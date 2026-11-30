---
id: BUG-023
title: "Seed refuses every generation because the vendored appearance schema predates surface.overlay"
kind: bug
status: in-progress
lane: 2
severity: high
links:
  openspec: none
  bmad: none
worktree: .worktrees/BUG-023/
branch: ticket/BUG-023-overlay-surface-role
repro: "`uv run python -c \"import tomllib; from pathlib import Path; from runtime.adapters.skin_expander import validate_v2_manifest; p=Path('/home/inumaki/.local/share/dotfiles/skins/manifests/terminal-host.toml'); validate_v2_manifest(tomllib.loads(p.read_text()), 'terminal-host', p)\"`"
observed: "`ValueError: skin manifest is not a v2 appearance manifest: data.groups.surface must not contain {'overlay'} properties: /home/inumaki/.local/share/dotfiles/skins/manifests/terminal-host.toml` — the runtime vendors the contracts v0.13.0 appearance schemas, which reject the optional `surface.overlay` role that the dotfiles-assets v1.2.0 skin manifest authors."
expected: "The runtime validates the real overlay-bearing `terminal-host.toml` through the same `appearance_manifest_validator` the seed uses, resolves its tokens, and refuses an unknown group property. The vendored schemas and `cli-invocation-contract` pin move to contracts v0.14.0."
---

# Seed refuses every generation on `surface.overlay`

## Triage

- `kind: bug` — the vendored `appearance-manifest` schema is pinned at
  contracts v0.13.0 while the installed assets manifest already authors the
  additive v0.14.0 `surface.overlay` role. Validation fails closed, so the
  seed cannot publish any appearance generation.
- `lane: 2` — bounded contracts vendoring + pin bump + regression test; no
  OpenSpec change.
- `severity: high` — every seed refuses; no new generation is published.
- `Guard:` `bash scripts/worktree-guard.sh check-clean` returned 0 on main
  (`d430e1d`) before `create BUG-023 overlay-surface-role`.

## Evidence

- `Evidence:` live manifest
  `/home/inumaki/.local/share/dotfiles/skins/manifests/terminal-host.toml:40-48`
  authors `[groups.surface.overlay]`.
- `Evidence:` contracts `v0.14.0` (tag object
  `7fa78e1de665eda2653af1295a23325d3fcc66b6`, commit `2b4a662`) adds only the
  optional `overlay` property + `overlayRole` definition to
  `schemas/appearance-manifest.schema.json` and
  `schemas/appearance-json.schema.json`.
- `Evidence:` the runtime vars
  `src/runtime/adapters/appearance.py:1` and
  `src/runtime/adapters/skin_expander.py:375` name contracts v0.12.0; its
  `CONTRACT_PIN` is the v0.12.0 tag object and its
  `cli-invocation-contract` pin is v0.13.0.

## Repro

```bash
uv run python - <<'PY'
import tomllib
from pathlib import Path
from runtime.adapters.skin_expander import validate_v2_manifest
p = Path("/home/inumaki/.local/share/dotfiles/skins/manifests/terminal-host.toml")
validate_v2_manifest(tomllib.loads(p.read_text()), "terminal-host", p)
PY
```

## Observed

`ValueError: skin manifest is not a v2 appearance manifest:
data.groups.surface must not contain {'overlay'} properties`.

## Expected

- The vendored conformance and embedded `appearance-manifest` /
  `appearance-json` schemas are byte-identical to contracts v0.14.0.
- `CONTRACT_PIN` is the contracts v0.14.0 annotated tag object and
  `cli-invocation-contract` is pinned at v0.14.0.
- A byte-copy fixture of the real overlay-bearing manifest validates through
  the seed's validator and resolves a v2 token document.
- An unknown group property still fails closed; a non-overlay manifest still
  resolves and expands.

## Fix notes

Copy the two additive schemas into `contracts/schemas/` and
`src/runtime/adapters/schemas/`, move `CONTRACT_PIN`, bump the
`cli-invocation-contract` pin (and `uv.lock`), update the contract-version
docstrings, and add the regression test. No composition/assets/AGS edit and
no apply in this slice.
