"""Typer CLI — the composition root (outer shell) of the runtime hexagon."""

from __future__ import annotations

import logging
import os
import shlex
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from itertools import count as _count
from pathlib import Path
from typing import TYPE_CHECKING

import typer
from cli_output.adapters.factory import create_renderer
from cli_output.domain.enums import OutputFormat
from cli_output.domain.views import CustomView, ErrorView

from runtime.domain.models import PaletteUnavailableError

if TYPE_CHECKING:
    from cli_output.adapters.factory import Renderer

    from runtime.adapters.ags_supervision import AgsSupervisionProbe, AgsSupervisionRepair
    from runtime.adapters.daemon_status import DaemonReport, DaemonStatusSnapshot
    from runtime.adapters.dbus_event_bus import HubService, SignalSink
    from runtime.adapters.gtk4_app_subscriber import Gtk4AppSubscriber
    from runtime.adapters.systemd_notify import SystemdNotifier
    from runtime.application.apply_wallpaper import ApplyWallpaperResult
    from runtime.application.capture_host import CaptureHost
    from runtime.application.check_inputs import CheckInputsResult
    from runtime.application.clipboard_host import ClipboardHost
    from runtime.application.converge import ReactiveConvergeResult
    from runtime.application.doctor import DoctorReport, RepairResult
    from runtime.application.inspect import (
        HistoryRecord,
        InspectCacheResult,
        InspectStatusResult,
        PaletteInspection,
    )
    from runtime.application.planner import ConvergenceReport
    from runtime.application.prune import PrunePlan
    from runtime.application.reconcile import ReconcileResult
    from runtime.application.regenerate import RegenerateResult
    from runtime.application.regenerate_icons import RegenerateIconsResult
    from runtime.application.verify_cache import VerifyCacheResult
    from runtime.application.watch import WatchTrigger
    from runtime.domain.hub import HubEvent
    from runtime.domain.models import ChangeSet, DesktopState
    from runtime.ports.ags_app_refresher import IAgsAppRefresher
    from runtime.ports.bus_name_owner import IBusNameOwner
    from runtime.ports.desktop_reloader import IDesktopReloader
    from runtime.ports.event_bus import IJobRegistry
    from runtime.ports.host_event_source import IHostEventSource
    from runtime.ports.jobs import (
        IControlChannel,
        IControllableJobClient,
        IJobClient,
        IRecorderProcess,
    )
    from runtime.ports.wallpaper_applier import IWallpaperApplier
    from runtime.ports.watch_source import IWatchSource

app = typer.Typer(
    name="dotfiles-runtime",
    help=(
        "Dotfiles runtime engine.\n\n"
        "Manages wallpaper, state, history, and cache for the dotfiles system.\n\n"
        "Commands:\n"
        "  version  Show the installed package version\n"
        "  wallpaper set  Derive, cache, swap, reload, and persist state for a wallpaper\n"
        "  monitors list  List connected, enabled, non-mirrored outputs"
    ),
)

wallpaper_app = typer.Typer(help="Wallpaper commands")
app.add_typer(wallpaper_app, name="wallpaper")

inspect_app = typer.Typer(help="Inspect commands")
app.add_typer(inspect_app, name="inspect")

cache_app = typer.Typer(help="Cache commands")
inspect_app.add_typer(cache_app, name="cache")

daemon_app = typer.Typer(help="Reactive daemon commands (systemd ExecStart surface)")
app.add_typer(daemon_app, name="daemon")

icons_app = typer.Typer(help="Icons commands")
app.add_typer(icons_app, name="icons")

gtk4_app = typer.Typer(help="GTK4 app reload commands")
app.add_typer(gtk4_app, name="gtk4")

monitors_app = typer.Typer(help="Monitor commands")
app.add_typer(monitors_app, name="monitors")

logger = logging.getLogger(__name__)


def _call_with_producer(
    fn: Callable[..., object],
    *args: object,
    producer: str | None,
    **kwargs: object,
) -> object:
    """Call a composition helper, adding ``producer`` only for an override.

    Keeping the keyword absent for the default path preserves the historical
    call shape (tests and callers patch these helpers with narrow signatures).
    """
    if producer is None:
        return fn(*args, **kwargs)
    return fn(*args, producer=producer, **kwargs)


def _log_automatic_action(
    *,
    trigger: str,
    action: str,
    outcome: str,
    **fields: object,
) -> None:
    """Emit one structured log line for an automatic daemon action (AD-41).

    Every automatic action (reactive converge, its regenerate step, prune)
    records **what** ran, **why** (its trigger), and the outcome, so an
    invisible mutation is never possible. Fields ride both the message
    (greppable) and the ``LogRecord`` (``extra=``) for machine consumers.
    """
    details = " ".join(f"{key}={value}" for key, value in sorted(fields.items()))
    message = f"automatic action: trigger={trigger} action={action} outcome={outcome}"
    if details:
        message = f"{message} {details}"
    logger.info(message, extra={"trigger": trigger, "action": action, "outcome": outcome})


def _resolve_install_spine() -> Path:
    """Resolve provisioning install spine path (read-only, absolute).

    Resolution order (AD-15):
    1. Check ``$DOTFILES_INSTALL_SPINE`` env var (explicit override)
    2. Fallback: ``$XDG_DATA_HOME/dotfiles`` (default ``~/.local/share/dotfiles``)

    The result is always expanded and resolved to an absolute path: relative
    XDG/env values would otherwise make symlink targets and repo-fallback
    template discovery depend on the invoking CWD.
    """
    if explicit := os.environ.get("DOTFILES_INSTALL_SPINE"):
        return Path(explicit).expanduser().resolve()
    xdg_data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return (xdg_data / "dotfiles").expanduser().resolve()


def _resolve_state_root(session_id: str | None = None) -> Path:
    """Resolve runtime state root path (absolute).

    Uses ``$XDG_STATE_HOME/dotfiles`` (default ``~/.local/state/dotfiles``).
    Resolved to an absolute path so symlink targets never dangle when the
    env var holds a relative value.

    **Multi-session scoping (P5 follow-up).** Two concurrent graphical
    sessions of the same user otherwise share one ``state_root`` and cross-wire
    each other (one session's ``wallpaper set``/converge repoints the other's
    consumers). When a session identifier is resolvable the root becomes
    ``<base>/sessions/<id>``; with no identifier the historical single-session
    path is returned **byte-identically**. Resolution order:

    1. ``$DOTFILES_SESSION_ID`` (explicit override, sanitized; invalid/empty
       falls back to the unscoped path — a safe fallback, never a traversal);
    2. when ``$DOTFILES_SESSION_SCOPE`` is truthy, ``$XDG_SESSION_ID`` then the
       ``$XDG_RUNTIME_DIR`` basename (e.g. ``/run/user/1000`` → ``1000``).
    """
    xdg_state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    base = (xdg_state / "dotfiles").expanduser().resolve()
    scoped = _sanitize_session_id(session_id) if session_id is not None else _resolve_session_id()
    if scoped is None:
        return base
    return (base / "sessions" / scoped).resolve()


#: Explicit per-session ``state_root`` opt-in (P5 follow-up). Absent ⇒ the
#: historical single-session path is used byte-identically.
_SESSION_ID_ENV = "DOTFILES_SESSION_ID"
_SESSION_SCOPE_ENV = "DOTFILES_SESSION_SCOPE"
_SESSION_ID_ALLOWED = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")


def _truthy_env(value: str | None) -> bool:
    return value is not None and value.strip().lower() in {"1", "true", "yes", "on"}


def _sanitize_session_id(raw: str | None) -> str | None:
    """Return a safe session id, or ``None`` (safe fallback to unscoped).

    Rejects empty/``.``/``..`` and anything outside ``[A-Za-z0-9._-]`` so a
    hostile/odd environment value can never escape the sessions directory.
    """
    if raw is None:
        return None
    candidate = raw.strip()
    if not candidate or candidate in {".", ".."}:
        return None
    if any(ch not in _SESSION_ID_ALLOWED for ch in candidate):
        return None
    return candidate


def _resolve_session_id() -> str | None:
    """Resolve a session identifier, or ``None`` for single-session default."""
    explicit = _sanitize_session_id(os.environ.get(_SESSION_ID_ENV))
    if explicit is not None:
        return explicit
    if not _truthy_env(os.environ.get(_SESSION_SCOPE_ENV)):
        return None
    session = _sanitize_session_id(os.environ.get("XDG_SESSION_ID"))
    if session is not None:
        return session
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir:
        return _sanitize_session_id(Path(runtime_dir).name)
    return None


def _resolve_config_home() -> Path:
    """Resolve the user config home (absolute).

    Uses ``$XDG_CONFIG_HOME`` (default ``~/.config``), resolved so the
    relocated intent path is CWD-independent.
    """
    xdg_config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return xdg_config.expanduser().resolve()


def _resolve_desired_path() -> Path:
    """Resolve the relocated intent document path (AD-39).

    ``$XDG_CONFIG_HOME/dotfiles/desired.json`` — deliberately OUTSIDE
    ``state_root`` so the runtime can watch it without watching an output it
    writes.
    """
    from runtime.adapters.desired_state_reader import resolve_desired_path

    return resolve_desired_path(_resolve_config_home())


def _resolve_skin_name() -> str:
    """Resolve the selected skin from ``desired.json`` (default ``glass``).

    Malformed intent propagates loudly (the same strict reader the declarative
    planner uses); an absent document means the frozen default.
    """
    from runtime.adapters.desired_state_reader import read_desired_state
    from runtime.domain.models import DEFAULT_SKIN

    desired = read_desired_state(_resolve_desired_path())
    return desired.skin if desired is not None else DEFAULT_SKIN


def _resolve_desired_mode() -> str:
    """Resolve the palette mode from ``desired.json`` (default ``smart``).

    Malformed intent propagates loudly before any palette work; an absent
    document means the runtime default. The mode is forwarded to tpr's
    ``settings.output.default_mode`` and folded into the palette cache key.
    """
    from runtime.adapters.desired_state_reader import read_desired_state
    from runtime.domain.models import DEFAULT_DESIRED_MODE

    desired = read_desired_state(_resolve_desired_path())
    return desired.mode if desired is not None else DEFAULT_DESIRED_MODE


def _run_seed_if_needed(*, producer: str | None = None) -> None:
    """Run first-run seeding if current.json is absent.

    Validates provisioning output before constructing the use case, then
    runs it under the same ``converge.lock`` as every other mutation. The
    use case's inner seed mutex is a pass-through, so there is no nested
    flock and a killed process releases the kernel lock automatically.
    Failures are logged loudly (error level) but do not prevent CLI commands
    from executing.
    """
    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()

    # Pre-validate before constructing anything (Task 3 contract): a missing
    # provisioning spine is expected on machines provisioned without a default
    # desktop — skip quietly; anything else fails loudly below.
    # The wallpaper itself lives in the assets role's output (Story 2-6
    # AC 2): the ``wallpapers.tar.gz`` tarball unpacks to
    # ``<install>/wallpapers/`` including ``default.png``.
    default_png = install_spine / "wallpapers" / "default.png"
    if not default_png.is_file():
        logger.warning(
            "seed skipped: provisioning output not found (%s); "
            "run provisioning to enable first-run seeding",
            default_png,
        )
        return

    try:
        from runtime.adapters.consumer_path_spec import StaticConsumerPathSpec
        from runtime.adapters.converge_lock import ConvergeLock
        from runtime.adapters.flock_seed_mutex import PassThroughSeedMutex
        from runtime.adapters.hyprland_host_defaults import HyprlandHostDefaults
        from runtime.adapters.hyprland_monitor_source import HyprlandMonitorSource
        from runtime.adapters.itr_adapter import ItrAdapter
        from runtime.adapters.json_state_repository import JsonStateRepository
        from runtime.adapters.seeder import CacheSeeder
        from runtime.adapters.skin_expander import SkinExpander
        from runtime.adapters.weg_adapter import WegAdapter
        from runtime.application.palette_producer import create_palette_producer
        from runtime.application.seed_cache import SeedCacheUseCase
        from runtime.ports.wallpaper_backend import IStaticWallpaperBackend, IVideoWallpaperBackend
        from runtime.ports.wallpaper_backend_factory import (
            IWallpaperBackendFactory,
            _validate_static_backend,
            _validate_video_backend,
        )

        state_repo = JsonStateRepository(state_root=state_root)
        palette_producer = create_palette_producer(
            install_spine, producer=producer, mode=_resolve_desired_mode()
        )
        weg = WegAdapter()
        itr = ItrAdapter()
        seeder = CacheSeeder(state_root, consumer_spec=StaticConsumerPathSpec())
        # First-run seeding is a sub-step of the one convergence: the outer
        # ConvergeLock serializes it against daemon/CLI mutations, and the
        # use case's inner mutex is a pass-through (no nested flock).
        mutex = PassThroughSeedMutex()

        # Factory is not used by SeedCacheUseCase (wallpaper backend deferred to Epic 2).
        # Faithful placeholder: validates backend types per the port contract
        # (Literal is static-only) and refuses to create backends.
        class _NoOpFactory(IWallpaperBackendFactory):
            def create_static(
                self,
                backend_type: object,
            ) -> IStaticWallpaperBackend:
                _validate_static_backend(backend_type)
                raise NotImplementedError("wallpaper backend deferred to Epic 2")

            def create_video(
                self,
                backend_type: object,
            ) -> IVideoWallpaperBackend:
                _validate_video_backend(backend_type)
                raise NotImplementedError("wallpaper backend deferred to Epic 2")

            def auto_detect(self, source_path: str) -> None:
                return None

        use_case = SeedCacheUseCase(
            state_repo=state_repo,
            palette_producer=palette_producer,
            weg=weg,
            itr=itr,
            factory=_NoOpFactory(),
            install_spine=install_spine,
            state_root=state_root,
            seeder=seeder,
            mutex=mutex,
            monitor_source=HyprlandMonitorSource(),
            skin_name=_resolve_skin_name(),
            skin_expander=SkinExpander(),
            host_defaults=HyprlandHostDefaults(),
        )
        with ConvergeLock(state_root).hold():
            use_case.run()
    except (ValueError, RuntimeError) as exc:
        # Corrupt state, palette generation failure, provisioning contract
        # violations — must be observable (debug-level hid real failures).
        logger.error(
            "first-run seeding failed: %s — inspect/repair state under %s and re-run",
            exc,
            state_root,
        )
    except Exception:
        logger.exception("first-run seeding failed unexpectedly")


@app.callback()
def main_callback(
    ctx: typer.Context,
    output_format: OutputFormat = typer.Option(
        OutputFormat.PLAIN,
        "--format",
        "-f",
        help="Output format",
    ),
) -> None:
    # Surface INFO logs (e.g. prune's per-removal line) when no handler is
    # configured; never override an embedding app's logging.
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # P3 — do not auto-seed before reconcile (reconcile must fail loud on
    # absent state). Same for the read-only inspect commands (Story 3.2,
    # AC 3): auto-seeding would mask the absent-state error on provisioned
    # machines and invoke tpr/weg/itr for free behind a read command.
    # The COMMAND comes from typer's resolved context (never argv parsing:
    # operands named "reconcile"/flag values must not skip seeding, and
    # flag-first invocations must).
    if ctx.invoked_subcommand in (
        "reconcile",
        "inspect",
        "icons",
        "doctor",
        "daemon",
        "capture",
        "clipboard",
        "gtk4",
        "monitors",
    ):
        return
    _run_seed_if_needed()


@dataclass(frozen=True, slots=True)
class _WallpaperSetResult:
    """Combined outcome of the ``wallpaper set`` visible-first chain.

    Keeps the apply's per-layer cache-hit descriptors (which layers were
    derived vs served from cache) alongside the reconcile's swap/reload
    data (``repointed``/``skipped``/``cache_regenerated``/
    ``reload_failures``) so the CLI renders both coherently. The
    additive ``visible_at``/``themed_at`` ISO timestamps and
    ``swap_elapsed_s``/``theme_elapsed_s`` durations pin the two D1
    phases for the ``--format json`` object and the human summary.
    """

    apply: ApplyWallpaperResult
    reconcile: ReconcileResult
    visible_at: str = ""
    themed_at: str = ""
    swap_elapsed_s: float = 0.0
    theme_elapsed_s: float = 0.0
    producer: str = ""
    producer_source: str = ""
    producer_engine: str | None = None


def _build_reloaders(state_root: Path, *, include_terminal: bool = True) -> list[IDesktopReloader]:
    """Build the deterministic palette/UI consumer reloader list (AD-17).

    Shared by ``reconcile`` and ``wallpaper set`` in the same pinned order:
    Hyprland (``hyprctl reload``), then the terminal palette (OSC from
    ``current/colors.sequences``) when ``include_terminal`` is set, then the
    kitty, btop and nvim reloaders (each ``SIGUSR*``) last.

    AGS is deliberately absent: it is driven by the manifest-discovered
    :class:`AgsAppRefreshCoordinator` (parallel live lane + serialized restart
    lane), not by an ordinary boolean reloader. Event-driven consumers are NOT
    part of this synchronous chain: the daemon-hosted GTK4 restart subscriber
    and ICME's live refresh act on ``wallpaper.state done`` afterwards.

    ``include_terminal=False`` excludes ``TerminalColorApplier`` — the
    daemon has no controlling tty, so the ``/dev/tty`` applier would surface
    a failure on every converge. CLI runs keep it (they may run inside a
    terminal).
    """
    from runtime.adapters.btop_reloader import BtopReloader
    from runtime.adapters.hyprland_reloader import HyprlandReloader
    from runtime.adapters.kitty_reloader import KittyReloader
    from runtime.adapters.nvim_reloader import NvimReloader
    from runtime.adapters.terminal_color_applier import TerminalColorApplier

    reloaders: list[IDesktopReloader] = [HyprlandReloader()]
    if include_terminal:
        reloaders.append(TerminalColorApplier(state_root=state_root))
    reloaders.append(KittyReloader())
    # LAST: btop re-reads its theme from disk on SIGUSR2, so the consumer
    # pointer must already have been repointed by the seeder. Mirrors the
    # KittyReloader ordering constraint.
    reloaders.append(BtopReloader())
    # AFTER btop: nvim reads the same on-disk palette artifact, so the
    # seeder must already have repointed the consumer pointer.
    reloaders.append(NvimReloader())
    return reloaders


def _build_app_refresher(state_root: Path, install_spine: Path) -> IAgsAppRefresher:
    """Build the manifest-driven AGS refresh coordinator (AD-27…AD-30).

    Discovery reads only the installed spine's ``config/`` links; the ledger
    and operation lock live under the runtime state root.
    """
    from runtime.adapters.ags_app_refresh import AgsAppRefreshCoordinator
    from runtime.adapters.json_state_repository import JsonStateRepository

    return AgsAppRefreshCoordinator(
        state_root=state_root,
        install_spine=install_spine,
        state_repo=JsonStateRepository(state_root=state_root),
    )


def _build_wallpaper_applier(state_root: Path) -> IWallpaperApplier:
    """Build Hyprpaper's distinct wallpaper-application actor."""
    from runtime.adapters.hyprpaper_reloader import HyprpaperWallpaperApplier

    return HyprpaperWallpaperApplier(state_root=state_root)


#: Domain topic published around every ``wallpaper set`` and every
#: ``icons regenerate`` (contract ``topics`` → ``wallpaper.state``):
#: ``applying`` at start, ``visible`` after the swap (set only — pixels
#: never change on regenerate), ``done``/``error`` at finish.
#: Publish-only — the synchronous commands register no job lease; the
#: hub's ``Emit`` needs no job.
_WALLPAPER_STATE_TOPIC = "wallpaper.state"

#: ``contracts/event-contract.json`` ``topics['wallpaper.state']`` enums. The
#: payload helper only publishes a member when it is in these sets, so a
#: future caller cannot make the hub reject the whole transition (the hub
#: reports schema violations as ``PayloadTooLarge``).
_WALLPAPER_STATE_TRIGGERS = frozenset({"set", "regenerate", "reconcile", "reactive"})
_WALLPAPER_STATE_STAGES = frozenset(
    {
        "setting_wallpaper",
        "generating_palette",
        "palette_generated",
        "preparing_appearance_assets",
        "appearance_assets_ready",
        "reconciling_consumers",
        "finished",
    }
)

#: Optional payload fields are summaries, never full manifests/stderr dumps.
#: These bounds keep ``wallpaper.state`` far below ``MAX_PAYLOAD_BYTES`` (64
#: KiB) even in the worst case and keep the single-line consumer text useful.
_MAX_WALLPAPER_HASH_CHARS = 128
_MAX_WALLPAPER_ERROR_CHARS = 512
_MAX_RELOAD_FAILURES = 32
_MAX_RELOAD_FAILURE_CHARS = 200


def _compact_text(value: object, limit: int) -> str:
    """Collapse whitespace and clamp one optional string field."""
    text = " ".join(str(value).split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)].rstrip() + "..."


def _compact_wallpaper_state_payload(
    *,
    state: str,
    wallpaper_hash: str,
    trigger: str,
    stage: str | None,
    reload_failures: list[str] | None,
    error: str | None,
) -> dict[str, object]:
    """Build the bounded ``wallpaper.state`` payload (contract-valid members)."""
    payload: dict[str, object] = {
        "state": state,
        "wallpaper_hash": _compact_text(wallpaper_hash, _MAX_WALLPAPER_HASH_CHARS),
    }
    if trigger in _WALLPAPER_STATE_TRIGGERS:
        payload["trigger"] = trigger
    if stage in _WALLPAPER_STATE_STAGES:
        payload["stage"] = stage
    if reload_failures:
        payload["reload_failures"] = [
            _compact_text(item, _MAX_RELOAD_FAILURE_CHARS)
            for item in reload_failures[:_MAX_RELOAD_FAILURES]
        ]
    if error is not None:
        compact_error = _compact_text(error, _MAX_WALLPAPER_ERROR_CHARS)
        if compact_error:
            payload["error"] = compact_error
    return payload


def _build_wallpaper_client() -> IJobClient:
    """Build the production wallpaper-state publisher, degrading with no hub.

    Mirrors :func:`_build_capture_client`: one bus probe (never a poll).
    An absent daemon is reduced functionality — the set still applies, it
    simply publishes no ``wallpaper.state`` events — never an error
    (AD-41). The degraded adapter is a no-op so every caller path is
    identical on both arms.
    """
    from runtime.adapters.daemon_status import probe_session_bus
    from runtime.adapters.dbus_job_client import DbusJobClient
    from runtime.adapters.local_job_client import LocalJobClient

    snapshot = probe_session_bus()
    if not snapshot.name_owned:
        logger.info(
            "wallpaper: daemon absent (%s); applying without wallpaper.state events",
            snapshot.detail or "no owner for the hub name",
        )
        return LocalJobClient()
    return DbusJobClient()


def _publish_wallpaper_state(
    client: IJobClient,
    state: str,
    wallpaper_hash: str,
    trigger: str,
    *,
    stage: str | None = None,
    reload_failures: list[str] | None = None,
    error: str | None = None,
) -> None:
    """Publish one ``wallpaper.state`` transition; never fail the set.

    Emission is informational (AD-37: indicators, never control) — a hub
    failure must not turn a successful apply into a failed command, and a
    publish failure on the error path must not mask the original
    exception. ``trigger`` names the palette-affecting operation
    (``set``/``regenerate``/``reconcile``/``reactive``); an unknown value is
    omitted rather than sent into a schema rejection.

    The payload is deliberately a compact summary: optional error and
    reload-failure text is collapsed and clamped, stages/triggers are filtered
    through the contract enums, and optional members are dropped if a future
    field ever pushes the canonical JSON over the hub's 64 KiB cap.
    """
    try:
        from runtime.adapters.emit_validation import MAX_PAYLOAD_BYTES, payload_size_bytes

        payload = _compact_wallpaper_state_payload(
            state=state,
            wallpaper_hash=wallpaper_hash,
            trigger=trigger,
            stage=stage,
            reload_failures=reload_failures,
            error=error,
        )
        # Defensive fit: the bounded fields above already guarantee this, but
        # a publish must never fail because a caller smuggled in a huge value.
        for optional in ("error", "reload_failures", "stage"):
            if payload_size_bytes(payload) <= MAX_PAYLOAD_BYTES:
                break
            payload.pop(optional, None)
        size = payload_size_bytes(payload)
        if size > MAX_PAYLOAD_BYTES:  # pragma: no cover - only state/hash remain
            logger.warning(
                "wallpaper: wallpaper.state payload is %d bytes (limit %d); not publishing",
                size,
                MAX_PAYLOAD_BYTES,
            )
            return
        client.publish(
            _WALLPAPER_STATE_TOPIC,
            payload,
        )
    except Exception as exc:
        # A warning, never a traceback: the apply/reconcile outcome is the
        # real result and a bus/validation failure must not mask it.
        logger.warning(
            "wallpaper: wallpaper.state publish failed (state=%s stage=%s trigger=%s): "
            "%s; continuing",
            state,
            stage,
            trigger,
            exc,
        )


def _run_wallpaper_set(
    image_path: Path,
    *,
    suppress_history: bool = False,
    include_terminal: bool = True,
    client: IJobClient | None = None,
    producer: str | None = None,
) -> _WallpaperSetResult:
    """Run ``wallpaper set`` through the one ``converge(intent)`` function.

    There is no visible-first/two-pipeline chain in v3: the explicit wallpaper
    path is a generation input, the same derive → stage → commit → apply scope
    as ``reconcile`` and the daemon. A palette failure aborts before the commit
    pointer moves; the previous generation stays current.
    """
    from runtime.adapters.hashing import hash_file
    from runtime.application.apply_wallpaper import ApplyWallpaperResult
    from runtime.application.palette_producer import resolve_palette_producer
    from runtime.domain.models import PaletteUnavailableError

    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()
    if client is None:
        client = _build_wallpaper_client()
    try:
        resolved = image_path.expanduser().resolve()
        pending_hash = hash_file(resolved) if resolved.is_file() else ""
    except OSError:
        resolved = image_path
        pending_hash = ""
    _publish_wallpaper_state(
        client, "applying", pending_hash, "set", stage="setting_wallpaper"
    )
    started = time.monotonic()
    producer_resolution = resolve_palette_producer(install_spine, producer=producer)
    try:
        reconcile_result = _converge_cli(
            trigger="set",
            wallpaper_path=resolved,
            producer=producer,
            suppress_history=suppress_history,
            include_terminal=include_terminal,
        )
    except PaletteUnavailableError as exc:
        _publish_wallpaper_state(
            client, "error", pending_hash, "set", stage="generating_palette", error=str(exc)
        )
        try:
            from runtime.adapters.seeder import CacheSeeder

            CacheSeeder(state_root).append_failure(
                wallpaper_path=exc.wallpaper_path,
                wallpaper_hash=exc.wallpaper_hash,
                stage=exc.stage,
                tool=exc.tool,
                returncode=exc.returncode,
                stderr=exc.stderr,
                hint=exc.hint,
                error=str(exc),
                stdout=exc.stdout,
                elapsed_seconds=exc.elapsed_seconds,
                timed_out=exc.timed_out,
                termination=exc.termination,
                missing_artifacts=exc.missing_artifacts,
            )
        except Exception:
            logger.exception("wallpaper set: failed to append failures.jsonl record")
        raise
    except RuntimeError as exc:
        if "palette reconcile failed" in str(exc):
            failure = PaletteUnavailableError(
                str(exc),
                wallpaper_path=str(resolved),
                wallpaper_hash=pending_hash,
                tool=producer_resolution.producer,
                stderr="",
                hint=f"re-set the wallpaper / check {producer_resolution.producer}",
            )
            _publish_wallpaper_state(
                client, "error", pending_hash, "set", stage="generating_palette", error=str(failure)
            )
            raise failure from exc
        _publish_wallpaper_state(
            client, "error", pending_hash, "set", stage="reconciling_consumers", error=str(exc)
        )
        raise
    except Exception as exc:
        _publish_wallpaper_state(
            client, "error", pending_hash, "set", stage="reconciling_consumers", error=str(exc)
        )
        raise
    elapsed = time.monotonic() - started
    if not suppress_history:
        # Persist the explicit selection so a later reactive converge (e.g.
        # an icon save) keeps this wallpaper instead of re-applying the old
        # desired.json intent. The reactive path itself never rewrites intent.
        try:
            from runtime.adapters.desired_state_reader import update_desired_wallpaper

            update_desired_wallpaper(_resolve_desired_path(), str(resolved))
        except Exception as exc:  # noqa: BLE001 - intent update is best-effort
            logger.warning("wallpaper set: could not update desired.json: %s", exc)
    state = reconcile_result.state
    assert state.palette is not None
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    apply_result = ApplyWallpaperResult(
        wallpaper_hash=state.wallpaper.content_hash,
        palette=state.palette,
        effects=state.effects,
        icons=state.icons,
        cache_hit_palette="palette" not in reconcile_result.cache_regenerated,
        cache_hit_effects="effects" not in reconcile_result.cache_regenerated,
        cache_hit_icons="icons" not in reconcile_result.cache_regenerated,
        state=state,
    )
    _publish_wallpaper_state(
        client,
        "done",
        state.wallpaper.content_hash,
        "set",
        stage="finished",
        reload_failures=reconcile_result.reload_failures,
    )
    from runtime.adapters.dbus_job_client import DbusJobClient

    if isinstance(client, DbusJobClient):
        client.close()
    return _WallpaperSetResult(
        apply=apply_result,
        reconcile=reconcile_result,
        visible_at=now,
        themed_at=now,
        swap_elapsed_s=elapsed,
        theme_elapsed_s=0.0,
        producer=producer_resolution.producer,
        producer_source=producer_resolution.source,
        producer_engine=producer_resolution.engine,
    )


@app.command(help="Show the installed package version")
def version(
    output_format: OutputFormat = typer.Option(OutputFormat.PLAIN, "--format", "-f"),
) -> None:
    renderer = create_renderer(output_format)
    try:
        ver = _pkg_version("dotfiles-runtime")
    except PackageNotFoundError:
        renderer.error(
            ErrorView(
                kind="PackageNotFoundError",
                message="dotfiles-runtime package not installed",
            )
        )
        raise typer.Exit(code=1) from None

    renderer.custom(CustomView(plain=ver, object={"version": ver}, rich=ver))


_IMAGE_PATH_ARG = typer.Argument(help="Path to the wallpaper image file")
_OUTPUT_FORMAT_OPTION = typer.Option(OutputFormat.PLAIN, "--format", "-f")
_HISTORY_LIMIT_OPTION = typer.Option(
    20, "--limit", "-n", help="Maximum history entries to show (newest first, 0 = all)"
)
_CAPTURE_COMMAND_OPTION = typer.Option(
    ...,
    "--command",
    help="Recorder command line, e.g. 'gpu-screen-recorder -w DP-1 -o out.mp4'",
)
_CAPTURE_BACKEND_OPTION = typer.Option(
    None,
    "--backend",
    help="Recorder backend override (inferred from the executable when omitted)",
)
_CAPTURE_OUTPUT_PATH_OPTION = typer.Option(
    None,
    "--output-path",
    help="Final output file the 'Recording saved' toast reports (the "
    "capture-tool launcher threads its resolved path through here; the "
    "GIF pipeline reports the converted .gif, not the intermediate)",
)


@wallpaper_app.command("set")
def wallpaper_set(
    image_path: Path = _IMAGE_PATH_ARG,
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
    producer: str | None = typer.Option(
        None,
        "--producer",
        help="One-shot palette producer override (only 'tpr' is supported); the "
        "runtime-owned producer config is authoritative otherwise",
    ),
) -> None:
    """Derive, cache, swap, reload, and persist state for a wallpaper.

    The full end-to-end pipeline in one synchronous command (AD-12,
    visible-first D1): the swap phase imports the wallpaper, persists a
    wallpaper-only ``current.json``, repoints the wallpaper symlinks and
    applies the wallpaper immediately; the themed phase then derives the
    palette/effects/icons layers, ensures cache entries (zero tool
    invocations on cache hits), and writes the full ``current.json``;
    the chained converge repoints the ``current/`` symlinks atomically,
    appends a ``history.jsonl`` line (trigger ``"set"``), skips the already
    completed wallpaper stage, and reloads palette/UI consumers (Hyprland,
    AGS, terminal palette, Kitty). Failures are surfaced and exit non-zero
    (R5).
    """
    renderer = create_renderer(output_format)
    try:
        result = _call_with_producer(_run_wallpaper_set, image_path, producer=producer)
    except PaletteUnavailableError as exc:
        logger.error("wallpaper set failed: palette unavailable: %s", exc)
        renderer.error(
            ErrorView(
                kind="PaletteUnavailableError",
                message=str(exc),
                details=exc.to_details(),
            )
        )
        raise typer.Exit(code=1) from None
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("wallpaper set failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("wallpaper set failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="wallpaper set failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    # Apply/reload failures populate ReconcileResult.reload_failures; a
    # non-empty list is surfaced and
    # exits non-zero per R5 (no daemon retry) — the exact pattern the
    # reconcile command uses.
    if result.reconcile.reload_failures:
        failed = ", ".join(result.reconcile.reload_failures)
        logger.error("wallpaper set: apply/reload failed for %s", failed)
        renderer.error(
            ErrorView(
                kind="ReloadError",
                message=f"reload failed for: {failed}",
            )
        )
        raise typer.Exit(code=1) from None

    # Render the AUTHORITATIVE post-swap state (what reconcile actually
    # repointed/persisted), not apply's pre-swap snapshot: reconcile can
    # regenerate/degrade layers or converge a concurrent write, so
    # apply-pass descriptors are kept only for the cache-hit flags.
    state = result.reconcile.state
    palette_desc = "cache hit" if result.apply.cache_hit_palette else "generated"
    effects_desc = (
        "cache hit"
        if result.apply.cache_hit_effects
        else ("generated" if result.apply.effects else "unavailable")
    )
    icons_desc = (
        "cache hit"
        if result.apply.cache_hit_icons
        else ("generated" if result.apply.icons else "unavailable")
    )
    summary = (
        f"wallpaper applied: {state.wallpaper.content_hash[:12]}"
        f" (palette {palette_desc}, effects {effects_desc}, icons {icons_desc})"
        f", {len(result.reconcile.repointed)} symlink(s) repointed"
        + (
            f", {len(result.reconcile.consumer_symlinks)} consumer link(s)"
            if result.reconcile.consumer_symlinks
            else ""
        )
        + f"\nvisible in {result.swap_elapsed_s:.1f}s · themed in {result.theme_elapsed_s:.1f}s"
    )
    obj: dict[str, object] = {
        "wallpaper": state.wallpaper.content_hash,
        "palette": state.palette.entry_hash if state.palette else None,
        "effects": state.effects.entry_hash if state.effects else None,
        "icons": state.icons.entry_hash if state.icons else None,
        "producer": result.producer,
        "producer_source": result.producer_source,
        "producer_engine": result.producer_engine,
        "visible_at": result.visible_at,
        "themed_at": result.themed_at,
        "cache_hits": {
            "palette": result.apply.cache_hit_palette,
            "effects": result.apply.cache_hit_effects,
            "icons": result.apply.cache_hit_icons,
        },
        "repointed": [str(p) for p in result.reconcile.repointed],
        "consumer_symlinks": [str(p) for p in result.reconcile.consumer_symlinks],
        "skipped": list(result.reconcile.skipped),
        "cache_regenerated": list(result.reconcile.cache_regenerated),
        "reload_failures": list(result.reconcile.reload_failures),
        "appearance_hash": getattr(result.reconcile, "appearance_hash", None),
        "appearance_skin": getattr(result.reconcile, "appearance_skin", None),
        "appearance_mode": getattr(result.reconcile, "appearance_mode", None),
        "inputs_stale": [],
        "inputs_fresh": [],
        "inputs_check_error": None,
    }
    summary = _append_inputs_check(summary, obj)
    renderer.custom(CustomView(plain=summary, object=obj, rich=summary))


def _run_icons_regenerate(
    *,
    client: IJobClient | None = None,
    producer: str | None = None,
) -> RegenerateIconsResult:
    """Compose the icons-only ``icons regenerate`` pipeline (D3).

    The GUI's live-toggle path: re-derives ONLY the icons layer from the
    CURRENT palette and commits it through the same one
    ``converge.lock``/generation scope as wallpaper/skin/mode changes.
    That scope saves ``current.json``, appends one ``history.jsonl`` line
    (trigger ``"regenerate"``, icons detail), refreshes AGS only, and runs
    GC — wallpaper/palette/effects bytes are never touched (no flicker),
    pixels are never re-set.

    Concurrency contract: the one lock is acquired non-blocking up front.
    A convergence already in progress surfaces the existing GUI busy error
    (``SeedLockedError`` → non-zero exit, ``error`` event with an empty
    hash) instead of queuing or interleaving. Kernel ``flock`` releases on
    process death, so a crashed holder never wedges the next command.

    Events: ``applying`` at start, ``done``/``error`` at finish on
    ``wallpaper.state`` — never ``visible``. Absent/corrupt
    ``current.json`` fails loud before mutating anything (cache,
    symlinks, history, and generation untouched).

    ``client`` (tests): an injected :class:`IJobClient` recording the
    transitions; the CLI passes none and the production client is built.
    """
    from runtime.adapters.consumer_path_spec import StaticConsumerPathSpec
    from runtime.adapters.converge_lock import ConvergeLock, ConvergeLockBusyError
    from runtime.adapters.dbus_job_client import DbusJobClient
    from runtime.adapters.flock_seed_mutex import PassThroughSeedMutex
    from runtime.adapters.itr_adapter import ItrAdapter
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.seeder import CacheSeeder
    from runtime.adapters.weg_adapter import WegAdapter
    from runtime.application.palette_producer import create_palette_producer
    from runtime.application.regenerate_icons import RegenerateIconsUseCase
    from runtime.domain.models import SeedLockedError

    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()
    if client is None:
        client = _build_wallpaper_client()

    try:
        live = JsonStateRepository(state_root).load_current()
    except ValueError, RuntimeError, OSError:
        _publish_wallpaper_state(client, "error", "", "regenerate")
        raise
    if live is None:
        _publish_wallpaper_state(client, "error", "", "regenerate")
        raise RuntimeError(
            "nothing to regenerate: no runtime state recorded yet "
            "(run `dotfiles-runtime wallpaper set <img>` first)"
        )
    pending_hash = live.wallpaper.content_hash
    _publish_wallpaper_state(client, "applying", pending_hash, "regenerate")

    inner_mutex = PassThroughSeedMutex()
    palette_producer = create_palette_producer(install_spine, producer=producer)
    lock = ConvergeLock(state_root)
    try:
        with lock.hold(blocking=False):
            result = RegenerateIconsUseCase(
                state_repo=JsonStateRepository(state_root=state_root),
                palette_producer=palette_producer,
                weg=WegAdapter(),
                itr=ItrAdapter(),
                install_spine=install_spine,
                state_root=state_root,
                seeder=CacheSeeder(state_root, consumer_spec=StaticConsumerPathSpec()),
                mutex=inner_mutex,
                reloaders=[],
                app_refresher=_build_app_refresher(state_root, install_spine),
            ).run(acquire_lock=False)
    except ConvergeLockBusyError as exc:
        _publish_wallpaper_state(client, "error", "", "regenerate")
        raise SeedLockedError(
            f"icons regenerate already in progress (lock held): {lock.path}"
        ) from exc
    except Exception:
        _publish_wallpaper_state(client, "error", pending_hash, "regenerate")
        raise
    _publish_wallpaper_state(client, "done", result.state.wallpaper.content_hash, "regenerate")
    if isinstance(client, DbusJobClient):
        client.close()
    return result


@icons_app.command("regenerate")
def icons_regenerate(
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
    producer: str | None = typer.Option(
        None,
        "--producer",
        help="One-shot palette producer override (only 'tpr' is supported); the "
        "runtime-owned producer config is authoritative otherwise",
    ),
) -> None:
    """Re-render ONLY the icons layer from the live palette and reconverge.

    The live-toggle path (D3): re-derives icons from the current palette,
    repoints ``current/icons``, appends a ``history.jsonl`` line (trigger
    ``"regenerate"``), and reloads AGS only. Wallpaper pixels, palette, and
    effects are untouched (no flicker). Fails loud when no state has been
    recorded yet.
    """
    renderer = create_renderer(output_format)
    try:
        result = _call_with_producer(_run_icons_regenerate, producer=producer)
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("icons regenerate failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("icons regenerate failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="icons regenerate failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    if result.reload_failures:
        failed = ", ".join(result.reload_failures)
        logger.error("icons regenerate: reload failed for %s", failed)
        renderer.error(
            ErrorView(
                kind="ReloadError",
                message=f"reload failed for: {failed}",
            )
        )
        raise typer.Exit(code=1) from None

    if result.no_op:
        summary = (
            f"icons unchanged: {result.icons.entry_hash[:12]}"
            ", current generation kept"
        )
    else:
        summary = (
            f"icons regenerated: {result.icons.entry_hash[:12]}"
            f", {len(result.repointed)} symlink(s) repointed"
            + (
                f", {len(result.consumer_symlinks)} consumer link(s)"
                if result.consumer_symlinks
                else ""
            )
        )
    renderer.custom(
        CustomView(
            plain=summary,
            object={
                "icons": result.icons.entry_hash,
                "cache_hit": result.cache_hit,
                "no_op": result.no_op,
                "repointed": [str(p) for p in result.repointed],
                "consumer_symlinks": [str(p) for p in result.consumer_symlinks],
                "reload_failures": list(result.reload_failures),
            },
            rich=summary,
        )
    )


def _run_gtk4_restart() -> list[str]:
    """Restart every allowlisted running GTK4 app; return the names restarted.

    Manual/degraded-mode escape hatch (no daemon or hub required): reuses the
    same allowlist-only, race-free restart primitive as the daemon-hosted
    ``gtk4_app_subscriber``. Runs the primitive over exactly the apps it
    discovered, so the reported names match the restart attempt.

    Raises:
        RuntimeError: when any discovered app fails to restart.
    """
    from runtime.adapters import gtk4_app_reloader

    apps = gtk4_app_reloader._discover_gtk4_apps()
    names = [app.app_name for app in apps]
    if not gtk4_app_reloader.Gtk4AppReloader(app_lister=lambda: apps).reload():
        raise RuntimeError(f"restart failed for: {', '.join(names) or 'unknown'}")
    return names


@gtk4_app.command("restart")
def gtk4_restart(output_format: OutputFormat = _OUTPUT_FORMAT_OPTION) -> None:
    """Restart allowlisted running GTK4 apps to pick up the active palette.

    Escape hatch for degraded mode (daemon/hub absent) and manual recovery;
    no hub is required. Uses the same restart primitive as the daemon-hosted
    subscriber and exits non-zero when any restart fails.
    """
    renderer = create_renderer(output_format)
    try:
        names = _run_gtk4_restart()
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("gtk4 restart failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("gtk4 restart failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="gtk4 restart failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    summary = (
        f"gtk4 restarted: {', '.join(names)}"
        if names
        else "gtk4: no allowlisted apps running; nothing to restart"
    )
    renderer.custom(CustomView(plain=summary, object={"restarted": names}, rich=summary))


def _run_monitors_list() -> dict[str, object]:
    """Compose the read-only monitor catalog (REQ-009).

    No state root, seeder, mutex, cache, or reloader: the command reads
    ``hyprctl monitors -j`` and projects the contract shape. Detection
    failure is the adapter's empty list, which the projection renders as
    ``source: "unavailable"`` — never an exception.
    """
    from runtime.adapters.hyprland_monitor_source import HyprlandMonitorSource
    from runtime.application.monitors import catalog_payload

    return catalog_payload(HyprlandMonitorSource().list_monitors())


def _monitors_plain(payload: dict[str, object]) -> str:
    """One line per targetable monitor; a single line when unavailable."""
    monitors = payload.get("monitors")
    if not isinstance(monitors, list) or not monitors:
        return "no monitors available"
    lines: list[str] = []
    for monitor in monitors:
        if not isinstance(monitor, dict):
            continue
        geometry = monitor.get("geometry")
        if not isinstance(geometry, dict):
            geometry = {}
        focus = " [focused]" if monitor.get("focused") else ""
        lines.append(
            f"{monitor.get('connector')}\t{monitor.get('label')}"
            f"\t{geometry.get('width')}x{geometry.get('height')}"
            f"+{geometry.get('x')}+{geometry.get('y')}"
            f"\tscale={monitor.get('scale')} transform={monitor.get('transform')}{focus}"
        )
    return "\n".join(lines) if lines else "no monitors available"


@monitors_app.command("list")
def monitors_list(output_format: OutputFormat = _OUTPUT_FORMAT_OPTION) -> None:
    """List connected, enabled, non-mirrored outputs.

    Read-only and safe in headless/CI: no daemon, no state/XDG write, no
    provisioned spine. ``--format json`` is the machine contract
    (``schema_version: 1``); detection failure exits 0 with
    ``source: "unavailable"`` and an empty list.
    """
    renderer = create_renderer(output_format)
    try:
        payload = _run_monitors_list()
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("monitors list failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("monitors list failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="monitors list failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    plain = _monitors_plain(payload)
    renderer.custom(CustomView(plain=plain, object=payload, rich=plain))


def _append_inputs_check(summary: str, obj: dict[str, object]) -> str:
    """Run the invalidation check and append its result (Story 4.7).

    Informational only (AC 4): a stale input never changes the exit code —
    the reload gate already owns set failure — and a check failure is a
    warning line, never swallowed and never promoted to a set failure.
    """
    try:
        check = _run_check_inputs()
    except (ValueError, RuntimeError, OSError) as exc:
        logger.warning("wallpaper set: inputs check failed: %s", exc)
        obj["inputs_check_error"] = str(exc)
        return summary + f"\ninputs check failed: {exc}"
    except Exception:
        logger.warning("wallpaper set: inputs check failed unexpectedly", exc_info=True)
        obj["inputs_check_error"] = "unexpected failure; see logs"
        return summary + "\ninputs check failed unexpectedly; see logs"
    stale = sorted(check.stale)
    fresh = sorted(check.fresh)
    obj["inputs_stale"] = stale
    obj["inputs_fresh"] = fresh
    if stale:
        fresh_desc = ", ".join(fresh) if fresh else "none"
        return summary + f"\ninputs stale: {', '.join(stale)} (fresh: {fresh_desc})"
    return summary + "\ninputs: all layers fresh"


def _committed_reconcile_result(state_root: Path, generation_hash: str) -> ReconcileResult:
    """Project a daemon-committed generation into the CLI result shape."""
    from runtime.adapters.generation_store import GenerationStore
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.application.reconcile import ReconcileResult

    state = JsonStateRepository(state_root=state_root).load_current()
    if state is None:
        raise RuntimeError(
            f"generation {generation_hash[:12]} committed but current.json is unavailable"
        )
    store = GenerationStore(state_root)
    return ReconcileResult(
        repointed=[],
        skipped=[],
        state=state,
        cache_regenerated=[],
        generation_hash=generation_hash,
        generation_path=store.generation_path(generation_hash),
    )


def _converge_cli_result(
    *,
    trigger: str,
    wallpaper_path: Path | None = None,
    producer: str | None = None,
    suppress_history: bool = False,
    include_terminal: bool = True,
    regenerate: bool = False,
) -> tuple[ReconcileResult, dict[str, object] | None]:
    """CLI entry returning the committed result plus the queue job payload.

    The preflight is one ``NameHasOwner``; if the daemon owns the bus name the
    CLI submits and waits on ``JobFinished`` (no state polling). With no
    daemon it runs the exact same convergence function under ``converge.lock``.
    A submitted job's payload (including ``regenerated``) is returned so a
    mutating command can report the committed work without reading a
    pre-commit snapshot.
    """
    from runtime.adapters.dbus_converge_client import DbusConvergeClient
    from runtime.adapters.desired_state_reader import read_desired_state
    from runtime.application.generation_converge import ConvergeIntent, intent_hash_for

    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()
    desired = read_desired_state(_resolve_desired_path())
    wallpaper = wallpaper_path.expanduser().resolve() if wallpaper_path is not None else None
    if wallpaper is None and desired is not None:
        candidate = Path(desired.wallpaper).expanduser()
        wallpaper = candidate if candidate.is_file() else None
    if wallpaper is not None:
        from runtime.adapters.hashing import hash_file

        wallpaper_hash = hash_file(wallpaper)
    else:
        from runtime.adapters.json_state_repository import JsonStateRepository

        current = JsonStateRepository(state_root=state_root).load_current()
        wallpaper_hash = current.wallpaper.content_hash if current is not None else "0" * 64
    resolved_skin = desired.skin if desired is not None else _resolve_skin_name()
    resolved_mode = desired.mode if desired is not None else _resolve_desired_mode()
    request = {
        "trigger": trigger,
        "wallpaperPath": str(wallpaper) if wallpaper is not None else None,
        "skin": resolved_skin,
        "mode": resolved_mode,
        # Queue jobs execute in the daemon, so the caller's history, tty, and
        # regenerate intent must travel with the request: a reactive
        # composite's inner reconcile stays history-suppressed and terminal
        # reloaders stay off.
        "suppressHistory": bool(suppress_history),
        "includeTerminal": bool(include_terminal),
        "regenerate": bool(regenerate),
    }
    intent_hash = intent_hash_for(
        wallpaper=wallpaper_hash,
        skin=resolved_skin,
        mode=resolved_mode,
    )
    client = DbusConvergeClient(state_root=state_root)
    try:
        job = (
            None
            if os.environ.get("DOTFILES_RUNTIME_DISABLE_DAEMON") == "1"
            else client.submit(intent_hash, request)
        )
    except RuntimeError as exc:
        if "cannot connect to the session bus" not in str(exc):
            logger.error("converge: daemon job failed: %s", exc)
            raise
        # No session bus is the same reduced-functionality state as no daemon
        # owning the name: run the one convergence under ``converge.lock``.
        logger.warning("converge: session bus unavailable (%s); running fallback", exc)
        job = None
    except TimeoutError as exc:
        logger.error("converge: daemon job failed: %s", exc)
        raise
    if job is not None and job.generation_hash is not None:
        return _committed_reconcile_result(state_root, job.generation_hash), job.payload
    engine = _build_converge_engine(
        state_root,
        install_spine,
        producer=producer,
        suppress_history=suppress_history,
        include_terminal=include_terminal,
        regenerate=regenerate,
    )
    outcome = engine.converge(
        ConvergeIntent(
            trigger=trigger,
            source="cli",
            wallpaper_path=wallpaper,
            # The queue key is host-free; reconcile computes the generation
            # intent from the snapshot it reads inside converge.lock.
            intent_hash=None,
        )
    )
    return outcome.reconcile, {
        "generationHash": outcome.generation_hash,
        "regenerated": list(getattr(outcome, "regenerated", ()) or ()),
    }


def _converge_cli(
    *,
    trigger: str,
    wallpaper_path: Path | None = None,
    producer: str | None = None,
    suppress_history: bool = False,
    include_terminal: bool = True,
    regenerate: bool = False,
) -> ReconcileResult:
    """Return only the committed reconcile state for the one convergence."""
    result, _payload = _converge_cli_result(
        trigger=trigger,
        wallpaper_path=wallpaper_path,
        producer=producer,
        suppress_history=suppress_history,
        include_terminal=include_terminal,
        regenerate=regenerate,
    )
    return result


def _run_reconcile(
    *,
    trigger: str = "reconcile",
    regenerate: bool = False,
    suppress_history: bool = False,
    include_terminal: bool = True,
    producer: str | None = None,
) -> ReconcileResult:
    """Compose and run ReconcileDesktopStateUseCase (reconcile command).

    Mirrors ``_run_wallpaper_set``'s wiring: resolve state_root /
    install_spine (both absolute), construct the JSON state repository,
    the palette/WEG/ITR adapters, the ``CacheSeeder``, and the state mutex,
    then inject all of them into ``ReconcileDesktopStateUseCase``. The
    mutex is the same flock file the seeder and apply use: reconcile
    serializes against concurrent ``wallpaper set`` (Story 1.13 review,
    D1 decision).

    ``suppress_history`` builds the history-suppressing seeder for callers
    that own the audit line elsewhere; the reactive composite no longer sets
    it because its inner reconcile appends the single ``reactive`` line under
    the commit lock (BUG-013).
    """
    return _converge_cli(
        trigger=trigger,
        regenerate=regenerate,
        producer=producer,
        suppress_history=suppress_history,
        include_terminal=include_terminal,
    )


def _build_converge_engine(
    state_root: Path,
    install_spine: Path,
    *,
    producer: str | None = None,
    suppress_history: bool = False,
    include_terminal: bool = True,
    regenerate: bool = False,
):
    """Build the one execution implementation for daemon and CLI.

    The factory receives ``(source, job_id)`` so the committed manifest records
    who ran the single pipeline. The mutex is a pass-through: ``converge.lock``
    is the only lock and the engine holds it across an optional regenerate
    pre-step plus the commit/history scope (BUG-013).
    """
    from runtime.adapters.consumer_path_spec import StaticConsumerPathSpec
    from runtime.adapters.converge_lock import ConvergeLock
    from runtime.adapters.flock_seed_mutex import PassThroughSeedMutex
    from runtime.adapters.generation_store import GenerationStore
    from runtime.adapters.hyprland_host_defaults import HyprlandHostDefaults
    from runtime.adapters.itr_adapter import ItrAdapter
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.seeder import CacheSeeder
    from runtime.adapters.skin_expander import SkinExpander
    from runtime.adapters.weg_adapter import WegAdapter
    from runtime.application.generation_converge import ConvergenceEngine
    from runtime.application.palette_producer import create_palette_producer
    from runtime.application.reconcile import ReconcileDesktopStateUseCase

    def _factory(source: str, job_id: str | None) -> ReconcileDesktopStateUseCase:
        return ReconcileDesktopStateUseCase(
            state_repo=JsonStateRepository(state_root=state_root),
            palette_producer=create_palette_producer(
                install_spine, producer=producer, mode=_resolve_desired_mode()
            ),
            weg=WegAdapter(),
            itr=ItrAdapter(),
            install_spine=install_spine,
            state_root=state_root,
            seeder=CacheSeeder(
                state_root,
                consumer_spec=StaticConsumerPathSpec(),
                suppress_history=suppress_history,
            ),
            mutex=PassThroughSeedMutex(),
            converge_lock=ConvergeLock(state_root),
            generation_store=GenerationStore(state_root),
            source_kind=source,
            job_id=job_id,
            reloaders=_build_reloaders(state_root, include_terminal=include_terminal),
            wallpaper_applier=_build_wallpaper_applier(state_root),
            app_refresher=_build_app_refresher(state_root, install_spine),
            skin_name=_resolve_skin_name(),
            skin_expander=SkinExpander(),
            host_defaults=HyprlandHostDefaults(),
        )

    pre_step = (
        (
            lambda: _run_regenerate_stale(
                suppress_history=True,
                reconcile=False,
                include_terminal=include_terminal,
                producer=producer,
            )
        )
        if regenerate
        else None
    )
    return ConvergenceEngine(
        _factory,
        lock=ConvergeLock(state_root),
        regenerate=pre_step,
    )


def _run_check_inputs(*, producer: str | None = None) -> CheckInputsResult:
    """Compose and run CheckInputsUseCase (reconcile --check-inputs).

    Read-only wiring (Story 1.3): resolve state_root / install_spine (both
    absolute), construct the JSON state repository, resolve the four spine
    inputs via ``derive.find_*`` (composition owns discovery per the Story 1.2
    seam), build the ``InvalidationQueryAdapter``, and inject the repository,
    the port, and the adapter's ``recorded_inputs`` reader into
    ``CheckInputsUseCase``. No seeder, mutex, derivation adapters, or
    reloaders — inspection mutates nothing and invokes no tools.
    """
    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()

    from runtime.adapters.invalidation import InvalidationQueryAdapter
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.application.check_inputs import CheckInputsUseCase
    from runtime.application.derive import (
        find_effects_catalog,
        find_icon_mappings,
        find_icon_templates,
    )
    from runtime.application.palette_producer import create_palette_producer

    palette_producer = create_palette_producer(install_spine, producer=producer)
    invalidation = InvalidationQueryAdapter(
        state_root=state_root,
        catalog_path=find_effects_catalog(install_spine),
        icon_templates=find_icon_templates(install_spine),
        icon_mappings=find_icon_mappings(install_spine),
        palette_producer=palette_producer,
    )
    use_case = CheckInputsUseCase(
        state_repo=JsonStateRepository(state_root=state_root),
        invalidation=invalidation,
        recorded_inputs=invalidation.recorded_inputs,
    )
    return use_case.run()


@dataclass(frozen=True, slots=True)
class _ReconcilePlanResult:
    """Combined outcome of the ``reconcile --plan`` read-only preview.

    Keeps the stale set from ``CheckInputsUseCase`` alongside the removal
    plan from ``PruneUseCase`` so the CLI renders both coherently. Pure
    composition-root data — no application-layer unit backs it (the Phase 4
    diff engine will replace these internals behind this same surface).
    """

    stale: frozenset[str]
    fresh: frozenset[str]
    removals: dict[str, tuple[str, ...]]
    kept: dict[str, int]
    total_removable: int
    keep: int
    prune_pinned: bool


@dataclass(frozen=True, slots=True)
class _DeclarativePlanResult:
    """Declarative ``reconcile --plan`` preview (Story 4.5).

    The real gap (``ChangeSet``) plus the stale/fresh continuity rows and the
    AD-30 prunable set. Pure composition-root data like
    :class:`_ReconcilePlanResult`.
    """

    stale: frozenset[str]
    fresh: frozenset[str]
    changeset: ChangeSet
    prunable: dict[str, tuple[str, ...]]
    total_removable: int
    compute_keep: int
    current_keep: int
    prune_pinned: bool


def _run_reconcile_plan(
    keep: int | None, prune_pinned: bool, *, producer: str | None = None
) -> _ReconcilePlanResult | _DeclarativePlanResult:
    """Compose and run the ``reconcile --plan`` read-only preview.

    Composes the two existing read-only use cases (precedent:
    ``_run_wallpaper_set`` composes apply + reconcile): ``CheckInputsUseCase``
    for the stale set, ``PruneUseCase`` for the removal set. No seeder,
    mutex (no lock — read-only like dry-run), derivation adapters,
    reloaders, or history appends — the preview mutates nothing and invokes
    no tools.

    With a ``desired.json`` present (Story 4.5), the declarative branch
    engages: the same adapter callables feed ``build_actual_state`` and the
    ``ChangeSet`` diff. Absent file → legacy imperative output untouched.
    Malformed file → ``ValueError`` (loud, never silent fallback).
    """
    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()

    from runtime.adapters.desired_state_reader import read_desired_state
    from runtime.adapters.invalidation import InvalidationQueryAdapter
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.prune_source import entries_for, seed_pins
    from runtime.application.check_inputs import CheckInputsUseCase
    from runtime.application.derive import (
        find_effects_catalog,
        find_icon_mappings,
        find_icon_templates,
    )
    from runtime.application.palette_producer import create_palette_producer
    from runtime.application.prune import PruneUseCase

    state_repo = JsonStateRepository(state_root=state_root)
    # Fail fast on malformed intent: before any invalidation work, loud
    # ValueError on bad file (AC 4) — never silent fallback to imperative.
    desired = read_desired_state(_resolve_desired_path())
    palette_producer = create_palette_producer(
        install_spine, producer=producer, mode=_resolve_desired_mode()
    )
    invalidation = InvalidationQueryAdapter(
        state_root=state_root,
        catalog_path=find_effects_catalog(install_spine),
        icon_templates=find_icon_templates(install_spine),
        icon_mappings=find_icon_mappings(install_spine),
        palette_producer=palette_producer,
    )
    check_result = CheckInputsUseCase(
        state_repo=state_repo,
        invalidation=invalidation,
        recorded_inputs=invalidation.recorded_inputs,
    ).run()
    if desired is None:
        resolved_keep = keep if keep is not None else 5
        plan = PruneUseCase(
            state_repo=state_repo,
            entries_for=lambda layer: entries_for(state_root, layer),
            seed_pins=lambda: seed_pins(state_root),
            keep=resolved_keep,
        ).run(prune_pinned=prune_pinned)
        return _ReconcilePlanResult(
            stale=frozenset(check_result.stale),
            fresh=frozenset(check_result.fresh),
            removals=dict(plan.removals),
            kept=dict(plan.kept),
            total_removable=plan.total_removable,
            keep=resolved_keep,
            prune_pinned=prune_pinned,
        )
    # Declarative branch (AD-30 precedence: code default < desired < CLI flag).
    if keep is not None:
        desired = replace(desired, keep=keep)
    compute_keep = keep if keep is not None else desired.keep
    current_keep = keep if keep is not None else 5
    from runtime.application.actual_state import build_actual_state
    from runtime.application.diff import diff_states

    actual = build_actual_state(
        state_repo.load_current(),
        lambda layer: entries_for(state_root, layer),
        lambda: seed_pins(state_root),
        compute_keep,
        prune_pinned,
    )
    changeset = diff_states(desired, actual, current_keep)
    prunable = dict(actual.prunable_hashes)
    return _DeclarativePlanResult(
        stale=frozenset(check_result.stale),
        fresh=frozenset(check_result.fresh),
        changeset=changeset,
        prunable=prunable,
        total_removable=sum(len(hashes) for hashes in prunable.values()),
        compute_keep=compute_keep,
        current_keep=current_keep,
        prune_pinned=prune_pinned,
    )


def _run_regenerate_stale(
    *,
    suppress_history: bool = False,
    reconcile: bool = True,
    include_terminal: bool = True,
    producer: str | None = None,
) -> RegenerateResult:
    """Compose and run RegenerateStaleUseCase (reconcile --regenerate-stale).

    Mirrors ``_run_wallpaper_set``'s construction: resolve state_root /
    install_spine (both absolute), build one shared set of adapters
    (``CacheSeeder``, palette/WEG/ITR, pass-through inner mutex; the engine
    owns ``converge.lock``), resolve the four spine
    inputs via ``derive.find_*`` (composition owns discovery), then wire
    ``CheckInputsUseCase`` + ``DerivationPipeline`` + ``ReconcileDesktopState-
    UseCase`` (with ``_build_reloaders``) into ``RegenerateStaleUseCase``.
    Shared instances (not duplicated per use case) so locking and staging
    behave as one pipeline.

    ``suppress_history`` shares ONE history-suppressing seeder with the
    composite so the convergence writes a single audit line.

    When ``reconcile`` is true (the CLI command), this runs the same daemon
    converge job / fallback engine as every other mutation, so the returned
    state is the committed generation and never a pre-commit snapshot
    (BUG-013). ``reconcile=False`` is the engine's regenerate-only pre-step
    (inside the same job and ``converge.lock``) and stays local.
    """
    if reconcile:
        from runtime.application.regenerate import RegenerateResult

        committed, payload = _converge_cli_result(
            trigger="regenerate",
            producer=producer,
            suppress_history=suppress_history,
            include_terminal=include_terminal,
            regenerate=True,
        )
        regenerated = frozenset(
            str(layer)
            for layer in (payload or {}).get("regenerated", ())
            if isinstance(layer, str)
        )
        return RegenerateResult(
            regenerated=regenerated,
            state=committed.state,
            repointed=tuple(committed.repointed),
            reload_failures=tuple(committed.reload_failures),
        )

    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()

    from runtime.adapters.consumer_path_spec import StaticConsumerPathSpec
    from runtime.adapters.flock_seed_mutex import PassThroughSeedMutex
    from runtime.adapters.hyprland_host_defaults import HyprlandHostDefaults
    from runtime.adapters.invalidation import InvalidationQueryAdapter
    from runtime.adapters.itr_adapter import ItrAdapter
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.seeder import CacheSeeder
    from runtime.adapters.skin_expander import SkinExpander
    from runtime.adapters.weg_adapter import WegAdapter
    from runtime.application.check_inputs import CheckInputsUseCase
    from runtime.application.derive import (
        DerivationPipeline,
        find_effects_catalog,
        find_icon_mappings,
        find_icon_templates,
    )
    from runtime.application.palette_producer import create_palette_producer
    from runtime.application.reconcile import ReconcileDesktopStateUseCase
    from runtime.application.regenerate import RegenerateStaleUseCase

    state_repo = JsonStateRepository(state_root=state_root)
    seeder = CacheSeeder(
        state_root, consumer_spec=StaticConsumerPathSpec(), suppress_history=suppress_history
    )
    # The regenerate-only pre-step runs inside the ConvergenceEngine's
    # converge.lock scope; a nested real lock would deadlock.
    mutex = PassThroughSeedMutex()
    palette_producer = create_palette_producer(
        install_spine, producer=producer, mode=_resolve_desired_mode()
    )
    weg, itr = WegAdapter(), ItrAdapter()
    invalidation = InvalidationQueryAdapter(
        state_root=state_root,
        catalog_path=find_effects_catalog(install_spine),
        icon_templates=find_icon_templates(install_spine),
        icon_mappings=find_icon_mappings(install_spine),
        palette_producer=palette_producer,
    )
    use_case = RegenerateStaleUseCase(
        check=CheckInputsUseCase(
            state_repo=state_repo,
            invalidation=invalidation,
            recorded_inputs=invalidation.recorded_inputs,
        ),
        pipeline=DerivationPipeline(
            state_root=state_root,
            seeder=seeder,
            palette_producer=palette_producer,
            weg=weg,
            itr=itr,
            install_spine=install_spine,
            skins=SkinExpander(),
        ),
        state_repo=state_repo,
        reconcile=ReconcileDesktopStateUseCase(
            state_repo=state_repo,
            palette_producer=palette_producer,
            weg=weg,
            itr=itr,
            install_spine=install_spine,
            state_root=state_root,
            seeder=seeder,
            mutex=mutex,
            reloaders=_build_reloaders(state_root, include_terminal=include_terminal),
            wallpaper_applier=_build_wallpaper_applier(state_root),
            app_refresher=_build_app_refresher(state_root, install_spine),
            skin_name=_resolve_skin_name(),
            skin_expander=SkinExpander(),
            host_defaults=HyprlandHostDefaults(),
        ),
        mutex=mutex,
        state_root=state_root,
    )
    return use_case.run(reconcile=reconcile)


def _build_supervision_probe() -> AgsSupervisionProbe | None:
    """Build the live systemd --user supervision probe (RFC §4.3)."""
    from runtime.adapters.ags_supervision import AgsSupervisionProbe

    return AgsSupervisionProbe(install_spine=_resolve_install_spine())


def _build_supervision_repair() -> AgsSupervisionRepair | None:
    """Build the safe restart/quit supervision repair (RFC §4.2/§4.3)."""
    from runtime.adapters.ags_supervision import AgsSupervisionRepair

    return AgsSupervisionRepair()


def _run_doctor_check() -> DoctorReport:
    """Compose and run DoctorUseCase.check (doctor command).

    Read-only wiring (Story 2.1): resolve state_root (absolute), construct
    the JSON state repository, inject both into ``DoctorUseCase``. No seeder,
    mutex, derivation adapters, or reloaders — the check mutates nothing.
    The live supervision probe is read-only too (systemctl/ags/busctl/proc).
    """
    state_root = _resolve_state_root()

    from runtime.adapters.hyprland_host_defaults import HyprlandHostDefaults
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.application.doctor import DoctorUseCase

    probe = _build_supervision_probe()
    use_case = DoctorUseCase(
        state_repo=JsonStateRepository(state_root=state_root),
        state_root=state_root,
        install_spine=_resolve_install_spine(),
        supervision_probe=probe,
        host_probe=HyprlandHostDefaults(),
    )
    return use_case.check()


def _run_doctor_repair(*, producer: str | None = None) -> RepairResult:
    """Compose and run DoctorRepairUseCase.repair (doctor --repair).

    Mutation wiring (Story 2.2), sharing ONE set of adapters with the
    composed reconcile (mirrors ``_run_regenerate_stale``): resolve
    state_root / install_spine (absolute), build the JSON repository, the
    seeder, the flock mutex, the palette/WEG/ITR adapters, the derivation
    pipeline, and the reconcile use case (with ``_build_reloaders``), then
    inject the read-only ``DoctorUseCase``, the ``quarantine_entry`` seam,
    and reconcile into ``DoctorRepairUseCase``.
    """
    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()

    from runtime.adapters.cache import quarantine_entry
    from runtime.adapters.consumer_path_spec import StaticConsumerPathSpec
    from runtime.adapters.flock_seed_mutex import PassThroughSeedMutex
    from runtime.adapters.hyprland_host_defaults import HyprlandHostDefaults
    from runtime.adapters.itr_adapter import ItrAdapter
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.seeder import CacheSeeder
    from runtime.adapters.skin_expander import SkinExpander
    from runtime.adapters.weg_adapter import WegAdapter
    from runtime.application.doctor import DoctorRepairUseCase, DoctorUseCase
    from runtime.application.palette_producer import create_palette_producer
    from runtime.application.reconcile import ReconcileDesktopStateUseCase

    state_repo = JsonStateRepository(state_root=state_root)
    seeder = CacheSeeder(state_root, consumer_spec=StaticConsumerPathSpec())
    # Reconcile acquires converge.lock itself; this inner mutex is a
    # pass-through so doctor --repair creates no second lock file.
    mutex = PassThroughSeedMutex()
    palette_producer = create_palette_producer(
        install_spine, producer=producer, mode=_resolve_desired_mode()
    )
    weg, itr = WegAdapter(), ItrAdapter()
    probe = _build_supervision_probe()
    repairer = _build_supervision_repair()
    use_case = DoctorRepairUseCase(
        doctor=DoctorUseCase(
            state_repo=state_repo,
            state_root=state_root,
            install_spine=install_spine,
            supervision_probe=probe,
            host_probe=HyprlandHostDefaults(),
        ),
        quarantine=lambda layer, entry_hash: quarantine_entry(state_root, layer, entry_hash),
        reconcile=ReconcileDesktopStateUseCase(
            state_repo=state_repo,
            palette_producer=palette_producer,
            weg=weg,
            itr=itr,
            install_spine=install_spine,
            state_root=state_root,
            seeder=seeder,
            mutex=mutex,
            reloaders=_build_reloaders(state_root),
            wallpaper_applier=_build_wallpaper_applier(state_root),
            app_refresher=_build_app_refresher(state_root, install_spine),
            skin_name=_resolve_skin_name(),
            skin_expander=SkinExpander(),
            host_defaults=HyprlandHostDefaults(),
        ),
        state_root=state_root,
        heal_history_tail=seeder.heal_torn_history_tail,
        append_history=seeder.append_history,
        state_repo=state_repo,
        supervision_repair=repairer.repair if repairer is not None else None,
    )
    return use_case.repair()


@app.command(help="Check current.json vs current/ symlinks vs cache entries for drift")
def doctor(
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
    repair: bool = typer.Option(
        False,
        "--repair",
        help="Quarantine bad entries and reconverge the desktop (mutating)",
    ),
    producer: str | None = typer.Option(
        None,
        "--producer",
        help="One-shot palette producer override (only 'tpr' is supported); the runtime-owned "
        "producer config is authoritative otherwise",
    ),
) -> None:
    """Report store/symlink/cache divergence; optionally repair it.

    Read-only drift detection (FR-3, CAP-3) by default: classifies every
    checked item ok/missing/diverged/dangling and exits non-zero on drift.
    With ``--repair`` (FR-4): quarantine bad entries by rename-aside and
    reconverge via reconcile (repopulate/repoint/save/history ``doctor``/reload),
    idempotent. Mutates nothing without the flag.
    """
    renderer = create_renderer(output_format)
    if repair:
        try:
            repair_result = _call_with_producer(_run_doctor_repair, producer=producer)
        except (ValueError, RuntimeError, OSError) as exc:
            logger.error("doctor --repair failed: %s", exc)
            renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
            raise typer.Exit(code=1) from None
        except Exception:
            logger.exception("doctor --repair failed unexpectedly")
            renderer.error(
                ErrorView(
                    kind="UnexpectedError",
                    message="doctor --repair failed unexpectedly; see logs",
                )
            )
            raise typer.Exit(code=1) from None

        if repair_result.reload_failures:
            failed = ", ".join(repair_result.reload_failures)
            logger.error("doctor --repair: reload failed for %s", failed)
            renderer.error(ErrorView(kind="ReloadError", message=f"reload failed for: {failed}"))
            raise typer.Exit(code=1) from None
        failed_actions = [
            action for action in repair_result.supervision_actions if action.returncode != 0
        ]
        if failed_actions:
            failed = ", ".join(f"{a.kind} {a.target}" for a in failed_actions)
            logger.error("doctor --repair: supervision action failed: %s", failed)
            renderer.error(
                ErrorView(kind="SupervisionError", message=f"supervision action failed: {failed}")
            )
            raise typer.Exit(code=1) from None
        action_note = ""
        if repair_result.supervision_actions:
            action_note = "; supervision: " + ", ".join(
                f"{action.kind} {action.target}" for action in repair_result.supervision_actions
            )
        if repair_result.history_trigger is None and repair_result.history_tail_quarantined is None:
            plain = (
                f"repaired: {action_note.removeprefix('; ')}"
                if action_note
                else "already clean: nothing to repair"
            )
        elif repair_result.history_trigger is None:
            plain = f"repaired: healed torn history tail{action_note}"
        else:
            repopulated = ", ".join(repair_result.repopulated) or "none"
            tail_note = (
                ", history tail healed"
                if repair_result.history_tail_quarantined is not None
                else ""
            )
            plain = (
                f"repaired: quarantined {len(repair_result.quarantined)}, "
                f"regenerated {repopulated}{tail_note}{action_note}"
            )
        renderer.custom(
            CustomView(
                plain=plain,
                object={
                    "quarantined": [str(p) for p in repair_result.quarantined],
                    "repopulated": list(repair_result.repopulated),
                    "history_trigger": repair_result.history_trigger,
                    "history_tail_quarantined": (
                        str(repair_result.history_tail_quarantined)
                        if repair_result.history_tail_quarantined is not None
                        else None
                    ),
                    "reload_failures": list(repair_result.reload_failures),
                    "supervision_actions": [
                        {
                            "kind": action.kind,
                            "app": action.app,
                            "target": action.target,
                            "argv": list(action.argv),
                            "returncode": action.returncode,
                        }
                        for action in repair_result.supervision_actions
                    ],
                },
                rich=plain,
            )
        )
        return
    try:
        report = _run_doctor_check()
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("doctor failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("doctor failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="doctor failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    if report.clean:
        plain = f"desktop clean: {len(report.items)} item(s) checked"
    else:
        counts: dict[str, int] = {}
        for item in report.items:
            if item.status != "ok":
                counts[item.status] = counts.get(item.status, 0) + 1
        breakdown = ", ".join(f"{status}: {n}" for status, n in sorted(counts.items()))
        plain = f"drift detected: {breakdown}"
    # Watch-set health is informational here: registration exhaustion is an
    # environment limit, not desktop drift, so it must not change doctor's
    # exit code — but it must be visible (AD-40/AD-41).
    from runtime.adapters.watch_health import WatchHealthStore

    health = WatchHealthStore(_resolve_state_root()).read()
    if health is None:
        watch_desc = "watch health: unknown (daemon has not reported)"
    elif health.degraded:
        watch_desc = f"watch health: degraded ({len(health.failed_roots)} unwatched)" + (
            f": {health.last_error}" if health.last_error else ""
        )
    else:
        watch_desc = "watch health: ok"
    optional_desc = ""
    if health is not None:
        optional_desc = "".join(
            f"; OPTIONAL (absent, not watched) {path}" for path in health.optional_absent
        )
    plain = f"{plain}; {watch_desc}{optional_desc}"
    vocabulary_item = next(
        (item for item in report.items if item.kind == "vocabulary"),
        None,
    )
    if vocabulary_item is not None:
        plain = f"{plain}; {vocabulary_item.detail}"
    supervision_items = [item for item in report.items if item.kind == "supervision"]
    if supervision_items:
        skipped = next(
            (item for item in supervision_items if item.name == "supervision:systemd"),
            None,
        )
        if skipped is not None:
            plain = f"{plain}; {skipped.detail}"
        else:
            unhealthy = [item for item in supervision_items if item.status != "ok"]
            if unhealthy:
                details = "; ".join(item.detail for item in unhealthy)
                plain = f"{plain}; supervision: {len(unhealthy)} issue(s): {details}"
            else:
                plain = f"{plain}; supervision: ok"
    renderer.custom(
        CustomView(
            plain=plain,
            object={
                "clean": report.clean,
                "palette_vocabulary": (
                    None
                    if vocabulary_item is None
                    else {
                        "status": vocabulary_item.status,
                        "detail": vocabulary_item.detail,
                    }
                ),
                "supervision": (
                    None
                    if report.supervision is None
                    else {
                        "available": report.supervision.available,
                        "note": report.supervision.note,
                        "units": [
                            {
                                "app": unit.app,
                                "unit": unit.unit,
                                "instance": unit.instance,
                                "active": unit.active,
                                "main_pid": unit.main_pid,
                                "main_pid_alive": unit.main_pid_alive,
                                "bus_owner_pid": unit.bus_owner_pid,
                                "bus_owner_in_unit": unit.bus_owner_in_unit,
                                "instance_live": unit.instance_live,
                                "stale_appearance": unit.stale_appearance,
                                "healthy": unit.healthy,
                                "detail": unit.detail,
                            }
                            for unit in report.supervision.units
                        ],
                        "orphans": [
                            {
                                "pid": orphan.pid,
                                "kind": orphan.kind,
                                "app": orphan.app,
                                "unit": orphan.unit,
                                "instance": orphan.instance,
                                "config_dir": orphan.config_dir,
                            }
                            for orphan in report.supervision.orphans
                        ],
                    }
                ),
                "items": [
                    {
                        "name": item.name,
                        "kind": item.kind,
                        "status": item.status,
                        "detail": item.detail,
                    }
                    for item in report.items
                ],
                "watch_health": (
                    None
                    if health is None
                    else {
                        "degraded": health.degraded,
                        "failed_roots": list(health.failed_roots),
                        "optional_absent": list(health.optional_absent),
                        "last_error": health.last_error,
                        "updated_at": health.updated_at,
                    }
                ),
            },
            rich=plain,
        )
    )
    if not report.clean:
        raise typer.Exit(code=1) from None


def _build_bus_name_owner(service: HubService | None = None) -> IBusNameOwner:
    """Construct the session-bus owner serving the hub service (P5-1-2b-i)."""
    from runtime.adapters.dbus_event_bus import JeepneyNameOwner

    return JeepneyNameOwner(service=service)


#: In-memory hub epoch source (P5-1-2a Gate-1 rec 4): a fresh process
#: restarts the counter, so the first hub always takes epoch 1 and every
#: further hub in the process bumps — never reused within a bus session.
_HUB_EPOCH_COUNTER = _count(1)


def _log_hub_event(event: HubEvent) -> None:
    """Domain-sink for the daemon hub: lifecycle records go to the logs."""
    logger.debug("hub: %s", event)


def _build_hub(sink: Callable[[HubEvent], None] | None = None) -> IJobRegistry:
    """Construct the in-process hub (epoch bumped per start, in-memory).

    ``sink`` is the domain-record destination: the daemon passes the
    adapter :class:`SignalSink` (queue-then-emit), while tests default to
    the log-only sink.  Called again on the restart path so each hub start
    takes a fresh epoch and a fresh registry (``JobsCleared`` first).
    """
    import time
    import uuid

    from runtime.adapters.in_process_hub import InProcessJobRegistry
    from runtime.domain.hub import EventHub

    event_sink = _log_hub_event if sink is None else sink
    return InProcessJobRegistry(
        EventHub(
            epoch=next(_HUB_EPOCH_COUNTER),
            clock=time.monotonic,
            id_factory=lambda: uuid.uuid4().hex,
            sink=event_sink,
        )
    )


def _build_hub_service(
    registry: IJobRegistry,
    *,
    sink: SignalSink | None = None,
    registry_factory: Callable[[], IJobRegistry] | None = None,
    control_channel: IControlChannel | None = None,
    registry_lock: object | None = None,
    job_submitter: Callable[[str, float], str | None] | None = None,
) -> HubService:
    """Wrap a registry in the wire-dispatch + signal service (2b-ii-b).

    5-4: the injected ``control_channel`` is the hub's request/response path
    to a job (D-Bus in production, in-process for a co-hosted job). With no
    channel ``Control`` fails loud (``UnknownJob``) instead of a silent
    success (N2).
    """
    from runtime.adapters.dbus_event_bus import HubService

    return HubService(
        registry,
        sink=sink,
        registry_factory=registry_factory,
        control_channel=control_channel,
        registry_lock=registry_lock,  # type: ignore[arg-type]
        job_submitter=job_submitter,
    )


def _install_release_handlers(bus_owner: IBusNameOwner) -> Callable[[], None]:
    """Install SIGTERM/SIGINT → release handlers; return a restore callable.

    Installed BEFORE ``acquire()`` so no window kills without orderly
    release (safe: the port requires ``release()`` to tolerate the
    never-owned state). A signal during startup releases and the loop then
    exits orderly. Previous dispositions are always restored by the caller —
    a leaked disposition would wedge the embedding process (and the test
    runner). A half-installed pair (second install raising) restores the
    first before propagating.
    """
    import signal as _signal

    from runtime.ports.bus_name_owner import BUS_NAME

    previous_term = _signal.getsignal(_signal.SIGTERM)
    previous_int = _signal.getsignal(_signal.SIGINT)

    def _release_on_signal(signum: int, _frame: object) -> None:
        logger.info("daemon: caught signal %s — releasing %s", signum, BUS_NAME)
        bus_owner.release()

    _signal.signal(_signal.SIGTERM, _release_on_signal)
    try:
        _signal.signal(_signal.SIGINT, _release_on_signal)
    except BaseException:
        _signal.signal(_signal.SIGTERM, previous_term)
        raise

    def _restore() -> None:
        _signal.signal(_signal.SIGTERM, previous_term)
        _signal.signal(_signal.SIGINT, previous_int)

    return _restore


def _run_reactive_converge(
    *,
    observe_only: bool = True,
    source: str | None = None,
    prune_on_reactive: bool = False,
    client: IJobClient | None = None,
    producer: str | None = None,
) -> ReactiveConvergeResult:
    """Compose the daemon's reactive converge (P5-1-3, AD-35/AD-36/AD-42).

    Runs the existing use cases in the pinned composite order

        CheckInputs → Reconcile(regenerate pre-step) → declarative

    The regenerate pre-step and the commit/save run inside one daemon job and
    one ``converge.lock`` scope. The inner reconcile owns exactly one
    ``trigger="reactive"`` history line, appended from the committed snapshot;
    the composite then — **only when opted in** — runs a prune pass and
    persists the last-converged backstop. The backstop hash is computed over
    exactly the AD-39 watched set, so a change always corresponds to a
    fireable event.

    ``observe_only`` (the shipped default, AD-35/AD-41) detects a changed
    input set and returns without running any use case and without appending
    history. Corrupt/symlinked intent is a logged recoverable skip of the
    declarative step only — the rest of the composite still converges.

    ``prune_on_reactive`` (default **False**) is the sole deletion gate in the
    reactive path. The declarative step always runs with ``allow_delete=False``
    (it plans but never deletes), so when the flag is off the composite
    performs **no deletion at all** and writes no ``prune`` history line; the
    would-be removal count under the AD-30 floor is computed read-only and
    logged at INFO at the settled state. When on, the real AD-30-bounded prune
    runs exactly once after the declarative step and is audited with exactly
    one ``prune`` line whose counts equal the entries actually removed. The
    opt-in is a CLI flag / env var and never lives under a watched root.

    ``client`` (tests) injects the ``wallpaper.state`` publisher used for the
    ``done``/``trigger="reactive"`` emission; the daemon passes none and the
    production client is built (D-Bus when the hub is owned, no-op otherwise).
    """
    from runtime.adapters.converge_backstop import LastConvergedBackstop
    from runtime.adapters.converge_inputs import compute_watch_input_hash
    from runtime.adapters.desired_state_reader import read_desired_state
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.watch_roots import enumerate_watch_roots
    from runtime.application.converge import ReactiveConvergeUseCase

    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()
    intent_path = _resolve_desired_path()
    roots = enumerate_watch_roots(install_spine, intent_path)
    backstop = LastConvergedBackstop(state_root)
    state_repo = JsonStateRepository(state_root=state_root)

    def _declarative() -> object:
        try:
            return _run_converge(
                suppress_history=True,
                allow_delete=False,
                include_terminal=False,
                producer=producer,
            )
        except ValueError as exc:
            # Corrupt/symlinked intent is a logged recoverable skip, never a
            # crash-loop (AD-41); the other steps still converge.
            logger.warning("reactive: intent document invalid; declarative step skipped: %s", exc)
            return None

    def _keep() -> int:
        try:
            desired = read_desired_state(intent_path)
        except ValueError:
            return 5
        return desired.keep if desired is not None else 5

    result = ReactiveConvergeUseCase(
        input_hash=lambda: compute_watch_input_hash(roots),
        read_backstop=backstop.read,
        write_backstop=backstop.write,
        has_state=lambda: state_repo.load_current() is not None,
        check_inputs=lambda: _call_with_producer(_run_check_inputs, producer=producer),
        # The regenerate pre-step runs inside the same daemon job and
        # converge.lock as the reconcile commit (``regenerate=True``); doing it
        # locally here let the daemon's watcher and a CLI job race (BUG-013).
        regenerate_stale=lambda: None,
        reconcile=lambda: _call_with_producer(
            _run_reconcile,
            trigger="reactive",
            regenerate=True,
            include_terminal=False,
            producer=producer,
        ),
        declarative=_declarative,
        # The inner reconcile owns the single reactive audit line: it appends
        # under converge.lock from the committed generation snapshot, so this
        # post-composite callback is a true no-op (BUG-013).
        append_history=lambda: None,
        prune=(
            (lambda: _run_prune(dry_run=False, keep=_keep(), prune_pinned=False))
            if prune_on_reactive
            else None
        ),
        observe_only=observe_only,
    ).run()
    # Opt-in-off: no deletion, no prune history line. Compute the AD-30
    # would-be count read-only at the settled post-composite state and log the
    # skip (AD-30; the reactive line is the only history record).
    if result.ran and not prune_on_reactive:
        _log_reactive_prune_skipped(state_root, _keep())
    # Trigger-logged automatic action (AD-41): reactive converge + its
    # regenerate step carry trigger="reactive"; source is the watch reason.
    _log_automatic_action(
        trigger="reactive",
        action="converge",
        outcome=result.reason,
        ran=result.ran,
        input_hash=result.input_hash[:12],
        source=source or "event",
    )
    # Publish coverage (trigger="reactive"): only a converge that actually ran
    # changed the palette, so a no-op (unchanged/unseeded/observe-only) stays
    # silent. The daemon's converge-on-start ("startup") is also skipped: the
    # subscriber is not hosted yet, and the extra bus round trip would delay
    # watch registration. Exactly one event per ran reactive converge; the
    # inner composite steps publish none.
    if result.ran and source != "startup":
        try:
            from runtime.adapters.dbus_job_client import DbusJobClient

            if client is None:
                client = _build_wallpaper_client()
            current = state_repo.load_current()
            done_hash = current.wallpaper.content_hash if current is not None else ""
            _publish_wallpaper_state(client, "done", done_hash, "reactive")
            if isinstance(client, DbusJobClient):
                client.close()
        except Exception:
            logger.exception("reactive: wallpaper.state publish failed; continuing")
    return result


def _run_host_converge(
    *,
    observe_only: bool = False,
    source: str = "configreloaded",
    client: IJobClient | None = None,
) -> bool:
    """Converge once after a Hyprland ``configreloaded`` event (H-3.4).

    This is the same single :class:`ConvergenceEngine` used by every other
    mutation, so host values are read by :class:`HyprlandHostDefaults` only
    inside ``converge.lock``. The intent opts into the strict idempotent
    short-circuit: a changed participating ``hostHash`` commits a new
    generation and refreshes consumers; an unchanged host, or a change only
    to non-delegated Hyprland settings, keeps ``current``/``current.json``,
    history and consumers untouched.

    ``observe_only`` preserves the daemon's shipped AD-35/AD-41 default; the
    event is logged but no use case runs. Returns ``True`` only when a real
    generation was committed (never for a no-op or observe-only event).
    """
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.application.generation_converge import ConvergeIntent

    if observe_only:
        logger.info("host events: configreloaded observed; observe-only (no converge)")
        _log_automatic_action(
            trigger="reactive",
            action="converge",
            outcome="observe-only",
            source=source,
        )
        return False

    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()
    if JsonStateRepository(state_root=state_root).load_current() is None:
        logger.info("host events: unseeded (no current.json); benign no-op")
        return False
    engine = _build_converge_engine(
        state_root,
        install_spine,
        include_terminal=False,
    )
    outcome = engine.converge(
        ConvergeIntent(
            trigger="reactive",
            source="daemon",
            intent_hash=None,
            idempotent=True,
        )
    )
    no_op = bool(getattr(outcome.reconcile, "no_op", False))
    _log_automatic_action(
        trigger="reactive",
        action="converge",
        outcome="no-op" if no_op else "converged",
        source=source,
        generation=outcome.generation_hash[:12],
    )
    if no_op:
        logger.info(
            "host events: configreloaded changed no participating host value; "
            "generation %s kept",
            outcome.generation_hash[:12],
        )
        return False

    try:
        from runtime.adapters.dbus_job_client import DbusJobClient

        if client is None:
            client = _build_wallpaper_client()
        current = JsonStateRepository(state_root=state_root).load_current()
        done_hash = current.wallpaper.content_hash if current is not None else ""
        _publish_wallpaper_state(client, "done", done_hash, "reactive")
        if isinstance(client, DbusJobClient):
            client.close()
    except Exception:
        logger.exception("host events: wallpaper.state publish failed; continuing")
    return True


def _daemon_converge_worker(intent_hash: str, job_id: str):
    """Run one queued daemon converge through the same CLI/daemon function."""
    import json

    from runtime.adapters.converge_types import ConvergeQueueResult
    from runtime.adapters.desired_state_reader import read_desired_state
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.application.generation_converge import ConvergeIntent
    from runtime.domain.history import normalize_history_trigger

    state_root = _resolve_state_root()
    install_spine = _resolve_install_spine()
    desired = read_desired_state(_resolve_desired_path())
    wallpaper_path: Path | None = None
    request_path = state_root / "converge-requests" / f"{intent_hash}.json"
    try:
        request = json.loads(request_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        request = None
    if isinstance(request, dict) and isinstance(request.get("wallpaperPath"), str):
        wallpaper_path = Path(request["wallpaperPath"])
    # ``daemon`` is a generation-manifest source kind, not a history trigger.
    # Preserve the originating intent (``set`` for wallpaper set, ``reconcile``
    # for a standalone reconcile) and fall back to ``reactive`` for a
    # daemon-originated/malformed request. No invalid value ever reaches the
    # reconcile use case (which would reject it before any mutation).
    trigger = normalize_history_trigger(
        request.get("trigger") if isinstance(request, dict) else None,
        fallback="reactive",
    )
    suppress_history = bool(request.get("suppressHistory")) if isinstance(request, dict) else False
    include_terminal = (
        bool(request.get("includeTerminal")) if isinstance(request, dict) else True
    )
    regenerate = bool(request.get("regenerate")) if isinstance(request, dict) else False
    current = JsonStateRepository(state_root=state_root).load_current()
    current_hash = current.wallpaper.content_hash if current is not None else None
    if wallpaper_path is None and desired is not None:
        candidate = Path(desired.wallpaper).expanduser()
        if candidate.is_file():
            from runtime.adapters.hashing import hash_file

            if hash_file(candidate) != current_hash:
                wallpaper_path = candidate
    engine = _build_converge_engine(
        state_root,
        install_spine,
        suppress_history=suppress_history,
        include_terminal=include_terminal,
        regenerate=regenerate,
    )
    outcome = engine.converge(
        ConvergeIntent(
            trigger=trigger,
            source="daemon",
            job_id=job_id,
            wallpaper_path=wallpaper_path,
            # The daemon queue key is host-free; the job computes the
            # generation intent from the snapshot read under converge.lock.
            intent_hash=None,
        )
    )
    return ConvergeQueueResult(
        generation_hash=outcome.generation_hash,
        exit_code=0,
        degraded=outcome.degraded,
        app_results=tuple(
            record.to_dict() for record in outcome.reconcile.app_refresh_results
        ),
        regenerated=tuple(getattr(outcome, "regenerated", ()) or ()),
    )


def _build_watch_source() -> IWatchSource | None:
    """Build the real inotify source over the AD-39 roots (None if unavailable).

    Environment absence (no inotify/libc) is reduced functionality, never a
    crash: the daemon still owns the name and serves; it simply cannot react.
    """
    from runtime.adapters.inotify_watch_source import InotifyWatchSource
    from runtime.adapters.watch_roots import enumerate_watch_roots

    try:
        roots = enumerate_watch_roots(_resolve_install_spine(), _resolve_desired_path())
        return InotifyWatchSource(roots)
    except Exception:
        logger.exception("daemon: inotify unavailable; serving without watches")
        return None


def _build_host_event_source() -> IHostEventSource | None:
    """Build the read-only Hyprland socket2 event source.

    Construction only resolves the binary; the socket is opened in ``start``.
    A missing socket is degraded health, never a crash, so this builder has
    no failure mode on a headless host. ``None`` is reserved for a truly
    unexpected adapter import/construction error.
    """
    from runtime.adapters.hyprland_event_source import HyprlandConfigSocketSource

    try:
        return HyprlandConfigSocketSource()
    except Exception:
        logger.exception("daemon: host event source unavailable; continuing without it")
        return None


def _build_gtk4_subscriber() -> Gtk4AppSubscriber:
    """Build the daemon's GTK4 restart consumer (its own bus connection).

    The binding opens its connection only when its host thread runs, so this
    is cheap and cannot fail; the daemon owns ``org.dotfiles.Events`` by the
    time the thread starts, so hydration finds the hub.
    """
    from runtime.adapters.gtk4_app_subscriber import Gtk4AppSubscriber

    return Gtk4AppSubscriber()


def _serve_gtk4_subscriber(subscriber: Gtk4AppSubscriber, stop_event: threading.Event) -> None:
    """Background thread target: run the consumer loop, containing failures.

    The daemon must never crash because its subscriber did (AD-41); the
    binding's own ``serve`` already logs connection/handler failures, and this
    outer guard catches anything a test fake or a future binding raises.
    """
    try:
        subscriber.serve(stop_event)
    except Exception:
        logger.exception("daemon: gtk4 subscriber thread terminated unexpectedly")


def _run_daemon_run(
    owner: IBusNameOwner | None = None,
    registry: IJobRegistry | None = None,
    *,
    converge: Callable[[WatchTrigger], None] | None = None,
    watch_source: IWatchSource | None = None,
    host_event_source: IHostEventSource | None = None,
    notifier: SystemdNotifier | None = None,
    subscriber_factory: Callable[[], Gtk4AppSubscriber] | None = None,
    converge_worker: Callable[[str, str], object] | None = None,
) -> None:
    """Name-first daemon loop (P5-1-3: watch + reactive converge).

    1. Build the hub (epoch bumped in-memory per start, ``JobsCleared``
       recorded first) over the shared :class:`SignalSink`, wrap it in the
       wire-dispatch service, and ``acquire()`` the well-known name
       (fail-fast, never queue). Failure is fatal (non-zero) so the
       supervisor retries with backoff — and the process NEVER exits 0
       before owning the name (Type=dbus readiness).
    2. **sd_notify readiness + watchdog** (AD-33/AD-41 residual): once the
       name is owned the daemon sends ``READY=1`` and, if a watchdog budget
       is configured, pings ``WATCHDOG=1`` on a background thread so systemd
       restarts a wedged-but-name-owning process. With no ``NOTIFY_SOCKET``
       every call is a no-op and the daemon behaves exactly as before.
    3. Unseeded (no ``current.json``) is a benign no-op: log at info and
       serve holding the name (AD-11/C5 — the daemon never seeds).
       A corrupt OR unreadable store is fatal (fail loud, release the name).
    4. **Converge-on-start** (AD-36), after readiness so it never gates it
       (AD-33) and non-gating on failure: a converge error is logged and the
       daemon keeps serving (AD-41 fatal-vs-recoverable). The injected
       ``converge`` performs the input-hash backstop short-circuit, so an
       unchanged input set is a cheap no-op.
    5. **Watch loop** on a dedicated thread: the transport is an injected
       :class:`IWatchSource`; :class:`WatchCoordinator` coalesces bursts and
       hands one trigger per burst to ``converge``. A degraded watch set
       (registration exhaustion) is persisted via
       :class:`~runtime.adapters.watch_health.WatchHealthStore` so the
       daemon-independent ``inspect``/``doctor`` surface can report it. The
       main thread parks on the bus owner (no polling).
    6. **GTK4 subscriber** on a second dedicated thread (when a
       ``subscriber_factory`` is injected): the hub consumer that restarts
       the allowlisted GTK4 apps on a palette-affecting ``wallpaper.state
       done``. It opens its own bus connection; a bus/hub absence is logged
       and degrades to "no automatic restart" — it never crashes the daemon.
    7. SIGTERM/SIGINT releases the name, stops the watch + subscriber +
       watchdog threads, sends ``STOPPING=1``, closes the source, and
       returns → exit 0.

    The daemon holds NO lock across a use-case call (AD-35): every mutation
    acquires and releases the one ``converge.lock`` (plus the millisecond-scale
    ``.history.lock`` append scope) internally and sequentially; the
    coordinator's callback never pre-holds one. There is no `.seed.lock`. The
    daemon never writes a watched root (AD-36).

    Tests inject ``owner``/``converge``/``watch_source``/``notifier``/
    ``subscriber_factory``; with neither converge nor watch nor subscriber
    injected the loop is the P5-1-1 no-watch idle (backward compatible).
    """
    import threading

    from runtime.adapters.dbus_event_bus import SignalSink
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.systemd_notify import SystemdNotifier
    from runtime.adapters.watch_health import WatchHealthStore
    from runtime.application.host_watch import HostEventCoordinator, WatchStatusAggregator
    from runtime.application.watch import WatchCoordinator
    from runtime.application.watch import WatchTrigger as _WatchTrigger
    from runtime.domain.models import BusNameError
    from runtime.ports.bus_name_owner import BUS_NAME

    state_root = _resolve_state_root()
    watch_health = WatchHealthStore(state_root)
    if notifier is None:
        notifier = SystemdNotifier.from_env()
    bus_owner = owner
    hub_registry = registry
    sink = SignalSink()
    registry_lock = threading.Lock()
    converge_queue = None
    registry_factory: Callable[[], IJobRegistry] | None = None
    if hub_registry is None:
        hub_registry = _build_hub(sink)
        # Restart path: each NameOwnerChanged rebuilds the hub on a fresh
        # epoch writing to the SAME sink, so JobsCleared(new epoch) is
        # flushed first by HubService.restart().
        registry_factory = lambda: _build_hub(sink)  # noqa: E731
    if bus_owner is None:
        # 5-4: the hub delegates a validated Control to the job's unique name
        # over this channel; the owner binds its owned connection on acquire.
        from runtime.adapters.dbus_event_bus import DbusControlChannel

        if converge_worker is not None:
            from runtime.adapters.converge_queue import ConvergeJobQueue

            converge_queue = ConvergeJobQueue(
                registry=hub_registry,
                state_root=state_root,
                converge=converge_worker,  # type: ignore[arg-type]
                registry_lock=registry_lock,
            )
        service = _build_hub_service(
            hub_registry,
            sink=sink,
            registry_factory=registry_factory,
            control_channel=DbusControlChannel(),
            registry_lock=registry_lock,
            job_submitter=converge_queue.submit if converge_queue is not None else None,
        )
        bus_owner = _build_bus_name_owner(service=service)
    restore_handlers = _install_release_handlers(bus_owner)
    stop_watch = threading.Event()
    stop_host_watch = threading.Event()
    stop_subscriber = threading.Event()
    watchdog_stop = threading.Event()
    watcher: threading.Thread | None = None
    host_watcher: threading.Thread | None = None
    subscriber: Gtk4AppSubscriber | None = None
    subscriber_thread: threading.Thread | None = None
    watchdog_thread: threading.Thread | None = None
    watch_status = WatchStatusAggregator(watch_health.write)
    try:
        try:
            bus_owner.acquire()
        except BusNameError as exc:
            raise RuntimeError(f"daemon: cannot own {BUS_NAME}: {exc}") from exc
        if converge_queue is not None:
            converge_queue.start()
        # Readiness: the name is owned (Type=dbus). sd_notify is best-effort;
        # no NOTIFY_SOCKET ⇒ no-op (never gates or crashes startup).
        notifier.ready()
        if notifier.enabled:
            watchdog_thread = threading.Thread(
                target=notifier.run_watchdog,
                args=(watchdog_stop,),
                name="watchdog",
                daemon=True,
            )
            watchdog_thread.start()
        try:
            state = JsonStateRepository(state_root=state_root).load_current()
        except ValueError as exc:
            raise RuntimeError(f"daemon: corrupt current.json: {exc}") from exc
        except (RuntimeError, OSError) as exc:
            raise RuntimeError(f"daemon: cannot read current.json: {exc}") from exc
        if state is None:
            logger.info(
                "daemon: unseeded (no current.json) — idling holding %s; "
                "run `dotfiles-runtime wallpaper set <img>` to seed",
                BUS_NAME,
            )
        if converge is not None:
            try:
                converge(_WatchTrigger(reason="startup", full_rescan=True))
            except Exception:
                logger.exception("daemon: converge-on-start failed (recoverable); continuing")
        if watch_source is not None and converge is not None:
            coordinator = WatchCoordinator(
                watch_source,
                converge,
                on_status=lambda status: watch_status.update("inotify", status),
            )
            try:
                watch_source.start()
            except Exception:
                logger.exception("daemon: watch source start failed; serving without watches")
                watch_status.update("inotify", watch_source.status())
            else:
                watcher = threading.Thread(
                    target=coordinator.serve_events,
                    args=(stop_watch,),
                    name="watch",
                    daemon=True,
                )
                watcher.start()
        if host_event_source is not None:
            host_coordinator = HostEventCoordinator(
                host_event_source,
                converge if converge is not None else (lambda _trigger: None),
                on_status=lambda status: watch_status.update("hyprland", status),
            )
            try:
                host_event_source.start()
            except Exception:
                logger.exception(
                    "daemon: host event source start failed; serving without host events"
                )
                watch_status.update("hyprland", host_event_source.status())
            else:
                host_watcher = threading.Thread(
                    target=host_coordinator.serve_events,
                    args=(stop_host_watch,),
                    name="hyprland-events",
                    daemon=True,
                )
                host_watcher.start()
        if subscriber_factory is not None:
            try:
                subscriber = subscriber_factory()
                subscriber_thread = threading.Thread(
                    target=_serve_gtk4_subscriber,
                    args=(subscriber, stop_subscriber),
                    name="gtk4-subscriber",
                    daemon=True,
                )
                subscriber_thread.start()
                logger.info("daemon: hosting gtk4 app subscriber")
            except Exception:
                logger.exception(
                    "daemon: could not start gtk4 subscriber; automatic restart disabled"
                )
        logger.debug("daemon: hub epoch %s serving job + event surface", hub_registry.epoch)
        bus_owner.wait_until_terminated()
    finally:
        stop_watch.set()
        stop_host_watch.set()
        stop_subscriber.set()
        watchdog_stop.set()
        if converge_queue is not None:
            converge_queue.stop()
        # Close first: this wakes the real source's blocking select (stop
        # pipe + fd close) and the fake's blocking read, so the join returns
        # promptly instead of waiting out the debounce window.
        if watch_source is not None:
            try:
                watch_source.close()
            except Exception:
                logger.exception("daemon: closing watch source failed")
        if host_event_source is not None:
            try:
                host_event_source.close()
            except Exception:
                logger.exception("daemon: closing host event source failed")
        if watcher is not None:
            watcher.join(timeout=5)
        if host_watcher is not None:
            host_watcher.join(timeout=5)
        if subscriber is not None:
            try:
                subscriber.stop()
            except Exception:
                logger.exception("daemon: stopping gtk4 subscriber failed")
        if subscriber_thread is not None:
            subscriber_thread.join(timeout=5)
        if watchdog_thread is not None:
            watchdog_thread.join(timeout=5)
        notifier.stopping()
        restore_handlers()
        bus_owner.release()


@daemon_app.command("run")
def daemon_run(
    activate: bool = typer.Option(
        False,
        "--activate",
        envvar="DOTFILES_RUNTIME_ACTIVATE",
        help="Enable automatic convergence (default: observe-only)",
    ),
    prune_on_reactive: bool = typer.Option(
        False,
        "--prune-on-reactive",
        envvar="DOTFILES_REACTIVE_PRUNE",
        help=(
            "Run the AD-30-bounded prune once per reactive converge "
            "(default: no deletion at all, no prune history line)"
        ),
    ),
) -> None:
    """Own org.dotfiles.Events name-first, then watch + serve (systemd ExecStart).

    Foreground blocking command (AD-33): acquires the well-known name with
    DO_NOT_QUEUE (fails fast non-zero on contention), converges-on-start
    non-gating, then watches the AD-39 spine roots via inotify (no polling)
    and serves the hub surface. Automatic convergence is **observe-only by
    default** (AD-35/AD-41): ``--activate`` enables it. No start/stop
    subcommands exist — ``systemctl --user`` is the control surface.
    SIGTERM releases the name → exit 0.

    **Reactive prune is opt-in, default off — and off means no deletion.**
    The reactive path's declarative step never deletes (it only plans), so
    with the flag off a reactive converge regenerates/reconciles and removes
    nothing anywhere (no cache entry, no ``prune`` history line); the
    would-be count is logged read-only at INFO. Pass ``--prune-on-reactive``
    (or set ``$DOTFILES_REACTIVE_PRUNE``) to opt into the real AD-30-bounded
    prune, which runs exactly once after the declarative step and is audited
    with exactly one ``prune`` line. The flag is inert while observe-only.

    **Kill switch (AD-41):** ``systemctl --user stop dotfiles-runtime-daemon``
    sends SIGTERM; the installed handler releases ``org.dotfiles.Events`` and
    the process exits 0. There is no self-managed stop mechanism — systemd is
    the only control surface, so a compromised or wedged daemon can always be
    stopped with the standard supervisor command.
    """
    watch_source = _build_watch_source()
    host_event_source = _build_host_event_source()

    def _converge(trigger: WatchTrigger) -> None:
        if trigger.reason == "configreloaded":
            try:
                _run_host_converge(observe_only=not activate)
            except (ValueError, RuntimeError, OSError) as exc:
                logger.error("daemon: host config converge failed: %s", exc)
                return
            except Exception:
                logger.exception("daemon: host config converge failed unexpectedly")
                return
            return
        try:
            _run_reactive_converge(
                observe_only=not activate,
                source=trigger.reason,
                prune_on_reactive=prune_on_reactive,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            logger.error("daemon: reactive converge failed: %s", exc)
            return
        except Exception:
            logger.exception("daemon: reactive converge failed unexpectedly")
            return

    try:
        _run_daemon_run(
            converge=_converge,
            watch_source=watch_source,
            host_event_source=host_event_source,
            subscriber_factory=_build_gtk4_subscriber,
            converge_worker=_daemon_converge_worker,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("daemon run failed: %s", exc)
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("daemon run failed unexpectedly")
        raise typer.Exit(code=1) from None
    finally:
        if watch_source is not None:
            watch_source.close()
        if host_event_source is not None:
            host_event_source.close()


def _noop() -> None:
    """A do-nothing restore/teardown callback."""


def _build_capture_client() -> IControllableJobClient:
    """Build the production capture job client, degrading when no hub exists.

    One bus probe (never a poll): the reactive daemon owns
    ``org.dotfiles.Events`` and the capture job must register with it. An
    absent bus or an absent daemon is **reduced functionality** — the
    recorder still runs, it simply reports to no hub and accepts no remote
    ``Control`` — never an error (AD-41). The degraded adapter is a no-op so
    the host lifecycle is identical on both arms.
    """
    from runtime.adapters.daemon_status import probe_session_bus
    from runtime.adapters.dbus_job_client import DbusJobClient
    from runtime.adapters.local_job_client import LocalJobClient

    snapshot = probe_session_bus()
    if not snapshot.name_owned:
        logger.warning(
            "capture: daemon absent (%s); running with reduced functionality "
            "(no capture.state events, no remote pause/resume/stop)",
            snapshot.detail or "no owner for the hub name",
        )
        return LocalJobClient()
    return DbusJobClient()


def _install_capture_stop_handlers(host: CaptureHost) -> Callable[[], None]:
    """Install SIGTERM/SIGINT → request_stop; return a restore callable.

    Mirrors the daemon's release-handler discipline: installed before the
    blocking serve loop, always restored by the caller (a leaked disposition
    would wedge the embedding process). SIGINT is installed after SIGTERM
    with rollback so a half-installed pair never survives.
    """
    import signal as _signal

    previous_term = _signal.getsignal(_signal.SIGTERM)
    previous_int = _signal.getsignal(_signal.SIGINT)

    def _on_signal(signum: int, _frame: object) -> None:
        logger.info("capture: caught signal %s — stopping recording", signum)
        host.request_stop()

    _signal.signal(_signal.SIGTERM, _on_signal)
    try:
        _signal.signal(_signal.SIGINT, _on_signal)
    except BaseException:
        _signal.signal(_signal.SIGTERM, previous_term)
        raise

    def _restore() -> None:
        _signal.signal(_signal.SIGTERM, previous_term)
        _signal.signal(_signal.SIGINT, previous_int)

    return _restore


def _spawn_capture_notification(argv: list[str]) -> None:
    """Fire a detached ``capture-tool notify …`` toast (fail-open, never raises).

    The capture-tool backend owns the notification emission contract
    (icon resolution, actions, urgencies); the resident host only routes the
    finalize outcome to it. An absent binary (tests, minimal installs) is a
    silent no-op. Module-level so tests can monkeypatch it.

    The helper's output is captured to the capture-tool notify log rather
    than discarded: it is the only post-mortem record of whether a finalize
    toast was emitted (and why an action chip did nothing).
    """
    import shutil
    import subprocess
    from typing import Any

    try:
        binary = shutil.which("capture-tool")
        if binary is None:
            return
        handle: Any = subprocess.DEVNULL
        try:
            log_dir = _capture_state_dir() / "capture-tool"
            log_dir.mkdir(parents=True, exist_ok=True)
            handle = open(log_dir / "notify.log", "a", encoding="utf-8")
        except OSError:
            handle = subprocess.DEVNULL
        try:
            subprocess.Popen(
                [binary, *argv],
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=handle,
                start_new_session=True,
            )
        finally:
            # The child owns its own descriptor; the parent must not hold the
            # log open for the rest of the (long-lived) capture host.
            if handle != subprocess.DEVNULL:
                handle.close()
    except OSError:
        logger.warning("capture: notification spawn failed; continuing")


def _capture_state_dir() -> Path:
    """``$XDG_STATE_HOME`` (default ``~/.local/state``) as an absolute Path."""
    import os

    state = os.environ.get("XDG_STATE_HOME")
    if state:
        return Path(state)
    return Path.home() / ".local" / "state"


def _notify_recording_saved(path: str, duration_s: float) -> None:
    """Route a finalized recording to the capture backend's success toast."""
    import os

    size: int | None = None
    try:
        size = os.path.getsize(path)
    except OSError:
        size = None
    argv = [
        "notify",
        "--kind",
        "recording-saved",
        "--path",
        path,
        "--duration",
        str(max(0.0, float(duration_s))),
    ]
    if size is not None:
        argv += ["--size", str(size)]
    _spawn_capture_notification(argv)


def _notify_capture_failed(message: str) -> None:
    """Route a host failure to the capture backend's critical toast.

    The backend categorizes the short card body itself (permission sniff,
    typed kinds); the full message travels as details, never a traceback.
    """
    short = (message or "").strip().splitlines()[0].strip() if message else ""
    argv = [
        "notify",
        "--kind",
        "failed",
        "--message",
        short or "Capture failed",
        "--details",
        (message or "")[:2000],
    ]
    _spawn_capture_notification(argv)


def _run_capture_host(
    *,
    command: str,
    backend: str | None = None,
    duration: float = 0.0,
    gif_input: str | None = None,
    gif_output: str | None = None,
    gif_size: str = "original",
    output_path: str | None = None,
    recorder: IRecorderProcess | None = None,
    client: IControllableJobClient | None = None,
    clock: Callable[[], float] | None = None,
    stop_event: threading.Event | None = None,
    gif_convert: Callable[[str, str, str], None] | None = None,
) -> int:
    """Run the resident capture host in the foreground (blocking, no polling).

    The recorder command is a shell words string (the launcher resolves the
    target/backend and passes the exact argv). With a live daemon the client
    is a :class:`DbusJobClient`: ``BeginJob`` registers the job, its blocking
    ``serve`` loop drives ``tick`` (lease renew + >= 1/s ``capture.state``)
    and answers ``org.dotfiles.Job1.Control``; a validated ``stop`` (or a
    SIGTERM/SIGINT, or a finite ``duration`` expiring) ends the loop and
    :meth:`CaptureHost.stop` finalizes the recorder and ``EndJob``. With no
    daemon/bus the degraded local client runs the same lifecycle but pumps
    the cadence itself (no bus receive loop exists to drive ``tick``);
    SIGTERM/SIGINT still stops the recorder and exits 0.

    ``duration`` (seconds, ``0`` = infinite) arms the controller auto-stop:
    on expiry the recorder is stopped, the file finalized, and completion
    reported exactly like a manual stop. ``gif_input``/``gif_output``/
    ``gif_size`` arm the GIF special pipeline: after the recorder stops,
    the intermediate is converted to the final GIF via FFmpeg (``gif_size``
    ``original``/``75``/``50``); the intermediate is removed on success and
    left in place on failure. Conversion failures raise the typed
    ``GifConversionError`` (plan §49 ``encoder_unavailable``).

    Injectables (``recorder``/``client``/``clock``/``stop_event``/
    ``gif_convert``) exist for hermetic tests; the CLI passes none and
    installs signal handlers.
    """
    from runtime.adapters.dbus_job_client import DbusJobClient
    from runtime.adapters.gif_converter import (
        GIF_SIZE_SCALES,
        convert_to_gif,
    )
    from runtime.adapters.subprocess_recorder import SubprocessRecorder
    from runtime.application.capture import DEFAULT_CAPTURE_CADENCE
    from runtime.application.capture_host import CaptureHost

    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or duration < 0:
        raise ValueError(f"capture duration must be >= 0 seconds, got {duration!r}")
    if gif_output is not None and gif_input is None:
        raise ValueError("capture --gif-output requires --gif-input")
    if gif_size not in GIF_SIZE_SCALES:
        raise ValueError(f"unknown GIF size {gif_size!r}; known: {sorted(GIF_SIZE_SCALES)}")
    resolved_clock: Callable[[], float] = time.monotonic if clock is None else clock
    if recorder is None:
        argv = shlex.split(command)
        if output_path is not None and gif_output is None:
            # Resilience (AD-37): a plain mp4 recording restarts the backend
            # onto a fresh segment when it dies unexpectedly (a compositor
            # output reset, memory pressure from a concurrent wallpaper
            # derivation), then joins the segments on stop. The promised
            # output path and every downstream contract are unchanged.
            from runtime.adapters.segmenting_recorder import SegmentingRecorder

            recorder = SegmentingRecorder(
                output_path,
                argv,
                backend=backend,
                recorder_factory=lambda cmd: SubprocessRecorder(cmd, backend=backend),
            )
        else:
            recorder = SubprocessRecorder(argv, backend=backend)
    if client is None:
        client = _build_capture_client()
    host = CaptureHost(
        client,
        recorder,
        clock=resolved_clock,
        duration=float(duration),
        stop_event=stop_event,
    )
    restore = _install_capture_stop_handlers(host) if stop_event is None else _noop
    started_at = resolved_clock()

    def _drive_tick() -> None:
        if not host.check_health():
            return
        host.tick()

    try:
        host.start()
        if isinstance(client, DbusJobClient):
            client.serve(host.stop_requested, tick=_drive_tick)
        else:
            # Degraded arm: no bus receive loop drives tick, so pump the
            # cadence here (lease renew is a local no-op; periodic state
            # publish and duration auto-stop still apply).
            while not host.stop_requested():
                if not host.check_health():
                    break
                host.tick()
                host.stop_event.wait(DEFAULT_CAPTURE_CADENCE)
    finally:
        if host.failed is not None:
            host.stop(exit_code=1)
        else:
            host.stop()
        if isinstance(client, DbusJobClient):
            client.close()
        restore()
    if gif_output is not None:
        assert gif_input is not None  # validated above
        convert = gif_convert if gif_convert is not None else convert_to_gif
        convert(gif_input, gif_output, gif_size)
        try:
            Path(gif_input).unlink(missing_ok=True)
        except OSError:
            logger.warning("capture: could not remove GIF intermediate %s", gif_input)
    # Finalize toast (add-ags-notifd-notifications): the GIF pipeline reports
    # the converted .gif, otherwise the launcher-threaded output path. Fires
    # only when the launcher told us what to report — unit/integration runs
    # that drive the host directly stay silent. An unexpected recorder death
    # or a failed segment join reports a failure toast (partial file kept)
    # instead of "saved".
    final_path = gif_output if gif_output is not None else output_path
    concat_failed = getattr(recorder, "concat_ok", None) is False
    if host.failed is not None or concat_failed:
        detail = f"Recording interrupted: {host.failed or 'segment join failed'}."
        if final_path is not None:
            detail += f" Partial file kept at {final_path}."
        _notify_capture_failed(detail)
        return 1
    if final_path is not None:
        _notify_recording_saved(final_path, resolved_clock() - started_at)
    return 0


@app.command(help="Run the resident capture job (owns the recorder; serves hub Control)")
def capture(
    command: str = _CAPTURE_COMMAND_OPTION,
    backend: str | None = _CAPTURE_BACKEND_OPTION,
    duration: float = typer.Option(
        0.0,
        "--duration",
        help="Auto-stop after N seconds and finalize (0 = record until stopped)",
    ),
    gif_input: str | None = typer.Option(
        None,
        "--gif-input",
        help="Intermediate video the recorder wrote (GIF pipeline)",
    ),
    gif_output: str | None = typer.Option(
        None,
        "--gif-output",
        help="Final GIF path (enables the FFmpeg conversion stage)",
    ),
    gif_size: str = typer.Option(
        "original",
        "--gif-size",
        help="GIF output scale: original, 75, or 50",
    ),
    output_path: str | None = _CAPTURE_OUTPUT_PATH_OPTION,
) -> None:
    """Foreground resident capture host (Phase 5, AD-37/AD-38/AD-40).

    Owns the recorder child, registers a ``capture`` lifetime job with a
    running daemon (``BeginJob``/``RenewJob``/``EndJob``), publishes the
    ``capture.state`` domain event through the hub on every transition and
    at least once per second while recording, and serves
    ``org.dotfiles.Job1.Control`` so the bar's pause/resume/stop reaches the
    real recording — closing the N1 production-host gap. This is the only
    process that owns the recorder; the legacy short-lived ``capture-tool``
    control path spawns it. With no daemon/bus it still records with reduced
    functionality (no events, no remote control) and never crash-loops;
    SIGTERM/SIGINT stops the recorder and exits 0.
    """
    try:
        _run_capture_host(
            command=command,
            backend=backend,
            duration=duration,
            gif_input=gif_input,
            gif_output=gif_output,
            gif_size=gif_size,
            output_path=output_path,
        )
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("capture failed: %s", exc)
        _notify_capture_failed(str(exc))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("capture failed unexpectedly")
        _notify_capture_failed("Capture failed unexpectedly.")
        raise typer.Exit(code=1) from None


def _build_clipboard_client() -> IControllableJobClient:
    """Build the production clipboard job client, degrading when no hub exists.

    Mirrors :func:`_build_capture_client`: one bus probe (never a poll). An
    absent daemon is reduced functionality — the watcher still records history,
    it simply publishes no events and accepts no remote ``Control`` — never an
    error (AD-41). The degraded adapter is a no-op so the host lifecycle is
    identical on both arms.
    """
    from runtime.adapters.daemon_status import probe_session_bus
    from runtime.adapters.dbus_job_client import DbusJobClient
    from runtime.adapters.local_job_client import LocalJobClient

    snapshot = probe_session_bus()
    if not snapshot.name_owned:
        logger.warning(
            "clipboard: daemon absent (%s); running with reduced functionality "
            "(no clipboard events, no remote pause/resume/stop)",
            snapshot.detail or "no owner for the hub name",
        )
        return LocalJobClient()
    return DbusJobClient()


def _install_clipboard_stop_handlers(host: ClipboardHost) -> Callable[[], None]:
    """Install SIGTERM/SIGINT → request_stop; return a restore callable."""
    import signal as _signal

    previous_term = _signal.getsignal(_signal.SIGTERM)
    previous_int = _signal.getsignal(_signal.SIGINT)

    def _on_signal(signum: int, _frame: object) -> None:
        logger.info("clipboard: caught signal %s — stopping watcher", signum)
        host.request_stop()

    _signal.signal(_signal.SIGTERM, _on_signal)
    try:
        _signal.signal(_signal.SIGINT, _on_signal)
    except BaseException:
        _signal.signal(_signal.SIGTERM, previous_term)
        raise

    def _restore() -> None:
        _signal.signal(_signal.SIGTERM, previous_term)
        _signal.signal(_signal.SIGINT, previous_int)

    return _restore


def _run_clipboard_host(
    *,
    source: object | None = None,
    store: object | None = None,
    config: object | None = None,
    client: IControllableJobClient | None = None,
    clock: Callable[[], float] | None = None,
    stop_event: threading.Event | None = None,
) -> int:
    """Run the resident clipboard host in the foreground (blocking, no polling).

    With a live daemon the client is a :class:`DbusJobClient`: ``BeginJob``
    registers the ``clipboard`` job, its blocking ``serve`` loop drives
    ``tick`` (source drain + lease renew) and answers
    ``org.dotfiles.Job1.Control``; a validated ``stop`` (or SIGTERM/SIGINT)
    ends the loop and :meth:`ClipboardHost.stop` ends the hub job. With no
    daemon/bus the degraded local client runs the same lifecycle but the host
    drains its own loop with no bus. Injectables exist for hermetic tests.
    """
    from runtime.adapters.clipboard_config import JsonClipboardConfigReader
    from runtime.adapters.clipboard_migration import migrate_clipboard_paths
    from runtime.adapters.dbus_job_client import DbusJobClient
    from runtime.adapters.json_history_store import JsonClipboardStore
    from runtime.adapters.wl_paste_source import WlPasteSource
    from runtime.application.clipboard_host import ClipboardHost

    # AD-35: one-time move from the retired hypr-pano namespace. Never fail
    # the watcher because migration could not run; new paths still work.
    try:
        migrate_clipboard_paths()
    except Exception:
        logger.exception("clipboard: hypr-pano data migration failed; using clipboard paths")

    resolved_clock: Callable[[], float] = time.monotonic if clock is None else clock
    resolved_source = WlPasteSource() if source is None else source
    resolved_store = JsonClipboardStore() if store is None else store
    resolved_config = JsonClipboardConfigReader() if config is None else config
    if client is None:
        client = _build_clipboard_client()
    host = ClipboardHost(
        client,
        resolved_source,  # type: ignore[arg-type]
        resolved_store,  # type: ignore[arg-type]
        resolved_config,  # type: ignore[arg-type]
        clock=resolved_clock,
        stop_event=stop_event,
    )
    restore = _install_clipboard_stop_handlers(host) if stop_event is None else _noop

    def _drive_tick() -> None:
        host.tick()

    try:
        host.start()
        logger.info("clipboard: watching (mode=%s)", host.controller.source_mode)
        if isinstance(client, DbusJobClient):
            client.serve(host.stop_requested, tick=_drive_tick)
        else:
            host.serve()
    finally:
        host.stop()
        if isinstance(client, DbusJobClient):
            client.close()
        restore()
    return 0


@app.command(help="Run the resident clipboard watcher (history + hub events)")
def clipboard() -> None:
    """Foreground resident clipboard host (Phase 5, AD-37/AD-38/AD-40).

    Owns the clipboard source (``wl-paste --watch`` with a declared polling
    fallback), persists history to the JSON store, registers a ``clipboard``
    lifetime job with a running daemon, publishes ``clipboard.update`` per
    captured item and ``clipboard.state`` on every transition, and serves
    ``org.dotfiles.Job1.Control`` so the overlay's incognito pause/resume/stop
    reaches the real watcher. With no daemon/bus it still records history with
    reduced functionality and never crash-loops.
    """
    try:
        _run_clipboard_host()
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("clipboard failed: %s", exc)
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("clipboard failed unexpectedly")
        raise typer.Exit(code=1) from None


def _render_imperative_plan(renderer: Renderer, plan_result: _ReconcilePlanResult) -> None:
    """Render the legacy imperative preview (byte-identical, AC 2)."""
    stale = sorted(plan_result.stale)
    fresh = sorted(plan_result.fresh)
    from runtime.application.prune import LAYERS

    removals = {layer: sorted(plan_result.removals.get(layer, ())) for layer in LAYERS}
    parts = []
    if stale:
        fresh_desc = ", ".join(fresh) if fresh else "none"
        parts.append(f"stale layers: {', '.join(stale)} (fresh: {fresh_desc})")
    else:
        parts.append("all layers fresh")
    if plan_result.total_removable:
        parts.append(f"reclaimable: {plan_result.total_removable}")
        for layer in LAYERS:
            if removals[layer]:
                parts.append(f"{layer} ({len(removals[layer])}):")
                parts.extend(f"  {h[:12]}" for h in removals[layer])
    else:
        parts.append("nothing reclaimable")
    plain = "\n".join(parts)
    renderer.custom(
        CustomView(
            plain=plain,
            object={
                "stale": stale,
                "fresh": fresh,
                "removals": removals,
                "kept": dict(plan_result.kept),
                "total_removable": plan_result.total_removable,
                "keep": plan_result.keep,
                "prune_pinned": plan_result.prune_pinned,
            },
            rich=plain,
        )
    )


def _render_declarative_plan(renderer: Renderer, result: _DeclarativePlanResult) -> None:
    """Render the ChangeSet gap (AC 1). Pins-absent rows are informational."""
    from runtime.application.prune import LAYERS

    changeset = result.changeset
    stale = sorted(result.stale)
    fresh = sorted(result.fresh)
    parts = ["declarative gap vs desired.json:"]
    if changeset.wallpaper_target is None:
        parts.append("wallpaper: converged")
    else:
        parts.append(f"wallpaper -> {changeset.wallpaper_target}")
    if changeset.pins_to_add:
        parts.append(f"pins to add ({len(changeset.pins_to_add)}):")
        parts.extend(f"  {h[:12]}" for h in changeset.pins_to_add)
    else:
        parts.append("pins to add: none")
    if changeset.pins_absent:
        parts.append(f"pins absent (protected, informational) ({len(changeset.pins_absent)}):")
        parts.extend(f"  {h[:12]}" for h in changeset.pins_absent)
    if changeset.keep_target is None:
        parts.append(f"keep: {result.current_keep} (converged)")
    else:
        parts.append(f"keep: {result.current_keep} -> {changeset.keep_target}")
    if result.total_removable:
        parts.append(
            f"prunable under AD-30 floor (keep={result.compute_keep}): {result.total_removable}"
        )
        for layer in LAYERS:
            hashes = sorted(result.prunable.get(layer, ()))
            if hashes:
                parts.append(f"{layer} ({len(hashes)}):")
                parts.extend(f"  {h[:12]}" for h in hashes)
    else:
        parts.append("nothing prunable")
    if stale:
        fresh_desc = ", ".join(fresh) if fresh else "none"
        parts.append(f"stale layers: {', '.join(stale)} (fresh: {fresh_desc})")
    else:
        parts.append("all layers fresh")
    if changeset.is_empty and not result.total_removable:
        parts.append("already converged: desired state matches actual")
    plain = "\n".join(parts)
    renderer.custom(
        CustomView(
            plain=plain,
            object={
                "declarative": True,
                "wallpaper_target": changeset.wallpaper_target,
                "pins_to_add": list(changeset.pins_to_add),
                "pins_absent": list(changeset.pins_absent),
                "keep_target": changeset.keep_target,
                "is_empty": changeset.is_empty,
                "prunable": {layer: sorted(result.prunable.get(layer, ())) for layer in LAYERS},
                "total_removable": result.total_removable,
                "compute_keep": result.compute_keep,
                "prune_pinned": result.prune_pinned,
                "stale": stale,
                "fresh": fresh,
            },
            rich=plain,
        )
    )


@app.command(help="Repoint current/ symlinks to converge the desktop with current.json")
def reconcile(
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
    check_inputs: bool = typer.Option(
        False,
        "--check-inputs",
        help="Read-only: report stale derivation layers without mutating anything",
    ),
    regenerate_stale: bool = typer.Option(
        False,
        "--regenerate-stale",
        help="Regenerate stale layers (+ cascade) and reconverge the desktop",
    ),
    plan: bool = typer.Option(
        False,
        "--plan",
        help="Read-only: preview stale layers + prune removal plan without mutating anything",
    ),
    keep: int | None = typer.Option(
        None,
        "--keep",
        min=0,
        help="Keep N recent entries per layer (explicit flag overrides desired.json keep)",
    ),
    prune_pinned: bool = typer.Option(
        False, "--prune-pinned", help="Include seed-pinned entries in the plan/prune removal set"
    ),
    producer: str | None = typer.Option(
        None,
        "--producer",
        help="One-shot palette producer override (only 'tpr' is supported); the runtime-owned "
        "producer config is authoritative otherwise",
    ),
) -> None:
    """Repoint current/ symlinks to match current.json (swap sequence steps 1-4).

    Ensures every cache entry referenced by current.json exists (regenerating
    on miss), repoints current/ symlinks atomically, saves refreshed
    current.json, and appends a history.jsonl line with trigger "reconcile".

    Reconcile applies the persisted wallpaper once, then restarts Hyprland
    and AGS and updates terminal/Kitty palette state. Wallpaper application
    is a distinct stage; only palette/UI consumers are in the reloader list.

    Emits ``wallpaper.state applying/done`` (or ``error``) with
    ``trigger="reconcile"`` around the use case so event consumers see this
    palette-affecting convergence; emission is informational and never fails
    the command.
    """
    renderer = create_renderer(output_format)
    if (keep is not None or prune_pinned) and not plan:
        logger.error("reconcile: --keep/--prune-pinned require --plan")
        renderer.error(
            ErrorView(
                kind="MutuallyExclusiveOptions",
                message="--keep and --prune-pinned require --plan",
            )
        )
        raise typer.Exit(code=2) from None
    modes = [check_inputs, regenerate_stale, plan]
    if sum(1 for mode in modes if mode) > 1:
        logger.error(
            "reconcile: --check-inputs, --regenerate-stale, and --plan are mutually exclusive"
        )
        renderer.error(
            ErrorView(
                kind="MutuallyExclusiveOptions",
                message="--check-inputs (read), --regenerate-stale (mutate), and "
                "--plan (preview) are mutually exclusive",
            )
        )
        raise typer.Exit(code=2) from None
    if regenerate_stale:
        try:
            regen_result = _call_with_producer(_run_regenerate_stale, producer=producer)
        except (ValueError, RuntimeError, OSError) as exc:
            logger.error("reconcile --regenerate-stale failed: %s", exc)
            renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
            raise typer.Exit(code=1) from None
        except Exception:
            logger.exception("reconcile --regenerate-stale failed unexpectedly")
            renderer.error(
                ErrorView(
                    kind="UnexpectedError",
                    message="reconcile --regenerate-stale failed unexpectedly; see logs",
                )
            )
            raise typer.Exit(code=1) from None

        if regen_result.reload_failures:
            failed = ", ".join(regen_result.reload_failures)
            logger.error("reconcile --regenerate-stale: reload failed for %s", failed)
            renderer.error(ErrorView(kind="ReloadError", message=f"reload failed for: {failed}"))
            raise typer.Exit(code=1) from None
        regenerated = sorted(regen_result.regenerated)
        if regenerated:
            plain = f"regenerated: {', '.join(regenerated)}"
        else:
            plain = "already converged: all layers fresh"
        state = regen_result.state
        renderer.custom(
            CustomView(
                plain=plain,
                object={
                    "regenerated": regenerated,
                    "repointed": [str(p) for p in regen_result.repointed],
                    "reload_failures": list(regen_result.reload_failures),
                    "wallpaper": state.wallpaper.content_hash,
                    "palette": state.palette.entry_hash if state.palette else None,
                    "effects": state.effects.entry_hash if state.effects else None,
                    "icons": state.icons.entry_hash if state.icons else None,
                },
                rich=plain,
            )
        )
        return
    if plan:
        try:
            plan_result = _call_with_producer(
                _run_reconcile_plan, keep, prune_pinned, producer=producer
            )
        except (ValueError, RuntimeError, OSError) as exc:
            logger.error("reconcile --plan failed: %s", exc)
            renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
            raise typer.Exit(code=1) from None
        except Exception:
            logger.exception("reconcile --plan failed unexpectedly")
            renderer.error(
                ErrorView(
                    kind="UnexpectedError",
                    message="reconcile --plan failed unexpectedly; see logs",
                )
            )
            raise typer.Exit(code=1) from None
        if isinstance(plan_result, _DeclarativePlanResult):
            _render_declarative_plan(renderer, plan_result)
        else:
            _render_imperative_plan(renderer, plan_result)
        return
    if check_inputs:
        try:
            check_result = _run_check_inputs()
        except (ValueError, RuntimeError, OSError) as exc:
            logger.error("reconcile --check-inputs failed: %s", exc)
            renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
            raise typer.Exit(code=1) from None
        except Exception:
            logger.exception("reconcile --check-inputs failed unexpectedly")
            renderer.error(
                ErrorView(
                    kind="UnexpectedError",
                    message="reconcile --check-inputs failed unexpectedly; see logs",
                )
            )
            raise typer.Exit(code=1) from None

        stale = sorted(check_result.stale)
        fresh = sorted(check_result.fresh)
        if stale:
            fresh_desc = ", ".join(fresh) if fresh else "none"
            plain = f"stale layers: {', '.join(stale)} (fresh: {fresh_desc})"
        else:
            plain = "all layers fresh"
        renderer.custom(
            CustomView(
                plain=plain,
                object={"stale": stale, "fresh": fresh},
                rich=plain,
            )
        )
        return
    # Publish coverage: a standalone palette-affecting reconcile is no longer
    # silent to subscriber consumers. Same non-fatal discipline as
    # ``_run_wallpaper_set`` — emission is informational and never fails the
    # command; ``done`` is emitted only after the use case succeeds.
    from runtime.adapters.dbus_job_client import DbusJobClient

    client = _build_wallpaper_client()
    pending_hash = ""
    try:
        from runtime.adapters.desired_state_reader import read_desired_state
        from runtime.adapters.json_state_repository import JsonStateRepository

        # Pre-validate intent before ANY mutation (AC 4): a malformed file
        # must fail here, not after repoint + history append.
        read_desired_state(_resolve_desired_path())
        try:
            live = JsonStateRepository(state_root=_resolve_state_root()).load_current()
        except ValueError, RuntimeError, OSError:
            live = None
        pending_hash = live.wallpaper.content_hash if live is not None else ""
        _publish_wallpaper_state(client, "applying", pending_hash, "reconcile")
        result = _call_with_producer(_run_reconcile, producer=producer)
    except (ValueError, RuntimeError, OSError) as exc:
        _publish_wallpaper_state(client, "error", pending_hash, "reconcile")
        logger.error("reconcile failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        _publish_wallpaper_state(client, "error", pending_hash, "reconcile")
        logger.exception("reconcile failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="reconcile failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None
    _publish_wallpaper_state(client, "done", result.state.wallpaper.content_hash, "reconcile")
    if isinstance(client, DbusJobClient):
        client.close()

    # Apply/reload failures populate ReconcileResult.reload_failures; a
    # non-empty list is surfaced and
    # exits non-zero per AC 4 (no daemon retry).
    if result.reload_failures:
        failed = ", ".join(result.reload_failures)
        logger.error("reconcile: apply/reload failed for %s", failed)
        renderer.error(
            ErrorView(
                kind="ReloadError",
                message=f"reload failed for: {failed}",
            )
        )
        raise typer.Exit(code=1) from None
    # Skipped entries: the reconcile use case populates skipped with entries
    # containing "reload" or "consumer" — CLI already renders skipped.

    summary = (
        f"desktop reconciled: {len(result.repointed)} symlink(s) repointed"
        + (f", {len(result.skipped)} skipped" if result.skipped else "")
        + (
            f", regenerated: {', '.join(result.cache_regenerated)}"
            if result.cache_regenerated
            else ""
        )
        + (
            f", {len(result.consumer_symlinks)} consumer link(s)"
            if result.consumer_symlinks
            else ""
        )
        + (
            f", appearance {result.appearance_hash[:12]}"
            f" ({result.appearance_skin}/{result.appearance_mode})"
            if getattr(result, "appearance_hash", None)
            else ""
        )
    )
    obj: dict[str, object] = {
        "repointed": [str(p) for p in result.repointed],
        "consumer_symlinks": [str(p) for p in result.consumer_symlinks],
        "skipped": list(result.skipped),
        "cache_regenerated": list(result.cache_regenerated),
        "reload_failures": list(result.reload_failures),
        "appearance_hash": getattr(result, "appearance_hash", None),
        "appearance_skin": getattr(result, "appearance_skin", None),
        "appearance_mode": getattr(result, "appearance_mode", None),
    }
    try:
        converge_report = _call_with_producer(_run_converge, producer=producer)
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("reconcile succeeded, converge failed: %s", exc)
        renderer.error(
            ErrorView(
                kind=type(exc).__name__,
                message=f"reconcile succeeded, converge failed: {exc}",
            )
        )
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("reconcile converge failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="reconcile converge failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None
    if converge_report is not None:
        summary, obj = _render_converge(summary, obj, converge_report)
    renderer.custom(
        CustomView(
            plain=summary,
            object=obj,
            rich=summary,
        )
    )


def _render_converge(
    summary: str, obj: dict[str, object], report: ConvergenceReport
) -> tuple[str, dict[str, object]]:
    """Append declarative convergence lines (Story 4.5, AC 3)."""
    deleted_total = sum(len(hashes) for hashes in report.deleted.values())
    if report.wallpaper_set is None and not deleted_total and not report.pins_pending:
        return summary + "\ndeclarative state: already converged", {
            **obj,
            "converge": "already-converged",
        }
    if report.wallpaper_set is not None:
        summary += f"\nconverged wallpaper: {report.wallpaper_set}"
    if deleted_total:
        summary += f"\npruned under AD-30 floor: {deleted_total}"
        for layer in sorted(report.deleted):
            if report.deleted[layer]:
                summary += f"\n  {layer}: {len(report.deleted[layer])}"
    if report.pins_pending:
        summary += f"\npins pending (manual): {len(report.pins_pending)}"
    if report.keep_target is not None:
        summary += f"\nkeep policy: {report.keep_target} (in force)"
    return summary, {
        **obj,
        "converge_wallpaper": report.wallpaper_set,
        "converge_deleted": {layer: list(hashes) for layer, hashes in report.deleted.items()},
        "converge_pins_pending": list(report.pins_pending),
        "converge_keep_target": report.keep_target,
    }


def _run_converge(
    *,
    suppress_history: bool = False,
    allow_delete: bool = True,
    include_terminal: bool = True,
    producer: str | None = None,
) -> ConvergenceReport | None:
    """Execute the declarative gap for plain ``reconcile`` (Story 4.5, AC 3).

    Returns ``None`` when no ``desired.json`` is present (imperative mode
    untouched). Malformed file → ``ValueError`` (loud, AC 4). No prompt
    (B2): wallpaper target converges through the existing
    ``_run_wallpaper_set`` pipeline, then AD-30 deletes run through the
    ``remove_entry`` seam. ``pins_absent`` never triggers removal.

    ``suppress_history`` (Phase 5) is threaded to the wallpaper-set pipeline
    so a reactive composite's declarative step writes no line.

    ``allow_delete`` (default ``True``) selects the deletion executor. The
    manual ``reconcile`` path keeps the real ``remove_entry`` seam (Phase 4
    behavior unchanged). When ``False`` a no-op executor (returns ``False``)
    is wired instead: ``ConvergeUseCase`` still plans the AD-30 removals but
    physically deletes nothing and reports no deleted hashes. The daemon's
    reactive declarative step always passes ``allow_delete=False`` so the
    opt-in ``prune`` leg is the sole deletion authority in that path (R1).
    """
    from pathlib import Path

    from runtime.adapters.desired_state_reader import read_desired_state
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.prune_source import entries_for, remove_entry, seed_pins
    from runtime.application.actual_state import build_actual_state
    from runtime.application.diff import diff_states
    from runtime.application.planner import ConvergeUseCase
    from runtime.domain.models import ActualState

    state_root = _resolve_state_root()
    desired = read_desired_state(_resolve_desired_path())
    if desired is None:
        return None
    state_repo = JsonStateRepository(state_root=state_root)

    def refresh_actual() -> ActualState:
        return build_actual_state(
            state_repo.load_current(),
            lambda layer: entries_for(state_root, layer),
            lambda: seed_pins(state_root),
            desired.keep,
            False,
        )

    changeset = diff_states(desired, refresh_actual(), 5)

    def set_wallpaper(target: str) -> object:
        res = _call_with_producer(
            _run_wallpaper_set,
            Path(target),
            suppress_history=suppress_history,
            include_terminal=include_terminal,
            producer=producer,
        )
        if res.reconcile.reload_failures:
            raise RuntimeError(f"reload failed for: {', '.join(res.reconcile.reload_failures)}")
        return res

    def remove_executor(layer: str, entry_hash: str) -> bool:
        if not allow_delete:
            return False
        return remove_entry(state_root, layer, entry_hash)

    return ConvergeUseCase(
        set_wallpaper,
        remove_executor,
        refresh_actual,
    ).run(changeset)


def _run_inspect_status() -> InspectStatusResult:
    """Compose and run InspectStateUseCase (inspect status command).

    Mirrors ``_run_reconcile``'s wiring: resolve state_root (absolute),
    construct the JSON state repository, and inject both into the
    read-only use case. No seeder, mutex, derivation adapters, or
    reloaders — inspection mutates nothing (AC 4) and consumes no tools.
    """
    state_root = _resolve_state_root()

    from runtime.adapters.consumer_path_spec import StaticConsumerPathSpec
    from runtime.adapters.desired_state_reader import read_desired_state
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.application.inspect import InspectStateUseCase

    use_case = InspectStateUseCase(
        state_repo=JsonStateRepository(state_root=state_root),
        state_root=state_root,
        install_spine=_resolve_install_spine(),
        consumer_spec=StaticConsumerPathSpec(),
        desired=read_desired_state(_resolve_desired_path()),
    )
    return use_case.run()


def _run_inspect_palette() -> PaletteInspection:
    """Compose and run InspectPaletteUseCase (inspect palette command).

    Read-only wiring mirroring ``_run_inspect_status``: JSON state repository
    + state_root only. No seeder, mutex, derivation adapters, or reloaders.
    """
    state_root = _resolve_state_root()

    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.application.inspect import InspectPaletteUseCase

    return InspectPaletteUseCase(
        state_repo=JsonStateRepository(state_root=state_root),
        state_root=state_root,
    ).run()


def _run_inspect_daemon(
    probe: Callable[[], DaemonStatusSnapshot] | None = None,
) -> DaemonReport:
    """Compose the read-only daemon status report (P5-1-4, AD-41).

    The live probe is daemon-independent: absent daemon or absent bus is an
    explicit reduced-functionality result, never an error. The locally
    persisted facts (last-converged backstop record + resolved AD-39 watch
    roots) are always available even with no daemon. ``probe`` is injectable
    so tests never touch a live bus.
    """
    from runtime.adapters.converge_backstop import LastConvergedBackstop
    from runtime.adapters.daemon_status import (
        assemble_daemon_report,
        probe_session_bus,
    )
    from runtime.adapters.watch_health import WatchHealthStore
    from runtime.adapters.watch_roots import enumerate_watch_roots

    state_root = _resolve_state_root()
    backstop = LastConvergedBackstop(state_root)
    snapshot = probe() if probe is not None else probe_session_bus()
    return assemble_daemon_report(
        snapshot,
        backstop_record=backstop.read_record(),
        backstop_path=backstop.path,
        watch_roots=enumerate_watch_roots(_resolve_install_spine(), _resolve_desired_path()),
        watch_health_record=WatchHealthStore(state_root).read(),
    )


@inspect_app.command("status")
def inspect_status(
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
) -> None:
    """Show the current desktop state (wallpaper/palette/effects/icons).

    Read-only inspection (FR-7, CAP-7, NFR-3): projects ``current.json``
    and reflects the live ``current/`` consumer symlinks, flagging each
    as ok/missing/diverged/dangling (filesystem is the authority).
    Mutates nothing — no cache population, no symlink repoint, no
    history append, no seed side-effects. Exits non-zero when no state
    has been recorded yet (run ``dotfiles-provision apply`` or
    ``dotfiles-runtime wallpaper set <img>`` to seed).
    """
    renderer = create_renderer(output_format)
    try:
        result = _run_inspect_status()
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("inspect status failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("inspect status failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="inspect status failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    palette_desc = result.palette[:12] if result.palette is not None else "absent"
    effects_desc = result.effects[:12] if result.effects is not None else "absent"
    icons_desc = result.icons[:12] if result.icons is not None else "absent"
    skin_desc = result.skin_name or "absent"
    appearance_desc = (
        f"{result.appearance_hash[:12]} ({result.appearance_skin}/{result.appearance_mode})"
        if result.appearance_hash is not None
        else "absent"
    )
    summary = (
        f"desktop state: wallpaper {result.wallpaper[:12]}"
        f" (palette {palette_desc}, effects {effects_desc}, icons {icons_desc},"
        f" skin {skin_desc})"
        f", appearance {appearance_desc}"
        f", {len(result.current_symlinks)} symlink(s) checked"
    )
    renderer.custom(
        CustomView(
            plain=summary,
            object={
                "wallpaper": result.wallpaper,
                "wallpaper_source_path": result.wallpaper_source_path,
                "monitors": result.monitors,
                "palette": result.palette,
                "effects": result.effects,
                "icons": result.icons,
                "skin": result.skin,
                "skin_name": result.skin_name,
                "skin_tokens": result.skin_tokens,
                "appearance_hash": result.appearance_hash,
                "appearance_skin": result.appearance_skin,
                "appearance_mode": result.appearance_mode,
                "desired_wallpaper": result.desired_wallpaper,
                "desired_skin": result.desired_skin,
                "desired_mode": result.desired_mode,
                "committed_generation": result.committed_generation,
                "applied_generation": result.applied_generation,
                "appearance_pointer": (
                    {
                        "status": result.appearance_pointer.status,
                        "target": result.appearance_pointer.target,
                    }
                    if result.appearance_pointer is not None
                    else None
                ),
                "appearance_watch": result.appearance_watch,
                "applied_at": result.applied_at,
                "current_symlinks": {
                    name: {"status": status.status, "target": status.target}
                    for name, status in result.current_symlinks.items()
                },
                "consumer_pointers": {
                    path: {"status": status.status, "target": status.target}
                    for path, status in result.consumer_pointers.items()
                },
            },
            rich=summary,
        )
    )


@inspect_app.command("palette")
def inspect_palette(
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
) -> None:
    """Show ``palette.v1`` vocabulary conformance of the live palette (REQ-006).

    Read-only: reads ``current.json`` and the live palette entry's
    ``colors.yaml``/``colors.gtk.css``, reports the declared vocabulary
    version, per-artifact conformance, and additive extra roles (information
    only). Exits 1 when the palette is nonconforming.
    """
    renderer = create_renderer(output_format)
    try:
        result = _run_inspect_palette()
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("inspect palette failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("inspect palette failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="inspect palette failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    conformance = result.conformance
    if result.palette is None or conformance is None:
        plain = "no palette recorded in current.json"
        renderer.custom(
            CustomView(
                plain=plain,
                object={"palette": None, "entry_present": False, "vocabulary": None},
                rich=plain,
            )
        )
        return

    extras = ", ".join(conformance.extra_roles) or "none"
    if conformance.conforming:
        from runtime.domain.palette_vocabulary import PALETTE_VOCABULARY_V1

        plain = (
            f"palette vocabulary v{conformance.vocabulary_version}: conforming "
            f"({len(PALETTE_VOCABULARY_V1)} declared roles); extra roles: {extras}"
        )
    else:
        parts: list[str] = []
        if conformance.missing_roles:
            parts.append("missing: " + ", ".join(conformance.missing_roles))
        if conformance.malformed_roles:
            parts.append("malformed: " + ", ".join(conformance.malformed_roles))
        for error in conformance.errors():
            parts.append(error)
        plain = (
            f"palette vocabulary v{conformance.vocabulary_version}: NONCONFORMING ("
            + "; ".join(parts)
            + f"); extra roles: {extras}"
        )
    renderer.custom(
        CustomView(
            plain=plain,
            object={
                "palette": result.palette,
                "entry_present": result.entry_present,
                "vocabulary": conformance.to_dict(),
            },
            rich=plain,
        )
    )
    if not conformance.conforming:
        raise typer.Exit(code=1) from None


@inspect_app.command("daemon")
def inspect_daemon(
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
) -> None:
    """Show daemon presence/health and the persisted last-converged backstop.

    Read-only and daemon-independent (AD-41): absence of the daemon or the
    session bus degrades explicitly to "reduced functionality" and exits 0 —
    never an error. Reports whether ``org.dotfiles.Events`` is owned, the hub
    epoch (via ``GetTopicState`` when reachable), active jobs (via
    ``GetActiveJobs`` when reachable), the persisted last-converged record
    (inputs hash + timestamp), and the resolved AD-39 watch-root set.
    Mutates nothing and requires no daemon.
    """
    renderer = create_renderer(output_format)
    try:
        report = _run_inspect_daemon()
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("inspect daemon failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("inspect daemon failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="inspect daemon failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    if report.name_owned:
        epoch_desc = report.epoch if report.epoch is not None else "unknown"
        head = f"daemon: present ({len(report.active_jobs)} active job(s), epoch {epoch_desc})"
    else:
        head = "daemon: absent / reduced functionality (commands stay authoritative)"
    bus_desc = "available" if report.bus_available else "unavailable"
    parts = [head, f"bus: {bus_desc}"]
    if report.detail:
        parts.append(f"detail: {report.detail}")
    backstop = report.backstop
    if backstop.present and backstop.input_hash:
        converged_at = backstop.converged_at or "unknown"
        parts.append(f"last converged: {backstop.input_hash[:12]} at {converged_at}")
    else:
        parts.append("last converged: none recorded")
    for job_id, kind in sorted(report.active_jobs.items()):
        parts.append(f"  active job {job_id} ({kind})")
    parts.append(f"watch roots ({len(report.watch_roots)}):")
    for root in report.watch_roots:
        if root.kind == "directory":
            parts.append(f"  {root.path} (directory, depth {root.depth})")
        else:
            parts.append(f"  {root.path} (file)")
    health = report.watch_health
    if health is None:
        parts.append("watch health: unknown (daemon has not reported)")
    else:
        if health.degraded:
            error_desc = f": {health.last_error}" if health.last_error else ""
            parts.append(
                f"watch health: degraded ({len(health.failed_roots)} unwatched){error_desc}"
            )
            for failed_root in health.failed_roots:
                parts.append(f"  UNWATCHED {failed_root}")
        else:
            parts.append("watch health: ok")
        for optional_root in health.optional_absent:
            parts.append(f"  OPTIONAL (absent, not watched) {optional_root}")
    plain = "\n".join(parts)
    renderer.custom(
        CustomView(
            plain=plain,
            object={
                "daemon_present": report.name_owned,
                "bus_available": report.bus_available,
                "reduced_functionality": report.reduced_functionality,
                "epoch": report.epoch,
                "active_jobs": dict(report.active_jobs),
                "detail": report.detail,
                "last_converged": {
                    "path": backstop.path,
                    "present": backstop.present,
                    "input_hash": backstop.input_hash,
                    "converged_at": backstop.converged_at,
                },
                "watch_roots": [
                    {"path": root.path, "kind": root.kind, "depth": root.depth}
                    for root in report.watch_roots
                ],
                "watch_health": (
                    None
                    if health is None
                    else {
                        "degraded": health.degraded,
                        "failed_roots": list(health.failed_roots),
                        "optional_absent": list(health.optional_absent),
                        "last_error": health.last_error,
                        "updated_at": health.updated_at,
                    }
                ),
            },
            rich=plain,
        )
    )


def _run_inspect_history(limit: int) -> tuple[list[HistoryRecord], int]:
    """Compose and run InspectHistoryUseCase (inspect history command).

    Mirrors ``_run_inspect_status``'s wiring: resolve state_root (absolute)
    and inject it into the read-only use case. No seeder, mutex, derivation
    adapters, reloaders, or state_repo — inspection mutates nothing (AC 4).

    Returns:
        A ``(entries, total)`` pair: ``entries`` newest-first bounded by
        ``limit`` (``0`` = all), ``total`` the parseable on-disk line count
        (torn trailing line excluded).
    """
    state_root = _resolve_state_root()

    from runtime.application.inspect import InspectHistoryUseCase

    use_case = InspectHistoryUseCase(state_root=state_root)
    # Single full scan: avoids 2x I/O and the inter-read TOCTOU where a
    # concurrent append makes entries/total inconsistent.
    all_entries = use_case.run(limit=0)
    total = len(all_entries)
    entries = all_entries if limit == 0 else all_entries[:limit]
    return entries, total


@inspect_app.command("history")
def inspect_history(
    limit: int = _HISTORY_LIMIT_OPTION,
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
) -> None:
    """Show the append-only desktop history, newest first (FR-7, CAP-7).

    Read-only inspection: reads ``history.jsonl`` (oldest-first on disk)
    and prints the transition log newest-first. Mutates nothing — no
    history append, no current.json write, no current/ repoint, no seed
    side-effects. An absent or empty history is clean (exit 0 with
    "no history recorded yet"), NOT an error.
    """
    renderer = create_renderer(output_format)
    try:
        entries, total = _run_inspect_history(limit)
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("inspect history failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("inspect history failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="inspect history failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    count = len(entries)
    truncated = total > count
    if count == 0:
        plain = "no history recorded yet"
    else:
        lines: list[str] = []
        for record in entries:
            palette_desc = record.palette[:12] if record.palette is not None else "absent"
            effects_desc = record.effects[:12] if record.effects is not None else "absent"
            icons_desc = record.icons[:12] if record.icons is not None else "absent"
            source_suffix = f" {record.source_path}" if record.source_path else ""
            lines.append(
                f"{record.ts} {record.trigger} {record.wallpaper[:12]}"
                f" palette {palette_desc} effects {effects_desc} icons {icons_desc}"
                f"{source_suffix}"
            )
        plain = "\n".join(lines)
    renderer.custom(
        CustomView(
            plain=plain,
            object={
                "entries": [record.to_dict() for record in entries],
                "count": count,
                "total": total,
                "truncated": truncated,
                "limit": limit,
            },
            rich=plain,
        )
    )


@inspect_app.command("failures")
def inspect_failures(
    limit: int = _HISTORY_LIMIT_OPTION,
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
) -> None:
    """Show the runtime-owned palette failure log, newest first (BUG-001).

    Read-only projection of ``failures.jsonl`` (``history.jsonl`` cannot
    carry ``set-failed``: closed trigger enum + additionalProperties
    false). An absent log is clean (exit 0 with "no failures recorded").
    """
    renderer = create_renderer(output_format)
    try:
        from runtime.application.inspect import InspectFailuresUseCase

        entries = InspectFailuresUseCase(state_root=_resolve_state_root()).run(limit=0)
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("inspect failures failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("inspect failures failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="inspect failures failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    total = len(entries)
    shown = entries if limit == 0 else entries[:limit]
    if not shown:
        plain = "no failures recorded yet"
    else:
        lines: list[str] = []
        for record in shown:
            stderr_tail = record.stderr.splitlines()[-1] if record.stderr else ""
            lines.append(
                f"{record.ts} {record.trigger} {record.wallpaper_hash[:12]}"
                f" stage {record.stage} tool {record.tool}"
                f" rc {record.returncode if record.returncode is not None else '-'}"
                f" {stderr_tail}"
            )
        plain = "\n".join(lines)
    renderer.custom(
        CustomView(
            plain=plain,
            object={
                "entries": [record.to_dict() for record in shown],
                "count": len(shown),
                "total": total,
                "truncated": total > len(shown),
                "limit": limit,
            },
            rich=plain,
        )
    )


@inspect_app.command("producer")
def inspect_producer(
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
    producer: str | None = typer.Option(
        None,
        "--producer",
        help="Report this one-shot override instead of the configured producer",
    ),
) -> None:
    """Show the runtime-owned palette producer decision and its provenance.

    Read-only (REQ-004): reports the resolved producer/source/engine/runtime,
    the config path, ambient producer/engine env, any ignored ambient values,
    and the warnings a composition root would log. An absent config uses the
    documented default (``tpr``) and exits 0 with a warning; a malformed
    config or an unregistered producer fails loud.
    """
    renderer = create_renderer(output_format)
    try:
        from runtime.application.palette_producer import resolve_palette_producer

        resolution = resolve_palette_producer(_resolve_install_spine(), producer=producer)
    except (ValueError, OSError) as exc:
        logger.error("inspect producer failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("inspect producer failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="inspect producer failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    engine_desc = resolution.engine or "-"
    runtime_desc = resolution.runtime or "-"
    parts = [
        f"palette producer: {resolution.producer} (source: {resolution.source}, "
        f"engine: {engine_desc}, runtime: {runtime_desc})",
        f"config: {resolution.config_path}",
    ]
    if resolution.ambient_env:
        parts.append(
            "ambient env: "
            + ", ".join(f"{key}={value}" for key, value in sorted(resolution.ambient_env.items()))
        )
    else:
        parts.append("ambient env: none")
    if resolution.ignored_env:
        parts.append(
            "ignored env: "
            + ", ".join(f"{key}={value}" for key, value in sorted(resolution.ignored_env.items()))
        )
    for warning in resolution.warnings:
        parts.append(f"warning: {warning}")
    plain = "\n".join(parts)
    renderer.custom(CustomView(plain=plain, object=resolution.to_dict(), rich=plain))


def _run_inspect_cache_list() -> InspectCacheResult:
    """Compose and run InspectCacheUseCase (inspect cache list command).

    Mirrors ``_run_inspect_status``'s wiring: resolve state_root (absolute)
    and inject it into the read-only use case. No seeder, mutex, derivation
    adapters, reloaders, or state_repo — inspection mutates nothing (AC 4).

    Returns:
        The single-scan ``InspectCacheResult`` (layers/counts/total from
        one directory walk, so ``total`` never needs a second read).
    """
    state_root = _resolve_state_root()

    from runtime.application.inspect import InspectCacheUseCase

    use_case = InspectCacheUseCase(state_root=state_root)
    return use_case.run()


def _run_verify_cache() -> VerifyCacheResult:
    """Compose and run VerifyCacheUseCase (inspect cache list --verify).

    Single-walk verify (Story 3.1): the lister does one directory scan; the
    ``verify_entry`` adapter seam (p3-3-1) is injected with ``annotate=True``
    so a legacy entry is lazily annotated on read (AD-27). Read-only except
    that sanctioned annotation.
    """
    state_root = _resolve_state_root()

    from runtime.adapters.cache import verify_entry
    from runtime.application.inspect import InspectCacheUseCase
    from runtime.application.verify_cache import VerifyCacheUseCase

    use_case = VerifyCacheUseCase(
        state_root=state_root,
        lister=InspectCacheUseCase(state_root=state_root),
        verify_entry=lambda entry_dir: verify_entry(entry_dir, annotate=True),
    )
    return use_case.run()


@cache_app.command("list")
def inspect_cache_list(
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
    verify: bool = typer.Option(
        False,
        "--verify",
        help="Re-hash each entry (ok/corrupt/missing); annotate legacy entries",
    ),
) -> None:
    """List cached derived artifacts per layer, by hash (FR-7, CAP-7).

    Read-only inspection: reads ``cache/<layer>/<hash>/`` dir names and
    prints each layer's entries in canonical pipeline order
    (wallpapers → palettes → effects → icons → skins) with hashes sorted per
    layer. Mutates nothing — no cache population, no current.json write,
    no current/ repoint, no history append, no seed side-effects. An
    absent or empty cache is clean (exit 0 with
    "no cache entries recorded yet"), NOT an error. List-only: no
    eviction surface (AC 2).

    With ``--verify`` (Story 3.1): each entry carries an ``ok/corrupt/missing``
    verdict from the same single walk; legacy entries are annotated (AD-27);
    exits 1 when any entry is unhealthy.
    """
    renderer = create_renderer(output_format)
    if verify:
        try:
            verify_result = _run_verify_cache()
        except (ValueError, RuntimeError, OSError) as exc:
            logger.error("inspect cache list --verify failed: %s", exc)
            renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
            raise typer.Exit(code=1) from None
        except Exception:
            logger.exception("inspect cache list --verify failed unexpectedly")
            renderer.error(
                ErrorView(
                    kind="UnexpectedError",
                    message="inspect cache list --verify failed unexpectedly; see logs",
                )
            )
            raise typer.Exit(code=1) from None

        from runtime.application.inspect import CACHE_LAYER_ORDER

        if verify_result.total == 0:
            plain = "no cache entries recorded yet"
        else:
            sections = []
            for layer in CACHE_LAYER_ORDER:
                items = verify_result.layers[layer]
                lines = [f"{layer} ({len(items)}):"]
                lines.extend(
                    f"  {entry_hash[:12]} [{health.status}]" for entry_hash, health in items
                )
                sections.append("\n".join(lines))
            plain = "\n".join(sections)
            if verify_result.unhealthy:
                plain += f"\nunhealthy: {verify_result.unhealthy}"
        renderer.custom(
            CustomView(
                plain=plain,
                object={
                    "layers": {
                        layer: [
                            {
                                "hash": entry_hash,
                                "status": health.status,
                                "detail": health.detail,
                                "annotated": health.annotated,
                            }
                            for entry_hash, health in verify_result.layers[layer]
                        ]
                        for layer in CACHE_LAYER_ORDER
                    },
                    "counts": verify_result.counts,
                    "total": verify_result.total,
                    "unhealthy": verify_result.unhealthy,
                },
                rich=plain,
            )
        )
        if verify_result.unhealthy:
            raise typer.Exit(code=1) from None
        return
    try:
        result = _run_inspect_cache_list()
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("inspect cache list failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("inspect cache list failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="inspect cache list failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    from runtime.application.inspect import CACHE_LAYER_ORDER

    if result.total == 0:
        plain = "no cache entries recorded yet"
    else:
        sections: list[str] = []
        for layer in CACHE_LAYER_ORDER:
            entries = result.layers[layer]
            lines = [f"{layer} ({len(entries)}):"]
            lines.extend(f"  {entry_hash[:12]}" for entry_hash in entries)
            sections.append("\n".join(lines))
        plain = "\n".join(sections)
    renderer.custom(
        CustomView(
            plain=plain,
            object={
                "layers": {layer: list(result.layers[layer]) for layer in CACHE_LAYER_ORDER},
                "counts": {layer: result.counts[layer] for layer in CACHE_LAYER_ORDER},
                "total": result.total,
            },
            rich=plain,
        )
    )


def _build_prune_plan(state_root: Path, keep: int, prune_pinned: bool) -> PrunePlan:
    """Compute the AD-30 prune plan read-only (no deletion, no lock, no history).

    Shared by the real prune (which calls it under the seed mutex) and the
    opt-in-off reactive skip log (which calls it read-only just to report the
    would-be count). Fails closed when ``current.json`` is absent.
    """
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.prune_source import entries_for, seed_pins
    from runtime.application.prune import PruneUseCase

    state_repo = JsonStateRepository(state_root=state_root)
    if state_repo.load_current() is None:
        raise ValueError("no runtime state recorded (missing current.json); refusing to prune")
    return PruneUseCase(
        state_repo=state_repo,
        entries_for=lambda layer: entries_for(state_root, layer),
        seed_pins=lambda: seed_pins(state_root),
        keep=keep,
    ).run(prune_pinned=prune_pinned)


def _log_reactive_prune_skipped(state_root: Path, keep: int) -> None:
    """Log the opt-in-off prune skip with its read-only would-be count (AD-30).

    No deletion, no lock, no history line: only the reactive audit line is
    written. The plan is computed after the composite settled, so the count
    reflects exactly what a real prune would have removed. A planning failure
    is logged (never raised) so observability cannot turn a good converge into
    a daemon-side failure.
    """
    try:
        plan = _build_prune_plan(state_root, keep, prune_pinned=False)
    except (ValueError, RuntimeError, OSError) as exc:
        logger.info(
            "reactive: prune skipped (opt-in off: --prune-on-reactive / "
            "DOTFILES_REACTIVE_PRUNE); would-be count unavailable: %s",
            exc,
        )
        return
    logger.info(
        "reactive: prune skipped (opt-in off: --prune-on-reactive / "
        "DOTFILES_REACTIVE_PRUNE); %d entr%s would be removed under the AD-30 floor",
        plan.total_removable,
        "y" if plan.total_removable == 1 else "ies",
    )


def _run_prune(
    dry_run: bool, keep: int, prune_pinned: bool
) -> tuple[PrunePlan, int, list[tuple[str, str]]]:
    """Compose + run prune (Story 3.3).

    Fails closed when ``current.json`` is absent (refuse to prune without the
    active set). Real removal holds the one ``converge.lock`` across plan +
    deletions so a concurrent ``wallpaper set``/reconcile cannot activate an
    entry mid-prune; dry-run is read-only and takes no lock. Returns the plan,
    the number actually removed (0 for dry-run), and the removed
    ``(layer, hash)`` pairs.
    """
    state_root = _resolve_state_root()

    from runtime.adapters.converge_lock import ConvergeLock
    from runtime.adapters.json_state_repository import JsonStateRepository
    from runtime.adapters.prune_source import remove_entry

    state_repo = JsonStateRepository(state_root=state_root)
    state = state_repo.load_current()
    if state is None:
        raise ValueError("no runtime state recorded (missing current.json); refusing to prune")

    if dry_run:
        plan = _build_prune_plan(state_root, keep, prune_pinned)
        _log_automatic_action(
            trigger="prune",
            action="prune",
            outcome="dry-run",
            removable=plan.total_removable,
            dry_run=True,
        )
        return plan, 0, []

    lock = ConvergeLock(state_root)
    removed: list[tuple[str, str]] = []
    failures: list[str] = []
    with lock.hold():
        plan = _build_prune_plan(state_root, keep, prune_pinned)
        for layer, hashes in plan.removals.items():
            for entry_hash in hashes:
                try:
                    if remove_entry(state_root, layer, entry_hash):
                        removed.append((layer, entry_hash))
                except (OSError, ValueError) as exc:
                    failures.append(f"{layer}/{entry_hash}")
                    logger.error("prune: failed cache/%s/%s: %s", layer, entry_hash, exc)
    # One audit line per real execution (AD-30 / R-1), after converge.lock is
    # released so no two flock files are held at once. An append failure must
    # not mask a removal failure: report both.
    append_error: str | None = None
    try:
        _append_prune_history(state_root, state, removed, failures)
    except (ValueError, RuntimeError, OSError) as exc:
        append_error = str(exc)
        logger.error("prune: audit line not written: %s", exc)
    if failures or append_error:
        parts = []
        if failures:
            parts.append(
                f"prune removed {len(removed)}, failed {len(failures)}: {', '.join(failures)}"
            )
        if append_error:
            parts.append(f"audit line not written: {append_error}")
        _log_automatic_action(
            trigger="prune",
            action="prune",
            outcome="audit-failed" if append_error and not failures else "failed",
            removed=len(removed),
            failed=len(failures),
            dry_run=False,
        )
        raise RuntimeError("; ".join(parts))
    _log_automatic_action(
        trigger="prune",
        action="prune",
        outcome="removed" if removed else "noop",
        removed=len(removed),
        failed=0,
        dry_run=False,
    )
    return plan, len(removed), removed


def _append_prune_history(
    state_root: Path,
    state: DesktopState,
    removed: list[tuple[str, str]],
    failures: list[str],
) -> None:
    """Append the single prune audit line (AD-30, R-1). Uses the locked writer."""
    from runtime.adapters.seeder import CacheSeeder
    from runtime.application.prune import LAYERS

    layers: dict[str, object] = {}
    for layer in LAYERS:
        count = sum(1 for removed_layer, _ in removed if removed_layer == layer)
        if count:
            layers[layer] = count
    details: dict[str, object] = {"removed": len(removed), "layers": layers}
    if failures:
        details["failed"] = len(failures)
    CacheSeeder(state_root).append_history(
        trigger="prune",
        wallpaper_hash=state.wallpaper.content_hash,
        palette_hash=state.palette.entry_hash if state.palette else None,
        effects_hash=state.effects.entry_hash if state.effects else None,
        icons_hash=state.icons.entry_hash if state.icons else None,
        source_path=state.wallpaper.source_path,
        details=details,
    )


@cache_app.command("prune")
def inspect_cache_prune(
    output_format: OutputFormat = _OUTPUT_FORMAT_OPTION,
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report reclaimable entries without removing them"
    ),
    keep: int = typer.Option(
        5, "--keep", min=0, help="Keep the N most recent entries per layer (default 5)"
    ),
    prune_pinned: bool = typer.Option(
        False, "--prune-pinned", help="Also prune seed-pinned entries (default: protected)"
    ),
) -> None:
    """Prune unreferenced cache entries outside the keep-policy (FR-6, AD-24).

    Without ``--dry-run`` this is a MUTATING command: it deletes exactly the
    planned entries (active, last-N, seed-pinned, and undated are protected).
    ``--dry-run`` is the safe path — it reports reclaimable entries and removes
    nothing. Idempotent: a second run finds nothing to remove and exits 0.
    """
    renderer = create_renderer(output_format)
    try:
        plan, removed, removed_pairs = _run_prune(dry_run, keep, prune_pinned)
    except (ValueError, RuntimeError, OSError) as exc:
        logger.error("inspect cache prune failed: %s", exc)
        renderer.error(ErrorView(kind=type(exc).__name__, message=str(exc)))
        raise typer.Exit(code=1) from None
    except Exception:
        logger.exception("inspect cache prune failed unexpectedly")
        renderer.error(
            ErrorView(
                kind="UnexpectedError",
                message="inspect cache prune failed unexpectedly; see logs",
            )
        )
        raise typer.Exit(code=1) from None

    from runtime.application.prune import LAYERS

    if plan.total_removable == 0:
        plain = "nothing to prune"
    elif dry_run:
        lines = [f"reclaimable: {plan.total_removable}"]
        for layer in LAYERS:
            if plan.removals[layer]:
                lines.append(f"{layer} ({len(plan.removals[layer])}):")
                lines.extend(f"  {h[:12]}" for h in plan.removals[layer])
        plain = "\n".join(lines)
    else:
        lines = [f"reclaimed: {removed}"]
        lines.extend(f"  {layer}/{h[:12]}" for layer, h in removed_pairs)
        plain = "\n".join(lines)
    renderer.custom(
        CustomView(
            plain=plain,
            object={
                "dry_run": dry_run,
                "keep": keep,
                "prune_pinned": prune_pinned,
                "kept": plan.kept,
                "removals": {layer: list(plan.removals[layer]) for layer in LAYERS},
                "total_removable": plan.total_removable,
                "removed": removed,
                "removed_count": removed,
                "removed_hashes": [{"layer": layer, "hash": h} for layer, h in removed_pairs],
            },
            rich=plain,
        )
    )


if __name__ == "__main__":
    app()
