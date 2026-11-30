---
id: REQ-149
title: "Per-surface icon rendering and the one icons.json producer"
kind: requirement
status: in-progress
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
surface's ink. Two gaps sit in this repo:

1. **The runtime renders one bare artifact per row.** `ItrAdapter` invokes
   `itr render` once and returns whatever stems the corpus declares. A group
   that serves `wallpaper` + `dark-glass` therefore has no
   `<stem>@<surface>.svg` artifact at all, and no surface ink: the wallpaper ink
   is baked into every row. `ags-platform` v1.4.0 resolves
   `(group, surface, state) -> row -> <stem>@<surface>.svg` from
   `$XDG_STATE_HOME/dotfiles/current/icons`, so today every surface-aware call
   site resolves to `no-artifact`.

   Evidence: `src/runtime/adapters/itr_adapter.py:render` (one subprocess, one
   `artifact_hashes` map, no surface term); `dotfiles-assets@v1.1.1`
   `icons/mappings/icons.yaml` (5 of 23 groups serve two surfaces: battery,
   bluetooth, microphone, power-menu, volume);
   `ags-platform@v1.4.0` `ports/icon-source.ts:iconArtifactName`.

2. **`icons.json` has no producer in the toolchain.** The composition script
   `dotfiles-v3/scripts/sync-icons-manifest.py` carries only
   `("variants", "color_mappings", "bar_mappings")` per group, so a manifest it
   writes drops `surface`/`serves`/`styles`/`surface_styles` and each row's
   `state`/`style`. `ags-platform` v1.4.0's gate then refuses the artifact
   (`"surface" is missing`), which is the documented dead-widget failure.
   Nothing in the runtime writes the manifest either.

   Evidence: `dotfiles-v3/scripts/sync-icons-manifest.py:CARRY`; the
   before/after gate runs in *Evidence* below.

## Requirement

1. **Per-surface render.** For every group whose `serves` lists more than one
   surface, render every row once per served surface with that surface's ink
   (`wallpaper -> on_backdrop`; `dark-glass`/`solid -> on_surface`) and publish
   it as `<output stem>@<surface>.svg`. Single-surface groups keep today's bare
   `<output stem>` names byte-identically (wlogout's CSS references never move).
   A row's own `surface` override narrows the surfaces it renders on.
2. **Resolved rows, not a naming convention.** `styles`/`surface_styles` are
   consumed as declared data (`style = surface_styles[surface] else styles[0]`
   is the *consumer's* selection; the runtime renders the full `state x style`
   grid so any surface selection has an artifact) and each row's `state`/`style`
   is carried into the manifest verbatim.
3. **One producer.** The runtime emits `icons.json` from the same mapping file
   it rendered (the one it hashed into the icons entry), as a hashed artifact of
   that icons layer, so it is published at
   `<state>/current/icons/icons.json` under the same generation lifecycle as the
   SVGs it names. No spine write, no app-tag write
   (`<install>/config/ags` is the immutable bar unit; the engine's migration
   sweep deletes runtime artifacts from tags). A `schema_major 1` corpus keeps
   today's single-render path and emits no manifest.
4. **Consumer-gated.** The produced manifest passes `ags-platform` v1.4.0's
   gate: `readIconManifest` + `readIconGroup` for every group, and the
   `(group, surface, state-key)` chain resolves the surface's row.
5. **Pins + release.** `dotfiles-assets` and `itr` pins are consumed (not
   edited here); the composition pin values are reported, not changed. Green
   `make gates`, annotated tag, merge.

Out of scope: the corpus, `ags-platform`, `ags-bar`/app call sites, every
composition file, and the retirement of
`dotfiles-v3/scripts/sync-icons-manifest.py` (that is a `dotfiles-v3` edit and
lands with the pin bump that makes this producer live).

## Acceptance

- [ ] Multi-surface groups render `<stem>@<surface>.svg` per served surface
      with that surface's ink; a variant `surface` override renders only there.
- [ ] Single-surface groups keep bare names and byte-identical output.
- [ ] `icons.json` is emitted from the rendered mapping file, recorded in the
      icons entry's `artifact_hashes`, and survives
      `verify_entry`/`populate_via_staging` (no unrecorded file, no digest
      drift).
- [ ] A fixture corpus renders `bluetooth` to the `@wallpaper`/`@dark-glass`
      rune+badge artifacts and `network` to bare names; a flipped
      `surface_styles` resolves the flipped style with no re-render.
- [ ] The produced manifest passes `ags-platform` v1.4.0's gate (cross-repo
      check, skips without the sibling checkout).
- [ ] `make gates` green; annotated tag; branch merged; pin values reported.

## Evidence / verify

| Claim | Command | Result |
| --- | --- | --- |
| Before: the composition producer's `CARRY` manifest is rejected | `node gate2.mjs carry-only.json` (platform v1.4.0 gate + per-group `readIconGroup`) | `IconManifestError: icons manifest group "app-icons": "surface" is missing, expected one of wallpaper, dark-glass, solid` |
| Before: the runtime emits one bare artifact per row, no surface term | `src/runtime/adapters/itr_adapter.py:render` | one `itr render`, `artifact_hashes` keys are row stems only |
| Projection format is byte-stable | `python3` `json.dumps({"schemaVersion":2, **groups}, indent=2, sort_keys=True)+"\n"` vs `dotfiles-assets@v1.1.1` | produced manifest accepted by the platform gate |
| Default map resolves rune/badge per surface | `node gate2.mjs` on the v1.1.1 projection | `wallpaper -> bluetooth-on@wallpaper.svg`, `dark-glass -> bluetooth-on-badge@dark-glass.svg`, `solid -> wrong-surface` |
| Flipped `surface_styles` resolves the flipped style | same script on the flipped projection | `wallpaper -> bluetooth-on-badge@wallpaper.svg`, `dark-glass -> bluetooth-on@dark-glass.svg` |

(Filled in with the implementation's own gate/run output below.)

## Commits

| Commit | Subject |
| --- | --- |
| this commit | `tickets: file REQ-149 per-surface rendering + manifest producer` |

## Pin values (reported, not edited)

- `dotfiles-runtime` (this repo): tag produced by this slice.
- `dotfiles-v3/dotfiles/provisioning/cli-tools.yaml`: `itr: v0.5.0` (unchanged),
  `dotfiles-runtime: v1.6.4` -> this tag.
- `dotfiles-v3/dotfiles/provisioning/program-tuple.yaml`: `dotfiles-assets`
  must move to `v1.1.1` and `ags-platform` to `v1.4.0` for this slice to be
  visible; neither file is edited here.
