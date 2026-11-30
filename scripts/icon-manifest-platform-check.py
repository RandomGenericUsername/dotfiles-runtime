#!/usr/bin/env python3
"""icon-manifest-platform-check -- the produced icons.json against the REAL gate.

WHY THIS EXISTS (REQ-149 slice 6). The icons manifest has exactly one producer:
the runtime's icon render (``ItrAdapter`` writes ``icons.json`` into the icons
layer from the same mapping file it rendered, so it is published at
``<state>/current/icons/icons.json``). This script is the proof that the
produced artifact is consumable, not just well-formed:

  1. ``readIconManifest`` - the reserved ``schemaVersion`` is ``2``.
  2. ``readIconGroup`` for EVERY group - ``surface``/``serves``/``styles``/
     ``surface_styles`` and each row's ``state``/``style``/``surface`` are
     gated exactly as the AGS registry gates them at import time.
  3. THE CHAIN. For every group, every surface it serves and every state its
     ``bar_mappings.states`` table names, the real chain
     (``iconByStateKey`` -> ``bar_mappings`` -> ``surface_styles[surface] ??
     styles[0]`` -> row -> artifact) must resolve to a file that EXISTS in the
     icons directory. A new variant that renders but never resolves (the
     documented dead-widget failure) fails here.

It is a CROSS-REPO check, so it skips (exit 0) without node or an
``ags-platform`` checkout, exactly like ``scripts/contract-pin-check.py``: a
stock runner has no sibling checkout. It is not a member of ``make gates``.

Usage:
    scripts/icon-manifest-platform-check.py [--manifest PATH] [--threshold N]
                                            [--platform DIR]

    --manifest   the produced manifest (default: <state>/dotfiles/current/icons/icons.json
                 from XDG_STATE_HOME)
    --platform   the ags-platform checkout (default: $AGS_PLATFORM_DIR, else a
                 sibling ../ags-platform of this repo)

Artifacts are looked for next to the manifest, i.e. the icons layer itself.
Exit 0 = the manifest passes the consumer gate and every state resolves to an
existing artifact. Exit 1 = a violation. Exit 0 with a SKIP line = no node /
no platform checkout / no manifest on this host.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent

_HARNESS = r"""
import { readFileSync, existsSync } from "node:fs"
import { pathToFileURL } from "node:url"

const [manifestPath, artifactsDir, platformDir] = process.argv.slice(2)
const manifestMod = await import(pathToFileURL(`${platformDir}/ports/icon-manifest.ts`).href)
const sourceMod = await import(pathToFileURL(`${platformDir}/ports/icon-source.ts`).href)

const data = JSON.parse(readFileSync(manifestPath, "utf8"))
const manifest = manifestMod.readIconManifest(data)

const groups = {}
for (const [name, raw] of Object.entries(manifest.groups)) {
  groups[name] = manifestMod.readIconGroup(raw, name)
}
console.log(`gate OK: schemaVersion=${manifest.schemaVersion} groups=${Object.keys(groups).length}`)

const provider = {
  barMappings: (group) => {
    const raw = manifest.groups[group]
    const bar = raw && raw.bar_mappings
    return bar && bar.states ? { states: bar.states } : null
  },
  group: (group) => groups[group] ?? null,
  resolve: (group, surface, variant) => {
    const declared = groups[group]
    const row = declared.variants.find((entry) => entry.name === variant)
    if (!row) return null
    if (!sourceMod.iconVariantServes(declared, row, surface)) return null
    return { kind: "file", path: sourceMod.iconArtifactName(declared, row, surface) }
  },
}

let checked = 0
let blank = 0
const problems = []
for (const [name, declared] of Object.entries(groups)) {
  const bar = provider.barMappings(name)
  const surfaces = sourceMod.iconGroupSurfaces(declared)
  for (const surface of surfaces) {
    const states = bar ? Object.keys(bar.states) : declared.variants.map((v) => v.name)
    for (const state of states) {
      const ref = sourceMod.iconByStateKey(name, surface, (s) => s)
      const outcome = sourceMod.explainIconSource(provider, ref, state)
      checked += 1
      if (!outcome.ok) {
        blank += 1
        problems.push(`${name}/${surface}/${state}: ${outcome.reason}`)
        continue
      }
      if (outcome.source.kind !== "file") continue
      if (!existsSync(`${artifactsDir}/${outcome.source.path}`)) {
        blank += 1
        problems.push(`${name}/${surface}/${state}: artifact missing ${outcome.source.path}`)
      }
    }
  }
}
console.log(`chain OK: ${checked - blank}/${checked} (group, surface, state) resolutions resolved`)
for (const problem of problems) console.log(`  BLANK ${problem}`)
if (blank > 0) process.exit(1)
"""


def _workspace_roots() -> list[Path]:
    """Roots whose siblings may hold the ``ags-platform`` checkout.

    A git WORKTREE lives at ``<repo>/.worktrees/<id>``, so ``repo_root.parent``
    is not the workspace: the main worktree (from the common git dir) is.
    """
    roots = [_REPO_ROOT]
    try:
        collected = subprocess.run(
            [
                "git",
                "-C",
                str(_REPO_ROOT),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if collected.returncode == 0 and collected.stdout.strip():
            roots.append(Path(collected.stdout.strip()).parent)
    except (OSError, subprocess.SubprocessError):
        pass
    return roots


def _platform_dir(explicit: str | None) -> Path | None:
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env = os.environ.get("AGS_PLATFORM_DIR")
    if env:
        candidates.append(Path(env).expanduser())
    for root in _workspace_roots():
        candidates.append(root.parent / "ags-platform")
    for candidate in candidates:
        if (candidate / "ports" / "icon-manifest.ts").is_file():
            return candidate
    return None


def _default_manifest() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state_home) / "dotfiles" / "current" / "icons" / "icons.json"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--platform", default=None)
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the gate summary as JSON instead of a line",
    )
    args = parser.parse_args()

    node = shutil.which("node")
    if node is None:
        print("SKIP: node is not on PATH (cross-repo consumer gate)")
        return 0
    platform = _platform_dir(args.platform)
    if platform is None:
        print("SKIP: no ags-platform checkout (set AGS_PLATFORM_DIR or --platform)")
        return 0
    manifest = args.manifest or _default_manifest()
    if not manifest.is_file():
        print(f"SKIP: no produced manifest at {manifest} (run `dotfiles-runtime icons regenerate`)")
        return 0

    with tempfile.TemporaryDirectory(prefix="icon-manifest-check-") as tmp:
        harness = Path(tmp) / "gate.mjs"
        harness.write_text(_HARNESS, encoding="utf-8")
        result = subprocess.run(
            [node, str(harness), str(manifest), str(manifest.parent), str(platform)],
            capture_output=True,
            text=True,
            timeout=120,
        )
    if args.json:
        print(
            json.dumps(
                {
                    "manifest": str(manifest),
                    "platform": str(platform),
                    "exit": result.returncode,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                },
                indent=2,
            )
        )
    if result.stdout:
        sys.stdout.write(result.stdout)
    if result.returncode != 0 and result.stderr:
        sys.stderr.write(result.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
