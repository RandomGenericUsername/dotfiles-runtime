"""Integration proof: real ``itr`` renders the v2 corpus per surface (REQ-149).

Skipped loudly when the two real inputs are absent (an ``itr`` binary and an
icon-templates corpus). Run it with the pinned versions on this host:

    DOTFILES_ICON_TEMPLATES_DIR=<assets checkout>/icons/templates \
    ITR_BIN=<icon-templates-renderer>/.venv/bin/itr \
    uv run pytest -q tests/integration/test_itr_surface_render_integration.py

``ITR_BIN`` exists because the integration venv does not install ``itr``: the
host binary is whatever the composition pinned (``v0.5.0``), which is exactly
what the assertion needs. A bare ``itr`` on ``PATH`` is used when the variable
is unset.

What it proves, with the REAL bluetooth art from ``dotfiles-assets v1.1.1``:
the adapter runs one render pass per served surface, bakes that surface's ink
into the artifact, publishes ``<stem>@<surface>.svg`` for the multi-surface
group, and writes an ``icons.json`` that names exactly those artifacts.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from conftest import resolve_icon_templates_dir

from runtime.adapters.hashing import (
    canonical_hash_dir,
    hash_file,
    icon_mappings_hash,
    icons_entry_hash,
)
from runtime.adapters.itr_adapter import ItrAdapter
from runtime.domain.icon_corpus import manifest_bytes

pytestmark = pytest.mark.integration

#: Distinct ink values: an artifact proves WHICH surface pass produced it.
ON_BACKDROP = "#0a0b0c"
ON_SURFACE = "#d1d2d3"
PRIMARY = "#3aa76d"

_BLUETOOTH_TEMPLATES = {
    "rune_on": "status-bar/bluetooth/on/default/icon.svg",
    "rune_off": "status-bar/bluetooth/off/default/icon.svg",
    "badge": "settings-panel/bluetooth/default/icon.svg",
}

#: ``dotfiles-assets v1.1.1`` bluetooth group, verbatim in shape.
_MAPPING = """
bluetooth:
  surface: wallpaper
  serves:
    - wallpaper
    - dark-glass
  styles:
    - rune
    - badge
  surface_styles:
    wallpaper: rune
    dark-glass: badge
  color_mappings:
    COLOR_FOREGROUND: on_backdrop
  variants:
    - name: bluetooth-on
      state: bluetooth-on
      style: rune
      template: status-bar/bluetooth/on/default/icon.svg
      output: bluetooth-on.svg
    - name: bluetooth-off
      state: bluetooth-off
      style: rune
      template: status-bar/bluetooth/off/default/icon.svg
      output: bluetooth-off.svg
    - name: bluetooth-on-badge
      state: bluetooth-on
      style: badge
      template: settings-panel/bluetooth/default/icon.svg
      output: bluetooth-on-badge.svg
      color_mappings:
        COLOR_FOREGROUND: primary
    - name: bluetooth-off-badge
      state: bluetooth-off
      style: badge
      template: settings-panel/bluetooth/default/icon.svg
      output: bluetooth-off-badge.svg
      color_mappings:
        COLOR_FOREGROUND: on_surface
  bar_mappings:
    widget: bluetooth
    icon_size: 24
    states:
      bluetooth-on: bluetooth-on
      bluetooth-off: bluetooth-off
"""


def _itr_bin() -> str | None:
    explicit = os.environ.get("ITR_BIN")
    if explicit:
        candidate = Path(explicit).expanduser()
        return str(candidate) if candidate.is_file() else None
    return shutil.which("itr")


def test_real_itr_renders_a_token_declared_only_in_defaults(tmp_path: Path) -> None:
    """BUG-024: the projected copy must carry the vocabulary defaults.

    Before the fix the adapter handed ``itr`` only group/variant
    ``color_mappings``, so a template using ``COLOR_BACKGROUND`` failed closed
    with ``Placeholder '{{COLOR_BACKGROUND}}' has no entry in color_mappings``.
    """
    itr_bin = _itr_bin()
    if itr_bin is None:
        pytest.skip("itr not found: set ITR_BIN or put the pinned itr on PATH")

    palette_hash = "c" * 64
    palette_entry = tmp_path / "state" / "cache" / "palettes" / palette_hash
    palette_entry.mkdir(parents=True, exist_ok=True)
    (palette_entry / "colors.yaml").write_text(
        "mode: \"dark\"\n"
        f'on_backdrop: "{ON_BACKDROP}"\n'
        f'on_surface: "{ON_SURFACE}"\n'
        'surface: "#1a1b1c"\n',
        encoding="utf-8",
    )

    templates_dir = tmp_path / "icon-templates"
    (templates_dir / "badge").mkdir(parents=True)
    (templates_dir / "badge" / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<path stroke="{{COLOR_FOREGROUND}}"/>'
        '<rect fill="{{COLOR_BACKGROUND}}"/>'
        "</svg>\n",
        encoding="utf-8",
    )

    mappings_dir = tmp_path / "icon-mappings"
    mappings_dir.mkdir()
    mappings_path = mappings_dir / "icons.yaml"
    mappings_path.write_text(
        "badge:\n"
        "  surface: wallpaper\n"
        "  serves:\n"
        "    - wallpaper\n"
        "    - dark-glass\n"
        "  color_mappings: {}\n"
        "  variants:\n"
        "    - name: badge\n"
        "      template: badge/icon.svg\n"
        "      output: badge.svg\n",
        encoding="utf-8",
    )
    (mappings_dir / "defaults.yaml").write_text(
        "defaults:\n"
        "  COLOR_FOREGROUND: on_surface\n"
        "  COLOR_BACKGROUND: surface\n",
        encoding="utf-8",
    )

    ih = icons_entry_hash(
        palette_hash, canonical_hash_dir(templates_dir), icon_mappings_hash(mappings_path)
    )
    output_dir = tmp_path / "state" / "cache" / "icons" / ih

    adapter = ItrAdapter(
        itr_bin=itr_bin,
        templates_dir=templates_dir,
        mappings_path=mappings_path,
        palette_cache_dir=palette_entry,
    )
    adapter.render(palette_hash, templates_dir, mappings_path, output_dir)

    wallpaper = (output_dir / "badge@wallpaper.svg").read_text()
    dark_glass = (output_dir / "badge@dark-glass.svg").read_text()
    assert "{{" not in wallpaper and "{{" not in dark_glass
    assert ON_BACKDROP in wallpaper and ON_SURFACE not in wallpaper
    assert ON_SURFACE in dark_glass and ON_BACKDROP not in dark_glass
    assert "#1a1b1c" in wallpaper and "#1a1b1c" in dark_glass


def test_real_itr_honors_style_mappings_precedence(tmp_path: Path) -> None:
    """The pinned itr v0.7.5 resolves defaults < group < style < variant."""
    itr_bin = _itr_bin()
    if itr_bin is None:
        pytest.skip("itr not found: set ITR_BIN or put the pinned itr on PATH")

    palette_hash = "e" * 64
    palette_entry = tmp_path / "state" / "cache" / "palettes" / palette_hash
    palette_entry.mkdir(parents=True, exist_ok=True)
    (palette_entry / "colors.yaml").write_text(
        "mode: \"dark\"\n"
        f'on_backdrop: "{ON_BACKDROP}"\n'
        f'on_surface: "{ON_SURFACE}"\n'
        f'primary: "{PRIMARY}"\n'
        'secondary: "#8a8b8c"\n'
        'error: "#ba1a1a"\n'
        'surface: "#1a1b1c"\n',
        encoding="utf-8",
    )

    templates_dir = tmp_path / "icon-templates"
    (templates_dir / "badge").mkdir(parents=True)
    (templates_dir / "badge" / "icon.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg">'
        '<path stroke="{{COLOR_FOREGROUND}}"/>'
        '<rect fill="{{COLOR_BACKGROUND}}"/>'
        '<path fill="{{COLOR_ACCENT}}"/>'
        "</svg>\n",
        encoding="utf-8",
    )

    mappings_dir = tmp_path / "icon-mappings"
    mappings_dir.mkdir()
    mappings_path = mappings_dir / "icons.yaml"
    mappings_path.write_text(
        "badge:\n"
        "  surface: wallpaper\n"
        "  serves:\n"
        "    - wallpaper\n"
        "    - dark-glass\n"
        "  styles:\n"
        "    - default\n"
        "    - bold\n"
        "  color_mappings:\n"
        "    COLOR_ACCENT: secondary\n"
        "  style_mappings:\n"
        "    bold:\n"
        "      COLOR_ACCENT: primary\n"
        "  variants:\n"
        "    - name: badge-default\n"
        "      state: default\n"
        "      style: default\n"
        "      template: badge/icon.svg\n"
        "      output: badge-default.svg\n"
        "    - name: badge-bold\n"
        "      state: bold\n"
        "      style: bold\n"
        "      template: badge/icon.svg\n"
        "      output: badge-bold.svg\n"
        "    - name: badge-bold-pinned\n"
        "      state: pinned\n"
        "      style: bold\n"
        "      template: badge/icon.svg\n"
        "      output: badge-bold-pinned.svg\n"
        "      color_mappings:\n"
        "        COLOR_ACCENT: error\n",
        encoding="utf-8",
    )
    (mappings_dir / "defaults.yaml").write_text(
        "defaults:\n"
        "  COLOR_FOREGROUND: on_surface\n"
        "  COLOR_BACKGROUND: surface\n",
        encoding="utf-8",
    )

    ih = icons_entry_hash(
        palette_hash, canonical_hash_dir(templates_dir), icon_mappings_hash(mappings_path)
    )
    output_dir = tmp_path / "state" / "cache" / "icons" / ih

    adapter = ItrAdapter(
        itr_bin=itr_bin,
        templates_dir=templates_dir,
        mappings_path=mappings_path,
        palette_cache_dir=palette_entry,
    )
    adapter.render(palette_hash, templates_dir, mappings_path, output_dir)

    default = (output_dir / "badge-default@wallpaper.svg").read_text()
    bold = (output_dir / "badge-bold@wallpaper.svg").read_text()
    pinned = (output_dir / "badge-bold-pinned@wallpaper.svg").read_text()
    assert "#8a8b8c" in default and PRIMARY not in default
    assert PRIMARY in bold and "#8a8b8c" not in bold
    assert "#ba1a1a" in pinned and PRIMARY not in pinned
    for body in (default, bold, pinned):
        assert "{{" not in body
        assert ON_BACKDROP in body
        assert "#1a1b1c" in body

    manifest = json.loads((output_dir / "icons.json").read_text())
    assert manifest["badge"]["style_mappings"] == {
        "bold": {"COLOR_ACCENT": "primary"}
    }
    assert [row["style"] for row in manifest["badge"]["variants"]] == [
        "default",
        "bold",
        "bold",
    ]


def test_itr_renders_the_bluetooth_group_per_surface(tmp_path: Path) -> None:
    itr_bin = _itr_bin()
    if itr_bin is None:
        pytest.skip("itr not found: set ITR_BIN or put the pinned itr v0.5.0 on PATH")
    templates_dir = resolve_icon_templates_dir()
    if templates_dir is None:
        pytest.skip(
            "icon templates dir not found: provision the spine (DOTFILES_INSTALL_SPINE "
            "or XDG_DATA_HOME) or set DOTFILES_ICON_TEMPLATES_DIR to an assets checkout"
        )
    missing = [rel for rel in _BLUETOOTH_TEMPLATES.values() if not (templates_dir / rel).is_file()]
    if missing:
        pytest.skip(
            f"icon templates corpus {templates_dir} lacks the v1.1.1 bluetooth art "
            f"({', '.join(missing)})"
        )

    palette_hash = "b" * 64
    palette_entry = tmp_path / "state" / "cache" / "palettes" / palette_hash
    palette_entry.mkdir(parents=True, exist_ok=True)
    (palette_entry / "colors.yaml").write_text(
        "mode: \"dark\"\n"
        f'on_backdrop: "{ON_BACKDROP}"\n'
        f'on_surface: "{ON_SURFACE}"\n'
        f'primary: "{PRIMARY}"\n'
        'surface: "#1a1b1c"\n',
        encoding="utf-8",
    )

    mappings_path = tmp_path / "icons.yaml"
    mappings_path.write_text(_MAPPING.lstrip(), encoding="utf-8")

    templates_hash = canonical_hash_dir(templates_dir)
    mappings_hash = hash_file(mappings_path)
    ih = icons_entry_hash(palette_hash, templates_hash, mappings_hash)
    output_dir = tmp_path / "state" / "cache" / "icons" / ih

    adapter = ItrAdapter(
        itr_bin=itr_bin,
        templates_dir=templates_dir,
        mappings_path=mappings_path,
        palette_cache_dir=palette_entry,
    )
    entry = adapter.render(palette_hash, templates_dir, mappings_path, output_dir)

    names = {p.name for p in output_dir.glob("*.svg")}
    assert names == {
        "bluetooth-on@wallpaper.svg",
        "bluetooth-on@dark-glass.svg",
        "bluetooth-off@wallpaper.svg",
        "bluetooth-off@dark-glass.svg",
        "bluetooth-on-badge@wallpaper.svg",
        "bluetooth-on-badge@dark-glass.svg",
        "bluetooth-off-badge@wallpaper.svg",
        "bluetooth-off-badge@dark-glass.svg",
    }

    # The rune row takes the SURFACE ink; the badge rows keep their tint pins.
    assert ON_BACKDROP in (output_dir / "bluetooth-on@wallpaper.svg").read_text()
    assert ON_SURFACE in (output_dir / "bluetooth-on@dark-glass.svg").read_text()
    assert ON_BACKDROP not in (output_dir / "bluetooth-on@dark-glass.svg").read_text()
    assert PRIMARY in (output_dir / "bluetooth-on-badge@dark-glass.svg").read_text()
    for name in names:
        assert "{{" not in (output_dir / name).read_text(), f"unsubstituted token in {name}"

    manifest = json.loads((output_dir / "icons.json").read_text())
    assert manifest["schemaVersion"] == 2
    bluetooth = manifest["bluetooth"]
    assert bluetooth["surface_styles"] == {"wallpaper": "rune", "dark-glass": "badge"}
    assert bluetooth["bar_mappings"]["states"]["bluetooth-on"] == "bluetooth-on"
    assert (output_dir / "icons.json").read_bytes() == manifest_bytes(
        {"bluetooth": bluetooth}
    )

    assert entry.artifact_hashes["icons.json"] == hash_file(output_dir / "icons.json")
    assert len(entry.artifact_hashes) == len(names) + 1
