"""Icons cache-entry currency against a ``schema_major 2`` corpus (REQ-149).

The icons entry key folds palette + templates + mappings. It does NOT fold the
renderer's output shape, so an entry rendered before per-surface rendering sits
at the SAME key as the current corpus and would be served as a hit — bare
stems, no manifest, and a surface-aware consumer that resolves nothing. The
pipeline evicts such an entry instead (the palette layer's "incomplete entry"
migration rule, applied to the manifest).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from runtime.adapters.hashing import canonical_hash_dir, hash_file, icons_entry_hash
from runtime.adapters.seeder import CacheSeeder
from runtime.application.derive import DerivationPipeline
from runtime.domain.icon_corpus import manifest_bytes

TEMPLATES_HASH = "t" * 64
MAPPINGS_HASH = "m" * 64
PALETTE_HASH = "ab" * 32

V2_MAPPING = """
bluetooth:
  surface: wallpaper
  serves:
    - wallpaper
    - dark-glass
  color_mappings:
    COLOR_FOREGROUND: on_backdrop
  variants:
    - name: bluetooth-on
      template: bluetooth.svg
      output: bluetooth-on.svg
"""

V1_MAPPING = """
bluetooth:
  color_mappings:
    COLOR_FOREGROUND: on_backdrop
  variants:
    - name: bluetooth-on
      template: bluetooth.svg
      output: bluetooth-on.svg
"""


class _RecordingItr:
    def __init__(self) -> None:
        self.calls = 0

    def render(
        self,
        palette_hash: str,
        templates_dir: Path,
        mappings_path: Path,
        output_dir: Path,
    ) -> Any:
        from runtime.domain.models import IconsArtifacts, IconsEntry

        self.calls += 1
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "bluetooth-on@wallpaper.svg").write_text("<svg/>", encoding="utf-8")
        (output_dir / "icons.json").write_bytes(b'{"schemaVersion": 2}\n')
        return IconsEntry(
            hash_algorithm="sha256",
            kind="icons",
            entry_hash=output_dir.name,
            source_palette_hash=palette_hash,
            input_templates_hash=TEMPLATES_HASH,
            input_mappings_hash=MAPPINGS_HASH,
            artifact_hashes=IconsArtifacts(
                **{
                    "bluetooth-on@wallpaper.svg": hash_file(
                        output_dir / "bluetooth-on@wallpaper.svg"
                    ),
                    "icons.json": hash_file(output_dir / "icons.json"),
                }
            ),
            generated_at="2026-11-29T00:00:00Z",
        )


def _spine(tmp_path: Path, mapping: str) -> tuple[Path, Path]:
    spine = tmp_path / "spine"
    templates = spine / "icon-templates"
    templates.mkdir(parents=True)
    (templates / "bluetooth.svg").write_text("<svg/>", encoding="utf-8")
    mappings_dir = spine / "icon-mappings"
    mappings_dir.mkdir()
    mapping_file = mappings_dir / "icons.yaml"
    mapping_file.write_text(mapping.lstrip(), encoding="utf-8")
    return spine, mapping_file


def _entry(
    tmp_path: Path,
    mapping_file: Path,
    *,
    manifest: bytes | None,
    artifact: str = "bluetooth-on.svg",
) -> Path:
    templates = mapping_file.parent.parent / "icon-templates"
    ieh = icons_entry_hash(
        PALETTE_HASH, canonical_hash_dir(templates), hash_file(mapping_file)
    )
    entry = tmp_path / "cache" / "icons" / ieh
    entry.mkdir(parents=True)
    (entry / artifact).write_text("<svg/>", encoding="utf-8")
    if manifest is not None:
        (entry / "icons.json").write_bytes(manifest)
    CacheSeeder(tmp_path).write_icons_meta_in(
        entry,
        entry_hash=ieh,
        source_palette_hash=PALETTE_HASH,
        input_templates_hash=TEMPLATES_HASH,
        input_mappings_hash=MAPPINGS_HASH,
        artifact_hashes={artifact: hash_file(entry / artifact)},
    )
    return entry


def _pipeline(tmp_path: Path, spine: Path, itr: _RecordingItr) -> DerivationPipeline:
    return DerivationPipeline(
        state_root=tmp_path,
        seeder=CacheSeeder(tmp_path),
        palette_producer=object(),  # unused by ensure_icons
        weg=object(),  # unused by ensure_icons
        itr=itr,
        install_spine=spine,
    )


def test_v2_entry_without_the_manifest_is_evicted_and_rerendered(tmp_path: Path) -> None:
    spine, mapping_file = _spine(tmp_path, V2_MAPPING)
    entry = _entry(tmp_path, mapping_file, manifest=None)
    itr = _RecordingItr()

    _result, cache_hit = _pipeline(tmp_path, spine, itr).ensure_icons(PALETTE_HASH)

    assert cache_hit is False
    assert itr.calls == 1
    assert entry.exists(), "the entry is regenerated at the same key"


def test_v2_entry_with_a_stale_manifest_is_evicted(tmp_path: Path) -> None:
    spine, mapping_file = _spine(tmp_path, V2_MAPPING)
    _entry(tmp_path, mapping_file, manifest=b'{"schemaVersion": 1}\n')
    itr = _RecordingItr()

    _result, cache_hit = _pipeline(tmp_path, spine, itr).ensure_icons(PALETTE_HASH)

    assert cache_hit is False
    assert itr.calls == 1


def test_v2_entry_with_the_current_manifest_is_a_hit(tmp_path: Path) -> None:
    spine, mapping_file = _spine(tmp_path, V2_MAPPING)
    import yaml

    expected = manifest_bytes(yaml.safe_load(mapping_file.read_text()))
    _entry(tmp_path, mapping_file, manifest=expected, artifact="bluetooth-on@wallpaper.svg")
    itr = _RecordingItr()

    _result, cache_hit = _pipeline(tmp_path, spine, itr).ensure_icons(PALETTE_HASH)

    assert cache_hit is True
    assert itr.calls == 0


def test_pre_surface_entry_stays_a_hit(tmp_path: Path) -> None:
    spine, mapping_file = _spine(tmp_path, V1_MAPPING)
    _entry(tmp_path, mapping_file, manifest=None)
    itr = _RecordingItr()

    _result, cache_hit = _pipeline(tmp_path, spine, itr).ensure_icons(PALETTE_HASH)

    assert cache_hit is True
    assert itr.calls == 0


def test_a_changed_mapping_is_a_different_entry_key(tmp_path: Path) -> None:
    """Currency is checked at the SAME key; a corpus edit misses by identity."""
    spine, mapping_file = _spine(tmp_path, V2_MAPPING)
    _entry(tmp_path, mapping_file, manifest=None)
    mapping_file.write_text(V2_MAPPING.replace("bluetooth-on", "bluetooth-off"), encoding="utf-8")
    itr = _RecordingItr()

    _result, cache_hit = _pipeline(tmp_path, spine, itr).ensure_icons(PALETTE_HASH)

    assert cache_hit is False
    assert itr.calls == 1
