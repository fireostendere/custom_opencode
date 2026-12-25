#!/usr/bin/env python3
"""Zero-token regression checks for workflow-integrated permission policy."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("OPENCODE_SERVER_PASSWORD", "test")
os.environ.setdefault("OPENCODE_BACKEND_URL", "http://localhost:9")
os.environ.setdefault("OPENCODE_BACKEND_PASSWORD", "test")
sys.path.insert(0, str(ROOT / "app"))

import control_plane
import server_control


def expect(request: dict[str, object], *, effect: str, risk: str, workspace: str,
           preset: str = "workspace") -> dict[str, object]:
    decision = control_plane.classify_permission(request, workspace=workspace, preset=preset)
    assert decision["effect"] == effect, (request, decision)
    assert decision["risk"] == risk, (request, decision)
    return decision


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="custom-opencode-control-plane-") as temp:
        root = Path(temp)
        workspace = root / "repo"
        workspace.mkdir()
        os.environ["CUSTOM_OPENCODE_FEATURE_STATE"] = str(root / "state" / "web-features.json")
        os.environ["OPENCODE_PERMISSION_AUDIT"] = "1"

        expect({"action":"read", "resources":["README.md"]}, effect="allow", risk="R0", workspace=str(workspace))
        expect({"action":"read", "resources":[".env"]}, effect="ask", risk="R4", workspace=str(workspace))
        expect({"permission":"read", "patterns":["../outside.txt"]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"glob", "resources":["../outside/*"]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"grep", "resources":[".env"]}, effect="ask", risk="R4", workspace=str(workspace))
        expect({"action":"shell", "resources":["git status --short"]}, effect="allow", risk="R0", workspace=str(workspace))
        expect({"action":"shell", "metadata":{"command":"pytest -q"}}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"shell", "resources":["rm -rf build"]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"shell", "resources":["cat README.md && rm -rf build"]}, effect="ask", risk="R3", workspace=str(workspace))
        # The engine lists every command of a compound line as its own resource.
        expect({"action":"shell", "resources":["git status", "git push --force"]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"shell", "resources":["git status", "cat .env"]}, effect="ask", risk="R4", workspace=str(workspace))
        # An unquoted glob reaches files the text does not name; a quoted one is a pattern.
        for command in ("cat .e*", "cat .en?", "cat .[e]nv", "cat '.'e*", 'cat "."e*'):
            expect({"action":"shell", "resources":[command]}, effect="ask", risk="R3", workspace=str(workspace))
        for command in ("grep 'a.*b' README.md", 'rg "a[bc]?" src', r"grep a\*b README.md"):
            expect({"action":"shell", "resources":[command]}, effect="allow", risk="R0", workspace=str(workspace))
        # The shell expands $VAR, braces and `--opt=/path` values after the
        # classifier has seen the literal text; none of these may stay R0.
        expect({"action":"shell", "resources":["cat $HOME/.netrc"]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"shell", "resources":["cat {/etc/passwd,README.md}"]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"shell", "resources":["grep --file=/etc/passwd x ."]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"shell", "resources":["git grep -Orm -- ."]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"shell", "resources":["git log --format=%H -n 3"]}, effect="allow", risk="R0", workspace=str(workspace))
        expect({"action":"edit", "resources":["app/web/api.js"]}, effect="allow", risk="R2", workspace=str(workspace))
        expect({"action":"edit", "resources":["../outside.txt"]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"edit", "resources":[]}, effect="ask", risk="R3", workspace=str(workspace))
        expect({"action":"edit", "resources":["app/web/api.js"]}, effect="ask", risk="R2", workspace=str(workspace), preset="safe")
        expect({"action":"webfetch", "resources":["https://example.invalid/"]}, effect="ask", risk="R1", workspace=str(workspace))
        expect({"action":"webfetch", "resources":["https://example.invalid/"]}, effect="allow", risk="R1", workspace=str(workspace), preset="autonomous")
        assert not server_control.features._rule_matches(
            {"action":"read", "resource":"src/secret.py"},
            {"action":"read", "resources":["src/*"]},
        )
        for effect, matches in (("allow", False), ("deny", True), ("ask", True)):
            assert server_control.features._rule_matches(
                {"action":"edit", "resource":"docs/*", "effect":effect},
                {"action":"edit", "resources":["docs/a.md", "app/server.py"]},
            ) is matches, effect

        # Git metadata can make server-side git run programs (fsmonitor, hooks,
        # filters, gpg): never an automatic workspace write.
        (workspace / "sub").mkdir()
        (workspace / "gitdir-link").symlink_to(workspace / ".git", target_is_directory=True)
        for target in (
            ".git/config", ".git/hooks/post-checkout", str(workspace / ".git" / "config"),
            "sub/.git", "sub/.git/info/attributes", ".gitattributes", "sub/.gitattributes",
            ".gitmodules", ".GIT/config", ".git./config", "GIT~1/config", ".git::$INDEX_ALLOCATION/config",
            "gitdir-link/config", "sub\\.git\\hooks\\pre-commit",
        ):
            for action in ("edit", "write", "patch"):
                decision = expect({"action": action, "resources": [target]}, effect="ask", risk="R4", workspace=str(workspace))
                assert "git metadata" in decision["reason"], decision
            expect({"action": "edit", "resources": [target]}, effect="ask", risk="R4", workspace=str(workspace), preset="autonomous")
        for ordinary in (".github/workflows/ci.yml", ".gitignore", "src/git.py", "docs/.gitkeep", "legit/config"):
            expect({"action": "edit", "resources": [ordinary]}, effect="allow", risk="R2", workspace=str(workspace))
        expect({"action": "shell", "resources": ["cp evil.sh .git/hooks/pre-commit"]}, effect="ask", risk="R4", workspace=str(workspace))
        expect({"action": "shell", "resources": ["touch .gitattributes"]}, effect="ask", risk="R4", workspace=str(workspace))
        expect({"action": "shell", "resources": ["git status --short"]}, effect="allow", risk="R0", workspace=str(workspace))

        # A saved project allow rule cannot punch through the git-metadata R4.
        original_rule_settings = server_control.features.project_settings
        try:
            server_control.features.project_settings = lambda directory: {
                "permissionRules": [{"action":"edit", "resource":"*", "effect":"allow"}]
            }
            decision = server_control.decision_for({"action":"edit", "resources":[".git/config"]}, str(workspace))
            assert decision["effect"] == "ask" and decision["risk"] == "R4" and not decision["auto"], decision
        finally:
            server_control.features.project_settings = original_rule_settings

        # Idle backoff: without busy sessions the worker scans all known
        # workspaces at most once per IDLE_SCAN_SECONDS, busy ones every tick.
        original_active = server_control._active_directories
        original_known = server_control._known_directories
        try:
            server_control._active_directories = lambda: []
            server_control._known_directories = lambda: ["/idle/workspace"]
            server_control.NEXT_IDLE_SCAN_AT = 0.0
            assert server_control._permission_directories() == ["/idle/workspace"]
            assert server_control._permission_directories() == []
            assert server_control.NEXT_IDLE_SCAN_AT - __import__("time").monotonic() > 5
            server_control._active_directories = lambda: ["/busy/workspace"]
            assert server_control._permission_directories() == ["/busy/workspace"]
            assert server_control._permission_directories() == ["/busy/workspace"]
            server_control._active_directories = lambda: []
            server_control.NEXT_IDLE_SCAN_AT = 0.0
            assert server_control._permission_directories() == ["/idle/workspace"]
        finally:
            server_control._active_directories = original_active
            server_control._known_directories = original_known

        original_settings = server_control.features.project_settings
        original_reply = server_control.features._permission_reply
        original_directory = server_control.features._session_directory
        original_requests = server_control.features._permission_requests
        try:
            os.environ["OPENCODE_PERMISSION_POLICY"] = "workspace"
            server_control.features.project_settings = lambda directory: {
                "permissionRules": [{"action":"read", "resource":"*", "effect":"ask"}]
            }
            decision = server_control.decision_for({"action":"read", "resources":["README.md"]}, str(workspace))
            assert decision["effect"] == "ask" and decision["source"] == "project", decision

            os.environ["OPENCODE_PERMISSION_POLICY"] = "safe"
            server_control.features.project_settings = lambda directory: {
                "permissionRules": [{"action":"edit", "resource":"*", "effect":"allow"}]
            }
            decision = server_control.decision_for({"action":"edit", "resources":["app/web/api.js"]}, str(workspace))
            assert decision["effect"] == "allow" and decision["risk"] == "R2", decision
            decision = server_control.decision_for({"action":"edit", "resources":["../outside.txt"]}, str(workspace))
            assert decision["effect"] == "ask" and decision["risk"] == "R3", decision

            server_control.features.project_settings = lambda directory: {
                "permissionRules": [{"action":"shell", "resource":"*", "effect":"allow"}]
            }
            decision = server_control.decision_for({"action":"shell", "resources":["rm -rf build"]}, str(workspace))
            assert decision["effect"] == "ask" and decision["risk"] == "R3", decision

            server_control.features.project_settings = lambda directory: {
                "permissionRules": [{"action":"shell", "resource":"*", "effect":"deny"}]
            }
            decision = server_control.decision_for({"action":"shell", "resources":["rm -rf build"]}, str(workspace))
            assert decision["effect"] == "deny" and decision["reply"] == "reject", decision

            # Client supplies only IDs. The server re-fetches the actual pending
            # permission before deciding, so action/resources cannot be forged.
            replies: list[str] = []
            os.environ["OPENCODE_PERMISSION_POLICY"] = "workspace"
            server_control.features.project_settings = lambda directory: {"permissionRules": []}
            server_control.features._session_directory = lambda session_id: str(workspace)
            server_control.features._permission_requests = lambda directory: [{
                "id":"p1", "sessionID":"s1", "action":"shell", "resources":["git status --short"]
            }]
            server_control.features._permission_reply = lambda request, reply: replies.append(reply)
            result = server_control.evaluate_permission("s1", "p1")
            assert result["autoReplied"] is True and replies == ["once"], (result, replies)

            replies.clear()
            server_control.features._permission_requests = lambda directory: [{
                "id":"p2", "sessionID":"s1", "action":"shell", "resources":["git push origin main"]
            }]
            result = server_control.evaluate_permission("s1", "p2")
            assert result["autoReplied"] is False and result["risk"] == "R3" and not replies, (result, replies)
        finally:
            server_control.features.project_settings = original_settings
            server_control.features._permission_reply = original_reply
            server_control.features._session_directory = original_directory
            server_control.features._permission_requests = original_requests

        secret_request = {"action":"shell", "resources":["TOKEN=do-not-store cat README.md"]}
        decision = control_plane.classify_permission(secret_request, workspace=str(workspace))
        control_plane.audit_decision(decision, request=secret_request, session_id="s", permission_id="p")
        audit_path = root / "state" / "permission-audit.jsonl"
        event = json.loads(audit_path.read_text(encoding="utf-8").splitlines()[-1])
        assert "do-not-store" not in json.dumps(event), event

        # A worker thread that died is started again; automatic answers depend on it.
        features, runs = server_control.features, []
        with patch.object(features, "WORKER_THREAD", None), patch.object(features, "_worker", lambda: runs.append(1)):
            for expected in (1, 2):
                features._ensure_worker()
                features.WORKER_THREAD.join(5)
                assert len(runs) == expected, "a dead worker stays dead until the next restart"

    print("Control-plane smoke passed: R0-R2 automation + project overrides + hard R3/R4 boundary + git metadata R4 + idle scan backoff")


if __name__ == "__main__":
    main()
