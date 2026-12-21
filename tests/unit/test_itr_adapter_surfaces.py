"""Per-surface rendering + the one ``icons.json`` producer (REQ-149 slice 6).

The adapter's contract with ``itr`` is "here is a mapping document and a colour
scheme, write ``<output>`` per row". These tests replace the subprocess with an
in-process renderer that performs the SAME merge (defaults < group < variant)
and ``{{TOKEN}}`` substitution, so what is asserted is the document the adapter
hands over and the artifacts it assembles — not a stub's opinion.

Fixture shapes are the ``dotfiles-assets v1.1.1`` ones: ``bluetooth`` (rune +
badge styles with a ``surface_styles`` map), ``network`` (styles, one surface),
``battery`` (multi-surface, no style axis) and ``microphone`` (multi-surface
whose ink is INHERITED from ``defaults.yaml``).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from runtime.adapters.cache import match_entry_artifacts
from runtime.adapters.hashing import (
    canonical_hash_dir,
    hash_file,
    icon_mappings_hash,
    icons_entry_hash,
)
from runtime.adapters.itr_adapter import ItrAdapter
from runtime.domain.icon_corpus import manifest_bytes

PALETTE_HASH = "ab" * 32

#: Distinct ink values so a rendered artifact proves WHICH surface's ink ran.
PALETTE = {
    "mode": "dark",
    "on_backdrop": "#0a0b0c",
    "on_surface": "#d1d2d3",
    "primary": "#3aa76d",
    "secondary": "#8a8b8c",
    "error": "#ba1a1a",
    "surface": "#1a1b1c",
    "foreground": "#ffffff",
}

TOKEN = re.compile(r"\{\{([A-Z0-9_]+)\}\}")

DEFAULTS = (
    "defaults:\n"
    "  COLOR_FOREGROUND: on_surface\n"
    "  COLOR_BACKGROUND: surface\n"
    "  COLOR_SECONDARY: secondary\n"
    "  COLOR_ACCENT: secondary\n"
)

ICONS_YAML = """
battery:
  surface: wallpaper
  serves:
    - wallpaper
    - dark-glass
  color_mappings:
    COLOR_ACCENT: primary
    COLOR_FOREGROUND: on_backdrop
  variants:
    - name: battery-0
      template: battery/icon.svg
      output: battery-0.svg
    - name: battery-100
      template: battery/icon.svg
      output: battery-100.svg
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
      template: bluetooth/rune.svg
      output: bluetooth-on.svg
    - name: bluetooth-off
      state: bluetooth-off
      style: rune
      template: bluetooth/rune.svg
      output: bluetooth-off.svg
    - name: bluetooth-on-badge
      state: bluetooth-on
      style: badge
      template: bluetooth/badge.svg
      output: bluetooth-on-badge.svg
      color_mappings:
        COLOR_FOREGROUND: primary
    - name: bluetooth-off-badge
      state: bluetooth-off
      style: badge
      template: bluetooth/badge.svg
      output: bluetooth-off-badge.svg
      color_mappings:
        COLOR_FOREGROUND: on_surface
  bar_mappings:
    widget: bluetooth
    states:
      bluetooth-on: bluetooth-on
      bluetooth-off: bluetooth-off
microphone:
  surface: wallpaper
  serves:
    - wallpaper
    - dark-glass
  color_mappings:
    COLOR_ACCENT: primary
  variants:
    - name: microphone-mic-on
      template: microphone/icon.svg
      output: microphone-mic-on.svg
network:
  surface: wallpaper
  styles:
    - default
    - bold
  color_mappings:
    COLOR_FOREGROUND: on_backdrop
    COLOR_ACCENT: secondary
  style_mappings:
    bold:
      COLOR_ACCENT: primary
  variants:
    - name: wifi-full-default
      state: wifi-full
      style: default
      template: network/default.svg
      output: wifi-full-default.svg
    - name: wifi-full-bold
      state: wifi-full
      style: bold
      template: network/bold.svg
      output: wifi-full-bold.svg
    - name: wifi-low-bold-pinned
      state: wifi-low
      style: bold
      template: network/bold.svg
      output: wifi-low-bold-pinned.svg
      color_mappings:
        COLOR_ACCENT: error
  bar_mappings:
    widget: network
    states:
      wifi-full: wifi-full-default
"""

TEMPLATE = '<svg xmlns="http://www.w3.org/2000/svg"><path stroke="{{COLOR_FOREGROUND}}"/></svg>\n'
TEMPLATE_WITH_ACCENT = (
    '<svg xmlns="http://www.w3.org/2000/svg"><path stroke="{{COLOR_FOREGROUND}}"/>'
    '<path fill="{{COLOR_ACCENT}}"/></svg>\n'
)
#: The live BUG-024 shape: COLOR_BACKGROUND is declared ONLY in defaults.yaml.
TEMPLATE_WITH_BACKGROUND = (
    '<svg xmlns="http://www.w3.org/2000/svg"><path stroke="{{COLOR_FOREGROUND}}"/>'
    '<path fill="{{COLOR_ACCENT}}"/><path fill="{{COLOR_BACKGROUND}}"/></svg>\n'
)


@pytest.fixture(name="corpus")
def fixture_corpus(tmp_path: Path) -> dict[str, Path]:
    """A v1.1.1-shaped corpus: mappings + defaults + templates + palette entry."""
    mappings = tmp_path / "icon-mappings"
    mappings.mkdir()
    (mappings / "icons.yaml").write_text(ICONS_YAML.lstrip(), encoding="utf-8")
    (mappings / "defaults.yaml").write_text(DEFAULTS, encoding="utf-8")

    templates = tmp_path / "icon-templates"
    for rel, body in {
        "battery/icon.svg": TEMPLATE_WITH_ACCENT,
        "bluetooth/rune.svg": TEMPLATE,
        "bluetooth/badge.svg": TEMPLATE,
        "microphone/icon.svg": TEMPLATE_WITH_BACKGROUND,
        "network/default.svg": TEMPLATE_WITH_ACCENT,
        "network/bold.svg": TEMPLATE_WITH_ACCENT,
    }.items():
        path = templates / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    palette_entry = tmp_path / "state" / "cache" / "palettes" / PALETTE_HASH
    palette_entry.mkdir(parents=True)
    (palette_entry / "colors.yaml").write_text(
        yaml.safe_dump(PALETTE, sort_keys=False), encoding="utf-8"
    )
    return {
        "tmp": tmp_path,
        "mappings": mappings,
        "templates": templates,
        "palette_entry": palette_entry,
    }


@pytest.fixture(name="renders")
def fixture_renders(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Replace ``itr`` with an in-process renderer; record each pass' argv."""
    calls: list[list[str]] = []

    def fake_render(
        args: list[str],
        capture_output: bool = False,  # noqa: ARG001
        text: bool = False,  # noqa: ARG001
        env: dict[str, str] | None = None,
        timeout: int | None = None,  # noqa: ARG001
        errors: str | None = None,  # noqa: ARG001
    ) -> subprocess.CompletedProcess[str]:
        assert env is not None
        calls.append(list(args))
        out = Path(env["ICON_RENDERER__OUTPUT__OUTPUT_DIR"])
        colors = yaml.safe_load(Path(env["ICON_RENDERER__COLOR_SCHEME__PATH"]).read_text())
        templates = Path(env["ICON_RENDERER__TEMPLATES__DIR"])
        mapping_file = Path(args[2])
        document = yaml.safe_load(mapping_file.read_text())
        out.mkdir(parents=True, exist_ok=True)
        for entry in document.values():
            for variant in entry["variants"]:
                # Like the real itr v0.7.5: only the mapping document it was
                # handed is consulted. Defaults must already be projected into
                # it, and style_mappings[variant.style] sits between group and
                # variant.
                tokens: dict[str, str] = {}
                tokens.update(entry.get("color_mappings") or {})
                tokens.update(
                    (entry.get("style_mappings") or {}).get(variant.get("style"), {})
                )
                tokens.update(variant.get("color_mappings") or {})
                body = (templates / variant["template"]).read_text()

                def _substitute(match: re.Match[str], table: dict[str, str] = tokens) -> str:
                    return str(colors.get(table[match.group(1)], ""))

                (out / variant["output"]).write_text(TOKEN.sub(_substitute, body), encoding="utf-8")
        # The real itr records a reported count; the adapter only needs exit 0.
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(subprocess, "run", MagicMock(side_effect=fake_render))
    return calls


def _render(corpus: dict[str, Path], *, mappings: Path | None = None) -> tuple[Any, Path]:
    mappings_path = mappings or corpus["mappings"] / "icons.yaml"
    templates = corpus["templates"]
    entry_hash = icons_entry_hash(
        PALETTE_HASH,
        canonical_hash_dir(templates),
        icon_mappings_hash(mappings_path),
    )
    output_dir = corpus["tmp"] / "state" / "cache" / "icons" / entry_hash
    output_dir.mkdir(parents=True, exist_ok=True)
    adapter = ItrAdapter(
        itr_bin="itr",
        templates_dir=templates,
        mappings_path=mappings_path,
        palette_cache_dir=corpus["palette_entry"],
    )
    entry = adapter.render(PALETTE_HASH, templates, mappings_path, output_dir)
    return entry, output_dir


class TestPerSurfaceArtifacts:
    def test_multi_surface_group_publishes_one_artifact_per_served_surface(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        _entry, out = _render(corpus)
        names = sorted(p.name for p in out.glob("*.svg"))
        assert "bluetooth-on@wallpaper.svg" in names
        assert "bluetooth-on@dark-glass.svg" in names
        assert "bluetooth-on-badge@wallpaper.svg" in names
        assert "bluetooth-on-badge@dark-glass.svg" in names
        assert "battery-0@wallpaper.svg" in names
        assert "battery-100@dark-glass.svg" in names
        # A pre-surface name for a multi-surface group must NOT survive: the
        # consumer would resolve `bluetooth-on.svg` for a surface it no longer
        # names, i.e. the wrong ink forever.
        assert "bluetooth-on.svg" not in names

    def test_single_surface_group_keeps_bare_names(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        """wlogout's CSS references are external; these names never move."""
        _entry, out = _render(corpus)
        assert (out / "wifi-full-default.svg").is_file()
        assert (out / "wifi-full-bold.svg").is_file()
        assert not list(out.glob("wifi-full-*@*.svg"))

    def test_one_render_pass_per_served_surface(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        _render(corpus)
        assert len(renders) == 2
        assert all(args[:2] == ["itr", "render"] for args in renders)
        # Each pass renders from a TEMPORARY projected copy, never the spine.
        assert len({args[2] for args in renders}) == 2
        assert all("icons.yaml" in args[2] for args in renders)


class TestSurfaceInk:
    def test_wallpaper_artifact_carries_the_wallpaper_ink(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        _entry, out = _render(corpus)
        assert PALETTE["on_backdrop"] in (out / "bluetooth-on@wallpaper.svg").read_text()
        assert PALETTE["on_surface"] not in (out / "bluetooth-on@wallpaper.svg").read_text()

    def test_dark_glass_artifact_carries_the_on_surface_ink(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        _entry, out = _render(corpus)
        assert PALETTE["on_surface"] in (out / "bluetooth-on@dark-glass.svg").read_text()
        assert PALETTE["on_backdrop"] not in (out / "bluetooth-on@dark-glass.svg").read_text()

    def test_inherited_ink_is_overridden_per_surface(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        """``microphone`` pins no ink; ``defaults.yaml`` says on_surface."""
        _entry, out = _render(corpus)
        assert PALETTE["on_backdrop"] in (out / "microphone-mic-on@wallpaper.svg").read_text()
        assert PALETTE["on_surface"] in (out / "microphone-mic-on@dark-glass.svg").read_text()

    def test_variant_ink_pins_are_tints_and_survive_both_surfaces(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        _entry, out = _render(corpus)
        for surface in ("wallpaper", "dark-glass"):
            badge = (out / f"bluetooth-on-badge@{surface}.svg").read_text()
            assert PALETTE["primary"] in badge
        off_badge = (out / "bluetooth-off-badge@dark-glass.svg").read_text()
        assert PALETTE["on_surface"] in off_badge

    def test_single_surface_artifacts_keep_their_ink(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        _entry, out = _render(corpus)
        assert PALETTE["on_backdrop"] in (out / "wifi-full-default.svg").read_text()

    def test_token_declared_only_in_defaults_reaches_the_renderer(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        """BUG-024: ``COLOR_BACKGROUND`` is pinned by no group or variant."""
        _entry, out = _render(corpus)
        for surface in ("wallpaper", "dark-glass"):
            body = (out / f"microphone-mic-on@{surface}.svg").read_text()
            assert PALETTE["surface"] in body
            assert "{{" not in body

    def test_a_group_pin_beats_the_vocabulary_default(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        """``battery`` pins COLOR_ACCENT: primary; defaults say secondary."""
        _entry, out = _render(corpus)
        body = (out / "battery-0@wallpaper.svg").read_text()
        assert PALETTE["primary"] in body
        assert PALETTE["secondary"] not in body

    def test_style_mappings_override_the_group_and_reach_the_renderer(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        """``network.bold`` style layer wins over the group/default layer."""
        _entry, out = _render(corpus)
        default = (out / "wifi-full-default.svg").read_text()
        bold = (out / "wifi-full-bold.svg").read_text()
        assert PALETTE["secondary"] in default
        assert PALETTE["primary"] in bold
        assert PALETTE["secondary"] not in bold

    def test_variant_pin_beats_the_style_layer(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        _entry, out = _render(corpus)
        pinned = (out / "wifi-low-bold-pinned.svg").read_text()
        assert PALETTE["error"] in pinned
        assert PALETTE["primary"] not in pinned

    def test_icons_entry_key_includes_the_defaults(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        entry, _out = _render(corpus)
        mappings_path = corpus["mappings"] / "icons.yaml"
        assert entry.input_mappings_hash == icon_mappings_hash(mappings_path)
        (corpus["mappings"] / "defaults.yaml").write_text(
            DEFAULTS.replace("COLOR_BACKGROUND: surface", "COLOR_BACKGROUND: surface_container"),
            encoding="utf-8",
        )
        assert icon_mappings_hash(mappings_path) != entry.input_mappings_hash


class TestManifestProducer:
    def test_manifest_is_written_beside_the_artifacts(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        _entry, out = _render(corpus)
        document = yaml.safe_load((corpus["mappings"] / "icons.yaml").read_text())
        assert (out / "icons.json").read_bytes() == manifest_bytes(document)

    def test_manifest_is_unchanged_by_the_defaults_merge(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        """The manifest and the hash source stay the authored document."""
        _entry, out = _render(corpus)
        source = yaml.safe_load((corpus["mappings"] / "icons.yaml").read_text())
        manifest = json.loads((out / "icons.json").read_text())
        assert "defaults" not in manifest
        assert manifest["microphone"]["color_mappings"] == {"COLOR_ACCENT": "primary"}
        assert manifest["bluetooth"] == source["bluetooth"]

    def test_manifest_carries_every_v3_field(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        _entry, out = _render(corpus)
        manifest = json.loads((out / "icons.json").read_text())
        assert manifest["schemaVersion"] == 3
        bluetooth = manifest["bluetooth"]
        assert bluetooth["surface"] == "wallpaper"
        assert bluetooth["serves"] == ["wallpaper", "dark-glass"]
        assert bluetooth["styles"] == ["rune", "badge"]
        assert bluetooth["surface_styles"] == {"wallpaper": "rune", "dark-glass": "badge"}
        # schema_major 3 passthrough: the corpus fixture also carries
        assert [row["state"] for row in bluetooth["variants"]] == [
            "bluetooth-on",
            "bluetooth-off",
            "bluetooth-on",
            "bluetooth-off",
        ]
        assert [row["style"] for row in bluetooth["variants"]] == [
            "rune",
            "rune",
            "badge",
            "badge",
        ]
        assert bluetooth["bar_mappings"]["states"] == {
            "bluetooth-on": "bluetooth-on",
            "bluetooth-off": "bluetooth-off",
        }
        # style_mappings and each row's style pass through verbatim.
        assert manifest["network"]["style_mappings"] == {
            "bold": {"COLOR_ACCENT": "primary"}
        }
        assert [row["style"] for row in manifest["network"]["variants"]] == [
            "default",
            "bold",
            "bold",
        ]

    def test_manifest_is_a_recorded_artifact_of_the_entry(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        entry, out = _render(corpus)
        assert entry.artifact_hashes["icons.json"] == hash_file(out / "icons.json")
        # A cache entry may not hold an unrecorded file: the same check the
        # seeder runs before publication and `inspect` runs afterwards.
        matched, error = match_entry_artifacts(out, entry.artifact_hashes)
        assert error is None, error
        assert set(matched) == set(entry.artifact_hashes)

    def test_a_flipped_surface_styles_map_needs_no_re_render(
        self, corpus: dict[str, Path], renders: list[list[str]]
    ) -> None:
        """The full ``state x style`` grid is published, so a consumer that flips
        the map resolves the other style's artifact on the other surface."""
        _entry, out = _render(corpus)
        flipped_document = yaml.safe_load((corpus["mappings"] / "icons.yaml").read_text())
        flipped_document["bluetooth"]["surface_styles"] = {
            "wallpaper": "badge",
            "dark-glass": "rune",
        }
        flipped = manifest_bytes(flipped_document)
        manifest = json.loads(flipped)
        assert manifest["bluetooth"]["surface_styles"] == {
            "wallpaper": "badge",
            "dark-glass": "rune",
        }
        # Both target artifacts already exist from the default-map render.
        assert (out / "bluetooth-on-badge@wallpaper.svg").is_file()
        assert (out / "bluetooth-on@dark-glass.svg").is_file()


class TestPreSurfaceCorpus:
    def test_legacy_corpus_renders_once_without_a_manifest(
        self, corpus: dict[str, Path], renders: list[list[str]], tmp_path: Path
    ) -> None:
        legacy = tmp_path / "legacy.yaml"
        legacy.write_text(
            "battery:\n"
            "  color_mappings:\n"
            "    COLOR_FOREGROUND: on_backdrop\n"
            "  variants:\n"
            "    - name: battery-0\n"
            "      template: bluetooth/rune.svg\n"
            "      output: battery-0.svg\n",
            encoding="utf-8",
        )
        _entry, out = _render(corpus, mappings=legacy)
        assert len(renders) == 1
        assert (out / "battery-0.svg").is_file()
        assert not (out / "icons.json").exists()


class TestFailLoud:
    def test_a_surface_pass_that_skips_a_row_fails_named(
        self, corpus: dict[str, Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import runtime.adapters.itr_adapter as adapter_module

        original = adapter_module.ItrAdapter._invoke
        calls = {"n": 0}

        def flaky(self: ItrAdapter, **kwargs: Any) -> None:
            calls["n"] += 1
            original(self, **kwargs)
            if calls["n"] == 1:
                # Drop one artifact from the first pass only.
                victim = Path(kwargs["output_dir"]) / "bluetooth-on.svg"
                victim.unlink()

        monkeypatch.setattr(adapter_module.ItrAdapter, "_invoke", flaky)
        monkeypatch.setattr(subprocess, "run", _patchable_renderer())

        with pytest.raises(RuntimeError, match=r"itr did not render bluetooth/bluetooth-on"):
            _render(corpus)

    def test_unparseable_mapping_file_fails_loud(
        self, corpus: dict[str, Path], renders: list[list[str]], tmp_path: Path
    ) -> None:
        broken = tmp_path / "broken.yaml"
        broken.write_text("battery: [unclosed\n", encoding="utf-8")
        with pytest.raises(RuntimeError, match="cannot parse icon mappings"):
            _render(corpus, mappings=broken)


def _patchable_renderer() -> MagicMock:
    """A renderer that writes one file per row (see ``fixture_renders``)."""

    def fake_render(
        args: list[str],
        capture_output: bool = False,  # noqa: ARG001
        text: bool = False,  # noqa: ARG001
        env: dict[str, str] | None = None,
        timeout: int | None = None,  # noqa: ARG001
        errors: str | None = None,  # noqa: ARG001
    ) -> subprocess.CompletedProcess[str]:
        assert env is not None
        out = Path(env["ICON_RENDERER__OUTPUT__OUTPUT_DIR"])
        templates = Path(env["ICON_RENDERER__TEMPLATES__DIR"])
        mapping_file = Path(args[2])
        document = yaml.safe_load(mapping_file.read_text())
        out.mkdir(parents=True, exist_ok=True)
        for entry in document.values():
            for variant in entry["variants"]:
                (out / variant["output"]).write_text(
                    (templates / variant["template"]).read_text(), encoding="utf-8"
                )
        return subprocess.CompletedProcess(args, 0, "", "")

    return MagicMock(side_effect=fake_render)


def test_python_version_is_the_venv() -> None:
    """The fake renderer runs in-process; keep the harness honest about it."""
    assert sys.version_info >= (3, 14)
