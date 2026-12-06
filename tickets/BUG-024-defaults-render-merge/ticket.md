---
id: BUG-024
title: "Converge fails when a template token is declared only in the icon vocabulary defaults"
kind: bug
status: done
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

## Outcome (2026-12-05)

**Worktree:** `.worktrees/BUG-024/`
**Branch:** `ticket/BUG-024-defaults-render-merge`
**Commits:** `bd1ecc4` (ticket + INDEX plan), `9310dce` (defaults merge +
hash + tests + 1.7.3 metadata), this ticket-close commit.
**Tag:** `v1.7.3` (annotated) after green gates.

### Delivered

| Path | What changed |
| --- | --- |
| `src/runtime/domain/icon_corpus.py` | `project_document(..., defaults=...)` merges the vocabulary under group pins (`defaults < group < variant`); variant maps verbatim; surface ink forcing unchanged |
| `src/runtime/adapters/itr_adapter.py` | reads `defaults.yaml`, passes it into the projection, and hashes a mapping file via `icon_mappings_hash`; legacy pre-surface path unchanged |
| `src/runtime/adapters/hashing.py` | new `icon_mappings_hash`: dir -> `canonical_hash_dir`; file -> `sha256("icons.mappings.v1\n" + mapping + "\x00" + defaults)`; no sibling defaults keeps the legacy file hash |
| `src/runtime/application/derive.py` | `ensure_icons` / `expected_icons_hash` hash through `icon_mappings_hash` |
| `src/runtime/adapters/invalidation.py` | recompute uses `icon_mappings_hash`, so a defaults edit is stale icons input |
| `tests/unit/test_icon_corpus.py` | defaults fill an unpinned token; group and variant pins win; manifest bytes unchanged |
| `tests/unit/test_itr_adapter_surfaces.py` | strict in-process renderer (no defaults merge, like real itr); defaults-only token renders; group pin wins; entry key changes on defaults edit; manifest unchanged |
| `tests/unit/test_hashing.py` | key combines file + defaults; defaults edit invalidates; no-defaults + dir parity |
| `tests/unit/test_invalidation_query_adapter.py` | defaults edit stales `icons` only |
| `tests/integration/test_itr_surface_render_integration.py` | real `itr` renders a `COLOR_BACKGROUND` token declared only in defaults |
| `pyproject.toml` / `uv.lock` / `src/runtime/__init__.py` | `1.7.3` |
| `CHANGELOG.md` / `README.md` | `1.7.3` notes |

### Verification

| Claim | Command | Result |
| --- | --- | --- |
| Full gate set | `make gates` | PASS — `2691 passed, 3 skipped, 13 deselected`; contracts-check `58 passed, 1 skipped`; lint/lock/docs clean |
| Workflow parity | `make ci-gates-parity` | PASS |
| Real itr defaults-only render | `uv run pytest -q tests/integration/test_itr_surface_render_integration.py -k token_declared_only_in_defaults` | `1 passed, 1 deselected` |
| Live before (pre-fix) | projected live `wifi` group + real `itr render` | exit 1 — `Placeholder '{{COLOR_BACKGROUND}}' has no entry in color_mappings` |
| Live after (fix) | same projection with `defaults=` + real `itr render` | exit 0 — 8 SVGs, 0 unsubstituted, all 8 carry the background role |
| Fast suite | `make test` | `2691 passed, 3 skipped, 13 deselected` |

### Pin

`dotfiles-v3` composition: `{name: dotfiles-runtime, repo: …, tag: v1.7.3}`.
