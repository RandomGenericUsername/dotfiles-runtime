"""Unit tests for the schema_major 2 icon corpus model (REQ-149 slice 6).

The model is pure data: the render plan (which row renders on which surface,
under which artifact name) and the ``icons.json`` projection the consumer gates.
The group shapes mirror ``dotfiles-assets v1.1.1`` (bluetooth = two styles with a
``surface_styles`` map; network = styles with no map; battery = multi-surface with
no style axis), so the tests read like the corpus they model.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from runtime.domain.icon_corpus import (
    INK_TOKENS,
    MANIFEST_SCHEMA_VERSION,
    SURFACE_INK,
    IconCorpus,
    IconCorpusError,
    manifest_bytes,
    manifest_document,
    project_document,
)

BLUETOOTH: dict[str, Any] = {
    "surface": "wallpaper",
    "serves": ["wallpaper", "dark-glass"],
    "styles": ["rune", "badge"],
    "surface_styles": {"wallpaper": "rune", "dark-glass": "badge"},
    "color_mappings": {"COLOR_FOREGROUND": "on_backdrop"},
    "variants": [
        {
            "name": "bluetooth-on",
            "state": "bluetooth-on",
            "style": "rune",
            "template": "status-bar/bluetooth/on/default/icon.svg",
            "output": "bluetooth-on.svg",
        },
        {
            "name": "bluetooth-off",
            "state": "bluetooth-off",
            "style": "rune",
            "template": "status-bar/bluetooth/off/default/icon.svg",
            "output": "bluetooth-off.svg",
        },
        {
            "name": "bluetooth-on-badge",
            "state": "bluetooth-on",
            "style": "badge",
            "template": "settings-panel/bluetooth/default/icon.svg",
            "output": "bluetooth-on-badge.svg",
            "color_mappings": {"COLOR_FOREGROUND": "primary"},
        },
        {
            "name": "bluetooth-off-badge",
            "state": "bluetooth-off",
            "style": "badge",
            "template": "settings-panel/bluetooth/default/icon.svg",
            "output": "bluetooth-off-badge.svg",
            "color_mappings": {"COLOR_FOREGROUND": "on_surface"},
        },
    ],
    "bar_mappings": {"states": {"bluetooth-on": "bluetooth-on", "bluetooth-off": "bluetooth-off"}},
}

NETWORK: dict[str, Any] = {
    "surface": "wallpaper",
    "styles": ["default", "bold"],
    "color_mappings": {"COLOR_FOREGROUND": "on_backdrop", "OPACITY_ARC_1": "1"},
    "variants": [
        {
            "name": "wifi-full-default",
            "state": "wifi-full",
            "style": "default",
            "template": "status-bar/network/wifi-full/default/icon.svg",
            "output": "wifi-full-default.svg",
        },
        {
            "name": "wifi-full-bold",
            "state": "wifi-full",
            "style": "bold",
            "template": "status-bar/network/wifi-full/bold/icon.svg",
            "output": "wifi-full-bold.svg",
        },
    ],
    "bar_mappings": {"states": {"wifi-full": "wifi-full-default"}},
}

BATTERY: dict[str, Any] = {
    "surface": "wallpaper",
    "serves": ["wallpaper", "dark-glass"],
    "color_mappings": {"COLOR_ACCENT": "primary", "COLOR_FOREGROUND": "on_backdrop"},
    "variants": [
        {
            "name": "battery-0",
            "template": "status-bar/battery/battery-0/default/icon.svg",
            "output": "battery-0.svg",
        }
    ],
}

DOCUMENT: dict[str, Any] = {"battery": BATTERY, "bluetooth": BLUETOOTH, "network": NETWORK}


def _corpus() -> IconCorpus:
    corpus = IconCorpus.from_document(DOCUMENT)
    assert corpus is not None
    return corpus


def _group(name: str) -> Any:
    return _corpus().groups[name]


class TestCorpusDetection:
    def test_v2_document_is_modelled(self) -> None:
        corpus = _corpus()
        assert sorted(corpus.groups) == ["battery", "bluetooth", "network"]

    def test_pre_surface_document_is_not_modelled(self) -> None:
        """The pinned assets v1.0.0 window keeps the legacy single-render path."""
        legacy = {"battery": {"variants": [{"name": "b", "template": "t.svg", "output": "b.svg"}]}}
        assert IconCorpus.from_document(legacy) is None

    def test_surfaces_are_the_served_set_in_contract_order(self) -> None:
        assert _corpus().surfaces() == ("wallpaper", "dark-glass")


class TestStyles:
    def test_surface_styles_selects_the_drawing(self) -> None:
        group = _group("bluetooth")
        assert group.style_for("wallpaper") == "rune"
        assert group.style_for("dark-glass") == "badge"

    def test_styles_first_is_the_fallback(self) -> None:
        assert _group("network").style_for("wallpaper") == "default"

    def test_group_without_style_axis_has_no_selection(self) -> None:
        assert _group("battery").style_for("wallpaper") is None

    def test_undeclared_style_value_is_rejected(self) -> None:
        broken = {**BLUETOOTH, "surface_styles": {"wallpaper": "flat"}}
        with pytest.raises(IconCorpusError, match=r"surface_styles maps 'wallpaper' to 'flat'"):
            IconCorpus.from_document({"bluetooth": broken})

    def test_surface_styles_on_an_unserved_surface_is_rejected(self) -> None:
        broken = {**BLUETOOTH, "surface_styles": {"solid": "rune"}}
        with pytest.raises(IconCorpusError, match="does not serve"):
            IconCorpus.from_document({"bluetooth": broken})

    def test_styled_group_requires_a_row_style(self) -> None:
        row = {
            "name": "x",
            "template": "t.svg",
            "output": "x.svg",
        }
        broken = {**NETWORK, "variants": [row]}
        with pytest.raises(IconCorpusError, match="must declare its style"):
            IconCorpus.from_document({"network": broken})


class TestArtifactNames:
    def test_multi_surface_group_suffixes_the_surface(self) -> None:
        group = _group("bluetooth")
        variant = group.variants[0]
        assert group.artifact_name(variant, "wallpaper") == "bluetooth-on@wallpaper.svg"
        assert group.artifact_name(variant, "dark-glass") == "bluetooth-on@dark-glass.svg"

    def test_single_surface_group_keeps_the_bare_name(self) -> None:
        """wlogout's CSS references these names; they must never move."""
        group = _group("network")
        assert group.artifact_name(group.variants[0], "wallpaper") == "wifi-full-default.svg"

    def test_a_stem_already_carrying_the_suffix_is_not_suffixed_twice(self) -> None:
        group = _group("battery")
        variant = group.variants[0].__class__(
            name="battery-0",
            output="battery-0@wallpaper.svg",
            template="status-bar/battery/battery-0/default/icon.svg",
            state="battery-0",
            style="default",
            surface=None,
        )
        assert group.artifact_name(variant, "wallpaper") == "battery-0@wallpaper.svg"

    def test_claimed_artifacts_cover_the_full_grid(self) -> None:
        """Every row renders on every surface it serves, so a flipped
        ``surface_styles`` map resolves without a re-render."""
        claimed = _corpus().claimed_artifacts()
        assert set(claimed) == {
            "battery-0@wallpaper.svg",
            "battery-0@dark-glass.svg",
            "bluetooth-on@wallpaper.svg",
            "bluetooth-on@dark-glass.svg",
            "bluetooth-off@wallpaper.svg",
            "bluetooth-off@dark-glass.svg",
            "bluetooth-on-badge@wallpaper.svg",
            "bluetooth-on-badge@dark-glass.svg",
            "bluetooth-off-badge@wallpaper.svg",
            "bluetooth-off-badge@dark-glass.svg",
            "wifi-full-default.svg",
            "wifi-full-bold.svg",
        }

    def test_variant_surface_override_narrows_the_grid(self) -> None:
        pinned_row = {**BLUETOOTH["variants"][2], "surface": "dark-glass"}
        document = {
            "bluetooth": {
                **BLUETOOTH,
                "variants": [*BLUETOOTH["variants"][:2], pinned_row],
            }
        }
        claimed = IconCorpus.from_document(document).claimed_artifacts()  # type: ignore[union-attr]
        assert "bluetooth-on-badge@wallpaper.svg" not in claimed
        assert "bluetooth-on-badge@dark-glass.svg" in claimed

    def test_duplicate_artifact_names_are_rejected(self) -> None:
        clashing = {
            "bluetooth": {
                **BLUETOOTH,
                "variants": [
                    *BLUETOOTH["variants"],
                    {**BLUETOOTH["variants"][0], "name": "bluetooth-on-copy"},
                ],
            }
        }
        with pytest.raises(IconCorpusError, match="two rows claim the artifact"):
            IconCorpus.from_document(clashing).claimed_artifacts()  # type: ignore[union-attr]


class TestSurfaceInkProjection:
    def test_group_ink_resolves_to_the_surface_role(self) -> None:
        projected = project_document(DOCUMENT, "dark-glass")
        assert projected["bluetooth"]["color_mappings"]["COLOR_FOREGROUND"] == "on_surface"
        assert projected["battery"]["color_mappings"]["COLOR_FOREGROUND"] == "on_surface"

    def test_wallpaper_pass_keeps_wallpaper_ink(self) -> None:
        projected = project_document(DOCUMENT, "wallpaper")
        assert projected["bluetooth"]["color_mappings"]["COLOR_FOREGROUND"] == "on_backdrop"

    def test_variant_ink_pins_are_tints_and_not_re_derived(self) -> None:
        projected = project_document(DOCUMENT, "dark-glass")
        assert projected["bluetooth"]["variants"][2]["color_mappings"] == {
            "COLOR_FOREGROUND": "primary"
        }

    def test_inherited_ink_is_written_at_group_level(self) -> None:
        """A group that inherits the default ink must still be overridden."""
        document = {"network": {**NETWORK, "color_mappings": {"OPACITY_ARC_1": "1"}}}
        projected = project_document(document, "dark-glass", default_ink_tokens=INK_TOKENS)
        assert projected["network"]["color_mappings"][INK_TOKENS[0]] == "on_surface"

    def test_projection_does_not_mutate_the_source_document(self) -> None:
        project_document(DOCUMENT, "dark-glass")
        assert DOCUMENT["bluetooth"]["color_mappings"]["COLOR_FOREGROUND"] == "on_backdrop"

    def test_defaults_fill_a_token_no_group_or_variant_pins(self) -> None:
        """The live BUG-024 shape: a template token declared only in defaults."""
        defaults = {"COLOR_BACKGROUND": "surface", "COLOR_SECONDARY": "secondary"}
        projected = project_document(DOCUMENT, "wallpaper", defaults=defaults)
        assert projected["network"]["color_mappings"]["COLOR_BACKGROUND"] == "surface"
        assert projected["network"]["color_mappings"]["COLOR_SECONDARY"] == "secondary"
        # A group that declared no color_mappings at all still gets the map.
        document = {"plain": {"surface": "wallpaper", "variants": []}}
        projected = project_document(document, "solid", defaults=defaults)
        assert projected["plain"]["color_mappings"] == defaults

    def test_group_pin_beats_the_vocabulary_default(self) -> None:
        defaults = {"COLOR_ACCENT": "secondary", "COLOR_BACKGROUND": "surface"}
        projected = project_document(DOCUMENT, "wallpaper", defaults=defaults)
        # BATTERY pins COLOR_ACCENT: primary; the default must not overwrite it.
        assert projected["battery"]["color_mappings"]["COLOR_ACCENT"] == "primary"
        # A token the group left out is filled by the default.
        assert projected["battery"]["color_mappings"]["COLOR_BACKGROUND"] == "surface"

    def test_variant_pin_beats_the_vocabulary_default(self) -> None:
        defaults = {"COLOR_FOREGROUND": "on_surface"}
        projected = project_document(DOCUMENT, "dark-glass", defaults=defaults)
        # bluetooth-on-badge pins its own tint at variant level and keeps it.
        assert projected["bluetooth"]["variants"][2]["color_mappings"] == {
            "COLOR_FOREGROUND": "primary"
        }
        # The group-level forced surface ink still overrides the default.
        assert projected["bluetooth"]["color_mappings"]["COLOR_FOREGROUND"] == "on_surface"

    def test_defaults_merge_leaves_the_manifest_unchanged(self) -> None:
        before = manifest_bytes(DOCUMENT)
        project_document(
            DOCUMENT,
            "wallpaper",
            defaults={"COLOR_BACKGROUND": "surface", "COLOR_FOREGROUND": "on_surface"},
        )
        assert manifest_bytes(DOCUMENT) == before

    def test_surface_ink_table_is_the_contract(self) -> None:
        assert SURFACE_INK == {
            "wallpaper": "on_backdrop",
            "dark-glass": "on_surface",
            "solid": "on_surface",
        }

    def test_unknown_surface_is_rejected(self) -> None:
        with pytest.raises(IconCorpusError, match="not one of"):
            project_document(DOCUMENT, "chrome")


class TestManifestProjection:
    def test_every_v2_field_survives(self) -> None:
        manifest = manifest_document(DOCUMENT)
        assert manifest["schemaVersion"] == MANIFEST_SCHEMA_VERSION
        bluetooth = manifest["bluetooth"]
        assert bluetooth["surface"] == "wallpaper"
        assert bluetooth["serves"] == ["wallpaper", "dark-glass"]
        assert bluetooth["styles"] == ["rune", "badge"]
        assert bluetooth["surface_styles"] == {"wallpaper": "rune", "dark-glass": "badge"}
        assert bluetooth["variants"][0]["state"] == "bluetooth-on"
        assert bluetooth["variants"][0]["style"] == "rune"
        assert bluetooth["variants"][0]["output"] == "bluetooth-on.svg"
        assert bluetooth["variants"][0]["template"].startswith("status-bar/")
        assert bluetooth["bar_mappings"]["states"]["bluetooth-on"] == "bluetooth-on"

    def test_no_group_field_is_dropped(self) -> None:
        """The CARRY-tuple bug: a partial projection fails the consumer gate."""
        manifest = manifest_document(DOCUMENT)
        for name, entry in DOCUMENT.items():
            assert manifest[name] == entry

    def test_bytes_are_the_consumer_wire_format(self) -> None:
        payload = manifest_bytes(DOCUMENT)
        expected = (
            json.dumps(manifest_document(DOCUMENT), indent=2, sort_keys=True) + "\n"
        ).encode("utf-8")
        assert payload.endswith(b"\n")
        assert payload == expected
        # Sorted keys: the consumer's projection and the composition's drift
        # script both serialise this way, so a re-serialisation is a no-op.
        assert payload.index(b'"battery"') < payload.index(b'"bluetooth"')


# ---- schema_major 3: where-it-draws settings and explicit substitutes ----


BLUETOOTH_V3: dict[str, Any] = {
    "surface": "wallpaper",
    "serves": ["wallpaper", "dark-glass"],
    "styles": ["rune", "badge"],
    "category_styles": {"panel": "badge"},
    "substitutions": {"bluetooth-off/badge": "not_drawn"},
    "color_mappings": {"COLOR_FOREGROUND": "on_backdrop"},
    "variants": [
        {
            "name": "bluetooth-on",
            "state": "bluetooth-on",
            "style": "rune",
            "template": "status-bar/bluetooth/on/default/icon.svg",
            "output": "bluetooth-on.svg",
        },
        {
            "name": "bluetooth-on-badge",
            "state": "bluetooth-on",
            "style": "badge",
            "template": "settings-panel/bluetooth/default/icon.svg",
            "output": "bluetooth-on-badge.svg",
        },
    ],
}


def test_category_styles_select_by_where_the_place_lives() -> None:
    corpus = IconCorpus.from_document({"bluetooth": BLUETOOTH_V3})
    assert corpus is not None
    group = corpus.groups["bluetooth"]
    # The wallpaper band is the bar; every other surface is a panel.
    assert group.style_for("wallpaper") == "rune"
    assert group.style_for("dark-glass") == "badge"
    assert group.style_for("solid") == "badge"


def test_default_style_wins_when_no_category_matches() -> None:
    document = {**BLUETOOTH_V3}
    document.pop("category_styles")
    document["default_style"] = "badge"
    corpus = IconCorpus.from_document({"bluetooth": document})
    assert corpus is not None
    assert corpus.groups["bluetooth"].style_for("wallpaper") == "badge"


def test_substitutions_are_parsed_and_validated() -> None:
    corpus = IconCorpus.from_document({"bluetooth": BLUETOOTH_V3})
    assert corpus is not None
    assert corpus.groups["bluetooth"].substitutions == {
        "bluetooth-off/badge": "not_drawn"
    }

    with pytest.raises(IconCorpusError, match=r"substitution key 'bad' must be"):
        IconCorpus.from_document(
            {"bluetooth": {**BLUETOOTH_V3, "substitutions": {"bad": "rune"}}}
        )
    with pytest.raises(IconCorpusError, match=r"must be 'not_drawn' or one of"):
        IconCorpus.from_document(
            {"bluetooth": {**BLUETOOTH_V3, "substitutions": {"on/badge": "nope"}}}
        )


def test_the_manifest_projection_carries_the_v3_fields() -> None:
    manifest = manifest_document({"bluetooth": BLUETOOTH_V3})
    assert manifest["schemaVersion"] == 3
    assert manifest["bluetooth"]["category_styles"] == {"panel": "badge"}
    assert manifest["bluetooth"]["substitutions"] == {
        "bluetooth-off/badge": "not_drawn"
    }


# ---- style_mappings: persistent style-level token layer (assets v2.1.0) ----


STYLE_DOCUMENT: dict[str, Any] = {
    "wifi": {
        "surface": "wallpaper",
        "styles": ["bare", "badge"],
        "color_mappings": {"COLOR_ACCENT": "primary", "OPACITY_ARC": "1"},
        "style_mappings": {
            "badge": {
                "COLOR_ACCENT": "secondary",
                "COLOR_BACKGROUND": "surface_container",
            }
        },
        "variants": [
            {
                "name": "wifi-full-bare",
                "state": "full",
                "style": "bare",
                "template": "wifi/full/bare/icon.svg",
                "output": "wifi-full-bare.svg",
            },
            {
                "name": "wifi-full-badge",
                "state": "full",
                "style": "badge",
                "template": "wifi/full/badge/icon.svg",
                "output": "wifi-full-badge.svg",
            },
            {
                "name": "wifi-low-badge-pinned",
                "state": "low",
                "style": "badge",
                "template": "wifi/low/badge/icon.svg",
                "output": "wifi-low-badge-pinned.svg",
                "color_mappings": {"COLOR_ACCENT": "error"},
            },
        ],
    }
}


def _effective_mappings(
    entry: dict[str, Any],
    variant: dict[str, Any],
    defaults: dict[str, str],
) -> dict[str, str]:
    """Resolve like itr's ``resolve_mappings`` over the projected document."""
    style_layer = (entry.get("style_mappings") or {}).get(variant.get("style"), {})
    return {
        **defaults,
        **(entry.get("color_mappings") or {}),
        **style_layer,
        **(variant.get("color_mappings") or {}),
    }


def test_style_mappings_are_parsed_and_validated() -> None:
    corpus = IconCorpus.from_document(STYLE_DOCUMENT)
    assert corpus is not None
    assert corpus.groups["wifi"].style_mappings == {
        "badge": {
            "COLOR_ACCENT": "secondary",
            "COLOR_BACKGROUND": "surface_container",
        }
    }

    with pytest.raises(IconCorpusError, match=r"style_mappings names style 'flat'"):
        IconCorpus.from_document(
            {
                "wifi": {
                    **STYLE_DOCUMENT["wifi"],
                    "style_mappings": {"flat": {"COLOR_ACCENT": "primary"}},
                }
            }
        )
    with pytest.raises(IconCorpusError, match="style_mappings is declared but the group has no styles"):
        IconCorpus.from_document(
            {
                "wifi": {
                    "surface": "wallpaper",
                    "style_mappings": {"default": {"COLOR_ACCENT": "primary"}},
                    "variants": [
                        {
                            "name": "x",
                            "template": "t.svg",
                            "output": "x.svg",
                        }
                    ],
                }
            }
        )
    with pytest.raises(IconCorpusError, match=r"style_mappings\['badge'\] must be a token map"):
        IconCorpus.from_document(
            {
                "wifi": {
                    **STYLE_DOCUMENT["wifi"],
                    "style_mappings": {"badge": "primary"},
                }
            }
        )


def test_project_document_precedence_defaults_group_style_variant() -> None:
    defaults = {
        "COLOR_ACCENT": "tertiary",
        "COLOR_BACKGROUND": "surface",
        "OPACITY_ARC": "0.5",
    }
    projected = project_document(STYLE_DOCUMENT, "wallpaper", defaults=defaults)
    group = projected["wifi"]
    variants = group["variants"]

    # defaults < group: the group pin wins; unpinned tokens take the default.
    assert group["color_mappings"]["COLOR_ACCENT"] == "primary"
    assert group["color_mappings"]["OPACITY_ARC"] == "1"
    assert group["color_mappings"]["COLOR_BACKGROUND"] == "surface"
    # The style layer and variant maps are carried verbatim.
    assert group["style_mappings"] == STYLE_DOCUMENT["wifi"]["style_mappings"]
    assert variants == STYLE_DOCUMENT["wifi"]["variants"]

    # bare: no style layer -> group accent + default background.
    bare = _effective_mappings(group, variants[0], defaults)
    assert bare["COLOR_ACCENT"] == "primary"
    assert bare["COLOR_BACKGROUND"] == "surface"
    assert bare["OPACITY_ARC"] == "1"

    # badge: group < style -> style overrides both the group pin and the default.
    badge = _effective_mappings(group, variants[1], defaults)
    assert badge["COLOR_ACCENT"] == "secondary"
    assert badge["COLOR_BACKGROUND"] == "surface_container"
    assert badge["OPACITY_ARC"] == "1"

    # badge with a variant pin: style < variant -> the variant wins.
    pinned = _effective_mappings(group, variants[2], defaults)
    assert pinned["COLOR_ACCENT"] == "error"
    assert pinned["COLOR_BACKGROUND"] == "surface_container"


def test_project_document_without_style_mappings_is_unchanged() -> None:
    defaults = {"COLOR_BACKGROUND": "surface"}
    projected = project_document(DOCUMENT, "wallpaper", defaults=defaults)
    for entry in projected.values():
        assert "style_mappings" not in entry
    assert projected["network"]["color_mappings"] == {
        "COLOR_FOREGROUND": "on_backdrop",
        "OPACITY_ARC_1": "1",
        "COLOR_BACKGROUND": "surface",
    }
    assert projected["network"]["variants"] == NETWORK["variants"]


def test_style_mappings_projection_does_not_mutate_the_source() -> None:
    before = manifest_bytes(STYLE_DOCUMENT)
    project_document(
        STYLE_DOCUMENT,
        "wallpaper",
        defaults={"COLOR_ACCENT": "tertiary", "COLOR_BACKGROUND": "surface"},
    )
    assert manifest_bytes(STYLE_DOCUMENT) == before
    assert STYLE_DOCUMENT["wifi"]["color_mappings"] == {
        "COLOR_ACCENT": "primary",
        "OPACITY_ARC": "1",
    }


def test_manifest_carries_style_mappings_and_variant_style() -> None:
    manifest = manifest_document(STYLE_DOCUMENT)
    assert manifest["wifi"]["style_mappings"] == STYLE_DOCUMENT["wifi"]["style_mappings"]
    assert [row["style"] for row in manifest["wifi"]["variants"]] == [
        "bare",
        "badge",
        "badge",
    ]
    payload = manifest_bytes(STYLE_DOCUMENT)
    decoded = json.loads(payload)
    assert decoded["wifi"]["style_mappings"] == {
        "badge": {
            "COLOR_ACCENT": "secondary",
            "COLOR_BACKGROUND": "surface_container",
        }
    }
    # A style-layer edit changes the manifest bytes (the cache key hashes the
    # authored mapping document, so this is also a new icons entry).
    changed = json.loads(json.dumps(STYLE_DOCUMENT))
    changed["wifi"]["style_mappings"]["badge"]["COLOR_ACCENT"] = "tertiary"
    assert manifest_bytes(changed) != payload
