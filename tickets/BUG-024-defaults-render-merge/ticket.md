---
id: BUG-024
title: "Converge fails when a template token is declared only in the icon vocabulary defaults"
kind: bug
status: in-progress
lane: 2
severity: high
links:
  openspec: none
  bmad: none
worktree: .worktrees/BUG-024/
branch: ticket/BUG-024-defaults-render-merge
repro: "`uv run pytest -q tests/integration/test_itr_surface_render_integration.py -k token_declared_only_in_defaults` (before the fix: `RuntimeError: itr render failed (exit 1): Error: Placeholder '{{COLOR_BACKGROUND}}' has no entry in color_mappings`)"
observed: "Every converge fails after unpinning `COLOR_BACKGROUND` from the `wifi` badge rows: the per-surface projected mapping copy handed to `itr` carries only group/variant `color_mappings` plus the forced surface ink, so the vocabulary default declared in `icons/mappings/defaults.yaml` never reaches the renderer. `itr` exits 1 with `Placeholder '{{COLOR_BACKGROUND}}' has no entry in color_mappings`."
expected: "The projected render copy merges `defaults.yaml` under group/variant pins (`defaults < group < variant`) and the icons input hash covers `defaults.yaml`, so a defaults-only token renders and a vocabulary edit invalidates the icons entry. The manifest (`icons.json`) and the corpus-hash source stay the authored document; the legacy pre-surface path is unchanged."
---

# Converge fails when a template token is declared only in the icon vocabulary defaults

## Triage

- `kind: bug` — the runtime's per-surface render projection drops the
  vocabulary defaults, so a template token declared only in
  `icons/mappings/defaults.yaml` fails closed in `itr`.
- `lane: 2` — bounded adapter/domain fix + hash inclusion + regression tests;
  no OpenSpec change.
- `severity: high` — every converge fails once a badge template uses a default
  token that no group/variant pins.
- `Guard:` `bash scripts/worktree-guard.sh check-clean` returned 0 on main
  (`603e836`) before `create BUG-024 defaults-render-merge`.

## Evidence

- `Evidence:` live corpus
  `/home/inumaki/.local/share/dotfiles/icon-mappings/defaults.yaml:18-27`
  declares `COLOR_BACKGROUND: surface`, `COLOR_SECONDARY: secondary` and
  `COLOR_ACCENT: primary`; the `wifi` group
  (`icons.yaml:642-718`) pins neither `COLOR_BACKGROUND` nor a group
  `COLOR_FOREGROUND`.
- `Evidence:` `src/runtime/domain/icon_corpus.py:290-333` (pre-fix)
  projected only group/variant `color_mappings` + the forced ink tokens, and
  `src/runtime/adapters/itr_adapter.py:584-640` (pre-fix) read defaults only
  for the ink-token list, never as a `color_mappings` source.
- `Evidence:` pre-fix manual reproduction against the live spine:
  `Placeholder '{{COLOR_BACKGROUND}}' has no entry in color_mappings`, exit 1,
  for the projected `wifi` group on the wallpaper surface.

## Repro

```bash
uv run pytest -q tests/integration/test_itr_surface_render_integration.py \
  -k token_declared_only_in_defaults
```

The pre-fix equivalent against the live spine projects the `wifi` group with
`project_document(..., default_ink_tokens=("COLOR_FOREGROUND",))` and runs real
`itr render`, which exits 1 on `COLOR_BACKGROUND`.

## Observed

`RuntimeError: itr render failed (exit 1): Error: Placeholder
'{{COLOR_BACKGROUND}}' has no entry in color_mappings`.

## Expected

- The per-surface projection merges the `defaults:` map into each group's
  `color_mappings` for keys the group did not pin; variant maps stay verbatim
  (`defaults < group < variant`). Surface ink forcing and variant ink pins keep
  today's behaviour.
- The icons input hash includes `defaults.yaml`, so a vocabulary edit is a new
  icons entry (and reconcile sees the input move). Both the adapter key and the
  derivation/invalidation recompute use the one helper.
- The manifest and the original corpus document are unchanged by the merge.
- A real-`itr` integration test proves the defaults-only token renders.

## Fix notes

Root cause: the render projection was built from `icons.yaml` alone while the
corpus contract treats `defaults.yaml` as part of the rendered vocabulary. Fix
by passing the parsed defaults into `project_document` and by hashing the
mapping file together with its sibling `defaults.yaml`
(`hashing.icon_mappings_hash`). Regression coverage: domain projection
precedence, adapter entry-key inclusion, manifest immutability, and a real
`itr` render of a defaults-only token.
