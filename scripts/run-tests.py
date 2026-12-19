#!/usr/bin/env python3
"""Run the isolated Fabric test suite without shell-specific environment syntax."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--batch", choices=("multi-client",))
    mode.add_argument("--rerun", type=Path, metavar="SUMMARY")
    parser.add_argument("--output-dir", type=Path, help="Existing directory for a new run's local evidence")
    parser.add_argument("--timeout", type=int, metavar="SECONDS")
    args = parser.parse_args()
    if args.batch or args.rerun:
        from ai_agent_fabric.validation_batch import run_batch

        if args.output_dir is None or not args.output_dir.is_dir():
            parser.error("Batch validation requires an existing --output-dir")
        if args.timeout is None or not 1 <= args.timeout <= 600:
            parser.error("Batch validation requires an explicit --timeout from 1 to 600 seconds")
        try:
            report = run_batch(ROOT, args.output_dir, timeout=args.timeout, previous=args.rerun)
        except (OSError, ValueError) as error:
            parser.exit(2, f"Validation batch could not run: {error}\n")
        print(json.dumps(report, separators=(",", ":")))
        return 0 if report["status"] == "passed" else 1
    if args.output_dir is not None or args.timeout is not None:
        parser.error("--output-dir and --timeout require --batch or --rerun")
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
