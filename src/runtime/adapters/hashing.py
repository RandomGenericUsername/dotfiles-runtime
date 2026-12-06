"""Canonical hashing helpers for layered content-addressed cache.

Implements shared-data-contract Derivation-input hashing:

- wallpaper = sha256(file_bytes) chunked
- palette   = sha256(wallpaper_hash || template_set_hash [|| producer_seed])
- effects   = sha256(wallpaper_hash || catalog_hash)
- icons     = sha256(palette_hash || templates_hash || mappings_hash)

template_set_hash / templates_hash = canonical_hash_dir(sorted relpath:sha)
catalog_hash = hash_file (single file).
mappings_hash = icon_mappings_hash: a mappings dir via canonical_hash_dir, or
                the mapping file combined with its sibling defaults.yaml
                (``sha256("icons.mappings.v1\\n" + mapping_hash + "\\x00" +
                defaults_hash)``) so a vocabulary-defaults edit invalidates the
                icons entry too.

Determinism contract (FR-8, Story 1.4):
  The palette producer must be deterministic: the same wallpaper + template set
  + engine/version yields the same artifacts. The cache key is the producer's
  content-addressed entry hash (``sha256`` over the wallpaper, template-set
  hash and producer fingerprint), so a divergent run is a new entry rather
  than a poisoned hit.

Cache entry contract (Task 4):
  Entry dir = ``cache/<layer>/<hash>/`` where <hash> is the per-layer
  entry_hash (lowercase hex). Future ``meta.json`` MUST contain
  ``hash_algorithm == HASH_ALGORITHM == "sha256"`` plus per-layer input
  hashes and artifact_hashes per shared-data-contract schemas.

``NondeterministicProducerError`` linkage: later cache consumers should raise
``NondeterministicProducerError(AssertionError)`` with
``"cache key must include pinned seed"`` if divergence is observed.

D2 decision 2026-08-28: join changed from ``"\\n".join(f"{rel}:{hex}")``
to ``"\\x00".join(f"{rel}\\x00{hex}")`` to avoid ``:``/``\\n`` injection.
Spec divergence noted; spec update required.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Final, Literal

HASH_ALGORITHM: Final[Literal["sha256"]] = "sha256"

#: Renderer/artifact-format version folded into skin entry identity.
#:
#: Authored inputs (templates + manifest) do not change when the runtime
#: renderer changes, so without this constant a renderer-only fix is a cache
#: hit on the old artifacts. Bumping the version changes the skin entry hash
#: and, through ``skinHash``, the appearance and generation hashes; it never
#: changes rendered bytes for unchanged inputs. ``2`` is the first versioned
#: identity and covers the v1.5.1 conf px→pt renderer.
SKIN_RENDERER_VERSION: Final[int] = 2

# Build noise that must not pollute canonical_hash_dir. All real
# derivation inputs are *.j2 / *.yaml / *.svg / generic files; these
# patterns are explicitly not derivation inputs.
# Spec allowlist: __pycache__, *.pyc, *.pyo, .git, *.swp, *~
# D3: _IGNORED_EXACT removed (.gitignore now counted per spec).
_IGNORED_NAMES = frozenset({"__pycache__", ".git"})
_IGNORED_SUFFIXES = frozenset({".pyc", ".pyo"})


def _is_ignored(path: Path) -> bool:
    """Return True for build noise that should not affect the hash."""
    if path.name in _IGNORED_NAMES:
        return True
    for part in path.parts:
        if part in _IGNORED_NAMES:
            return True
    if path.suffix in _IGNORED_SUFFIXES:
        return True
    if path.name.endswith("~") or path.name.endswith(".swp"):
        return True
    return False


def _is_hex64(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value.lower())


def _hash_file_chunked(path: Path) -> str:
    """Chunked SHA-256 of *path* (binary, 64 KiB)."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def hash_file_bytes(data: bytes) -> str:
    """SHA-256 hex (lowercase) of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def appearance_hash(
    *,
    palette_hash: str | None,
    effects_hash: str | None,
    icons_hash: str | None,
    icon_templates_hash: str | None,
    icon_mappings_hash: str | None,
    skins_hash: str | None = None,
) -> str:
    """Stable hash of the applied appearance (AD-29).

    Inputs are palette + effects + icons + skin entry hashes plus the
    icon-manifest inputs (templates + mappings). The serialization is canonical
    JSON so the same appearance always yields the same hash; ``None`` layers
    are explicit nulls so a degraded layer cannot collide with a populated one.
    """
    payload = json.dumps(
        {
            "palette": palette_hash,
            "effects": effects_hash,
            "icons": icons_hash,
            "iconTemplates": icon_templates_hash,
            "iconMappings": icon_mappings_hash,
            "skins": skins_hash,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def appearance_generation_hash(
    palette_hash: str,
    skin_hash: str,
    mode: str,
    *,
    host_hash: str | None = None,
) -> str:
    """Canonical v3 appearance hash: ``f(palette, skin, mode, hostHash)``.

    Canonical form from the frozen ``contracts`` v0.9.0 appearance contract::

        sha256("appearance.v3\\n" + paletteHash + "\\n" + skinHash + "\\n" + mode
               + "\\n" + (hostHash or "-"))

    Mode is part of the identity on purpose (RFC risk R-2): a mode flip must
    produce a new generation even when the palette and skin entry hashes are
    unchanged. ``hostHash`` is present only when a delegated host value actually
    participated; otherwise the literal ``-`` placeholder is used. Effects and
    icons are content layers, not appearance layers, so they are deliberately
    absent (RFC R-5).
    """
    _validate_hex64("palette_hash", palette_hash)
    _validate_hex64("skin_hash", skin_hash)
    if mode not in ("dark", "light"):
        raise ValueError(f"mode must be 'dark' or 'light', got {mode!r}")
    if host_hash is not None:
        _validate_hex64("host_hash", host_hash)
    material = f"appearance.v3\n{palette_hash}\n{skin_hash}\n{mode}\n{host_hash or '-'}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def hash_file(path: Path) -> str:
    """SHA-256 hex (lowercase) of a single file, chunked.

    Reads ``path`` in 64 KiB chunks so 30-100 MB wallpapers do not OOM.
    Raises ``FileNotFoundError`` if missing, ``IsADirectoryError`` if a
    directory, and ``OSError`` if unreadable.
    Binary only — no text mode / newline translation.

    Separated from ``canonical_hash_dir`` per-file sentinel: single-file
    hashing must raise, directory hashing must sentinel per file.
    """
    if not path.exists():
        raise FileNotFoundError(path)
    if not path.is_file():
        # Explicit guard so callers get documented exception, not bare open error.
        raise IsADirectoryError(path)
    return _hash_file_chunked(path)


def canonical_hash_file(path: Path) -> str:
    """Alias to :func:`hash_file` for single-file catalogs/mappings."""
    return hash_file(path)


def icon_mappings_hash(mappings: Path) -> str:
    """Hash the icon-mappings derivation input, vocabulary defaults included.

    The icon corpus is a mapping FILE plus a sibling vocabulary
    ``defaults.yaml``. The defaults are a render input (they supply tokens a
    group/variant does not pin), so they are part of the icons cache key:

    - a directory hashes with :func:`canonical_hash_dir`, which already covers
      every file inside it (``icons.yaml`` and ``defaults.yaml`` alike);
    - a mapping file hashes with :func:`hash_file` and, when the sibling
      ``defaults.yaml`` exists, both digests are combined as
      ``sha256("icons.mappings.v1\\n" + mapping_hash + "\\x00" + defaults_hash)``.

    A mapping file with no sibling ``defaults.yaml`` keeps the legacy
    ``hash_file`` value, so a pre-defaults corpus is not needlessly re-rendered
    by this runtime release. Raises the same file-system errors as
    :func:`hash_file`/:func:`canonical_hash_dir` for an unusable path.
    """
    if mappings.is_dir():
        return canonical_hash_dir(mappings)
    if not mappings.is_file():
        raise FileNotFoundError(mappings)
    mapping_hash = hash_file(mappings)
    defaults = mappings.parent / "defaults.yaml"
    if not defaults.is_file():
        return mapping_hash
    defaults_hash = hash_file(defaults)
    material = f"icons.mappings.v1\n{mapping_hash}\x00{defaults_hash}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def canonical_hash_dir(root: Path) -> str:
    """Canonical hash of a directory per shared-data-contract.

    Canonicalization: sorted list of ``(relpath_posix, sha256(file))``
    joined as ``"\\x00".join(f"{rel}\\x00{hex}")`` then ``sha256(joined)``.
    D2 (2026-08-28): changed from ``"\\n".join(f"{rel}:{hex}")`` to
    ``\\x00``-separated to avoid ``:``/``\\n`` injection; spec update pending.

    Properties:
    - Absolute ``root`` path does not affect hash (only relpaths).
    - ``rglob`` walk order does not affect hash (sorted).
    - Empty dir → ``sha256(b"")`` = ``e3b0c...b855`` (caller should
      treat empty templates dir as config error, not cacheable).
    - Missing ``root`` → ``FileNotFoundError``.
    - Non-dir ``root`` → ``NotADirectoryError``.
    - Per-file ``OSError`` → sentinel ``f"{rel}:unreadable"`` entry,
      still returns a hex hash (does not raise).
    - Symlinks: file symlinks are followed only if target is inside
      ``root`` (``resolve().is_relative_to(root.resolve())``); external
      targets become ``:unreadable`` sentinel. Dir symlinks are not
      recursed (``rglob(follow_symlinks=False)``); broken symlinks become
      ``:unreadable`` sentinel.
    - Build noise (``__pycache__``, ``*.pyc``, ``.git``, ``*.swp``, ``*~``)
      is filtered — dirty checkout does not change hash.
    - Binary chunked reads only; no ``read_text()`` normalization.
    """
    if not root.exists():
        raise FileNotFoundError(root)
    if not root.is_dir():
        raise NotADirectoryError(root)

    entries: list[tuple[str, str]] = []
    root_resolved = root.resolve()

    try:
        # Use try around the generator itself to catch PermissionError on traversal.
        iterator = root.rglob("*")
        for p in iterator:  # noqa: B007
            # Symlink handling first
            if p.is_symlink():
                if not p.exists():
                    # Broken symlink
                    try:
                        rel = p.relative_to(root).as_posix()
                    except ValueError as exc:
                        raise RuntimeError(
                            f"rglob yielded non-descendant {p} for root {root}"
                        ) from exc
                    if _is_ignored(p):
                        continue
                    entries.append((rel, f"{rel}:unreadable"))
                    continue
                # Valid symlink — follow only if file and inside root
                if p.is_file():
                    try:
                        target_resolved = p.resolve()
                        if not target_resolved.is_relative_to(root_resolved):
                            # External target — do not leak outside content; sentinel.
                            rel = p.relative_to(root).as_posix()
                            entries.append((rel, f"{rel}:unreadable"))
                            continue
                    except OSError, ValueError:
                        # Resolve failed — treat as unreadable.
                        try:
                            rel = p.relative_to(root).as_posix()
                        except ValueError as exc:
                            raise RuntimeError(
                                f"rglob yielded non-descendant {p} for root {root}"
                            ) from exc
                        entries.append((rel, f"{rel}:unreadable"))
                        continue
                    # Inside-root file symlink: fall through to hashing
                else:
                    # Dir symlink or other — do not recurse (rglob with
                    # follow_symlinks=False already does not recurse; skip entry)
                    continue

            if not p.is_file():
                continue
            if _is_ignored(p):
                continue

            try:
                rel = p.relative_to(root).as_posix()
            except ValueError as exc:
                raise RuntimeError(f"rglob yielded non-descendant {p} for root {root}") from exc

            try:
                file_hash = _hash_file_chunked(p)
                entries.append((rel, file_hash))
            except OSError:
                entries.append((rel, f"{rel}:unreadable"))
    except OSError as exc:
        # Traversal itself failed (e.g., unreadable subdir). Per AC-2 sentinel
        # contract, do not crash — record as unreadable and continue to hash.
        # Use root-relative sentinel if possible.
        try:
            rel = Path(
                str(exc.filename) if getattr(exc, "filename", None) else "traversal"
            ).as_posix()
        except Exception:
            rel = "traversal"
        # Avoid duplicate sentinel for same rel; just ensure entries captures failure.
        entries.append((rel, f"{rel}:unreadable"))

    if not entries:
        return hashlib.sha256(b"").hexdigest()

    entries.sort(key=lambda x: x[0])
    joined = "\x00".join(f"{rel}\x00{hx}" for rel, hx in entries)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def _validate_hex64(name: str, value: str) -> None:
    if not _is_hex64(value):
        raise ValueError(f"{name} must be 64-char lowercase hex sha256, got {value!r}")


def palette_entry_hash(wallpaper_hash: str, template_set_hash: str, seed: str | None = None) -> str:
    """Entry hash for ``cache/palettes/<ph>/``.

    ``sha256(wallpaper_hash || template_set_hash [|| seed])`` as UTF-8 of the
    concatenated 64-char hex strings. Fixed-length hex → no separator
    needed; if inputs ever become variable-length, add ``\\x00``.
    The producer-aware caller passes the fingerprint from
    :func:`palette_producer_seed` as ``seed``.

    ``wallpaper_hash`` and ``template_set_hash`` are each expected to be
    64-char lowercase hex.
    """

    _validate_hex64("wallpaper_hash", wallpaper_hash)
    _validate_hex64("template_set_hash", template_set_hash)
    base = f"{wallpaper_hash}{template_set_hash}"
    if seed is not None:
        base += seed
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


#: Palette modes the producer may receive; ``smart`` lets it choose the final
#: dark/light palette from the wallpaper.
PALETTE_MODES: Final[tuple[str, ...]] = ("dark", "light", "smart")


def _validate_palette_mode(mode: str) -> None:
    if mode not in PALETTE_MODES:
        accepted = "|".join(PALETTE_MODES)
        raise ValueError(f"palette mode must be one of {accepted}, got {mode!r}")


def palette_format_set_hash(formats: Iterable[str]) -> str:
    """Canonical, order-insensitive digest of a requested format set.

    ``sha256("\\x00".join(sorted(set(formats))))`` over the UTF-8 names. Sorting
    and de-duplicating make the identity a set, not an argv sequence: adding,
    removing or reordering ``--format`` flags changes the digest only when the
    set itself changes. An empty set is rejected — a producer asked for no
    formats cannot own a cache entry.
    """
    normalized = sorted({str(fmt) for fmt in formats})
    if not normalized:
        raise ValueError("palette format set must not be empty")
    if any(not fmt for fmt in normalized):
        raise ValueError("palette format names must be non-empty")
    return hashlib.sha256("\x00".join(normalized).encode("utf-8")).hexdigest()


def palette_producer_seed(
    producer_name: str,
    template_set_hash: str,
    *,
    engine: str | None = None,
    version: str | None = None,
    mode: str | None = None,
    formats: Iterable[str] | None = None,
) -> str | None:
    """Seed that folds a palette producer's identity into the entry key.

    ``tpr`` adds a 64-char hex fingerprint over its engine, version, template
    set, requested mode and requested format set:

    ``sha256("tpr:" + engine + ":" + version + ":" + template_set_hash
             [":" + mode] [":formats:" + format_set_hash])``

    Mode is part of the identity so ``dark``/``light``/``smart`` can never
    collide on one palette entry. ``formats`` is a canonical set digest (see
    :func:`palette_format_set_hash`), so a producer that starts requesting a
    new artifact — e.g. runtime v1.6.1 adding ``nvim.lua`` — is automatically a
    cache miss instead of reusing an entry with the old artifact set.

    Callers that omit ``mode``/``formats`` keep the legacy pre-mode/pre-format
    formula. Every runtime path passes both explicitly. Single source for the
    seed formula (``TprAdapter`` and any caller that recomputes the key).
    Unknown producers fail loud rather than silently reusing another producer's
    key.
    """
    if producer_name == "tpr":
        _validate_hex64("template_set_hash", template_set_hash)
        if not engine:
            raise ValueError("tpr producer seed requires a non-empty engine")
        if not version:
            raise ValueError("tpr producer seed requires a non-empty version")
        material = f"tpr:{engine}:{version}:{template_set_hash}"
        if mode is not None:
            _validate_palette_mode(mode)
            material = f"{material}:{mode}"
        if formats is not None:
            material = f"{material}:formats:{palette_format_set_hash(formats)}"
        return hashlib.sha256(material.encode("utf-8")).hexdigest()
    raise ValueError(f"unknown palette producer: {producer_name!r}")


def palette_entry_hash_for_producer(
    producer_name: str,
    wallpaper_hash: str,
    template_set_hash: str,
    *,
    engine: str | None = None,
    version: str | None = None,
    mode: str | None = None,
    formats: Iterable[str] | None = None,
) -> str:
    """Producer-aware palette entry hash.

    Thin wrapper over :func:`palette_producer_seed` + :func:`palette_entry_hash`
    so adapters never re-implement the fingerprint formula.
    """
    seed = palette_producer_seed(
        producer_name,
        template_set_hash,
        engine=engine,
        version=version,
        mode=mode,
        formats=formats,
    )
    return palette_entry_hash(wallpaper_hash, template_set_hash, seed=seed)


def effects_entry_hash(wallpaper_hash: str, catalog_hash: str, seed: str | None = None) -> str:
    """Entry hash for ``cache/effects/<eh>/``.

    ``sha256(wallpaper_hash || catalog_hash [|| seed])``.
    """

    _validate_hex64("wallpaper_hash", wallpaper_hash)
    _validate_hex64("catalog_hash", catalog_hash)
    base = f"{wallpaper_hash}{catalog_hash}"
    if seed is not None:
        base += seed
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


def icons_entry_hash(
    palette_hash: str, templates_hash: str, mappings_hash: str, seed: str | None = None
) -> str:
    """Entry hash for ``cache/icons/<ih>/``.

    ``sha256(palette_hash || templates_hash || mappings_hash [|| seed])``.
    """

    _validate_hex64("palette_hash", palette_hash)
    _validate_hex64("templates_hash", templates_hash)
    _validate_hex64("mappings_hash", mappings_hash)
    base = f"{palette_hash}{templates_hash}{mappings_hash}"
    if seed is not None:
        base += seed
    return hashlib.sha256(base.encode("utf-8")).hexdigest()


def skin_entry_hash(
    templates_hash: str,
    manifest_hash: str,
    *,
    renderer_version: int | None = None,
) -> str:
    """Entry hash for ``cache/skins/<sh>/`` (FROZEN SKIN SPEC v1).

    ``sha256("skin.v2\\nrendererVersion=<n>\\n" + templates_hash + "\\n" +
    manifest_hash)``. Wallpaper and palette hashes are deliberately absent: a
    skin expansion is palette-independent and must stay a cache hit across
    wallpaper changes.

    ``renderer_version`` defaults to :data:`SKIN_RENDERER_VERSION`. The
    version is identity-only: it invalidates cached skin/appearance/generation
    artifacts when renderer behavior changes, while rendered CSS bytes for the
    same authored inputs stay identical. Callers may pass an explicit version
    only for tests/migration identity checks.
    """

    _validate_hex64("templates_hash", templates_hash)
    _validate_hex64("manifest_hash", manifest_hash)
    version = SKIN_RENDERER_VERSION if renderer_version is None else renderer_version
    if type(version) is not int or version < 1:
        raise ValueError(f"renderer_version must be a positive int, got {version!r}")
    material = (
        f"skin.v2\nrendererVersion={version}\n{templates_hash}\n{manifest_hash}"
    )
    return hashlib.sha256(material.encode()).hexdigest()
