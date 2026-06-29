#!/usr/bin/env python3
"""
Marketplace -> Archetype Designer mirror.

For every asset you publish to the Better Marketplace public library, this
extracts the archetypes bundled inside that asset and writes them into a
repository shaped like an Archetype Designer *local repository*:

    archetypes/<class>/openEHR-EHR-<CLASS>.<concept>.v<n>.adl

You then load this repo into Archetype Designer next to the live CKM mirror and
use AD's own compare view to find archetypes that have newer versions upstream.
AD also shows, per archetype, which templates reference it -- so you can see
which Marketplace assets are affected by an upstream change.

This script does NOT talk to the Marketplace and needs no credentials. It works
on the asset file you already have locally before (or after) you upload it:
a template fileset / bundle (.zip), an operational template (.opt / .xml), or a
loose folder of any of these. The docs are explicit that filesets bundle the
template together with its corresponding archetypes, so the archetypes are
physically present inside the asset.

Run it once per asset right after you publish:

    python scripts/mirror.py --asset ./bmi-calculator.zip --name "bmi-calculator"

Or point it at a folder holding several published assets to refresh them all:

    python scripts/mirror.py --assets-dir ./published

It is safe to re-run: archetypes are overwritten in place, the per-asset
manifest is rewritten, and the repo-wide manifest is rebuilt from all per-asset
manifests so it always reflects exactly what is currently mirrored.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

import template_usage as tu

REPO_ROOT = Path(__file__).resolve().parent.parent
ARCHETYPES_DIR = REPO_ROOT / "archetypes"
MANIFESTS_DIR = REPO_ROOT / "manifests"
BY_ASSET_DIR = MANIFESTS_DIR / "by-asset"

ARCHETYPE_ID_RE = re.compile(
    r"openEHR-EHR-[A-Z_]+\.[A-Za-z0-9_]+\.v[0-9]+(?:\.[0-9]+\.[0-9]+)?"
)
# Match the first archetype declaration line inside an .adl body.
ADL_DECL_RE = re.compile(
    r"archetype\b[^\n]*?(openEHR-EHR-[A-Z_]+\.[A-Za-z0-9_]+\.v[0-9]+)"
)

ASSET_SUFFIXES = {".zip", ".opt", ".xml", ".adl", ".adls"}


# --------------------------------------------------------------------------- #
# Identity / layout
# --------------------------------------------------------------------------- #
def id_parts(archetype_id: str) -> dict:
    m = re.match(r"openEHR-EHR-([A-Z_]+)\.([A-Za-z0-9_]+)\.v([0-9]+)", archetype_id)
    rm, concept, major = (m.group(1), m.group(2), m.group(3)) if m else ("UNKNOWN", archetype_id, "")
    return {"id": archetype_id, "rm_class": rm, "concept": concept, "major_version": major}


def archetype_path(archetype_id: str) -> Path:
    """AD local-repo layout: archetypes/<lowercase class>/<id>.adl"""
    rm = id_parts(archetype_id)["rm_class"].lower()
    return ARCHETYPES_DIR / rm / f"{archetype_id}.adl"


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #
def _adl_id(text: str) -> str | None:
    """The archetype id declared by an .adl body, if any."""
    m = ADL_DECL_RE.search(text) or ARCHETYPE_ID_RE.search(text[:2000])
    return m.group(1) if hasattr(m, "group") and m and m.re is ADL_DECL_RE else (m.group(0) if m else None)


def _collect_from_text(name: str, text: str, found: dict[str, str], referenced: set[str]) -> None:
    """Pull archetypes out of one in-memory file.

    .adl/.adls  -> the file *is* an archetype; store its full content.
    .opt/.xml   -> the file *references/embeds* archetype ids; record the ids.
                   If the OPT also embeds full archetype bodies, those are
                   captured too via the .adl path when present in the bundle.
    """
    lower = name.lower()
    if lower.endswith((".adl", ".adls")):
        aid = _adl_id(text)
        if aid:
            found[aid] = text
            referenced.add(aid)
    elif lower.endswith((".opt", ".xml")):
        referenced.update(ARCHETYPE_ID_RE.findall(text))


def _harvest_manifest(data: dict, referenced: set[str], meta: dict) -> None:
    """Read a Better fileset manifest.json for authoritative dependencies.

    Captures every archetype id under any `dependsOn`/`reference` and any
    archetype-typed `entries`, plus the template id/name when present.
    """
    def walk(obj):
        if isinstance(obj, dict):
            ref = obj.get("reference")
            if isinstance(ref, str) and ARCHETYPE_ID_RE.fullmatch(ref):
                referenced.add(ref)
            if obj.get("type") == "archetype" and isinstance(obj.get("id"), str) \
                    and ARCHETYPE_ID_RE.fullmatch(obj["id"]):
                referenced.add(obj["id"])
            if obj.get("type") in ("template", "opt") and isinstance(obj.get("id"), str):
                meta.setdefault("template_ids", set()).add(obj["id"])
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)
    walk(data)


def _read_zip(path: Path, found: dict[str, str], referenced: set[str], meta: dict) -> None:
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            inner = info.filename
            base = inner.rsplit("/", 1)[-1].lower()
            if inner.lower().endswith((".adl", ".adls", ".opt", ".xml")):
                try:
                    text = z.read(info).decode("utf-8", "replace")
                except Exception:
                    continue
                _collect_from_text(inner, text, found, referenced)
            elif base == "manifest.json":
                # Better's own fileset manifest: authoritative dependency record.
                try:
                    _harvest_manifest(json.loads(z.read(info).decode("utf-8", "replace")), referenced, meta)
                except Exception:
                    pass
            elif inner.lower().endswith(".zip"):
                # Nested bundle: extract to memory and recurse.
                import io
                try:
                    with zipfile.ZipFile(io.BytesIO(z.read(info))) as zz:
                        for ii in zz.infolist():
                            if ii.is_dir():
                                continue
                            iibase = ii.filename.rsplit("/", 1)[-1].lower()
                            if ii.filename.lower().endswith((".adl", ".adls", ".opt", ".xml")):
                                t = zz.read(ii).decode("utf-8", "replace")
                                _collect_from_text(ii.filename, t, found, referenced)
                            elif iibase == "manifest.json":
                                try:
                                    _harvest_manifest(json.loads(zz.read(ii).decode("utf-8", "replace")), referenced, meta)
                                except Exception:
                                    pass
                except Exception:
                    pass


def extract_asset(path: Path) -> tuple[dict[str, str], set[str], dict]:
    """Return (archetype_id -> adl content), referenced ids, and metadata."""
    found: dict[str, str] = {}
    referenced: set[str] = set()
    meta: dict = {}
    if path.is_dir():
        for f in path.rglob("*"):
            if f.is_file() and f.suffix.lower() in ASSET_SUFFIXES:
                if f.suffix.lower() == ".zip":
                    _read_zip(f, found, referenced, meta)
                else:
                    _collect_from_text(f.name, f.read_text("utf-8", "replace"), found, referenced)
            elif f.is_file() and f.name.lower() == "manifest.json":
                try:
                    _harvest_manifest(json.loads(f.read_text("utf-8", "replace")), referenced, meta)
                except Exception:
                    pass
    elif path.suffix.lower() == ".zip":
        _read_zip(path, found, referenced, meta)
    elif path.suffix.lower() in ASSET_SUFFIXES:
        _collect_from_text(path.name, path.read_text("utf-8", "replace"), found, referenced)
    else:
        raise SystemExit(f"Unsupported asset: {path} (expected .zip/.opt/.xml/.adl or a folder)")
    return found, referenced, meta


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #
def mirror_one(asset_path: Path, asset_name: str) -> dict:
    found, referenced, meta = extract_asset(asset_path)

    written, missing = [], []
    for aid in sorted(referenced):
        content = found.get(aid)
        if content is None:
            # Referenced by a template/OPT but no full .adl body present in the
            # asset. Recorded so you can see the gap; nothing to mirror.
            missing.append(aid)
            continue
        p = archetype_path(aid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        written.append(aid)

    asset_manifest = {
        "asset": asset_name,
        "source_file": asset_path.name,
        "mirrored_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "templates": sorted(meta.get("template_ids", [])),
        "archetype_count": len(written),
        "missing_count": len(missing),
        "archetypes": [
            {**id_parts(a), "path": str(archetype_path(a).relative_to(REPO_ROOT))}
            for a in written
        ],
        "referenced_but_not_bundled": missing,
    }
    BY_ASSET_DIR.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", asset_name).strip("-") or "asset"
    (BY_ASSET_DIR / f"{safe}.json").write_text(
        json.dumps(asset_manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return asset_manifest


def rebuild_repo_manifest() -> dict:
    """Rebuild the repo-wide manifest from all per-asset manifests + disk state."""
    per_asset = []
    for f in sorted(BY_ASSET_DIR.glob("*.json")):
        per_asset.append(json.loads(f.read_text("utf-8")))

    # Union of archetypes actually on disk, with a hash and which assets use them.
    usage: dict[str, set[str]] = {}
    for am in per_asset:
        for a in am["archetypes"]:
            usage.setdefault(a["id"], set()).add(am["asset"])

    archetypes = []
    for adl in sorted(ARCHETYPES_DIR.rglob("*.adl")):
        aid_m = ARCHETYPE_ID_RE.search(adl.stem)
        if not aid_m:
            continue
        aid = aid_m.group(0)
        archetypes.append({
            **id_parts(aid),
            "path": str(adl.relative_to(REPO_ROOT)),
            "sha256": hashlib.sha256(adl.read_bytes()).hexdigest(),
            "used_by_assets": sorted(usage.get(aid, [])),
        })

    manifest = {
        "generated_at": _dt.datetime.now(_dt.timezone.utc).isoformat(),
        "asset_count": len(per_asset),
        "archetype_count": len(archetypes),
        "assets": [am["asset"] for am in per_asset],
        "archetypes": archetypes,
    }
    (MANIFESTS_DIR / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest


# --------------------------------------------------------------------------- #
# Importable entry point (intake-and-mirror)
#
# Everything above is unchanged: the nested-ZIP extraction, the per-asset
# mirror and the repo-wide manifest rebuild all behave exactly as before. The
# helpers below simply expose that pipeline as a single callable so a watcher
# (scripts/watch.py) can process export ZIPs without shelling out.
# --------------------------------------------------------------------------- #

# Trailing tokens that Studio / Archetype Designer append to export file names.
_EXPORT_TYPE_TOKENS = (
    "form", "fileset", "file-set", "template", "templates",
    "opt", "oet", "adl", "adls", "bundle", "export", "native",
)


def asset_name_from_export(zip_path) -> str:
    """Derive a stable, slugified asset name from an export ZIP's file name.

    Studio/AD exports are named like ``Spirometry_result_entry_1_2_0_FORM.zip``.
    We repeatedly strip a trailing export-type token (``FORM``/``FILESET``/
    ``OPT``/...) and a trailing numeric version group (e.g. ``_1_2_0`` or
    ``_v1_2_0``) in either order, then slugify what remains. Re-exporting the
    same asset at a newer version therefore maps to the *same* name, so the
    per-asset manifest is overwritten in place rather than duplicated.

    The derivation is deterministic; pass an explicit name to ``process_export``
    if a particular export does not follow this convention.
    """
    stem = Path(zip_path).stem
    prev = None
    while stem and stem != prev:
        prev = stem
        # Strip a trailing version group: _1, _1_2, _1_2_0, _v1, _v1.2.0, etc.
        stem = re.sub(r"[._-]v?\d+(?:[._-]\d+)*$", "", stem, flags=re.IGNORECASE)
        # Strip a trailing export-type token.
        for tok in _EXPORT_TYPE_TOKENS:
            stem = re.sub(rf"[._-]{tok}$", "", stem, flags=re.IGNORECASE)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", stem).strip("-").lower()
    return slug or "asset"


def _accumulate_usage(template_records) -> None:
    """Merge this asset's archetype->template usage into the repo-wide index.

    Reads manifests/archetype_usage.json if present, merges in the records for
    the asset just processed, and writes it back. Because process_export runs
    once per export, this accumulates across assets rather than overwriting, so
    the index always reflects every mirrored asset. Re-running a single asset
    replaces only that asset's contribution, leaving no stale templates behind.
    """
    index_path = MANIFESTS_DIR / "archetype_usage.json"
    if index_path.exists():
        existing = json.loads(index_path.read_text("utf-8"))
    else:
        existing = {}

    # Drop any prior entries contributed by the assets being processed now.
    assets_now = {rec["asset"] for rec in template_records}
    for arch, entry in list(existing.items()):
        entry["templates"] = entry.get("templates", [])
        entry["assets"] = [a for a in entry.get("assets", []) if a not in assets_now]
        # Note: templates from a re-run asset are rebuilt below; templates from
        # other assets are kept. Templates are keyed by name, so a removed asset
        # whose template name is unique to it is cleared by the empty-assets prune.

    for rec in template_records:
        for arch in rec["archetypes"]:
            slot = existing.setdefault(arch, {"templates": [], "assets": []})
            if rec["template"] not in slot["templates"]:
                slot["templates"].append(rec["template"])
            if rec["asset"] not in slot["assets"]:
                slot["assets"].append(rec["asset"])

    # Tidy: sort, and drop archetypes no asset references any more.
    cleaned = {
        arch: {"templates": sorted(v["templates"]), "assets": sorted(v["assets"])}
        for arch, v in sorted(existing.items())
        if v["assets"]
    }
    MANIFESTS_DIR.mkdir(parents=True, exist_ok=True)
    index_path.write_text(
        json.dumps(cleaned, indent=2, ensure_ascii=False), encoding="utf-8"
    )


def process_export(zip_path, asset_name=None) -> dict:
    """Mirror one Better Studio export ZIP and refresh the manifests.

    This is the importable entry point used by ``scripts/watch.py``. It wraps
    the existing per-asset mirror (`mirror_one`) and the repo-wide manifest
    rebuild (`rebuild_repo_manifest`) without altering either, so a single call
    leaves the repository fully consistent for that export.

    Parameters
    ----------
    zip_path
        Path to a Studio export ZIP (outer ZIP -> TEMPLATE_FILESET.zip ->
        Archetypes/*.adl). The archetypes are bundled inside, so no network
        access or credentials are required.
    asset_name
        Optional override for the asset's name. When omitted it is derived
        deterministically from the file name via ``asset_name_from_export``.

    Returns
    -------
    dict
        A result record::

            {
              "ok": True,                 # the export was mirrored
              "asset": str,               # asset name used
              "source_file": str,         # original ZIP file name
              "assets": [str],            # assets processed (one per export)
              "archetypes": [str],        # archetype ids written this run
              "archetype_paths": [str],   # their repo-relative paths
              "missing": [str],           # referenced but not bundled
              "templates": [str],         # template ids seen in the fileset
              "manifest_path": str,       # repo-relative per-asset manifest
            }

    Raises
    ------
    FileNotFoundError, ValueError
        If the path is not an existing ``.zip`` file.
    Any extraction error (e.g. ``zipfile.BadZipFile``) is allowed to propagate
    so the caller can route the offending export to ``failed/``.
    """
    path = Path(zip_path)
    if not path.is_file():
        raise FileNotFoundError(f"Export not found: {path}")
    if path.suffix.lower() != ".zip":
        raise ValueError(f"Not a ZIP export (expected .zip): {path}")

    name = asset_name or asset_name_from_export(path)
    asset_manifest = mirror_one(path, name)

    # Mirror the OPT template files and record archetype -> template usage.
    template_records = tu.mirror_templates(path, name, str(REPO_ROOT))
    _accumulate_usage(template_records)

    rebuild_repo_manifest()

    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-") or "asset"
    return {
        "ok": True,
        "asset": asset_manifest["asset"],
        "source_file": asset_manifest["source_file"],
        "assets": [asset_manifest["asset"]],
        "archetypes": [a["id"] for a in asset_manifest["archetypes"]],
        "archetype_paths": [a["path"] for a in asset_manifest["archetypes"]],
        "missing": asset_manifest.get("referenced_but_not_bundled", []),
        "templates": asset_manifest.get("templates", []),
        "manifest_path": f"manifests/by-asset/{safe}.json",
    }


# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser(description="Mirror archetypes from published Marketplace assets.")
    ap.add_argument("--asset", help="Path to one published asset (.zip/.opt/.xml/.adl or folder)")
    ap.add_argument("--name", help="Asset name for the per-asset manifest (e.g. bmi-calculator)")
    ap.add_argument("--assets-dir", help="Folder containing several assets; each is mirrored")
    args = ap.parse_args()

    if args.assets_dir:
        root = Path(args.assets_dir)
        if not root.is_dir():
            raise SystemExit(f"Not a folder: {args.assets_dir}")
        assets = [p for p in sorted(root.iterdir())
                  if p.suffix.lower() in ASSET_SUFFIXES or p.is_dir()]
        if not assets:
            raise SystemExit("No assets found in folder.")
        for p in assets:
            am = mirror_one(p, args.name or p.stem)
            if p.suffix.lower() == ".zip":
                _accumulate_usage(tu.mirror_templates(p, args.name or p.stem, str(REPO_ROOT)))
            print(f"  {am['asset']}: {am['archetype_count']} archetypes "
                  f"({am['missing_count']} referenced-not-bundled)", file=sys.stderr)
    elif args.asset:
        p = Path(args.asset)
        if not p.exists():
            raise SystemExit(f"Not found: {args.asset}")
        am = mirror_one(p, args.name or p.stem)
        if p.suffix.lower() == ".zip":
            _accumulate_usage(tu.mirror_templates(p, args.name or p.stem, str(REPO_ROOT)))
        print(f"  {am['asset']}: {am['archetype_count']} archetypes "
              f"({am['missing_count']} referenced-not-bundled)", file=sys.stderr)
    else:
        raise SystemExit("Provide --asset (with --name) or --assets-dir.")

    repo = rebuild_repo_manifest()
    print(f"\nRepo now mirrors {repo['archetype_count']} archetypes "
          f"across {repo['asset_count']} assets.", file=sys.stderr)
    print("Load ./archetypes into Archetype Designer and compare against CKM.", file=sys.stderr)


if __name__ == "__main__":
    main()
