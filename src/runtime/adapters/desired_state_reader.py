"""Desired-state file reader (Phase 4, Story 4.2; relocated in Phase 5).

Reads ``$XDG_CONFIG_HOME/dotfiles/desired.json`` — the declared intent the
diff engine converges toward. The intent document moved OUT of ``state_root``
(Phase 5, AD-36/AD-39) so it can be watched without the runtime writing into
its own watched root. All filesystem I/O for desired state lives here (AD-25);
the model itself is pure (``domain.models.DesiredState``).

v1 schema contract (validated strictly — fail loud on typos, matching repo
philosophy)::

    {"version": 1, "wallpaper": "<path>", "keep": 5, "pinned": ["<64hex>", ...],
     "skin": "glass", "mode": "smart"}

- Absent file → ``None`` ("no declared intent"; plain ``reconcile`` keeps
  today's imperative behavior). Never creates the file — readers don't
  provision.
- Symlinked file → ``ValueError`` (refuse to follow: a redirectable intent
  file is a spoofing vector; mirrors the history/meta symlink policy).
- Unparseable / non-object / wrong ``version`` / empty ``wallpaper`` /
  negative or non-int ``keep`` / non-list ``pinned`` / non-64-hex pin /
  unknown key → ``ValueError`` naming the file and the offending field.
- ``skin`` is optional and defaults to ``glass``; when present it must be a
  safe lowercase name (``[a-z0-9][a-z0-9_-]*``).
- ``mode`` is optional and defaults to ``smart``; when present it must be
  exactly ``dark``, ``light`` or ``smart`` (the producer projects the final
  dark/light palette for ``smart``).
"""

from __future__ import annotations

import errno
import json
import os
import re
from pathlib import Path

from runtime.domain.models import DEFAULT_DESIRED_MODE, DEFAULT_SKIN, DesiredState

DESIRED_FILENAME = "desired.json"
#: Config-home-relative directory holding the relocated intent document.
DESIRED_RELATIVE_DIR = "dotfiles"
DESIRED_VERSION = 1
#: Accepted ``mode`` values; absent means ``DEFAULT_DESIRED_MODE``.
DESIRED_MODES = ("dark", "light", "smart")

_HEX_DIGITS = frozenset("0123456789abcdef")
_SKIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def resolve_desired_path(config_home: Path) -> Path:
    """Return the relocated intent path: ``<config_home>/dotfiles/desired.json``."""
    return config_home / DESIRED_RELATIVE_DIR / DESIRED_FILENAME


def _is_lower_hex64(value: str) -> bool:
    """Strict 64-char lowercase hex (canonical entry-hash form, no case fold)."""
    return len(value) == 64 and all(c in _HEX_DIGITS for c in value)


def read_desired_state(intent_path: Path) -> DesiredState | None:
    """Load and validate the intent document at ``intent_path``.

    Returns ``None`` when the file is absent. Raises ``ValueError`` (naming
    file + field) on any schema violation. Never writes.
    """
    desired_path = intent_path
    if desired_path.is_symlink():
        raise ValueError(f"desired state is a symlink (refusing to follow): {desired_path}")
    try:
        fd = os.open(desired_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP or desired_path.is_symlink():
            raise ValueError(
                f"desired state is a symlink (refusing to follow): {desired_path}"
            ) from exc
        raise ValueError(f"cannot read desired state {desired_path}: {exc}") from exc
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            raw = f.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read desired state {desired_path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"desired state is not valid JSON: {desired_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"desired state must be a JSON object: {desired_path}")
    unknown = set(data) - {"version", "wallpaper", "keep", "pinned", "skin", "mode"}
    if unknown:
        raise ValueError(f"desired state has unknown keys {sorted(unknown)}: {desired_path}")
    version = data.get("version", "<absent>")
    if type(version) is not int or version != DESIRED_VERSION:
        raise ValueError(
            f"desired state version must be {DESIRED_VERSION}, got {version!r}: {desired_path}"
        )
    wallpaper = data.get("wallpaper")
    if not isinstance(wallpaper, str) or not wallpaper:
        raise ValueError(f"desired state 'wallpaper' must be a non-empty string: {desired_path}")
    keep = data.get("keep")
    if isinstance(keep, bool) or not isinstance(keep, int) or keep < 0:
        raise ValueError(
            f"desired state 'keep' must be an integer >= 0, got {keep!r}: {desired_path}"
        )
    pinned = data.get("pinned")
    if not isinstance(pinned, list):
        raise ValueError(f"desired state 'pinned' must be a list of 64-char hashes: {desired_path}")
    for entry_hash in pinned:
        if not isinstance(entry_hash, str) or not _is_lower_hex64(entry_hash):
            raise ValueError(
                f"desired state pinned entry must be 64-char lowercase hex, "
                f"got {entry_hash!r}: {desired_path}"
            )
    skin = data.get("skin", DEFAULT_SKIN)
    if not isinstance(skin, str) or not _SKIN_NAME_RE.match(skin):
        raise ValueError(
            f"desired state 'skin' must be a safe lowercase name "
            f"([a-z0-9][a-z0-9_-]*), got {skin!r}: {desired_path}"
        )
    mode = data.get("mode", DEFAULT_DESIRED_MODE)
    if not isinstance(mode, str) or mode not in DESIRED_MODES:
        accepted = "|".join(DESIRED_MODES)
        raise ValueError(
            f"desired state 'mode' must be one of {accepted}, got {mode!r}: {desired_path}"
        )
    return DesiredState(
        wallpaper=wallpaper,
        keep=keep,
        pinned=tuple(pinned),
        skin=skin,
        mode=mode,
    )


def update_desired_wallpaper(intent_path: Path, wallpaper: str) -> bool:
    """Persist an explicit ``wallpaper set`` into the declared intent file.

    The selector/CLI applies a wallpaper imperatively. Without updating
    ``desired.json`` the next reactive converge (for example an icon save)
    would re-apply the old intent and silently flip the wallpaper back.

    Returns ``True`` when the file was rewritten, ``False`` when there is no
    desired document or it already names this wallpaper. Refuses symlinks and
    malformed documents like :func:`read_desired_state`.
    """
    if not str(wallpaper).strip():
        raise ValueError("desired state 'wallpaper' must be a non-empty string")
    if intent_path.is_symlink():
        raise ValueError(f"desired state is a symlink (refusing to follow): {intent_path}")
    try:
        fd = os.open(intent_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(
                f"desired state is a symlink (refusing to follow): {intent_path}"
            ) from exc
        raise ValueError(f"cannot read desired state {intent_path}: {exc}") from exc
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            raw = f.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read desired state {intent_path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"desired state is not valid JSON: {intent_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"desired state must be a JSON object: {intent_path}")
    if data.get("wallpaper") == wallpaper:
        return False
    data["wallpaper"] = wallpaper
    # Validate the complete document before replacing anything.
    tmp = intent_path.with_name(f".{intent_path.name}.tmp-{os.getpid()}")
    try:
        tmp_fd = os.open(
            tmp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(data, indent=2) + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, intent_path)
        except Exception:
            try:
                tmp.unlink()
            except OSError:
                pass
            raise
    except OSError as exc:
        raise ValueError(f"cannot write desired state {intent_path}: {exc}") from exc
    return True
