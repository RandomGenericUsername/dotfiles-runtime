"""schema_major 3 icon corpus — the render plan and the consumer manifest.

Pure data: the input is the ALREADY-PARSED ``icons/mappings/icons.yaml``
document (a mapping of group name -> group entry), and the output is

- the per-surface render plan (which rows render on which surface, and under
  which artifact name), and
- the ``icons.json`` consumer manifest, the ``schema_major`` projection of that
  same document.

WHY THIS LIVES HERE (REQ-149 slice 6). The corpus declares the surface as a
render dimension: a group declares ``surface`` + ``serves``, a styled group
declares ``styles`` and its where-it-draws settings, and a multi-surface
group's artifact is ``<output stem>@<surface>.svg`` rendered with that
surface's ink. The consumer (``ags-platform``) resolves
``(group, surface, state-key) -> row -> artifact`` from
``current/icons/<name>``; it never paints, so the runtime must bake the ink and
derive the name. The same document is the manifest's source of truth, which is
why one projection function serves both.

THE STYLE AXIS (schema_major 3). ``styles`` is a redraw axis, not a state
vocabulary. A place's drawing follows WHERE IT LIVES: ``category_styles[bar |
panel]`` (else the legacy ``surface_styles[surface]``, else ``default_style``,
else ``styles[0]``). The runtime renders the full ``state x style`` grid on
every surface it serves, so any category selection (including a flipped
``category_styles`` map) already has its artifact and no re-render is needed.
A chosen style may have holes: a missing cell resolves through the explicit
``substitutions`` (``<state>/<style>`` -> a drawn style, or ``not_drawn``) or
prefills the default drawing — a consumer rule, not a render step.

THE INK. A row's ink is the ``COLOR_FOREGROUND``/``COLOR_JOIN`` declaration of
its group (``INK_TOKENS``; the corpus's own surface-ink rule). A row that pins
the ink itself keeps the pin — a variant-level ink pin is a genuine tint and is
never re-derived. A row that inherits it gets the surface's role
(:data:`SURFACE_INK`), which is what :func:`project_document` writes into the
per-surface mapping copy handed to the renderer.

A pre-surface document (no group declares ``surface``) is not modelled:
:meth:`IconCorpus.from_document` returns ``None`` and the caller keeps the
pre-surface single-render path.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

#: The closed surface vocabulary, in contract order (``icons/schema.json``).
SURFACES: tuple[str, ...] = ("wallpaper", "dark-glass", "solid")

#: The ink role a surface draws with: the declared surface-ink contract.
SURFACE_INK: Mapping[str, str] = {
    "wallpaper": "on_backdrop",
    "dark-glass": "on_surface",
    "solid": "on_surface",
}

#: The tokens the surface-ink rule governs (``validate-icons.py`` INK_TOKENS).
INK_TOKENS: tuple[str, ...] = ("COLOR_FOREGROUND", "COLOR_JOIN")

#: Consumer manifest version: the corpus's ``schema_major`` this repo emits.
MANIFEST_SCHEMA_VERSION = 3

#: Index suffix for multi-surface artifact names (``<stem>@<surface>.svg``).
SURFACE_SUFFIX_SEPARATOR = "@"


class IconCorpusError(ValueError):
    """The mapping document is not a usable ``schema_major 2`` corpus."""


@dataclass(frozen=True, slots=True)
class IconVariant:
    """One ``state x style`` row: a template plus its per-row params."""

    name: str
    output: str
    template: str
    state: str
    style: str
    #: Per-row surface override (paints its own container); ``None`` = every
    #: surface the group serves.
    surface: str | None


@dataclass(frozen=True, slots=True)
class IconGroup:
    """One icon group: the glyph family and every surface it renders on."""

    name: str
    surface: str
    serves: tuple[str, ...]
    styles: tuple[str, ...]
    surface_styles: Mapping[str, str]
    default_style: str | None
    category_styles: Mapping[str, str]
    substitutions: Mapping[str, str]
    style_mappings: Mapping[str, Mapping[str, str]]
    variants: tuple[IconVariant, ...]

    def style_for(self, surface: str) -> str | None:
        """The style a consumer selects for ``surface``.

        ``category_styles[category]`` (schema_major 3) when set, else the
        legacy ``surface_styles[surface]``, else ``default_style``, else
        ``styles[0]``; ``None`` for a group with no style axis (the row IS the
        variant). The category follows where the place lives: the wallpaper
        band is the bar, every other surface is a panel.
        """
        if not self.styles:
            return None
        category = "bar" if surface == "wallpaper" else "panel"
        chosen = self.category_styles.get(category)
        if chosen is not None:
            return chosen
        chosen = self.surface_styles.get(surface)
        if chosen is not None:
            return chosen
        return self.default_style or self.styles[0]

    def rows_for(self, surface: str) -> tuple[IconVariant, ...]:
        """Every row that renders on ``surface`` (a row override narrows)."""
        if surface not in self.serves:
            return ()
        return tuple(
            variant for variant in self.variants if variant.surface in (None, surface)
        )

    def artifact_name(self, variant: IconVariant, surface: str) -> str:
        """The published file name for ``variant`` on ``surface``.

        Multi-surface groups derive ``<stem>@<surface>.svg`` mechanically;
        single-surface groups keep today's unprefixed ``<stem>.svg`` so external
        references (wlogout's CSS) never move. A stem that already carries the
        surface suffix is not suffixed twice (the platform's rule).
        """
        stem = variant.output.removesuffix(".svg")
        if len(self.serves) <= 1:
            return f"{stem}.svg"
        suffix = f"{SURFACE_SUFFIX_SEPARATOR}{surface}"
        return f"{stem}.svg" if stem.endswith(suffix) else f"{stem}{suffix}.svg"


@dataclass(frozen=True, slots=True)
class IconCorpus:
    """The parsed ``schema_major 2`` corpus: one document, one render plan."""

    groups: Mapping[str, IconGroup]

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> IconCorpus | None:
        """Model ``document``; ``None`` when it is a pre-surface (v1) corpus.

        Raises:
            IconCorpusError: when a group declares ``surface`` but is unusable
                (bad surface, empty variants, a row without ``name``/``output``)
                — fail closed at render time, never a silently missing artifact.
        """
        groups: dict[str, IconGroup] = {}
        for name, entry in document.items():
            if not isinstance(entry, Mapping):
                continue
            surface = entry.get("surface")
            if surface is None:
                # One pre-surface group is enough: this is a schema_major 1
                # corpus and the caller keeps the legacy single-render path.
                return None
            groups[str(name)] = _group(str(name), surface, entry)
        return cls(groups=groups)

    def surfaces(self) -> tuple[str, ...]:
        """Every surface any group renders on, in contract order."""
        served = {surface for group in self.groups.values() for surface in group.serves}
        return tuple(surface for surface in SURFACES if surface in served)

    def claimed_artifacts(self) -> dict[str, tuple[str, str, str]]:
        """``artifact name -> (group, variant, surface)`` for the whole grid."""
        claimed: dict[str, tuple[str, str, str]] = {}
        for group in self.groups.values():
            for surface in group.serves:
                for variant in group.rows_for(surface):
                    name = group.artifact_name(variant, surface)
                    previous = claimed.get(name)
                    if previous is not None:
                        raise IconCorpusError(
                            f"two rows claim the artifact {name!r}: "
                            f"{previous[0]}/{previous[1]} and {group.name}/{variant.name}"
                        )
                    claimed[name] = (group.name, variant.name, surface)
        return claimed


def _group(name: str, surface: Any, entry: Mapping[str, Any]) -> IconGroup:
    if surface not in SURFACES:
        raise IconCorpusError(
            f"group {name!r}: surface {surface!r} is not one of {list(SURFACES)!r}"
        )
    default_surface = str(surface)

    serves_raw = entry.get("serves")
    if serves_raw is None:
        serves = (default_surface,)
    else:
        if not isinstance(serves_raw, Sequence) or isinstance(serves_raw, str):
            raise IconCorpusError(f"group {name!r}: serves must be a list of surfaces")
        serves = tuple(str(item) for item in serves_raw)
        if not serves:
            raise IconCorpusError(f"group {name!r}: serves must not be empty")
        for item in serves:
            if item not in SURFACES:
                raise IconCorpusError(
                    f"group {name!r}: serves holds {item!r}, not one of {list(SURFACES)!r}"
                )
        if default_surface not in serves:
            raise IconCorpusError(
                f"group {name!r}: serves {list(serves)!r} omits the default surface "
                f"{default_surface!r}"
            )

    styles_raw = entry.get("styles")
    styles: tuple[str, ...] = ()
    if styles_raw is not None:
        if not isinstance(styles_raw, Sequence) or isinstance(styles_raw, str) or not styles_raw:
            raise IconCorpusError(f"group {name!r}: styles must be a non-empty list")
        styles = tuple(str(item) for item in styles_raw)

    surface_styles_raw = entry.get("surface_styles")
    surface_styles: dict[str, str] = {}
    if surface_styles_raw is not None:
        if not isinstance(surface_styles_raw, Mapping):
            raise IconCorpusError(
                f"group {name!r}: surface_styles must be a surface -> style mapping"
            )
        for key, value in surface_styles_raw.items():
            if key not in serves:
                raise IconCorpusError(
                    f"group {name!r}: surface_styles names {key!r}, which the group "
                    f"does not serve {list(serves)!r}"
                )
            if value not in styles:
                raise IconCorpusError(
                    f"group {name!r}: surface_styles maps {key!r} to {value!r}, not one "
                    f"of the declared styles {list(styles)!r}"
                )
            surface_styles[str(key)] = str(value)

    default_style: str | None = None
    default_style_raw = entry.get("default_style")
    if default_style_raw is not None:
        if not styles:
            raise IconCorpusError(
                f"group {name!r}: default_style is declared but the group has no styles"
            )
        if not isinstance(default_style_raw, str) or default_style_raw not in styles:
            raise IconCorpusError(
                f"group {name!r}: default_style {default_style_raw!r} is not one of "
                f"the declared styles {list(styles)!r}"
            )
        default_style = default_style_raw

    category_styles_raw = entry.get("category_styles")
    category_styles: dict[str, str] = {}
    if category_styles_raw is not None:
        if not isinstance(category_styles_raw, Mapping):
            raise IconCorpusError(
                f"group {name!r}: category_styles must be a bar|panel -> style mapping"
            )
        if not styles:
            raise IconCorpusError(
                f"group {name!r}: category_styles is declared but the group has no styles"
            )
        for key, value in category_styles_raw.items():
            if key not in ("bar", "panel"):
                raise IconCorpusError(
                    f"group {name!r}: category_styles names {key!r}, not a consumer "
                    f"category ('bar', 'panel')"
                )
            if value not in styles:
                raise IconCorpusError(
                    f"group {name!r}: category_styles maps {key!r} to {value!r}, not one "
                    f"of the declared styles {list(styles)!r}"
                )
            category_styles[str(key)] = str(value)

    substitutions_raw = entry.get("substitutions")
    substitutions: dict[str, str] = {}
    if substitutions_raw is not None:
        if not isinstance(substitutions_raw, Mapping):
            raise IconCorpusError(
                f"group {name!r}: substitutions must be a '<state>/<style>' -> style "
                f"or 'not_drawn' mapping"
            )
        for raw_key, raw_target in substitutions_raw.items():
            key = str(raw_key)
            state_part, sep, style_part = key.partition("/")
            if not sep or not state_part or not style_part or "/" in style_part:
                raise IconCorpusError(
                    f"group {name!r}: substitution key {key!r} must be "
                    f"'<state>/<style>'"
                )
            if styles and style_part not in styles:
                raise IconCorpusError(
                    f"group {name!r}: substitution key {key!r} names style "
                    f"{style_part!r}, not one of {list(styles)!r}"
                )
            target = str(raw_target)
            if target != "not_drawn" and styles and target not in styles:
                raise IconCorpusError(
                    f"group {name!r}: substitution {key!r} -> {target!r} must be "
                    f"'not_drawn' or one of {list(styles)!r}"
                )
            substitutions[key] = target

    style_mappings_raw = entry.get("style_mappings")
    style_mappings: dict[str, dict[str, str]] = {}
    if style_mappings_raw is not None:
        if not isinstance(style_mappings_raw, Mapping):
            raise IconCorpusError(
                f"group {name!r}: style_mappings must be a style -> token map mapping"
            )
        if not styles:
            raise IconCorpusError(
                f"group {name!r}: style_mappings is declared but the group has no styles"
            )
        for style, tokens_raw in style_mappings_raw.items():
            if style not in styles:
                raise IconCorpusError(
                    f"group {name!r}: style_mappings names style {style!r}, not one of "
                    f"the declared styles {list(styles)!r}"
                )
            if not isinstance(tokens_raw, Mapping):
                raise IconCorpusError(
                    f"group {name!r}: style_mappings[{style!r}] must be a token map"
                )
            style_mappings[str(style)] = {
                str(token): str(value) for token, value in tokens_raw.items()
            }

    variants_raw = entry.get("variants")
    if not isinstance(variants_raw, Sequence) or isinstance(variants_raw, str) or not variants_raw:
        raise IconCorpusError(f"group {name!r}: variants must be a non-empty list")

    variants: list[IconVariant] = []
    for index, raw in enumerate(variants_raw):
        if not isinstance(raw, Mapping):
            raise IconCorpusError(f"group {name!r}[{index}]: a variant must be a mapping")
        variant_name = raw.get("name")
        output = raw.get("output")
        template = raw.get("template")
        if not isinstance(variant_name, str) or not variant_name:
            raise IconCorpusError(f"group {name!r}[{index}]: variant has no name")
        if not isinstance(output, str) or not output:
            raise IconCorpusError(f"group {name!r}/{variant_name}: no output stem")
        if not isinstance(template, str) or not template:
            raise IconCorpusError(f"group {name!r}/{variant_name}: no template")
        variant_surface = raw.get("surface")
        if variant_surface is not None and variant_surface not in serves:
            raise IconCorpusError(
                f"group {name!r}/{variant_name}: surface {variant_surface!r} is not in "
                f"the group's serves {list(serves)!r}"
            )
        row_style = raw.get("style")
        if styles:
            if row_style is None:
                raise IconCorpusError(
                    f"group {name!r}/{variant_name}: the group declares styles {list(styles)!r}, "
                    f"so the row must declare its style"
                )
            if row_style not in styles:
                raise IconCorpusError(
                    f"group {name!r}/{variant_name}: style {row_style!r} is not one of "
                    f"the declared styles {list(styles)!r}"
                )
        row_state = raw.get("state", variant_name)
        variants.append(
            IconVariant(
                name=variant_name,
                output=output,
                template=template,
                state=str(row_state),
                style=str(row_style) if row_style is not None else "default",
                surface=str(variant_surface) if variant_surface is not None else None,
            )
        )

    return IconGroup(
        name=name,
        surface=default_surface,
        serves=serves,
        styles=styles,
        surface_styles=surface_styles,
        default_style=default_style,
        category_styles=category_styles,
        substitutions=substitutions,
        style_mappings=style_mappings,
        variants=tuple(variants),
    )


def project_document(
    document: Mapping[str, Any],
    surface: str,
    *,
    default_ink_tokens: Sequence[str] = (),
    defaults: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A copy of ``document`` ready for one surface render pass.

    The vocabulary ``defaults`` (``icons/mappings/defaults.yaml`` ``defaults:``
    map) fill every ``color_mappings`` key a group did not pin. The effective
    merge order is ``defaults < group < style_mappings[<variant's style>] <
    variant``: a group pin always wins over a default, a style layer overrides
    the group for every variant of that style, and variant maps are copied
    verbatim so a per-variant override remains the highest priority. The
    ``style_mappings`` layer is carried verbatim in the projected copy for the
    renderer to apply between group and variant; an absent ``style_mappings``
    key contributes no layer and leaves the projection unchanged.

    Every group that declares (or, through ``default_ink_tokens``/``defaults``,
    inherits) an :data:`INK_TOKENS` entry then gets that entry set to
    :data:`SURFACE_INK` for ``surface`` at group level. Group-level ink is
    re-derived by design; a variant-level ink pin is a genuine tint and is
    never re-derived.

    The copy is what the renderer reads for one surface pass; the caller keeps
    the original document as the manifest and hashing source.
    """
    if surface not in SURFACES:
        raise IconCorpusError(f"surface {surface!r} is not one of {list(SURFACES)!r}")
    ink = SURFACE_INK[surface]
    vocabulary = dict(defaults) if defaults is not None else {}
    inherited = set(default_ink_tokens) | set(vocabulary)
    projected = deepcopy(dict(document))
    for entry in projected.values():
        if not isinstance(entry, dict):
            continue
        color_mappings = entry.get("color_mappings")
        original = dict(color_mappings) if isinstance(color_mappings, Mapping) else {}
        paint = dict(original)
        # defaults < group: fill only the tokens the group did not pin. The
        # style_mappings layer stays verbatim beside this map so the renderer
        # resolves defaults < group < style_mappings[variant.style] < variant.
        for token, value in vocabulary.items():
            paint.setdefault(token, value)
        changed = paint != original
        for token in INK_TOKENS:
            if token in inherited or token in original:
                paint[token] = ink
                changed = True
        if changed:
            entry["color_mappings"] = paint
    return projected


def manifest_document(document: Mapping[str, Any]) -> dict[str, Any]:
    """The ``icons.json`` projection: every group verbatim + ``schemaVersion``.

    Nothing is dropped or renamed: the consumer gates `surface`, `serves`,
    `styles`, `surface_styles`, `category_styles`, `substitutions`,
    `style_mappings`, each row's `state`/`style`/`surface` and the pass-through
    data (`bar_mappings`, `color_mappings`, `template`, `output`). The group
    `style_mappings` block and every variant `style` are carried verbatim, the
    same way group `color_mappings` is.
    """
    if MANIFEST_SCHEMA_VERSION < 2:  # pragma: no cover - compile-time guard
        raise IconCorpusError("manifest schemaVersion must stay at 2 or above")
    manifest: dict[str, Any] = {"schemaVersion": MANIFEST_SCHEMA_VERSION}
    for name, entry in document.items():
        manifest[str(name)] = entry
    return manifest


def manifest_bytes(document: Mapping[str, Any]) -> bytes:
    """The consumer artifact bytes: ``indent=2``, sorted keys, trailing newline.

    This is the wire format `ags-platform`'s projection and the composition's
    drift script both use, so a manifest produced here round-trips byte-for-byte
    and a re-serialisation never buries a real change in formatting noise.
    """
    text = json.dumps(manifest_document(document), indent=2, sort_keys=True) + "\n"
    return text.encode("utf-8")
