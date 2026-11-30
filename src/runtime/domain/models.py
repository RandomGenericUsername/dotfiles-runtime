"""Domain models for the derivation graph.

Pure, zero-I/O representations of wallpapers, palettes, effects, icons, skins,
and per-monitor wallpaper configuration. No filesystem or network access.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal, TypedDict


class BackendType(StrEnum):
    """Supported wallpaper backends."""

    hyprpaper = "hyprpaper"
    swaybg = "swaybg"
    swww = "swww"
    mpvpaper = "mpvpaper"


class FitMode(StrEnum):
    """Wallpaper fit modes."""

    cover = "cover"
    contain = "contain"
    fill = "fill"
    tile = "tile"
    center = "center"
    stretch = "stretch"


class WallpaperEntryHashes(TypedDict, total=False):
    """Artifact hashes for wallpaper entries.

    Currently empty: wallpaper has no derived artifacts.
    """


@dataclass(frozen=True, slots=True)
class WallpaperEntry:
    """A single wallpaper identified by its content hash."""

    hash_algorithm: Literal["sha256"]
    kind: Literal["wallpaper"]
    content_hash: str  # SHA-256 hex of the wallpaper file bytes
    source_path: str  # absolute path or empty string
    imported_at: str  # ISO-8601 UTC timestamp


class PaletteArtifacts(TypedDict):
    """Artifact hashes for palette entries."""

    colors_yaml: str  # key: "colors.yaml"
    colors_conf: str  # key: "colors.conf"
    colors_gtk_css: str  # key: "colors.gtk.css"
    colors_adw_css: str  # key: "colors.adw.css"
    colors_sequences: str  # key: "colors.sequences"
    colors_rasi: str  # key: "colors.rasi"
    colors_kitty: str  # key: "colors.kitty"
    colors_btop: str  # key: "colors.btop.theme"


#: The complete palette artifact set a producer must emit (BUG-002).
#: Single source of truth for the adapter's success/timeout verification and
#: the cache completeness guard in ``runtime.application.derive``.
PALETTE_ARTIFACT_NAMES: Final[tuple[str, ...]] = (
    "colors.yaml",
    "colors.conf",
    "colors.gtk.css",
    "colors.adw.css",
    "colors.sequences",
    "colors.rasi",
    "colors.kitty",
    "colors.btop.theme",
)

#: Optional palette artifacts: published when the producer emits them, but not
#: required for a palette cache hit (staged rollout, REQ-123).
PALETTE_OPTIONAL_ARTIFACT_NAMES: Final[tuple[str, ...]] = (
    "colors.nvim.lua",
)


@dataclass(frozen=True, slots=True)
class PaletteEntry:
    """A color palette derived from a wallpaper by the active producer."""

    hash_algorithm: Literal["sha256"]
    kind: Literal["palette"]
    entry_hash: str  # SHA-256 hex of (wallpaper_hash || template_set_hash)
    source_wallpaper_hash: str  # reference to WallpaperEntry.content_hash
    input_template_hash: str  # canonicalized hash of the producer templates dir
    artifact_hashes: PaletteArtifacts
    generated_at: str  # ISO-8601 UTC timestamp


@dataclass(frozen=True, slots=True)
class ConsumerPointer:
    """One declarative consumer-pointer table entry (investigation §3).

    Pure contract data (gt-4.2 ``shared-data-contract.md`` ConsumerPointer
    table): ``path`` is posix-relative to the install spine (e.g.
    ``"config/ags/colors.css"``); ``target`` is posix-relative to
    ``state_root/current/`` (e.g. ``"colors.gtk.css"``). Zero I/O.
    """

    path: str  # spine-relative posix path of the consumer pointer
    target: str  # current/-relative posix path of the target artifact


@dataclass(frozen=True, slots=True)
class ConsumerPointerRules:
    """Rules governing consumer-pointer repoint semantics (investigation §3).

    All flags default ``True`` (the pinned table has no per-pointer
    variation); the seeder loop reads them once and implements the
    semantics exactly once. The palette is REQUIRED (BUG-001), so there
    is deliberately no ``remove_on_null_palette`` rule: a null palette is
    rejected before any pointer is touched. Zero I/O.
    """

    replace_regular_file: bool = True
    skip_on_missing_target: bool = True
    skip_on_missing_parent: bool = True


class EffectsArtifacts(TypedDict, total=False):
    """Artifact hashes for effects entries.

    Keys are '<filename>.png' — variable set depending on the effects catalog.
    """


@dataclass(frozen=True, slots=True)
class EffectsEntry:
    """Visual effects derived from a wallpaper."""

    hash_algorithm: Literal["sha256"]
    kind: Literal["effects"]
    entry_hash: str  # SHA-256 hex of (wallpaper_hash || catalog_hash)
    source_wallpaper_hash: str  # reference to WallpaperEntry.content_hash
    input_catalog_hash: str  # canonicalized hash of effects catalog
    artifact_hashes: EffectsArtifacts
    generated_at: str  # ISO-8601 UTC timestamp


class IconsArtifacts(TypedDict, total=False):
    """Artifact hashes for icon entries.

    Keys are the published file names: ``<name>.svg`` (or
    ``<name>@<surface>.svg`` for a multi-surface group) plus the consumer
    manifest ``icons.json``.
    """


@dataclass(frozen=True, slots=True)
class IconsEntry:
    """Icon set derived from a palette via icon templates."""

    hash_algorithm: Literal["sha256"]
    kind: Literal["icons"]
    entry_hash: str  # SHA-256 hex of (palette_hash || templates_hash || mappings_hash)
    source_palette_hash: str  # reference to PaletteEntry.entry_hash
    input_templates_hash: str  # canonicalized hash of icon templates dir
    input_mappings_hash: str  # canonicalized hash of icon mappings
    artifact_hashes: IconsArtifacts
    generated_at: str  # ISO-8601 UTC timestamp


class SkinArtifacts(TypedDict, total=False):
    """Artifact hashes for skin entries.

    Keys are the published filenames — ``<configDir>.css`` files plus
    ``skin.json``.
    """


def skin_config_dirs(artifact_hashes: Mapping[str, str]) -> tuple[str, ...]:
    """Derive the skin target config dirs from a generation's artifacts.

    The expander renders one ``<configDir>.css`` per ``<configDir>.gtk.css.j2``
    template; ``skin.json`` is the shared token map, not a config-dir
    artifact. This is the single derivation rule — callers never keep a
    fixed app list. The result is sorted and de-duplicated so pointer order
    is deterministic.
    """
    dirs = {
        name[: -len(".css")]
        for name in artifact_hashes
        if name.endswith(".css") and len(name) > len(".css")
    }
    return tuple(sorted(dirs))


@dataclass(frozen=True, slots=True)
class SkinEntry:
    """Palette-independent skin expansion (FROZEN SKIN SPEC v1).

    A skin maps palette/ink roles, paint and rhythm into per-app CSS plus a
    resolved token map for ``skinValue`` consumers. It deliberately carries no
    structure or variant tokens.

    ``entry_hash`` is ``sha256("skin.v2\nrendererVersion=<n>\n" ‖
    templates_hash ‖ manifest_hash)``: wallpaper and palette changes never
    invalidate a skin, while a renderer/artifact-format bump does
    (``SKIN_RENDERER_VERSION``) without changing rendered bytes.
    """

    hash_algorithm: Literal["sha256"]
    kind: Literal["skin"]
    entry_hash: str
    name: str
    input_templates_hash: str
    input_manifest_hash: str
    artifact_hashes: SkinArtifacts
    generated_at: str


#: Default skin when ``desired.json`` carries no selection.
DEFAULT_SKIN: Final[str] = "glass"

#: Palette modes accepted by ``desired.json``. ``smart`` lets the producer
#: choose the final dark/light palette from the wallpaper.
DesiredMode = Literal["dark", "light", "smart"]

#: Default palette mode when ``desired.json`` carries no selection.
DEFAULT_DESIRED_MODE: Final[DesiredMode] = "smart"


@dataclass(frozen=True, slots=True)
class AppearanceArtifact:
    """One non-CSS appearance artifact (contracts v0.10.0).

    ``path`` is ``appearance/<consumer>.<format>``; CSS is deliberately not a
    format here because every CSS consumer belongs to ``config_dirs``. The
    format/extension pair is enforced at discovery, generated-manifest
    validation and generation-store verification.
    """

    consumer: str
    path: str
    format: Literal["rasi", "conf", "theme"]


@dataclass(frozen=True, slots=True)
class AppearanceEntry:
    """One immutable composed appearance generation (contracts v0.9.0/v0.10.0).

    ``appearance_hash`` is the cache directory name and the appearance.v3
    identity: ``f(palette_entry_hash, skin_entry_hash, mode, hostHash)``. The
    palette and skin caches stay independent inputs; this type never mutates
    either entry. ``config_dirs`` is derived from the skin's ``<configDir>.css``
    artifacts; ``artifacts`` is the separate non-CSS family. Neither is a fixed
    app list.
    """

    version: Literal[2]
    appearance_hash: str
    palette_hash: str
    skin_hash: str
    skin: str
    mode: Literal["dark", "light"]
    generation_hash: str
    token_ref: Literal["tokens.json"]
    config_dirs: tuple[str, ...]
    artifacts: tuple[AppearanceArtifact, ...] = ()
    #: Host participation is carried in memory for the generation manifest;
    #: appearance.json remains the frozen v2 artifact (no host field).
    host_hash: str | None = None
    host_values: tuple[tuple[str, int | float], ...] = ()


class SkinUnavailableError(RuntimeError):
    """A selected skin could not be resolved, parsed or expanded.

    Carries the traceability fields the CLI/log surfaces: the skin name, the
    reason, and the resolved asset paths (if any). The caller applies the
    fail-closed policy: keep the previous skin and never touch app CSS.
    """

    def __init__(
        self,
        message: str,
        *,
        name: str,
        reason: str,
        manifest_path: str = "",
        templates_dir: str = "",
        hint: str = "check the pinned assets skin tree; the previous skin is kept",
    ) -> None:
        super().__init__(message)
        self.name = name
        self.reason = reason
        self.manifest_path = manifest_path
        self.templates_dir = templates_dir
        self.hint = hint

    def to_details(self) -> dict[str, str]:
        """String-valued fields for structured logs/CLI error details."""
        return {
            "skin": self.name,
            "reason": self.reason,
            "manifest_path": self.manifest_path,
            "templates_dir": self.templates_dir,
            "hint": self.hint,
        }


@dataclass(frozen=True, slots=True)
class MonitorWallpaperConfig:
    """Per-monitor wallpaper backend selection and parameters."""

    backend: BackendType
    source_hash: str  # SHA-256 hex of the wallpaper content
    fit_mode: FitMode  # default: cover
    mpv_options: str | None  # mpv passthrough options string (only for mpvpaper)
    ipc_socket: str | None  # absolute path to mpv IPC socket (only for mpvpaper)
    bar_backdrop: Literal["light", "dark"] | None = None  # sampled appearance; None when unknown

    def __post_init__(self) -> None:
        if self.backend != BackendType.mpvpaper:
            if self.mpv_options is not None or self.ipc_socket is not None:
                raise ValueError("mpv_options and ipc_socket are only valid for mpvpaper backend")


# Default monitor name for Phase 2 (full monitor detection is Epic 2).
# Single source of truth for the seeder's and applier's default-monitor
# convention so they cannot drift (AD-18).
DEFAULT_MONITOR = "DP-1"


@dataclass(frozen=True, slots=True)
class DesktopState:
    """Projection of current derivation outputs — maps to current.json."""

    schema_version: Literal[2]
    wallpaper: WallpaperEntry
    monitors: dict[str, MonitorWallpaperConfig]  # keyed by monitor name (e.g., "DP-1")
    palette: PaletteEntry | None  # None only when never derived
    effects: EffectsEntry | None  # None only when never derived
    icons: IconsEntry | None  # None only when never derived
    applied_at: str  # ISO-8601 UTC timestamp
    skin: SkinEntry | None = None  # None until a skin is derived; v1 default glass


class SeedLockedError(RuntimeError):
    """Raised when another process already holds the seed mutex (AD-11)."""


class PaletteUnavailableError(RuntimeError):
    """The required palette could not be produced (BUG-001).

    The palette is a required composition artifact: a ``wallpaper set``
    must abort BEFORE the visible swap, and reconcile must refuse a
    legacy null-palette state rather than unlinking consumers. The error
    carries the traceability fields the CLI renders and the failure log
    records: the wallpaper identity, the stage, the tool, and the tool's
    return code + stderr tail.
    """

    def __init__(
        self,
        message: str,
        *,
        wallpaper_path: str,
        wallpaper_hash: str,
        stage: str = "palette",
        tool: str = "tpr",
        returncode: int | None = None,
        stdout: str = "",
        stderr: str = "",
        elapsed_seconds: float | None = None,
        timed_out: bool = False,
        termination: str | None = None,
        missing_artifacts: tuple[str, ...] = (),
        hint: str = "re-set the wallpaper / check tpr",
    ) -> None:
        super().__init__(message)
        self.wallpaper_path = wallpaper_path
        self.wallpaper_hash = wallpaper_hash
        self.stage = stage
        self.tool = tool
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.elapsed_seconds = elapsed_seconds
        self.timed_out = timed_out
        self.termination = termination
        self.missing_artifacts = missing_artifacts
        self.hint = hint

    def to_details(self) -> dict[str, str]:
        """String-valued fields for ``ErrorView.details`` (plain/json output)."""
        return {
            "wallpaper_path": self.wallpaper_path,
            "wallpaper_hash": self.wallpaper_hash,
            "stage": self.stage,
            "tool": self.tool,
            "returncode": "" if self.returncode is None else str(self.returncode),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "elapsed_seconds": (
                "" if self.elapsed_seconds is None else f"{self.elapsed_seconds:.3f}"
            ),
            "timed_out": "true" if self.timed_out else "false",
            "termination": self.termination or "",
            "missing_artifacts": ",".join(self.missing_artifacts),
            "hint": self.hint,
        }


class CorruptCacheError(RuntimeError):
    """Raised when a cache entry's bytes do not match its recorded digests (AD-26).

    Raised at populate time by ``adapters/cache.py::verify_staging`` (before
    the staging rename — the corrupt entry never becomes visible) and consumed
    by ``DoctorUseCase`` repair (Story 2.2: quarantine + repopulate). Lives in
    the domain so ``application/`` can catch it without importing
    ``adapters/`` (inward dependencies only).
    """


@dataclass(frozen=True, slots=True)
class EntryHealth:
    """Read-side health verdict for one cache entry (Story 3.1, FR-5).

    Shared domain value type: ``adapters/cache.py::verify_entry`` produces it
    and ``application/verify_cache.py`` consumes it, so neither has to import
    the other (inward dependencies only).
    """

    status: Literal["ok", "corrupt", "missing"]
    detail: str
    annotated: bool = False


@dataclass(frozen=True, slots=True)
class CacheEntryRef:
    """One cache entry + its recency timestamp (Story 3.2 prune).

    Shared domain value type: ``adapters/prune_source.py`` produces it and
    ``application/prune.py`` consumes it. ``timestamp`` is the entry's
    ``generated_at``/``imported_at`` (ISO-8601), or ``None`` when the meta is
    missing/corrupt/undated — an undated entry is PROTECTED by prune (never
    delete what cannot be classified).
    """

    entry_hash: str
    timestamp: str | None


@dataclass(frozen=True, slots=True)
class DesiredState:
    """Declared intent for Phase 4 declarative convergence (Story 4.2).

    Pure value type: the wallpaper the desktop should show, the keep policy
    the planner must obey, explicitly pinned entry hashes, and the selected
    palette mode. Carries no file-format version (validated at load, not
    carried) and performs no I/O. ``mode=smart`` asks the producer to choose
    the final dark/light palette from the wallpaper.
    """

    wallpaper: str
    keep: int
    pinned: tuple[str, ...]
    skin: str = DEFAULT_SKIN
    mode: DesiredMode = DEFAULT_DESIRED_MODE


@dataclass(frozen=True, slots=True)
class ActualState:
    """Observed reality for Phase 4 declarative convergence (Story 4.3).

    Dumb carrier: sorting/canonicalization is the builder's job
    (``application/actual_state.py``), not the model's. ``current_wallpaper``
    is ``None`` on a fresh machine (never derived). ``prunable_hashes``
    mirrors ``PrunePlan.removals`` shape. Nothing consumes this yet — the
    diff engine (Epic 3) will.
    """

    current_wallpaper: str | None
    monitors: tuple[str, ...]
    prunable_hashes: dict[str, tuple[str, ...]]
    pinned_hashes: tuple[str, ...]
    undated_hashes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ChangeSet:
    """Gap between declared intent and observed reality (Story 4.4).

    Dumb carrier: comparison/canonicalization is the diff's job
    (``application/diff.py``), not the model's. ``wallpaper_target`` is the
    desired path or ``None`` when converged; ``keep_target`` is the desired
    keep or ``None`` when unchanged. ``pins_absent`` is informational —
    seed-pin protection lives with the planner/policy (AD-30), never here.
    Nothing consumes this yet — the planner (p4-3-2) will.
    """

    wallpaper_target: str | None
    pins_to_add: tuple[str, ...]
    pins_absent: tuple[str, ...]
    keep_target: int | None

    @property
    def is_empty(self) -> bool:
        """Actionable-convergence signal: nothing the planner would act on.

        ``pins_absent`` is deliberately excluded — seed-pins stay protected
        per the AD-30 floor, so an extra pin is informational residue, not
        an actionable gap (owner decision, p4-3-1 Gate 2). The planner must
        still render ``pins_absent`` in ``--plan`` output.
        """
        return self.wallpaper_target is None and not self.pins_to_add and self.keep_target is None


class HistoryLockError(RuntimeError):
    """Raised when the history lock cannot be acquired or used (AD-31)."""


class MissingDerivationInputError(RuntimeError):
    """A derivation input was not found in the install spine (R-3, AD-43).

    Raised instead of silently reading a repo checkout: in production the
    runtime resolves inputs from the provisioned spine only, and a missing
    input is a provisioning defect that must fail loud.
    """


class BusNameError(RuntimeError):
    """Base for session-bus name ownership failures (Phase 5, AD-33)."""


class BusUnavailableError(BusNameError):
    """The session bus (or its D-Bus client) is unavailable at startup."""


class BusNameContentionError(BusNameError):
    """Another owner holds the well-known name (RequestName DO_NOT_QUEUE lost)."""


class HubError(RuntimeError):
    """Base for hub job-registry failures (Phase 5, AD-34).

    The six typed errors mirror ``contracts/event-contract.json`` `errors`
    exactly; P5-1-2b maps them to D-Bus error names on the wire.
    """


# NOTE on naming: the six classes below intentionally do NOT end with
# `Error` — they mirror the contract JSON `errors` list verbatim so the 2b
# wire mapping is a pure rename. Each carries a targeted noqa marker below.


class UnknownJob(HubError):  # noqa: N818
    """No job with this id is known to the hub (never seen or registry reset)."""

    def __init__(self, job_id: object) -> None:
        super().__init__(f"unknown job: {job_id!r}")
        self.job_id = job_id


class JobEnded(HubError):  # noqa: N818
    """The job ended (or its lease expired) — use-after-end is a loud error."""

    def __init__(self, job_id: object) -> None:
        super().__init__(f"job has ended: {job_id!r}")
        self.job_id = job_id


class UnknownTopic(HubError):  # noqa: N818
    """Emit-side (P5-1-2b): the topic is not in the contract topics table."""

    def __init__(self, topic: object) -> None:
        super().__init__(f"unknown topic: {topic!r}")
        self.topic = topic


class PayloadTooLarge(HubError):  # noqa: N818
    """Emit-side (P5-1-2b): the payload exceeds the structural caps."""

    def __init__(self, topic: object, size: int = -1, detail: str = "") -> None:
        message = f"payload for topic {topic!r} rejected"
        if size >= 0:
            message += f" ({size} bytes)"
        if detail:
            message += f": {detail}"
        super().__init__(message)
        self.topic = topic
        self.size = size
        self.detail = detail


class RateLimited(HubError):  # noqa: N818
    """Emit-side (P5-1-2b): the producer exceeded its publish rate."""

    def __init__(self, topic: object) -> None:
        super().__init__(f"publish rate exceeded for topic {topic!r}")
        self.topic = topic


class NotControllable(HubError):  # noqa: N818
    """The action is not in the job kind's control allowlist (H1)."""

    def __init__(self, job_id: object, action: object) -> None:
        super().__init__(f"job {job_id!r} is not controllable via {action!r}")
        self.job_id = job_id
        self.action = action
