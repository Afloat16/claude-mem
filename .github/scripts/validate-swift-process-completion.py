#!/usr/bin/env python3
"""Bounded native validation of an exact, uninstrumented Swift fix commit."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

SOURCE = "a21e936023d3d429a6bf90336076358f49cab6bc"
SOURCE_TREE = "01cecba5c5d682ab0effe43e72245ec1c703ca37"
BASE = "170de9d6b1d6df27d0cd6affccb950ef4c100dbb"
PACKAGE_TREE = "d8b0169c1dd2ac2d5f77e063abed2e3ffef53da9"
PACKAGE = "integrations/imessage-mac"
METHOD = "testFailedUnpickKeepsTheConfirmedChoiceAndBlocksListeningUntilSaved"
SELECTOR = "AppModelTests/" + METHOD
APP_MODEL_TEST_BLOB = "fee8af02e8456bc49caf68ec93baed75341ed4e0"
ALLOWED = {".github/workflows/validate-swift-process-completion.yml", ".github/scripts/validate-swift-process-completion.py"}
SOURCE_PATHS = {PACKAGE + "/Sources/MessagesObserverKit/CommandRunner.swift", PACKAGE + "/Tests/MessagesObserverKitTests/MessagesObserverKitTests.swift"}
RESULTS = []


def output(command, cwd=None):
    return subprocess.check_output(command, cwd=cwd, text=True, stderr=subprocess.STDOUT).strip()

def prepare_source():
    root = Path(os.environ["GITHUB_WORKSPACE"])
    evidence = Path(os.environ["RUNNER_TEMP"]) / "swift-process-completion"
    evidence.mkdir(parents=True, exist_ok=True)
    validation = output(["git", "rev-parse", "HEAD"], root)
    assert output(["git", "rev-parse", "HEAD^"], root) == SOURCE, "Unexpected validation parent"
    assert output(["git", "rev-parse", SOURCE + "^"], root) == BASE, "Unexpected fix parent"
    assert set(output(["git", "diff", "--name-only", BASE, SOURCE], root).splitlines()) == SOURCE_PATHS, "Unexpected source changes"
    assert output(["git", "rev-parse", "HEAD:" + PACKAGE], root) == PACKAGE_TREE, "Native source tree changed"
    changed = set(output(["git", "diff", "--name-only", SOURCE, validation], root).splitlines())
    assert changed == ALLOWED, "Validation commit changed unexpected paths"
    shutil.copyfile(Path(__file__), Path(os.environ["RUNNER_TEMP"]) / "validate-swift-process-completion.py")
    with open(os.environ["GITHUB_ENV"], "a") as stream:
        stream.write("SWIFT_VALIDATION_COMMIT=" + validation + "\n")
    (evidence / "validation-parent.json").write_text(json.dumps({"validation_commit": validation, "parent": SOURCE, "changed_paths": sorted(changed)}, indent=2) + "\n")
    subprocess.run(["git", "checkout", "--detach", SOURCE], cwd=root, check=True)
    assert output(["git", "rev-parse", "HEAD"], root) == SOURCE, "Exact source checkout failed"
    print("Exact source checkout: " + SOURCE + "; helper retained outside checkout", flush=True)
    return 0

def sample_descendants(parent, label, evidence):
    table = output(["ps", "-axo", "pid=,ppid=,command="])
    entries = []
    for line in table.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3:
            entries.append((int(parts[0]), int(parts[1]), parts[2]))
    descendants = {parent}
    for _ in range(8):
        new = {pid for pid, ppid, _ in entries if ppid in descendants}
        if new <= descendants:
            break
        descendants |= new
    (evidence / (label + ".processes.txt")).write_text("\n".join(f"{pid} {ppid} {cmd}" for pid, ppid, cmd in entries if pid in descendants))
    for pid, _, command in entries:
        if pid in descendants and ("ClaudeMemMessagesPackageTests" in command or "/xctest" in command):
            try:
                result = subprocess.run(["sample", str(pid), "1", "-file", str(evidence / f"{label}.{pid}.sample.txt")], capture_output=True, text=True, timeout=8)
                (evidence / f"{label}.{pid}.sample-command.txt").write_text(result.stdout + result.stderr)
            except (OSError, subprocess.TimeoutExpired) as error:
                (evidence / f"{label}.{pid}.sample-error.txt").write_text(str(error))

def run(command, cwd, label, evidence, deadline, expected=None):
    remaining = deadline - time.monotonic()
    if remaining < 10:
        raise RuntimeError("Bounded validation time budget exhausted")
    limit = min(180 if expected is None else 120, remaining)
    log = evidence / (label + ".log")
    began = time.monotonic()
    timed_out = False
    sampled = []
    with log.open("w") as stream:
        proc = subprocess.Popen(command, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        while proc.poll() is None:
            elapsed = time.monotonic() - began
            if expected is not None:
                for threshold in [15, 35]:
                    if elapsed >= threshold and threshold not in sampled:
                        sampled.append(threshold)
                        try:
                            sample_descendants(proc.pid, f"{label}-{threshold}s", evidence)
                        except Exception as error:
                            (evidence / f"{label}-{threshold}s.sample-error.txt").write_text(str(error))
            if elapsed >= limit:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=5)
                break
            time.sleep(0.25)
        code = proc.wait()
    text = log.read_text(errors="replace")
    counts = [int(n) for n in re.findall(r"Executed\s+(\d+)\s+tests?,\s+with\s+\d+\s+failures?", text)]
    target_seen = bool(re.search(r"Test Case .*" + re.escape(METHOD) + r".* (?:started|passed|failed)", text))
    target_failed = bool(re.search(r"Test Case .*" + re.escape(METHOD) + r".* failed", text))
    valid = expected is None or (expected in counts and target_seen)
    row = {"label": label, "command": command, "exit_code": code, "timed_out": timed_out, "seconds": round(time.monotonic() - began, 3), "executed_counts": counts, "expected_tests": expected, "target_seen": target_seen, "target_failed": target_failed, "valid_test_execution": valid, "passed": code == 0 and not timed_out and valid, "samples_at_seconds": sampled}
    RESULTS.append(row)
    (evidence / "results.json").write_text(json.dumps(RESULTS, indent=2) + "\n")
    print(json.dumps(row), flush=True)
    if code != 0 or not valid or timed_out:
        print("\n".join(text.splitlines()[-45:]), flush=True)
    return row

def prepare(package, label, evidence, deadline):
    build = run(["swift", "build"], package, label + "-build", evidence, deadline)
    if not build["passed"]:
        raise RuntimeError(label + " build failed; no test pass is claimed")
    listing = run(["swift", "test", "list"], package, label + "-discovery", evidence, deadline)
    names = (evidence / (label + "-discovery.log")).read_text()
    selected = [line for line in names.splitlines() if line.strip().endswith("/" + METHOD)]
    if not listing["passed"] or len(selected) != 1:
        raise RuntimeError("Test discovery did not identify exactly one target")

def main():
    root = Path(os.environ["GITHUB_WORKSPACE"])
    evidence = Path(os.environ["RUNNER_TEMP"]) / "swift-process-completion"
    evidence.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 14 * 60
    source = root / PACKAGE
    summary = []
    failed = False
    try:
        validation = os.environ["SWIFT_VALIDATION_COMMIT"]
        assert output(["git", "rev-parse", "HEAD"], root) == SOURCE, "Tests are not on the exact source commit"
        assert output(["git", "rev-parse", validation + "^"], root) == SOURCE, "Unexpected validation parent"
        assert output(["git", "rev-parse", SOURCE + "^"], root) == BASE, "Unexpected fix parent"
        assert output(["git", "rev-parse", SOURCE + "^{tree}"], root) == SOURCE_TREE, "Unexpected source tree"
        assert output(["git", "rev-parse", "HEAD:" + PACKAGE], root) == PACKAGE_TREE, "Native source tree changed"
        assert output(["git", "rev-parse", "HEAD:" + PACKAGE + "/Tests/ClaudeMemMessagesTests/AppModelTests.swift"], root) == APP_MODEL_TEST_BLOB, "Existing save assertions changed"
        changed = set(output(["git", "diff", "--name-only", SOURCE, validation], root).splitlines())
        assert changed == ALLOWED, "Validation commit changed unexpected paths"
        source_changes = set(output(["git", "diff", "--name-only", BASE, SOURCE], root).splitlines())
        assert source_changes == SOURCE_PATHS, "Unexpected source changes"
        subprocess.run(["git", "diff", "--exit-code"], cwd=root, check=True)
        identity = {"source_commit": SOURCE, "checked_out_commit": output(["git", "rev-parse", "HEAD"], root), "source_tree": SOURCE_TREE, "base_commit": BASE, "swift_package_tree": PACKAGE_TREE, "existing_app_model_tests_blob": APP_MODEL_TEST_BLOB, "validation_commit": validation, "swift": output(["swift", "--version"]), "macos": output(["sw_vers"]), "architecture": output(["uname", "-m"]), "validation_changed_paths": sorted(changed), "source_changed_paths": sorted(source_changes)}
        (evidence / "identity.json").write_text(json.dumps(identity, indent=2) + "\n")
        print(json.dumps(identity), flush=True)
        negative = {"source_commit": "f6ca5f3dfc0b7ecc821c070305dd8b95e736d5b2", "source_tree": "7877ed02ef694c755279e5b04638b90ab6e0e184", "swift_package_tree": "b28e6ed871d4a057798420293797f96af67a89a3", "job_url": "https://github.com/Afloat16/claude-mem/actions/runs/46576241126/job/142399319917", "artifact_id": 15453146404, "observed": "Original full 19-test suite failed the save-retry test; original target alone passed. Original and trace-only samples stopped in Process.waitUntilExit. This prior run is a negative control, not a claim of a failing main commit."}
        (evidence / "negative-control.json").write_text(json.dumps(negative, indent=2) + "\n")
        prepare(source, "fixed", evidence, deadline)
        names = (evidence / "fixed-discovery.log").read_text()
        discovered = [line for line in names.splitlines() if re.match(r"^\w+\.\w+/test\w+$", line)]
        assert len(discovered) == 20, "Expected all 19 existing tests plus the launch-failure regression"
        cases = [("suite-1", 20), ("suite-2", 20), ("target-1", 1), ("target-2", 1), ("target-3", 1)]
        fixed = []
        for label, count in cases:
            command = ["swift", "test"] if count == 20 else ["swift", "test", "--skip-build", "--filter", SELECTOR]
            result = run(command, source, "fixed-" + label, evidence, deadline, count)
            fixed.append(result)
            if not result["passed"]:
                raise RuntimeError(label + " failed; stopping further test attempts for diagnosis")
        subprocess.run(["git", "diff", "--exit-code"], cwd=root, check=True)
        summary.append(f"Exact uninstrumented fix {SOURCE}: two complete 20-test suites and three single-target runs passed ({sum(r['expected_tests'] for r in fixed)} test executions).")
        for label, command in [("root-typecheck", ["npm", "run", "typecheck:root"]), ("root-bundle-build", ["npm", "run", "build"])]:
            result = run(command, root, label, evidence, deadline)
            if not result["passed"]:
                raise RuntimeError(label + " failed")
        subprocess.run(["git", "diff", "--exit-code", "--", PACKAGE], cwd=root, check=True)
        summary.append("Root TypeScript check and bundle build passed; the native source and existing save assertions remained unchanged during verification.")
        summary.append("The prior negative control is recorded separately; no instrumented variant or baseline rerun was used in this job.")
    except Exception as error:
        failed = True
        summary.append("Validation incomplete: " + repr(error))
        print(summary[-1], flush=True)
    finally:
        text = "\n".join(summary) + "\n"
        (evidence / "summary.txt").write_text(text)
        print(text, flush=True)
        if os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
                stream.write("## Swift process completion validation\n\n" + text)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(prepare_source() if sys.argv[1:] == ["--prepare"] else main())
