"""
template_usage.py

Stdlib-only extension for the Better Marketplace archetype mirror.

Adds:
  1. Extraction of OPT template files from a Studio export ZIP.
  2. A reverse index: archetype_id -> { templates, assets } built from the
     flattened OPT, so indirect references (through nested templates and
     specialised archetypes) are caught.

OPT structure relied upon:
  An Operational Template is XML. Every archetype that contributes to the
  flattened template is listed once in <component_terminologies>, each entry
  keyed by its archetype id. We read those ids. We also sweep archetype_id
  values elsewhere as a fallback in case component_terminologies is absent.

Designed to plug into the existing mirror.py flow with no third-party deps.
"""

import json
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from pathlib import Path


# OPT files in Studio export filesets typically carry .opt; some carry .xml.
OPT_SUFFIXES = (".opt", ".opt.xml")

# Matches a full openEHR archetype id, e.g. openEHR-EHR-OBSERVATION.body_weight.v2
ARCHETYPE_ID_RE = re.compile(
    r"openEHR-[A-Za-z0-9]+-[A-Za-z0-9_]+\.[A-Za-z0-9_-]+\.v[0-9]+(?:\.[0-9]+){0,2}"
)


def _strip_ns(tag):
    """Return the local tag name, dropping any {namespace} prefix."""
    return tag.rsplit("}", 1)[-1]


def _base_archetype_id(arch_id):
    """
    Normalise to the major-version archetype id used in CKM and in your mirror,
    e.g. openEHR-EHR-OBSERVATION.body_weight.v2.1.12 -> ...body_weight.v2

    Keeps everything up to and including the major version (vN), drops any
    revision suffix (.minor.patch) that may appear in an OPT.
    """
    m = re.match(r"(.*\.v[0-9]+)", arch_id)
    return m.group(1) if m else arch_id


def template_name_from_opt(opt_bytes, fallback):
    """
    Best-effort extraction of the template id/name from the OPT XML.
    Falls back to the filename stem if nothing usable is found.
    """
    try:
        root = ET.fromstring(opt_bytes)
    except ET.ParseError:
        return fallback

    # template_id usually sits near the top: <template_id><value>X</value></template_id>
    for el in root.iter():
        if _strip_ns(el.tag) == "template_id":
            for child in el.iter():
                if _strip_ns(child.tag) == "value" and (child.text or "").strip():
                    return child.text.strip()
    # Fallback: any <concept> text
    for el in root.iter():
        if _strip_ns(el.tag) == "concept" and (el.text or "").strip():
            return el.text.strip()
    return fallback


def archetypes_in_opt(opt_bytes):
    """
    Return the set of base archetype ids referenced by a single OPT.

    Primary source: <component_terminologies> children, each keyed by an
    archetype id attribute. Fallback: regex sweep of the whole document so we
    still capture refs even if the structure differs across Studio versions.
    """
    ids = set()

    try:
        root = ET.fromstring(opt_bytes)
        for el in root.iter():
            if _strip_ns(el.tag) == "component_terminologies":
                for child in el:
                    # The archetype id is carried on an attribute on each entry.
                    for v in child.attrib.values():
                        if v and v.startswith("openEHR-"):
                            ids.add(_base_archetype_id(v))
            # archetype_node_id="openEHR-EHR-..." appears on definition nodes
            node_id = el.attrib.get("archetype_node_id", "")
            if node_id.startswith("openEHR-"):
                ids.add(_base_archetype_id(node_id))
    except ET.ParseError:
        pass

    # Fallback / belt-and-braces: regex sweep over the raw text.
    text = opt_bytes.decode("utf-8", errors="ignore")
    for m in ARCHETYPE_ID_RE.findall(text):
        ids.add(_base_archetype_id(m))

    return ids


def iter_opts_in_fileset(template_fileset_zip_path):
    """
    Yield (member_name, opt_bytes) for each OPT found inside the inner
    TEMPLATE_FILESET.zip. Accepts a path to that inner zip on disk.
    """
    with zipfile.ZipFile(template_fileset_zip_path) as zf:
        for name in zf.namelist():
            low = name.lower()
            if low.endswith(OPT_SUFFIXES):
                yield name, zf.read(name)


def iter_opts_in_export(export_zip_path):
    """
    Walk an outer Studio export ZIP, find the nested TEMPLATE_FILESET.zip, and
    yield (member_name, opt_bytes) for every OPT inside it. Mirrors the nesting
    your archetype extraction already handles (outer ZIP -> TEMPLATE_FILESET.zip).
    """
    with zipfile.ZipFile(export_zip_path) as outer:
        inner_names = [n for n in outer.namelist()
                       if n.lower().endswith("template_fileset.zip")]
        for inner_name in inner_names:
            import io
            inner_bytes = io.BytesIO(outer.read(inner_name))
            with zipfile.ZipFile(inner_bytes) as inner:
                for name in inner.namelist():
                    if name.lower().endswith(OPT_SUFFIXES):
                        yield name, inner.read(name)


def mirror_templates(export_zip_path, asset_slug, repo_root):
    """
    Copy OPT files for one asset into the mirror under templates/<asset_slug>/,
    and return the per-template archetype usage for index building.

    Returns: list of dicts:
        { "template": <template id>, "file": <relative path>,
          "archetypes": [<base archetype id>, ...] }
    """
    out_dir = Path(repo_root) / "templates" / asset_slug
    out_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for member_name, opt_bytes in iter_opts_in_export(export_zip_path):
        stem = Path(member_name).name
        out_path = out_dir / stem
        out_path.write_bytes(opt_bytes)

        tname = template_name_from_opt(opt_bytes, fallback=Path(stem).stem)
        archs = sorted(archetypes_in_opt(opt_bytes))
        results.append({
            "template": tname,
            "file": str(out_path.relative_to(repo_root)),
            "asset": asset_slug,
            "archetypes": archs,
        })
    return results


def build_usage_index(all_template_records, repo_root):
    """
    Given the combined list of per-template records from every asset, write the
    repo-wide reverse index archetype_usage.json:

        {
          "openEHR-EHR-OBSERVATION.body_weight.v2": {
             "templates": ["Vitals.v1", "Encounter.v1"],
             "assets": ["vitals-bundle", "encounter-form"]
          },
          ...
        }
    """
    index = defaultdict(lambda: {"templates": set(), "assets": set()})

    for rec in all_template_records:
        for arch in rec["archetypes"]:
            index[arch]["templates"].add(rec["template"])
            index[arch]["assets"].add(rec["asset"])

    serialisable = {
        arch: {
            "templates": sorted(v["templates"]),
            "assets": sorted(v["assets"]),
        }
        for arch, v in sorted(index.items())
    }

    out_path = Path(repo_root) / "archetype_usage.json"
    out_path.write_text(json.dumps(serialisable, indent=2, ensure_ascii=False))
    return out_path, serialisable


if __name__ == "__main__":
    import sys
    if len(sys.argv) < 3:
        print("usage: template_usage.py <export.zip> <asset_slug> [repo_root]")
        raise SystemExit(1)
    export_zip = sys.argv[1]
    slug = sys.argv[2]
    repo = sys.argv[3] if len(sys.argv) > 3 else "."
    recs = mirror_templates(export_zip, slug, repo)
    path, idx = build_usage_index(recs, repo)
    print(f"Mirrored {len(recs)} template(s) for asset '{slug}'.")
    print(f"Wrote reverse index: {path} ({len(idx)} archetypes mapped).")
