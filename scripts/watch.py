#!/usr/bin/env python3
"""Intake-and-mirror batch processor for Better Marketplace archetype exports.

Drop Studio export ZIPs into ``intake/`` and run this script. For each ZIP it:

  1. calls ``mirror.process_export`` to extract the bundled archetypes into the
     Archetype Designer-native layout and refresh the manifests;
  2. moves the ZIP to ``processed/`` on success, or ``failed/`` on any error;
  3. prints a clear summary of what was processed, what failed and which assets
     changed; and
  4. as a final stage, stages and commits the resulting changes per asset and
     pushes them -- after showing you the planned commits and asking for
     confirmation.

It is standard-library only (no ``watchdog``): the scan is a plain polling pass
over ``intake/`` using ``os.scandir``. Run it on demand, on a schedule (cron /
launchd), or as a simple poll loop with ``--interval``.

Usage
-----
    python scripts/watch.py                 # process, preview commits, ask, push
    python scripts/watch.py --dry-run       # process + preview commits only
    python scripts/watch.py --no-push       # commit locally, do not push
    python scripts/watch.py --yes           # skip the confirmation prompt
    python scripts/watch.py --no-git        # mirror + move only, no git stage
    python scripts/watch.py --interval 30   # re-scan every 30 seconds (use --yes)

Idempotency
-----------
Re-mirroring an unchanged export only rewrites the manifest timestamps. Those
timestamp-only edits are recognised and discarded, so no empty or noise commits
are made: if nothing of substance changed, the script says so and stops.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

# Make the sibling ``mirror`` module importable however this script is invoked.
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import mirror  # noqa: E402  (path set up above)

REPO_ROOT = SCRIPT_DIR.parent
INTAKE_DIR = REPO_ROOT / "intake"
PROCESSED_DIR = REPO_ROOT / "processed"
FAILED_DIR = REPO_ROOT / "failed"

# Only these trees are ever touched by the mirror, so the git stage is scoped to
# them and never sweeps up unrelated work elsewhere in the repo.
TRACKED_PREFIXES = ("archetypes/", "manifests/")
# Volatile manifest fields whose changes must not, on their own, trigger commits.
VOLATILE_KEYS = ('"mirrored_at"', '"generated_at"')


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _today() -> str:
    """Today's date as an unambiguous ISO 8601 string (UTC)."""
    return _dt.datetime.now(_dt.timezone.utc).date().isoformat()


def scan_intake(intake: Path) -> list[Path]:
    """Polling scan of ``intake/`` for export ZIPs, sorted by name.

    Uses ``os.scandir`` and skips directories and hidden/dot files.
    """
    if not intake.is_dir():
        return []
    found: list[Path] = []
    with os.scandir(intake) as it:
        for entry in it:
            name = entry.name
            if name.startswith("."):
                continue
            if entry.is_file() and name.lower().endswith(".zip"):
                found.append(Path(entry.path))
    return sorted(found, key=lambda p: p.name.lower())


def move_into(zip_path: Path, dest_dir: Path) -> Path:
    """Move ``zip_path`` into ``dest_dir``, avoiding collisions by timestamping."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / zip_path.name
    if target.exists():
        stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        target = dest_dir / f"{zip_path.stem}.{stamp}{zip_path.suffix}"
    shutil.move(str(zip_path), str(target))
    return target


# --------------------------------------------------------------------------- #
# Git plumbing (standard library only -- we shell out to the git binary)
# --------------------------------------------------------------------------- #
def git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run a git command inside the repository and capture its output."""
    return subprocess.run(
        ["git", *args],
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=True,
        check=check,
    )


def git_available() -> bool:
    """True if this is a git work tree and the git binary is present."""
    try:
        cp = git("rev-parse", "--is-inside-work-tree", check=False)
        return cp.returncode == 0 and cp.stdout.strip() == "true"
    except FileNotFoundError:
        return False


def status_entries() -> list[tuple[str, str]]:
    """Return (status, repo-relative path) pairs from ``git status``.

    Uses ``-z`` so paths are never quoted and spaces are handled cleanly.
    """
    out = git("status", "--porcelain", "-z").stdout
    fields = out.split("\0")
    entries: list[tuple[str, str]] = []
    i = 0
    while i < len(fields):
        field = fields[i]
        if not field:
            i += 1
            continue
        code, path = field[:2], field[3:]
        if code and code[0] in ("R", "C"):
            # Rename/copy: the following field is the source path; skip it.
            i += 2
        else:
            i += 1
        entries.append((code, path))
    return entries


def manifest_has_real_change(relpath: str) -> bool:
    """True if a tracked manifest differs from HEAD beyond its timestamp field."""
    diff = git("diff", "--no-color", "-U0", "--", relpath, check=False).stdout
    for line in diff.splitlines():
        if not line or line.startswith(("+++", "---", "@@")):
            continue
        if line[0] in "+-":
            body = line[1:].strip()
            if not body:
                continue
            if any(body.startswith(k) for k in VOLATILE_KEYS):
                continue
            return True
    return False


def classify_changes() -> tuple[set[str], list[str]]:
    """Split working-tree changes into (meaningful paths, paths to restore).

    Meaningful = any archetype add/modify/delete, plus manifest files that are
    new or whose diff is more than a timestamp bump. Timestamp-only manifest
    edits are returned in the restore list so the tree can be left clean.
    """
    meaningful: set[str] = set()
    restore: list[str] = []
    for code, path in status_entries():
        if not any(path.startswith(p) for p in TRACKED_PREFIXES):
            continue
        untracked = code == "??"
        if path.startswith("archetypes/"):
            meaningful.add(path)
        elif path.endswith(".json"):
            if untracked or manifest_has_real_change(path):
                meaningful.add(path)
            else:
                restore.append(path)
    return meaningful, restore


def build_commit_plan(results: list[dict], meaningful: set[str],
                      date_str: str) -> list[tuple[str, list[str]]]:
    """Group meaningful changes into per-asset commits plus a manifest rollup."""
    plan: list[tuple[str, list[str]]] = []
    used: set[str] = set()

    for r in results:
        files: list[str] = []
        for aid_path in r["archetype_paths"]:
            if aid_path in meaningful and aid_path not in used:
                files.append(aid_path)
                used.add(aid_path)
        mp = r["manifest_path"]
        if mp in meaningful and mp not in used:
            files.append(mp)
            used.add(mp)
        if not files:
            continue

        archetype_files = [f for f in files if f.startswith("archetypes/")]
        asset = r["asset"]
        if len(archetype_files) == 1:
            aid = next(
                (a for a, p in zip(r["archetypes"], r["archetype_paths"])
                 if p == archetype_files[0]),
                None,
            )
            subject = f"Mirror {asset}: {aid or '1 archetype'} ({date_str})"
        elif not archetype_files:
            subject = f"Mirror {asset}: manifest update ({date_str})"
        else:
            subject = f"Mirror {asset}: {len(archetype_files)} archetypes ({date_str})"
        plan.append((subject, sorted(files)))

    leftover = sorted(p for p in meaningful if p not in used)
    if leftover:
        if leftover == ["manifests/manifest.json"]:
            plan.append((f"Rebuild repo manifest ({date_str})", leftover))
        else:
            plan.append((f"Mirror update ({date_str})", leftover))
    return plan


def current_branch() -> str:
    cp = git("rev-parse", "--abbrev-ref", "HEAD", check=False)
    return cp.stdout.strip() or "HEAD"


# --------------------------------------------------------------------------- #
# Processing
# --------------------------------------------------------------------------- #
def process_intake() -> tuple[list[dict], list[tuple[str, str]]]:
    """Process every ZIP currently in ``intake/``.

    Returns (successful results, failures) where each failure is
    (zip name, error message).
    """
    INTAKE_DIR.mkdir(parents=True, exist_ok=True)
    zips = scan_intake(INTAKE_DIR)

    print(f"Scanning {INTAKE_DIR.relative_to(REPO_ROOT)}/ ... "
          f"{len(zips)} export ZIP(s) found.")
    if not zips:
        return [], []

    results: list[dict] = []
    failures: list[tuple[str, str]] = []

    for zip_path in zips:
        try:
            result = mirror.process_export(zip_path)
            dest = move_into(zip_path, PROCESSED_DIR)
            results.append(result)
            arch = len(result["archetypes"])
            missing = len(result["missing"])
            extra = f", {missing} referenced-not-bundled" if missing else ""
            print(f"  processed: {zip_path.name} -> asset '{result['asset']}' "
                  f"({arch} archetype(s){extra}) -> {dest.parent.name}/")
        except Exception as exc:  # noqa: BLE001 -- any failure routes to failed/
            dest = move_into(zip_path, FAILED_DIR)
            failures.append((zip_path.name, f"{type(exc).__name__}: {exc}"))
            print(f"  FAILED:    {zip_path.name} -> {dest.parent.name}/ "
                  f"({type(exc).__name__}: {exc})")

    return results, failures


def run_git_stage(results: list[dict], args: argparse.Namespace) -> None:
    """Final stage: review, commit per asset, and push (with confirmation)."""
    print("\nChecking git status ...")
    if not git_available():
        print("  Not a git work tree (or git not installed); skipping git stage.")
        return

    meaningful, restore = classify_changes()

    # Leave the tree tidy: drop timestamp-only manifest rewrites.
    if restore:
        git("checkout", "--", *restore, check=False)
        print(f"  Ignored {len(restore)} timestamp-only manifest update(s).")

    if not meaningful:
        print("  No archetype or manifest changes to commit. Nothing to do.")
        return

    plan = build_commit_plan(results, meaningful, _today())
    if not plan:
        print("  No commits to make. Nothing to do.")
        return

    print(f"\nPlanned commits ({len(plan)}):")
    for subject, files in plan:
        print(f"\n  * {subject}")
        for f in files:
            print(f"      {f}")

    if args.dry_run:
        print("\nDry run: nothing was committed or pushed. "
              "(Mirrored files remain in the working tree.)")
        return

    will_push = not args.no_push
    if args.yes:
        proceed = True
    elif not sys.stdin.isatty():
        print("\nNon-interactive shell: not committing. Re-run with --yes to "
              "commit" + (" and push" if will_push else "") +
              ", or --dry-run to preview only.")
        return
    else:
        action = "commit and push" if will_push else "commit"
        answer = input(f"\nProceed to {action} the above? [y/N] ").strip().lower()
        proceed = answer in ("y", "yes")

    if not proceed:
        print("Aborted. Nothing committed. (Mirrored files remain in the working tree.)")
        return

    # Commit each group on a clean index so every commit holds exactly its own
    # files (new or modified alike). Staging one group at a time and making a
    # normal commit avoids the edge cases of path-limited "partial" commits.
    git("reset", "-q", check=False)
    made = 0
    for subject, files in plan:
        git("add", "--", *files)
        commit = git("commit", "-q", "-m", subject, check=False)
        if commit.returncode != 0:
            print(f"  commit failed for: {subject}")
            print("   ", (commit.stderr or commit.stdout).strip())
            print("  Stopping. Commits already made are kept; nothing pushed.")
            return
        made += 1
        print(f"  committed: {subject}")

    if not will_push:
        print(f"Committed {made} change(s) locally. Skipped push (--no-push).")
        return

    branch = current_branch()
    push = git("push", check=False)
    if push.returncode == 0:
        print(f"Pushed {made} commit(s) to origin/{branch}.")
    else:
        print("Push failed (commits are saved locally; push manually when ready):")
        print((push.stderr or push.stdout).strip())


def run_once(args: argparse.Namespace) -> None:
    results, failures = process_intake()

    print(f"\nSummary: {len(results)} processed, {len(failures)} failed.")
    if results:
        changed = ", ".join(sorted(r["asset"] for r in results))
        print(f"  Assets processed: {changed}")
    if failures:
        for name, err in failures:
            print(f"  Failed: {name} ({err})")

    if args.no_git:
        if results:
            print("\nSkipping git stage (--no-git).")
        return
    if results:
        run_git_stage(results, args)
    else:
        print("\nNothing processed; skipping git stage.")


# --------------------------------------------------------------------------- #
def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Batch-mirror Better Marketplace export ZIPs from intake/.",
    )
    ap.add_argument("--dry-run", action="store_true",
                    help="Process and preview the planned commits, but do not "
                         "commit or push.")
    ap.add_argument("--yes", action="store_true",
                    help="Skip the confirmation prompt (for unattended runs).")
    ap.add_argument("--no-push", action="store_true",
                    help="Commit locally but do not push.")
    ap.add_argument("--no-git", action="store_true",
                    help="Only mirror and move ZIPs; skip the git stage entirely.")
    ap.add_argument("--interval", type=float, default=None, metavar="SECONDS",
                    help="Poll intake/ repeatedly every SECONDS (pair with --yes).")
    return ap


def main(argv: list[str] | None = None) -> None:
    args = build_arg_parser().parse_args(argv)

    if args.interval is not None:
        if args.interval <= 0:
            raise SystemExit("--interval must be a positive number of seconds.")
        print(f"Polling every {args.interval:g}s. Press Ctrl-C to stop.")
        try:
            while True:
                run_once(args)
                print(f"\n--- sleeping {args.interval:g}s ---\n")
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nStopped.")
    else:
        run_once(args)


if __name__ == "__main__":
    main()
