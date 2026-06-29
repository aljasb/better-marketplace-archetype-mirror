# Better Marketplace Archetype Mirror

A repository that mirrors **every archetype bundled inside the assets you
publish to the Better Marketplace public library**, laid out exactly like an
Archetype Designer *local repository* so you can load it straight into AD and
compare it against the live openEHR CKM mirror.

## Why this exists

When you publish an asset (a BMI calculator, a vitals panel, etc) to the public
library, it ships as a fileset that bundles the template together with the
archetypes it uses. This repo extracts those archetypes and keeps a running,
deduplicated copy of all of them.

Loaded into Archetype Designer next to the CKM mirror, AD's compare view then
shows you which archetypes have **newer versions upstream**. Because the repo
also records which assets use each archetype, you can go straight from "CKM
updated `body_weight.v2`" to "the BMI calculator and the vitals panel both need
reviewing".

This is the *input* to AD's comparison. It is not a diff engine itself — AD does
the comparing, exactly as in the screenshots where a local Templates repository
is compared against the CKM source.

## Layout

```
archetypes/<class>/openEHR-EHR-<CLASS>.<concept>.v<n>.adl   # AD local-repo shape
manifests/
  by-asset/<asset-name>.json     # one per published asset: its archetypes
  manifest.json                  # repo-wide rollup + which assets use each archetype
scripts/mirror.py                # the extractor (importable: process_export)
scripts/watch.py                 # batch processor + git automation for intake/
intake/ processed/ failed/       # working folders for the automated workflow (git-ignored)
```

`archetypes/` is the folder you point Archetype Designer at.

## How to use it

No credentials, no Marketplace API. You work on the asset file you already have
locally before or after uploading it. Supported inputs: a fileset / bundle
(`.zip`), an operational template (`.opt` / `.xml`), a loose `.adl` / `.adls`,
or a folder of any of these.

Right after you publish an asset:

```bash
python scripts/mirror.py --asset ./bmi-calculator.zip --name "bmi-calculator"
```

To refresh several at once, drop the asset files in a folder and run:

```bash
python scripts/mirror.py --assets-dir ./published
```

Then review and commit:

```bash
git add -A
git commit -m "Mirror archetypes from bmi-calculator"
git push
```

Re-running is safe: archetypes are overwritten in place and both manifests are
rebuilt, so the repo always reflects exactly what is currently mirrored.

## Automated intake-and-mirror workflow

For a hands-off routine, drop export ZIPs into `intake/` and let the batch
processor do the rest. Three working folders support this. Their contents are
git-ignored, so the ZIPs passing through are never committed; only the
extracted archetypes and the manifests are tracked.

```
intake/      # drop Studio export ZIPs here
processed/   # ZIPs that mirrored successfully are moved here
failed/      # ZIPs that errored are moved here, for inspection
```

Run the watcher:

```bash
python scripts/watch.py              # process intake/, preview commits, ask, push
python scripts/watch.py --dry-run    # process + show the planned commits only
python scripts/watch.py --no-push    # commit locally, do not push
python scripts/watch.py --yes        # skip the confirmation prompt (unattended)
python scripts/watch.py --interval 30  # keep polling intake/ every 30s (with --yes)
```

It scans `intake/` with a plain polling pass (standard library only, no
`watchdog`). For each ZIP it calls `process_export()` from `mirror.py` (the same
nested-ZIP extraction and manifest logic as the manual command, just exposed as
a callable), moves the ZIP to `processed/` or `failed/`, and prints a summary of
what was processed, what failed and which assets changed.

It then stages and commits the result **per asset**, with a commit message
naming the asset and archetype plus the date, and offers to push. Re-mirroring
an unchanged export only rewrites the manifest timestamps; those timestamp-only
edits are detected and discarded, so no empty or noise commits are ever made.
The first time it shows the planned commits and waits for your confirmation
rather than pushing automatically. Pass `--yes` once you are happy to let it run
unattended, for example from cron or launchd.

### Pointing Studio exports at `intake/`

Studio exports a template fileset as a `.zip` through your browser. There are
two easy ways to get those ZIPs into `intake/`.

**Option A: a shell helper (recommended).** Add this to `~/.zshrc` (or
`~/.bashrc`), adjusting the repo path. It moves matching export ZIPs out of
`Downloads` and runs the watcher in one go:

```bash
mirror-intake() {
  local repo="$HOME/path/to/better-marketplace-archetype-mirror"
  find "$HOME/Downloads" -maxdepth 1 -type f \
    \( -iname '*FORM*.zip' -o -iname '*FILESET*.zip' \) \
    -exec mv -n -- {} "$repo/intake/" \;
  ( cd "$repo" && python3 scripts/watch.py "$@" )
}
```

After exporting from Studio, run `mirror-intake` (or `mirror-intake --dry-run`
to preview). Adjust the `-iname` patterns if your exports are named differently.

**Option B: change the browser download location.** Point your browser's
download folder straight at the repo's `intake/`:

* Chrome / Edge / Brave: Settings, then Downloads, then Location.
* Firefox: Settings, then General, then Files and Applications.
* Safari: Settings, then General, then File download location.

This is the simplest option but affects *all* downloads, so many people prefer
Option A or a dedicated browser profile for Studio work.

## Comparing in Archetype Designer

1. Push this repo / keep it on disk.
2. In Archetype Designer, add `archetypes/` as a local repository.
3. Compare it against the CKM live mirror (the "Updates (Source: CKM)" view).
4. Archetypes shown with a newer upstream version are candidates for update.
5. Open `manifests/manifest.json` (or the per-asset files) to see which
   Marketplace assets reference each affected archetype.

## A note on "live"

The Marketplace upload flow is a manual UI action and exposes no documented
publish webhook or bulk-export API, so a fully automatic fires-on-publish sync
is not possible from the documented surface. The practical equivalent is the
one-command refresh above, run after each publish (or on a schedule via cron).
Same result for the comparison workflow.

## Requirements

Python 3.10+. Standard library only.
