#!/usr/bin/env python3
"""Run the reproducible, model-free regression matrix and retain every suite result.

The one full runner, local and in CI: `python3 tests/matrix.py --output DIR`
(`--suite NAME` narrows it). `scripts/verify.sh`, the pre-install gate, is its fast offline core.

Live providers, real RAG/DipTrace, kernel sandboxing and real service deployment
are deliberately separate acceptance gates, never silently counted as passes.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import site
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SUITES = [
    ("audit-model-context", [sys.executable, "tests/audit-fixes-regression.py"]),
    ("audit-mcp-payload", ["node", "tests/audit-fixes-regression.mjs"]),
    ("execution-ledger", [sys.executable, "tests/execution-ledger-regression.py"]),
    ("request-budget-protocol", ["node", "tests/request-budget-regression.mjs"]),
    ("tool-fabric-contracts", [sys.executable, "tests/tool-fabric-smoke.py", "--contracts-only"]),
    ("core", ["bash", "scripts/verify.sh"]),
    ("native-goal", [sys.executable, "tests/goal-live.py"]),
    ("api-contract-live", [sys.executable, "tests/api-contract-live.py"]),
    ("runtime-v3", ["bash", "tests/verify-runtime-v3.sh"]),
    ("routing-effort", [sys.executable, "tests/model-routing-effort-smoke.py"]),
    ("install-update-fixtures", ["bash", "tests/install-regression.sh"]),
    ("bootstrap", ["bash", "tests/bootstrap-regression.sh"]),
    ("ponytail", ["bash", "tests/ponytail-provision-regression.sh"]),
    ("composed-server", [sys.executable, "tests/web-server-smoke.py"]),
    ("web-security", [sys.executable, "tests/web-security-smoke.py"]),
    ("runtime-invariants", [sys.executable, "tests/runtime-invariants-smoke.py"]),
    ("runtime-perf", [sys.executable, "tests/runtime-perf-regression.py"]),
    ("control-plane", [sys.executable, "tests/control-plane-smoke.py"]),
    ("queue-reconciliation", [sys.executable, "tests/runtime-queue-reconcile-smoke.py"]),
    ("tui-panels", ["node", "tests/tui-regression.mjs"]),
    ("tui-clipboard", ["node", "tests/tui-clipboard-regression.mjs"]),
    ("panel-submit", ["node", "tests/panel-submit-regression.mjs"]),
    ("stream-render", ["node", "tests/stream-render-smoke.mjs"]),
    ("dnd-http-hooks", ["node", "tests/dnd-http-hooks-regression.mjs"]),
    ("queue-badges-browser", [sys.executable, "tests/queue-badge-convergence.py"]),
    ("web-session-create", [sys.executable, "tests/web-session-create-e2e.py"]),
    ("web-session-native", [sys.executable, "tests/web-session-native-e2e.py"]),
    ("web-fixtures-browser", [sys.executable, "tests/web-fixture-e2e.py"]),
    ("web-production-frontend", [sys.executable, "tests/local-web-harness.py", "test"]),
    ("web-critical-controls", [sys.executable, "tests/web-critical-controls-e2e.py"]),
    ("web-sidebar-pagination", [sys.executable, "tests/web-sidebar-pagination-e2e.py"]),
    ("goal-browser", [sys.executable, "tests/goal-web-e2e.py"]),
    ("web-ux-regression", [sys.executable, "tests/web-ux-regression-e2e.py"]),
    ("web-panel-scroll", [sys.executable, "tests/web-panel-scroll-e2e.py"]),
    ("web-runtime-status", [sys.executable, "tests/web-runtime-status-e2e.py"]),
    ("packaged-tui-pty", ["bash", "tests/tui-package-smoke.sh"]),
    ("integration-contract", [sys.executable, "scripts/integration-preflight.py"]),
    ("workflow-cli-consistency", [sys.executable, "tests/workflow-cli-consistency.py"]),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--suite", action="append", choices=[name for name, _ in SUITES])
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error("--timeout must be positive")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    # Resolve the real browser cache before replacing HOME/XDG for each suite.
    # Isolation must not hide the browser installed by the calling CI job.
    browser_cache = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or str(
        (
            Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "ms-playwright"
        ).resolve()
    )
    # pip --user installs (playwright, mcp) live in the real HOME's user site;
    # swapping HOME per suite would hide them exactly like the browser cache.
    user_site = site.getusersitepackages() if site.ENABLE_USER_SITE else ""
    if not (user_site and os.path.isdir(user_site)):
        user_site = ""
    rows = []
    report = {
        "startedAt": datetime.now(timezone.utc).isoformat(),
        "suites": rows,
        "externalGates": [
            "paid provider inference",
            "live RAG corpus",
            "live DipTrace",
            "kernel sandbox execution",
            "real install/service supervision",
        ],
    }
    for name, command in SUITES:
        if args.suite and name not in args.suite:
            continue
        with tempfile.TemporaryDirectory(prefix="opencode-audit-") as temporary:
            env = {
                k: v
                for k, v in os.environ.items()
                if not k.startswith(
                    (
                        "OPENCODE_",
                        "CUSTOM_OPENCODE_",
                        "TOKEN_PLAN_",
                        "MCP_RAG_",
                        "DIPTRACE_MCP_",
                        "GEMINI_",
                        "GOOGLE_",
                    )
                )
            }
            env.update(
                HOME=temporary,
                XDG_CONFIG_HOME=temporary + "/.config",
                XDG_DATA_HOME=temporary + "/.local/share",
                XDG_STATE_HOME=temporary + "/.local/state",
                XDG_CACHE_HOME=temporary + "/.cache",
                PYTHONUNBUFFERED="1",
                PLAYWRIGHT_BROWSERS_PATH=browser_cache,
            )
            if os.environ.get("OPENCODE2_BIN"):
                env["OPENCODE2_BIN"] = os.environ["OPENCODE2_BIN"]
            if user_site:
                env["PYTHONPATH"] = os.pathsep.join(
                    part for part in (user_site, os.environ.get("PYTHONPATH", "")) if part
                )
            # Safety valve, not harness contamination: keep the pinned CLI's own updater
            # detached from any bare invocation inside suites (the OPENCODE_* strip above
            # would otherwise drop the workflow-level gate).
            env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
            started = time.monotonic()
            with (output / f"{name}.log").open("w") as log:
                process = subprocess.Popen(
                    command,
                    cwd=ROOT,
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
                try:
                    code = process.wait(timeout=args.timeout)
                    status = "PASS" if code == 0 else "FAIL"
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGTERM)
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        os.killpg(process.pid, signal.SIGKILL)
                        process.wait()
                    code, status = 124, "TIMEOUT"
            row = {
                "name": name,
                "status": status,
                "exitCode": code,
                "seconds": round(time.monotonic() - started, 3),
                "log": f"{name}.log",
                "command": command,
            }
            rows.append(row)
            report["ok"] = all(row["status"] == "PASS" for row in rows)
            temporary_report = output / "report.json.tmp"
            temporary_report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            temporary_report.replace(output / "report.json")
            print(f"{status:7} {name} ({row['seconds']}s)", flush=True)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
