---
id: REQ-149
title: "Per-surface icon rendering and the one icons.json producer"
kind: requirement
status: done
lane: 2
links:
  openspec: dotfiles-v3/openspec/changes/add-icon-workbench (slice 6, tasks §6)
  bmad: none
worktree: .worktrees/REQ-149/
branch: ticket/REQ-149-icon-manifest-producer
---

# Per-surface icon rendering and the one `icons.json` producer

## Why

REQ-149 slice 6 (`dotfiles-v3/openspec/changes/add-icon-workbench`, design §3,
§5, §8 item 6) makes the icon **surface** a render dimension: a group declares
`surface` + `serves`, a styled group declares `styles` and `surface_styles`,
and the artifact for a multi-surface group is `<stem>@<surface>.svg` with that
surface's ink. Two gaps sat in this repo:

1. **The runtime rendered one bare artifact per row.** `ItrAdapter` invoked
   `itr render` once and returned whatever stems the corpus declared. A group
   serving `wallpaper` + `dark-glass` had no `<stem>@<surface>.svg` artifact and
   no surface ink: the wallpaper ink was baked into every row. `ags-platform`
   v1.4.0 resolves `(group, surface, state) -> row -> <stem>@<surface>.svg`
   from `$XDG_STATE_HOME/dotfiles/current/icons`, so every surface-aware call
   site resolved to `no-artifact`.
2. **`icons.json` had no producer in the toolchain.** The composition script
   `dotfiles-v3/scripts/sync-icons-manifest.py` carries only
   `("variants", "color_mappings", "bar_mappings")`, so its output drops
   `surface`/`serves`/`styles`/`surface_styles` and each row's `state`/`style`;
   `ags-platform` v1.4.0's gate refuses it. Nothing in the runtime wrote the
   manifest either.

## Requirement

1. **Per-surface render.** For every group whose `serves` lists more than one
   surface, render every row once per served surface with that surface's ink
   (`wallpaper -> on_backdrop`; `dark-glass`/`solid -> on_surface`) and publish
   it as `<output stem>@<surface>.svg`. Single-surface groups keep today's bare
   names byte-identically. A row's own `surface` override narrows the surfaces
   it renders on.
2. **Resolved rows, not a naming convention.** `styles`/`surface_styles` are
   consumed as declared data. The runtime renders the full `state x style` grid
   on every served surface — the consumer's selection
   (`surface_styles[surface] else styles[0]`) then always has its artifact, and
   flipping the map is a zero-render change. Each row's `state`/`style` is
   carried into the manifest verbatim.
3. **One producer.** The runtime emits `icons.json` from the same mapping file
   it rendered (the one it hashed into the icons entry), as a recorded
   `artifact_hashes` entry of that icons layer, published at
   `<state>/current/icons/icons.json` under the same generation lifecycle as the
   SVGs it names. No spine write, no app-tag write. A `schema_major 1` corpus
   keeps the single-render path and emits no manifest.
4. **Consumer-gated.** The produced manifest passes `ags-platform` v1.4.0's
   gate (`readIconManifest` + `readIconGroup` per group), and every
   `(group, surface, state)` resolution names an artifact that exists.
5. **Stale entry cannot masquerade as current.** The icons entry key does not
   fold the renderer's output shape, so a pre-surface entry at the same key is
   evicted and re-rendered instead of served as a hit.
6. **Pins + release.** Composition pins are reported, not edited. Green
   `make gates`, annotated tag, merge.

Out of scope: the corpus, `ags-platform`, `ags-bar`/app call sites, every
composition file, and retiring `dotfiles-v3/scripts/sync-icons-manifest.py`
(a `dotfiles-v3` edit that belongs with the pin bump).

## Acceptance

- [x] Multi-surface groups render `<stem>@<surface>.svg` per served surface with
      that surface's ink; a variant `surface` override renders only there.
- [x] Single-surface groups keep bare names and byte-identical output.
- [x] `icons.json` is emitted from the rendered mapping file, recorded in the
      icons entry's `artifact_hashes`, and survives the entry's unrecorded-file
      check (`cache.match_entry_artifacts`).
- [x] A fixture corpus renders `bluetooth` to the `@wallpaper`/`@dark-glass`
      rune+badge artifacts and `network` to bare names; a flipped
      `surface_styles` resolves the flipped style with no re-render.
- [x] The produced manifest passes `ags-platform` v1.4.0's gate on the REAL
      v1.1.1 corpus (23 groups, 135/135 resolutions).
- [x] A legacy (manifest-less) entry for a v2 corpus is evicted; a current one
      is a hit; a pre-surface corpus keeps directory-existence as the check.
- [x] `make gates` green; annotated tag; branch merged; pin values reported.

## Evidence / verify

Run from `.worktrees/REQ-149/`, branch `ticket/REQ-149-icon-manifest-producer`,
base `7718a21` (main, `v1.6.4`).

| Claim | Command | Result |
| --- | --- | --- |
| Before: the composition producer's `CARRY` manifest is refused by the consumer | `ags-platform` v1.4.0 `readIconManifest`+`readIconGroup` on a `CARRY`-only projection | `IconManifestError: icons manifest group "app-icons": "surface" is missing, expected one of wallpaper, dark-glass, solid`; script exit 1 |
| Full gates | `make gates` | exit 0 — `test` 2675 passed, 3 skipped, 12 deselected; `lint` All checks passed; `contracts-check` 58 passed, 1 skipped; `hermetic` 2675 passed; `lock-check` Resolved 26 packages; `docs-check` silent |
| New unit suites | `uv run pytest -q tests/unit/test_icon_corpus.py tests/unit/test_itr_adapter_surfaces.py tests/unit/test_derive_icons_entry_current.py` | `46 passed` |
| Real-renderer integration proof (real itr v0.5.0 + the v1.1.1 bluetooth art) | `DOTFILES_ICON_TEMPLATES_DIR=<assets>/icons/templates ITR_BIN=<itr>/.venv/bin/itr uv run pytest -q tests/integration/test_itr_surface_render_integration.py` | `1 passed` — 8 artifacts (`bluetooth-on/-off` × `@wallpaper`/`@dark-glass`, `bluetooth-on/-off-badge` × both), on_backdrop only in the wallpaper pass, on_surface only in the dark-glass pass, `primary` kept in the badge rows |
| Whole v1.1.1 corpus renders through the production path | adapter render with the real itr + a palette whose `on_surface` is `#123456` | `156` SVGs + `icons.json` = `157` hashed artifacts; e.g. `bluetooth-on@wallpaper.svg` stroke `#171d1e` vs `bluetooth-on@dark-glass.svg` stroke `#123456`; `volume-max@wallpaper.svg` fill `#171d1e` vs `@dark-glass` `#123456`; `wifi-full-default.svg` (single-surface) stays bare; `bluetooth-on-badge@dark-glass.svg` fill `#006875` (primary tint); `power-menu-default@solid.svg` present |
| Produced manifest passes the real consumer gate + resolves every state | `uv run python scripts/icon-manifest-platform-check.py --manifest <icons dir>/icons.json` | `gate OK: schemaVersion=2 groups=23`; `chain OK: 135/135 (group, surface, state) resolutions resolved`; exit 0 |
| Flipped `surface_styles` resolves the flipped style without re-render | same script on the same artifacts with `bluetooth.surface_styles = {wallpaper: badge, dark-glass: rune}` | `135/135` exit 0 (the full grid already published `bluetooth-on-badge@wallpaper.svg` and `bluetooth-on@dark-glass.svg`) |
| The chain check is not vacuous | delete `bluetooth-on@dark-glass.svg` from the flipped artifact set | `chain OK: 134/135`; `BLANK bluetooth/dark-glass/bluetooth-on: artifact missing bluetooth-on@dark-glass.svg`; exit 1 |
| Manifest carries the v2 fields verbatim | `python3 -c` on the produced `icons.json` | `schemaVersion 2`, 23 groups, `bluetooth.surface_styles = {'dark-glass': 'badge', 'wallpaper': 'rune'}`, row styles `['rune', 'rune', 'badge', 'badge']` |
| Byte format matches the consumer projection | `tests/unit/test_icon_corpus.py::…::test_bytes_are_the_consumer_wire_format` | `indent=2`, sorted keys, trailing newline |

Reproduce the whole-corpus render:

```console
uv run python <script using ItrAdapter(templates_dir=assets/icons/templates,
  mappings_path=assets/icons/mappings/icons.yaml, palette_cache_dir=<palette entry>)>
uv run python scripts/icon-manifest-platform-check.py --manifest <out>/icons.json
```

## Files changed

| Path | What |
| --- | --- |
| `src/runtime/domain/icon_corpus.py` (new) | corpus model, surface resolution, artifact naming, ink projection, manifest projection/bytes |
| `src/runtime/adapters/itr_adapter.py` | `load_corpus_document`/`expected_manifest`; one render pass per served surface; assembly; manifest emission; `_invoke` extracted |
| `src/runtime/application/derive.py` | `_icons_entry_is_current` + eviction of a manifest-less/stale icons entry |
| `src/runtime/domain/models.py` | `IconsArtifacts` keys now name `<stem>@<surface>.svg` and `icons.json` |
| `scripts/icon-manifest-platform-check.py` (new) | optional cross-repo consumer gate + chain check (skips without node/checkout) |
| `tests/unit/test_icon_corpus.py` (new) | 25 tests: detection, styles, naming, projection, manifest bytes |
| `tests/unit/test_itr_adapter_surfaces.py` (new) | 16 tests: artifacts, ink, manifest, flip, legacy, fail-loud |
| `tests/unit/test_derive_icons_entry_current.py` (new) | 5 tests: entry currency/eviction |
| `tests/integration/test_itr_surface_render_integration.py` (new) | real itr + real bluetooth art proof |
| `pyproject.toml`, `uv.lock` | `PyYAML>=6.0` dependency; version `1.7.0` |
| `README.md`, `CHANGELOG.md`, `docs/ARCHITECTURE.md` | release notes + the surface/producer contract |

## Commits

| Commit | Subject |
| --- | --- |
| `b505866` | `tickets: file REQ-149 per-surface rendering + manifest producer` |
| `9e68d2a` | `feat(REQ-149): per-surface icon rendering + the one icons.json producer` |
| `fd0bb2f` | `feat(REQ-149): evict a pre-surface icons entry at the same key` |
| `06c9782` | `docs(REQ-149): close with the 1.7.0 evidence` |
| this commit | `docs(REQ-149): correct the corpus-pin claim; release 1.7.1` |

## Rollout (composition, not edited here)

- The artifact-name change is gated on the CORPUS's ``schema_major``, not on
  this tag. ``dotfiles-assets v1.0.0`` — the pin in place when this slice
  landed — is ALREADY ``schema_major 2``: all 23 groups declare ``surface`` and
  four serve two surfaces (battery, microphone, power-menu/wallpaper+solid,
  volume). ``v1.1.1`` adds ``bluetooth`` to that set and gives it
  ``styles``/``surface_styles``. Only a corpus BEFORE ``v1.0.0`` is
  `schema_major 1` and receives the pre-surface single render.
- So the pin bump is a visible change on its own: those four groups stop
  publishing bare stems and start publishing `@<surface>` names. It must land
  as one composition move with `ags-platform v1.4.0` and the slice-7 call-site
  migration; an un-migrated caller asking for the bare stem then resolves to
  nothing.
- The icons layer's eviction guard covers the hosts that already cached a
  v1.0.0 entry under this runtime: the entry key does not fold the renderer's
  output shape, so the first run after the pin bump re-renders instead of
  serving the bare-name entry as a hit.
- The one-producer switch tells `dotfiles-v3` to retire
  `scripts/sync-icons-manifest.py` (and its `CARRY` tuple) in the same move; the
  runtime's `current/icons/icons.json` is the artifact to point at.
- `ags-platform`'s registry still `import`s a bundled `icons.json`; reading the
  runtime artifact is a consumer-side change (slice 7), not a runtime one.

## Pin values (reported, not edited)

```text
dotfiles-v3/dotfiles/provisioning/cli-tools.yaml
  itr:              v0.5.0   (unchanged; per-surface work lives in the runtime)
  dotfiles-runtime: v1.6.4 -> v1.7.0   (this tag)

dotfiles-v3/dotfiles/provisioning/program-tuple.yaml
  ags-platform:     v1.2.0 -> v1.4.0   (needed for the chain + gate)
  contracts:        v0.14.0 (no move)
  dotfiles-assets:  v1.0.0 -> v1.1.1   (needed for the v2 corpus)
```

No composition file was edited here.

## Status

Complete on `ticket/REQ-149-icon-manifest-producer`, worktree
`.worktrees/REQ-149/`, base `7718a21` (main, `v1.6.4`). Closeout commit tagged
`v1.7.0` and merged to `main`. No other-repo edit and no composition pin edit.
