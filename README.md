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
scripts/mirror.py                # the extractor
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
