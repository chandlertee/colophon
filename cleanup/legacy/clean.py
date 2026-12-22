#!/usr/bin/env python3
"""
clean.py — Run the full Calibre cleanup pipeline against a library.

Mechanical fixes first (cheap, deterministic, no network), then ISBN-driven
recovery for the remaining hard cases. The mechanical steps clean up the
inputs that the ISBN-driven steps consume, so their signal-to-noise is much
better when they run later.

Steps:
  1. audit             read-only catalog of the current state
  2. fix_pipes         normalize 'Name| Credential' bugs in authors
  3. fix_year_suffix   strip trailing '(YYYY)' from titles
  4. fix_isbns         claim ISBNs from filenames/paths (no network)
  5. fix_duplicates    merge same-ISBN/same-edition duplicate records
  6. fix_covers        fetch covers for has_cover=0 books; emit a
                       deletion-candidates CSV for garbage titles
  7. recover_titles    text-scan + fetch canonical metadata for broken
                       titles (slow, network-bound; produces a review CSV)

Default mode is DRY-RUN. Pass --apply to write changes for steps that
auto-apply (currently 5 and 6). Steps 2-4 (fix_pipes, fix_year_suffix,
fix_isbns) always produce reports only from here — review them
visually on the dashboard at /cards/<section> and click "Apply this
step" once you're satisfied. Step 7 (recover_titles) is also
report-only; apply happens via `apply_decisions.py --section
recover_titles` after you mark rows accept (or via the cards UI).

After all steps run, a unified HTML dashboard is generated at
`cleanup/reports/<slug>/dashboard.html` summarizing every section's
findings with sample rows + links out to the full CSVs. Pass
`--no-report` to skip it.

After this script in --apply mode:
  1. Open the review CSV (location printed at the end)
  2. Fill 'accept' (or 'yes' / 'accepted' / 'y') in the action column
  3. Run `apply_decisions.py --section recover_titles --apply` to commit
  4. (Optional) re-run audit to see the final state

Usage:
    python3 cleanup/clean.py --plan
    python3 cleanup/clean.py --library "$LIB"
    python3 cleanup/clean.py --library "$LIB" --apply
    python3 cleanup/clean.py --library "$LIB" --apply --skip-recover
    python3 cleanup/clean.py --library "$LIB" --apply --audit-after
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib.paths import get_paths


DEFAULT_LIBRARY = "/path/to/Calibre Library"

# (script_name, supports_apply, one_line_description)
#
# `supports_apply=False` means clean.py runs the script in report-only
# mode even when invoked with --apply. The user is expected to review
# the CSV visually on the dashboard at /cards/<section> and click
# "Apply this step" to commit. Reserves --apply from clean.py for the
# steps where bulk auto-apply is safe by design (fix_duplicates only
# merges the safe tier without explicit accept; fix_covers' apply path
# stages candidates rather than installing — see fix_covers --stage-only).
STEPS = [
    ("audit",           False, "read-only catalog of the current state"),
    ("fix_pipes",       False, "normalize 'Name| Credential' author bugs (cards: /cards/fix_pipes)"),
    ("fix_year_suffix", False, "strip '(YYYY)' from titles (cards: /cards/fix_year_suffix)"),
    ("fix_isbns",       False, "claim ISBNs from filenames/paths (cards: /cards/fix_isbns)"),
    ("fix_duplicates",  True,  "merge same-ISBN/same-edition duplicate records"),
    ("fix_covers",      True,  "fetch covers; emit deletion-candidates CSV"),
    ("recover_titles",  False, "text-scan + fetch metadata (produces review CSV)"),
]


def print_plan(library: str, apply_mode: bool, skip_recover: bool) -> None:
    bar = "=" * 64
    print(bar)
    print("CALIBRE CLEANUP PIPELINE")
    print(bar)
    print(f"Library:  {library}")
    print(f"Mode:     {'APPLY (writes changes)' if apply_mode else 'DRY RUN (no writes)'}")
    print()
    print("Steps:")
    for i, (name, supports_apply, desc) in enumerate(STEPS, 1):
        if skip_recover and name == "recover_titles":
            continue
        if apply_mode and supports_apply:
            flag = "[--apply --stage-only]" if name == "fix_covers" else "[--apply]"
        else:
            flag = "[report-only]"
        print(f"  {i}. {name + '.py':<20s} {flag:<22s}  {desc}")
    if not skip_recover:
        n = len(STEPS) + 1
        print(f"  {n}. [HUMAN]              fill 'accept' in the review CSV")
        print(f"  {n+1}. apply_decisions.py  {'[--apply]' if apply_mode else '[report-only]':<14s}  commit accepted decisions (--section recover_titles)")
        print(f"  {n+2}. report.py           [report-only]   unified dashboard (HTML)")
    else:
        n = len(STEPS) + 1
        print(f"  {n}. report.py           [report-only]   unified dashboard (HTML)")
    print()
    print("Rationale: mechanical fixes first (cheap, deterministic, no")
    print("network) clean up the inputs that ISBN-driven steps consume —")
    print("better signal-to-noise for the harder work that follows.")
    print(bar)
    print()


def run_step(script_name: str, library: str, apply_flag: bool) -> int:
    """Run one cleanup script with --library and (optionally) --apply.

    fix_covers in --apply mode runs with --stage-only so covers are
    fetched into the per-library staging dir and queued in
    cover_proposals.csv for review at /cards/propose_covers instead of
    landing in the library unreviewed. Direct invocation of
    `fix_covers.py --apply` (without --stage-only) preserves the legacy
    fetch-and-install behaviour for users who trust the auto-pick.
    """
    script_path = Path(__file__).parent / f"{script_name}.py"
    cmd = ["python3", str(script_path), "--library", library]
    if apply_flag:
        cmd.append("--apply")
        if script_name == "fix_covers":
            cmd.append("--stage-only")
    bar = "-" * 64
    print()
    print(bar)
    extra = " --apply" if apply_flag else ""
    if apply_flag and script_name == "fix_covers":
        extra += " --stage-only"
    print(f"> Running: {script_name}.py{extra}")
    print(bar)
    print()
    return subprocess.run(cmd).returncode


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the full Calibre cleanup pipeline in the recommended order.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--library", default=DEFAULT_LIBRARY,
                        help=f"Library path (default: {DEFAULT_LIBRARY!r})")
    parser.add_argument("--apply", action="store_true",
                        help="Run auto-apply steps with --apply (currently "
                             "fix_duplicates safe-tier merge + fix_covers). "
                             "fix_pipes/fix_year_suffix/fix_isbns are "
                             "always report-only from clean.py — review and "
                             "apply them via the dashboard cards UI.")
    parser.add_argument("--skip-recover", action="store_true",
                        help="Skip recover_titles (the slow network-bound step).")
    parser.add_argument("--plan", action="store_true",
                        help="Print the planned steps and exit without running.")
    parser.add_argument("--audit-after", action="store_true",
                        help="Re-run audit at the end so you can see the new state.")
    parser.add_argument("--no-report", action="store_true",
                        help="Skip the unified dashboard HTML generation at the end.")
    args = parser.parse_args()

    print_plan(args.library, args.apply, args.skip_recover)

    if args.plan:
        return 0

    # Sanity check: library exists
    db_path = Path(args.library) / "metadata.db"
    if not db_path.exists():
        print(f"ERROR: no metadata.db at {db_path}", file=sys.stderr)
        return 1

    paths = get_paths(Path(args.library))

    failures: list[tuple[str, int]] = []
    for name, supports_apply, _ in STEPS:
        if args.skip_recover and name == "recover_titles":
            continue
        apply_flag = args.apply and supports_apply
        rc = run_step(name, args.library, apply_flag)
        if rc != 0:
            failures.append((name, rc))
            print(f"\nWARN: step '{name}' exited with code {rc}. Continuing.")

    if args.audit_after:
        bar = "=" * 64
        print()
        print(bar)
        print("Final audit — current state after all writes")
        print(bar)
        run_step("audit", args.library, False)

    # Always generate the dashboard at the end — fast, read-only, summarizes
    # everything in one place. Skipped only with --no-report.
    dashboard_path = None
    if not args.no_report:
        bar = "-" * 64
        print()
        print(bar)
        print("> Generating unified dashboard")
        print(bar)
        print()
        rc = run_step("report", args.library, False)
        if rc == 0:
            dashboard_path = paths.report("dashboard.html")

    # Summary
    bar = "=" * 64
    print()
    print(bar)
    print("PIPELINE COMPLETE")
    print(bar)
    if failures:
        print("Failures:")
        for name, rc in failures:
            print(f"  - {name}.py: exit code {rc}")
        print()

    if dashboard_path and dashboard_path.exists():
        print(f"Unified dashboard:")
        print(f"  {dashboard_path}")
        print(f"  open {dashboard_path}")
        print()

    if not args.skip_recover:
        report_csv = paths.report("recover_titles_report.csv")
        print("NEXT STEPS (review queue from recover_titles):")
        print(f"  1. Open the review CSV:")
        print(f"       {report_csv}")
        print(f"  2. Fill 'accept' in the action column for proposals you want.")
        print(f"  3. Commit accepted decisions:")
        print(f"       python3 cleanup/apply_decisions.py --section recover_titles --library {args.library!r} --apply")
        print(f"  4. (Optional) re-audit to confirm the result:")
        print(f"       python3 cleanup/audit.py --library {args.library!r}")
        print()

    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
