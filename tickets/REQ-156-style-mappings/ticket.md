---
id: REQ-156
title: "Icon corpus carries style_mappings through projection, rendering and manifest"
kind: requirement
status: in-progress
lane: 2
links:
  openspec: none
  bmad: none
worktree: .worktrees/REQ-156/
branch: ticket/REQ-156-style-mappings
---

# Icon corpus carries `style_mappings` through projection, rendering and manifest

Slice 3 of the approved cross-repo feature "persistent style-level color
mappings" (`PLAN-icon-style-colors-2026-12-21.md` §2, §5, §8, §10).

## Requirement

`dotfiles-assets v2.1.0` (schema_major 3) adds the optional group key
`style_mappings: {<style>: {TOKEN: value}}` with merge order
`defaults.yaml < group color_mappings < style_mappings[<variant's style>] <
variant color_mappings`. `icon-templates-renderer v0.7.5` resolves that style
layer in `itr render`. The runtime must carry the layer through every path it
owns:

1. `domain.icon_corpus.project_document` keeps the projected render copy's
   effective precedence `defaults < group < style_mappings[variant.style] <
   variant`; absent `style_mappings` is a byte-for-byte no-op.
2. `domain.icon_corpus.manifest_document` / `manifest_bytes` carry the group
   `style_mappings` block and each variant's `style` verbatim, like every other
   pass-through group field.
3. `adapters.itr_adapter._render_surfaces` hands the projected copy (with
   `style_mappings` intact) to the pinned `itr` v0.7.5 renderer; no new CLI
   args.
4. Cache invalidation/hash paths cover `style_mappings` edits because the
   mapping document bytes are already the hash input.
5. Tests prove precedence, absence no-op, manifest pass-through and adapter
   rendering with a style-aware renderer.

## Evidence

- `Evidence:` `dotfiles-assets v2.1.0` `icons/schema.json`
  `shape.group_entry.style_mappings` + `shape.merge_order.lowest_to_highest`:
  `defaults.yaml -> group color_mappings -> style_mappings[<variant's style>] ->
  variant color_mappings`.
- `Evidence:` `icon-templates-renderer v0.7.5`
  `src/icon_templates_renderer/domain/models.py:49-62`
  `IconGroup.resolve_mappings` merges `{**base, **group, **style_layer,
  **variant}`; `adapters/icon_renderer.py:109` calls it per variant.
- `Evidence:` runtime pre-change `src/runtime/domain/icon_corpus.py:376-421`
  deep-copies the whole document and only merges `defaults` into group
  `color_mappings`; `style_mappings` passes through untouched (it was not
  parsed into `IconGroup` and had no test locking it). `manifest_document`
  (`:424-437`) copies each group entry verbatim, so `style_mappings` and
  variant `style` pass through; no manifest whitelist exists to extend.
- `Evidence:` runtime pins no `itr` package: `pyproject.toml`
  `[tool.uv.sources]` pins only `cli-output` and `cli-invocation-contract`;
  `itr` is a subprocess CLI pinned in `dotfiles-v3`
  `dotfiles/provisioning/cli-tools.yaml` (slice 5). Nothing to bump here.
- `Evidence:` `rg -n "color_mappings" src/` pre-change hits only
  `src/runtime/domain/icon_corpus.py` (projection); hashing/invalidation use
  `icon_mappings_hash` over the raw mapping file + sibling `defaults.yaml`, so
  a `style_mappings` edit is already a new icons entry key.

## Acceptance

- [ ] `IconGroup` parses and validates the optional `style_mappings` block
      (declared style keys, group must declare `styles`, token maps).
- [ ] `project_document` preserves `style_mappings` and variant maps; the
      effective order is `defaults < group < style_mappings[variant.style] <
      variant`; absent `style_mappings` changes nothing.
- [ ] `manifest_document` / `manifest_bytes` include group `style_mappings` and
      variant `style` verbatim.
- [ ] `ItrAdapter` renders through a style-aware renderer with the style layer
      applied; manifest artifact records the style block.
- [ ] `make gates` green; release `2.0.3` tagged and pushed.
