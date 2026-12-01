#!/usr/bin/env python3
"""Fork-only, bounded reproduction. The original checkout is never instrumented."""
import difflib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time

SOURCE = "f6ca5f3dfc0b7ecc821c070305dd8b95e736d5b2"
SOURCE_TREE = "7877ed02ef694c755279e5b04638b90ab6e0e184"
PACKAGE_TREE = "b28e6ed871d4a057798420293797f96af67a89a3"
PACKAGE = "integrations/imessage-mac"
METHOD = "testFailedUnpickKeepsTheConfirmedChoiceAndBlocksListeningUntilSaved"
SELECTOR = "AppModelTests/" + METHOD
ALLOWED = {".github/workflows/validate-swift-save-task.yml", ".github/scripts/validate-swift-save-task.py"}
RESULTS = []


def output(command, cwd=None):
    return subprocess.check_output(command, cwd=cwd, text=True, stderr=subprocess.STDOUT).strip()


def prepare_source():
    root = Path(os.environ["GITHUB_WORKSPACE"])
    evidence = Path(os.environ["RUNNER_TEMP"]) / "swift-save-validation"
    evidence.mkdir(parents=True, exist_ok=True)
    validation = output(["git", "rev-parse", "HEAD"], root)
    assert output(["git", "rev-parse", "HEAD^"], root) == SOURCE, "Unexpected validation parent"
    assert output(["git", "rev-parse", "HEAD:" + PACKAGE], root) == PACKAGE_TREE, "Native source tree changed"
    changed = set(output(["git", "diff", "--name-only", SOURCE, validation], root).splitlines())
    assert changed == ALLOWED, "Validation commit changed unexpected paths"
    shutil.copyfile(Path(__file__), Path(os.environ["RUNNER_TEMP"]) / "validate-swift-save-task.py")
    with open(os.environ["GITHUB_ENV"], "a") as stream:
        stream.write("SWIFT_VALIDATION_COMMIT=" + validation + "\n")
    (evidence / "validation-parent.json").write_text(json.dumps({"validation_commit": validation, "parent": SOURCE, "changed_paths": sorted(changed)}, indent=2) + "\n")
    subprocess.run(["git", "checkout", "--detach", SOURCE], cwd=root, check=True)
    assert output(["git", "rev-parse", "HEAD"], root) == SOURCE, "Exact source checkout failed"
    print("Exact source checkout: " + SOURCE + "; helper retained outside checkout", flush=True)
    return 0


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise RuntimeError("Instrumentation anchor is not unique: " + old[:100])
    return text.replace(old, new, 1)


def instrument(source, destination, evidence):
    # Never copy build caches; the diagnostic variant gets a fresh Swift build.
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns(".build", ".swiftpm", "node_modules"))
    changes = []
    runner = destination / "Sources/MessagesObserverKit/CommandRunner.swift"
    before = runner.read_text()
    after = replace_once(before, "import Foundation\n", '''import Foundation

private func saveTaskTrace(_ message: String) {
    let line = "[SAVE-TRACE \\(ProcessInfo.processInfo.systemUptime)] \\(message)\\n"
    FileHandle.standardError.write(Data(line.utf8))
}
''')
    after = replace_once(after, "        try process.run()\n        if let input", '''        saveTaskTrace("run.before executable=\\(launch.executable)")
        try process.run()
        saveTaskTrace("run.after pid=\\(process.processIdentifier)")
        if let input''')
    after = replace_once(after, "            DispatchQueue.global(qos: .userInitiated).async {\n", '''            DispatchQueue.global(qos: .userInitiated).async {
                saveTaskTrace("dispatch.enter pid=\\(process.processIdentifier)")
''')
    for stream in ["stdout", "stderr"]:
        pipe = "out" if stream == "stdout" else "err"
        old = f"                DispatchQueue.global().async {{ {stream}Data.set({pipe}.fileHandleForReading.readDataToEndOfFile()); group.leave() }}"
        new = f'''                DispatchQueue.global().async {{
                    saveTaskTrace("{stream}.begin pid=\\(process.processIdentifier)")
                    let data = {pipe}.fileHandleForReading.readDataToEndOfFile()
                    {stream}Data.set(data)
                    saveTaskTrace("{stream}.eof pid=\\(process.processIdentifier) bytes=\\(data.count)")
                    group.leave()
                }}'''
        after = replace_once(after, old, new)
    after = replace_once(after, "                group.wait()\n                process.waitUntilExit()", '''                saveTaskTrace("pipes.wait.before pid=\\(process.processIdentifier)")
                group.wait()
                saveTaskTrace("pipes.wait.after pid=\\(process.processIdentifier)")
                saveTaskTrace("exit.wait.before pid=\\(process.processIdentifier) running=\\(process.isRunning)")
                process.waitUntilExit()
                saveTaskTrace("exit.wait.after pid=\\(process.processIdentifier) status=\\(process.terminationStatus)")
                saveTaskTrace("continuation.resume.before pid=\\(process.processIdentifier)")''')
    resume = "                continuation.resume(returning: CommandResult(status: process.terminationStatus, stdout: stdoutData.get(), stderr: stderrData.get()))"
    after = replace_once(after, resume, resume + '\n                saveTaskTrace("continuation.resume.after pid=\\(process.processIdentifier)")')
    runner.write_text(after)
    changes.append((str(runner.relative_to(destination)), before, after))

    model = destination / "Sources/ClaudeMemMessages/AppModel.swift"
    before = model.read_text()
    after = replace_once(before, "@MainActor\nfinal class AppModel", '''private func appSaveTaskTrace(_ message: String) {
    let line = "[SAVE-TRACE \\(ProcessInfo.processInfo.systemUptime)] \\(message)\\n"
    FileHandle.standardError.write(Data(line.utf8))
}

@MainActor
final class AppModel''')
    after = replace_once(after, '''        Task {
            defer { savingPicks.remove(guid) }
            let saved = await pick(guid, ["--\\(on ? "on" : "off")"])''', '''        Task {
            appSaveTaskTrace("setObserved.task.enter guid=\\(guid)")
            defer {
                savingPicks.remove(guid)
                appSaveTaskTrace("setObserved.task.end guid=\\(guid)")
            }
            let saved = await pick(guid, ["--\\(on ? "on" : "off")"])
            appSaveTaskTrace("pick.return guid=\\(guid) saved=\\(saved)")''')
    after = replace_once(after, '''        let next = Task { [weak self] in
            _ = await previous?.value
            guard let self, let runner = self.runner else { return false }
            do {
                let result = try await runner.run(arguments)''', '''        let next = Task { [weak self] in
            appSaveTaskTrace("save.task.enter hasPrevious=\\(previous != nil)")
            _ = await previous?.value
            appSaveTaskTrace("save.previous.complete")
            guard let self, let runner = self.runner else { return false }
            do {
                appSaveTaskTrace("save.runner.await")
                let result = try await runner.run(arguments)
                appSaveTaskTrace("save.runner.return status=\\(result.status)")''')
    model.write_text(after)
    changes.append((str(model.relative_to(destination)), before, after))

    test = destination / "Tests/ClaudeMemMessagesTests/AppModelTests.swift"
    before = test.read_text()
    if before.count("await waitForSave(model)") != 2:
        raise RuntimeError("Expected exactly two save waits")
    after = before.replace("await waitForSave(model)", 'await waitForSave(model, stage: "failed-pick")', 1)
    after = after.replace("await waitForSave(model)", 'await waitForSave(model, stage: "retry-pick")', 1)
    after = replace_once(after, "private func waitForSave(_ model: AppModel) async {", '''private func waitForSave(_ model: AppModel, stage: String) async {
        let began = ProcessInfo.processInfo.systemUptime
        print("[SAVE-TRACE \\(began)] wait.begin stage=\\(stage) saving=\\(model.savingPicks)")''')
    after = replace_once(after, "        XCTAssertTrue(model.savingPicks.isEmpty)\n    }\n}", '''        print("[SAVE-TRACE \\(ProcessInfo.processInfo.systemUptime)] wait.end stage=\\(stage) elapsed=\\(ProcessInfo.processInfo.systemUptime - began) saving=\\(model.savingPicks)")
        XCTAssertTrue(model.savingPicks.isEmpty)
    }
}''')
    if after.count("XCTAssert") != before.count("XCTAssert"):
        raise RuntimeError("Instrumentation changed assertion count")
    test.write_text(after)
    changes.append((str(test.relative_to(destination)), before, after))
    patch = "".join("".join(difflib.unified_diff(a.splitlines(True), b.splitlines(True), fromfile="original/" + p, tofile="diagnostic/" + p)) for p, a, b in changes)
    (evidence / "diagnostic.patch").write_text(patch)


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
    limit = min(120, remaining)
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
    evidence = Path(os.environ["RUNNER_TEMP"]) / "swift-save-validation"
    evidence.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 12 * 60
    source = root / PACKAGE
    summary = []
    failed = False
    try:
        validation = os.environ["SWIFT_VALIDATION_COMMIT"]
        assert output(["git", "rev-parse", "HEAD"], root) == SOURCE, "Tests are not on the exact source commit"
        assert output(["git", "rev-parse", validation + "^"], root) == SOURCE, "Unexpected validation parent"
        assert output(["git", "rev-parse", SOURCE + "^{tree}"], root) == SOURCE_TREE, "Unexpected source tree"
        assert output(["git", "rev-parse", "HEAD:" + PACKAGE], root) == PACKAGE_TREE, "Native source tree changed"
        changed = set(output(["git", "diff", "--name-only", SOURCE, validation], root).splitlines())
        assert changed == ALLOWED, "Validation commit changed unexpected paths"
        subprocess.run(["git", "diff", "--exit-code", "--", PACKAGE], cwd=root, check=True)
        identity = {"source_commit": SOURCE, "checked_out_commit": output(["git", "rev-parse", "HEAD"], root), "source_tree": SOURCE_TREE, "swift_package_tree": PACKAGE_TREE, "validation_commit": validation, "swift": output(["swift", "--version"]), "macos": output(["sw_vers"]), "architecture": output(["uname", "-m"]), "changed_paths": sorted(changed)}
        (evidence / "identity.json").write_text(json.dumps(identity, indent=2) + "\n")
        print(json.dumps(identity), flush=True)
        prepare(source, "original", evidence, deadline)
        original = []
        cases = [("suite-1", 19), ("target-1", 1), ("suite-2", 19), ("target-2", 1), ("target-3", 1)]
        for label, count in cases:
            command = ["swift", "test"] if count == 19 else ["swift", "test", "--skip-build", "--filter", SELECTOR]
            original.append(run(command, source, "original-" + label, evidence, deadline, count))
            if len(original) >= 2 and any(not r["passed"] for r in original):
                break
        subprocess.run(["git", "diff", "--exit-code", "--", PACKAGE], cwd=root, check=True)
        failed = any(not r["passed"] for r in original)
        summary.append(f"Original source: {len(original)} test invocations; target failure reproduced: {any(r['target_failed'] for r in original)}.")
        if failed:
            diagnostic = Path(os.environ["RUNNER_TEMP"]) / "swift-save-diagnostic"
            instrument(source, diagnostic, evidence)
            prepare(diagnostic, "diagnostic", evidence, deadline)
            for label, count in [("suite-1", 19), ("target-1", 1), ("target-2", 1)]:
                command = ["swift", "test"] if count == 19 else ["swift", "test", "--skip-build", "--filter", SELECTOR]
                result = run(command, diagnostic, "diagnostic-" + label, evidence, deadline, count)
                if result["target_failed"] or result["timed_out"]:
                    break
            summary.append("Diagnostic copy used only after original failure; phase logging changes are saved in diagnostic.patch. Original failures remain failures.")
        else:
            summary.append("No failure reproduced in bounded original runs; no instrumented variant was run. This does not prove absence of an intermittent issue.")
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
                stream.write("## Swift save validation\n\n" + text)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(prepare_source() if sys.argv[1:] == ["--prepare"] else main())
