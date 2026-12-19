"""Bounded validation of the Fabric multi-client source checkout."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


@dataclass(frozen=True)
class Check:
    argv: tuple[str, ...]
    requires: tuple[str, ...] = ()


def python_check(file: str, *selectors: str, requires: tuple[str, ...] = ()) -> Check:
    return Check(
        (sys.executable, "-B", "-m", "unittest", "discover", "-v", "-s", "tests", "-p", file,
         *(part for selector in selectors for part in ("-k", selector))),
        requires,
    )


CHECKS = {
    "adapters": python_check(
        "test_codex_project.py", "test_pinned_tool_catalog", "test_both_bound_clients_restore",
        "test_copilot_adapter_adds_client", "test_two_bound_clients",
    ),
    "runtime-update": python_check(
        "test_project_update.py", "test_repair_after_committed_cleanup_boundaries",
        "test_update_preserves_binding", "test_update_preserves_project_data",
    ),
    "snapshot-contract": Check(("node", "--test", "--test-reporter=tap", "command-center/src/validate-snapshot.test.js")),
    "snapshot-export": python_check("test_project_task_export.py", requires=("snapshot-contract",)),
}

BATCH = "multi-client"
STATUSES = {"passed", "failed", "timed-out", "unavailable", "blocked", "reused"}


def prior_results(path: Path | None, root: Path) -> dict[str, str]:
    if path is None:
        return {}
    report = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(report, dict) or report.get("schema_version") != 1 or report.get("batch") != BATCH:
        raise ValueError("Expected a version 1 multi-client batch summary")
    if report.get("source_root") != str(root):
        raise ValueError("Previous batch belongs to another source checkout")
    groups = report.get("groups")
    if not isinstance(groups, dict) or set(groups) != set(CHECKS):
        raise ValueError("Previous batch has a different check inventory")
    statuses = {}
    for name, entry in groups.items():
        if not isinstance(entry, dict) or not isinstance(entry.get("status"), str) or entry["status"] not in STATUSES:
            raise ValueError(f"Invalid previous result for {name}")
        statuses[name] = entry["status"]
    if all(status in {"passed", "reused"} for status in statuses.values()):
        raise ValueError("Previous batch has no failed or blocked checks to rerun")
    return statuses


def _counts(log: Path) -> dict[str, int | None]:
    tests = failed = skipped = None
    with log.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            if match := re.fullmatch(r"(?:Ran |# tests )(\d+)(?: tests? in .*)?\n?", line):
                tests = int(match[1])
            elif match := re.fullmatch(r"# fail (\d+)\s*", line):
                failed = int(match[1])
            elif match := re.fullmatch(r"# skipped (\d+)\s*", line):
                skipped = int(match[1])
            elif match := re.fullmatch(r"(OK|FAILED)(?: \(([^)]*)\))?\s*", line):
                values = dict(re.findall(r"(failures|errors|skipped)=(\d+)", match[2] or ""))
                failed = sum(int(values.get(key, 0)) for key in ("failures", "errors"))
                skipped = int(values.get("skipped", 0))
    return {"tests": tests, "failed": failed, "skipped": skipped}


def _result(status: str, *, reason: str | None = None) -> dict:
    return {
        "status": status, "reason": reason, "exit_code": None, "duration_seconds": 0,
        "counts": {"tests": None, "failed": None, "skipped": None}, "log": None,
    }


def run_check(root: Path, name: str, output: Path, deadline: float) -> dict:
    start = time.monotonic()
    remaining = deadline - start
    if remaining <= 0:
        return _result("timed-out", reason="batch deadline reached before starting")
    check = CHECKS[name]
    argv = list(check.argv)
    executable = shutil.which(argv[0])
    if executable is None:
        return _result("unavailable", reason=f"Executable not found: {argv[0]}")
    argv[0] = executable
    log = output / f"{name}.log"
    environment = {**os.environ, "PYTHONPATH": str(root / "src"), "PYTHONIOENCODING": "utf-8"}
    with log.open("xb") as stream:
        try:
            process = subprocess.run(argv, cwd=root, env=environment, stdout=stream,
                                     stderr=subprocess.STDOUT, timeout=remaining, check=False)
        except subprocess.TimeoutExpired:
            result = _result("timed-out", reason="batch deadline reached")
        except OSError as error:
            result = _result("unavailable", reason=f"Could not launch check ({type(error).__name__})")
            stream.write(f"\n{error}\n".encode("utf-8", errors="replace"))
        else:
            result = _result("passed" if process.returncode == 0 else "failed",
                             reason="nonzero exit; see local log" if process.returncode else None)
            result["exit_code"] = process.returncode
    counts = _counts(log)
    if result["status"] == "passed" and (not counts["tests"] or counts["failed"] != 0):
        result.update(status="failed", reason="No successful test count reported; see local log")
    return {**result, "duration_seconds": round(time.monotonic() - start, 3), "counts": counts, "log": str(log)}


def run_batch(root: Path, output_parent: Path, *, timeout: int, previous: Path | None = None) -> dict:
    root = root.resolve()
    prior = prior_results(previous, root)
    output = Path(tempfile.mkdtemp(prefix=f"fabric-{BATCH}-", dir=output_parent.resolve()))
    started = time.monotonic()
    deadline = started + timeout
    results = {
        name: _result("reused", reason="not executed; previously passed")
        for name, status in prior.items() if status in {"passed", "reused"}
    }
    with ThreadPoolExecutor(max_workers=2) as pool:
        while len(results) < len(CHECKS):
            ready = [(name, check) for name, check in CHECKS.items()
                     if name not in results and all(dep in results for dep in check.requires)]
            if not ready:
                raise ValueError("Validation batch has unresolved check dependencies")
            running = {}
            for name, check in ready:
                blocked = [dep for dep in check.requires if results[dep]["status"] not in {"passed", "reused"}]
                if blocked:
                    results[name] = _result("blocked", reason="Prerequisite did not pass: " + ", ".join(blocked))
                else:
                    running[name] = pool.submit(run_check, root, name, output, deadline)
            for name, future in running.items():
                results[name] = future.result()
    summary = output / "summary.json"
    successful = all(item["status"] in {"passed", "reused"} for item in results.values())
    report = {
        "schema_version": 1, "batch": BATCH, "timeout_seconds": timeout,
        "source_root": str(root), "mode": "focused-rerun" if previous is not None else "full-batch",
        "duration_seconds": round(time.monotonic() - started, 3),
        "status": "passed" if successful else "failed",
        "reused_groups": sum(item["status"] == "reused" for item in results.values()),
        "previous_report": str(previous.resolve()) if previous is not None else None,
        "summary": str(summary), "groups": results,
    }
    summary.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report
