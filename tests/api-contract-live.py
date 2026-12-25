#!/usr/bin/env python3
"""Our own /api calls against the pinned OpenCode V2; no model is called.

Fixture backends accept any request body, so a renamed field (permission
`reply` -> `decision`, fork `boundary` -> `before`) stayed broken behind green
tests. Here the client's and the server's real functions talk to a real engine
and every refused request is a failure.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "contract-fixture"
AUTH = "Basic " + base64.b64encode(f"opencode:{PASSWORD}".encode()).decode()

WEB = """
import assert from 'node:assert/strict'
import { readFileSync, writeFileSync } from 'node:fs'
import * as api from './app/web/api.js'

const { BASE, AUTH, PROJECT, HUNK } = process.env
// The panel module needs a page; its splitter is a pure function.
const splitHunks = new Function(/^function splitHunks[^]*?^}/m.exec(readFileSync('app/web/advanced-features.js', 'utf8'))[0] + '\\nreturn splitHunks')()
const refused = []
const engine = globalThis.fetch
globalThis.fetch = async (path, options = {}) => {
  const response = await engine(new URL(path, BASE), { ...options, headers: { ...options.headers, authorization: AUTH } })
  if (!response.ok) refused.push(`${options.method || 'GET'} ${path} -> ${response.status} ${(await response.clone().text()).slice(0, 200)}`)
  return response
}
const post = (path, body) => api.request(path, { method: 'POST', body: JSON.stringify(body) })
// A failed check must not hide the refusals found before it.
process.on('exit', () => { if (refused.length) { console.error('refused by the engine:\\n' + refused.join('\\n')); process.exitCode = 1 } })

const session = await api.createSession({ directory: PROJECT, title: 'Contract' })
const id = session.id
assert.equal(session.location.directory, PROJECT)
assert.equal((await api.getSession(id)).title, 'Contract')
await api.renameSession(id, 'Renamed')
assert.equal((await api.getSession(id)).title, 'Renamed')
assert.ok((await api.listSessions({ search: 'renam' })).sessions.some((row) => row.id === id))
assert.ok((await api.listProjects()).length)
assert.ok(await api.sessionStatuses())

// Shell messages give the chat a history without a model.
for (const command of ['echo one', 'echo two']) await post(`/api/session/${id}/shell`, { command })
const history = await api.getContext(id)
assert.equal(history.length, 2, JSON.stringify(history))
assert.equal((await api.getContextPage(id)).messages.length, 2)
const cut = await api.forkSession(id, history[1].id)
assert.equal((await api.getContext(cut.id)).length, 1, 'a fork at a message must drop that message and everything after it')
const full = await api.forkSession(id)
assert.equal((await api.getContext(full.id)).length, 2)

const { agents, providers } = await api.getControls(PROJECT)
assert.ok(agents.some((agent) => agent.id === 'plan') && Array.isArray(providers))
await api.switchAgent(id, 'plan')
await api.switchModel(id, { providerID: 'fixture', id: 'fixture' })
const switched = await api.getSession(id)
assert.equal(switched.agent, 'plan')
assert.equal(switched.model.id, 'fixture')

assert.equal((await api.getVcs(PROJECT)).branch.current ?? (await api.getVcs(PROJECT)).branch, 'main')
assert.deepEqual((await api.getFileStatus(PROJECT)).map((row) => row.file), ['dir/#1.txt'])
const [diff, ...others] = await api.getVcsDiff(PROJECT)
assert.equal(others.length, 0)
assert.equal(diff.file, 'dir/#1.txt')
const hunks = splitHunks(diff.patch, diff.file)
assert.equal(hunks.length, 2, 'two distant edits are two hunks:\\n' + diff.patch)
writeFileSync(HUNK, hunks[1].raw) // reverted by server_calls()
await api.getSessionDiff(id)
assert.equal(await api.getFileContent(PROJECT, 'dir/a b.json'), '{"content":1}\\n')

for (const reply of ['once', 'reject']) {
  const asked = api.dataOf(await post(`/api/session/${id}/permission`, { action: 'fixture', resources: [reply] }))
  assert.equal(asked.effect, 'ask', JSON.stringify(asked))
  await api.replyPermission(id, asked.id, reply)
}
assert.deepEqual(api.dataOf(await api.request(`/api/session/${id}/permission`)), [])

await api.sendPrompt(session, { text: 'queued', delivery: 'queue' })
await api.sendPrompt(session, { text: 'now' })
await api.abortSession(id)
for (const chat of [cut.id, full.id, id]) await api.deleteSession(chat)
"""


def main() -> None:
    binary = os.environ.get("OPENCODE2_BIN") or shutil.which("opencode2")
    assert binary, "the pinned opencode2 is required"
    with tempfile.TemporaryDirectory(prefix="api-contract-", ignore_cleanup_errors=True) as temporary:
        home = Path(temporary).resolve()
        project = home / "project"
        (project / "dir").mkdir(parents=True)
        (project / "dir/a b.json").write_text('{"content":1}\n')
        lines = [f"line {number}\r\n" for number in range(40)]
        (project / "dir/#1.txt").write_bytes("".join(lines).encode())
        git = ["git", "-C", str(project), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-qb", "main"], check=True)
        subprocess.run([*git, "config", "core.autocrlf", "false"], check=True)
        subprocess.run([*git, "add", "."], check=True)
        subprocess.run([*git, "commit", "-qm", "base"], check=True)
        changed = {number: "changed\r\n" for number in (2, 38)}
        (project / "dir/#1.txt").write_bytes("".join(changed.get(n, line) for n, line in enumerate(lines)).encode())
        config = home / ".config/opencode"
        config.mkdir(parents=True)
        (config / "opencode.json").write_text(json.dumps({
            "permissions": [{"action": "fixture", "resource": "*", "effect": "ask"}],
            # Nothing listens there: a prompt is admitted, the turn itself fails.
            "providers": {"fixture": {
                "package": "aisdk:@ai-sdk/openai-compatible", "name": "Fixture",
                "settings": {"baseURL": "http://127.0.0.1:9/v1", "apiKey": "fixture"},
                "models": {"fixture": {"name": "Fixture", "limit": {"context": 32768, "output": 2048}}},
            }},
        }))
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = {key: value for key, value in os.environ.items() if not key.startswith(("OPENCODE", "CUSTOM_OPENCODE", "XDG_"))}
        env.update(HOME=str(home), OPENCODE_DISABLE_AUTOUPDATE="1", OPENCODE_PASSWORD=PASSWORD, BASE=f"http://127.0.0.1:{port}", AUTH=AUTH, PROJECT=str(project), HUNK=str(home / "hunk.patch"))
        log = home / "engine.log"
        with log.open("wb") as sink:
            engine = subprocess.Popen([binary, "serve", "--port", str(port)], cwd=project, env=env, stdout=sink, stderr=sink, start_new_session=True)
        try:
            deadline = time.monotonic() + 40
            while True:
                try:
                    with urlopen(Request(env["BASE"] + "/api/session", headers={"Authorization": AUTH}), timeout=5):
                        break
                except OSError:
                    assert engine.poll() is None and time.monotonic() < deadline, "the engine did not start"
                    time.sleep(0.2)
            web = subprocess.run(["node", "--input-type=module", "-e", WEB], cwd=ROOT, env=env, timeout=120)
            assert web.returncode == 0, "the web client's calls do not match the engine"
            server_calls(env["BASE"], home, project)
        except BaseException:
            print(log.read_text(errors="replace")[-3000:], file=sys.stderr)
            raise
        finally:
            os.killpg(engine.pid, signal.SIGTERM)
            engine.wait(timeout=20)
    print("API contract passed: web and server requests are accepted by the pinned OpenCode")


def server_calls(backend: str, home: Path, project: Path) -> None:
    """The Python side: the background worker's and the policy's requests."""
    os.environ.update(
        OPENCODE_BACKEND_URL=backend, OPENCODE_BACKEND_PASSWORD=PASSWORD, OPENCODE_SERVER_PASSWORD="web-fixture",
        OPENCODE_SCRATCH_DIRECTORY=str(home / "scratch"), OPENCODE_PROJECT_ROOTS=str(home),
        CUSTOM_OPENCODE_FEATURE_STATE=str(home / "state/features.json"),
        CUSTOM_OPENCODE_RUNTIME_DB=str(home / "state/runtime.sqlite3"),
    )
    sys.path.insert(0, str(ROOT / "app"))
    import server
    import server_features as features
    import server_runtime as runtime

    call = features._backend_request_json
    session = features._data(call("POST", "/api/session", {"location": {"directory": str(project)}}))
    sid = session["id"]
    call("POST", f"/api/session/{sid}/model", {"model": {"providerID": "fixture", "id": "fixture"}})
    call("POST", f"/api/session/{sid}/shell", {"command": "echo one"})
    assert features._session_directory(sid) == str(project)
    assert runtime._fork(features, sid)["id"] != sid

    call("POST", f"/api/session/{sid}/permission", {"action": "fixture", "resources": ["once"]})
    pending = features._permission_requests(str(project))
    assert [row["resources"] for row in pending] == [["once"]], pending
    features._permission_reply(pending[0], "once")
    assert features._permission_requests(str(project)) == []

    assert features._status_payload() is not None
    features._send_backend_prompt(sid, "hello", [])
    runtime._interrupt(features, sid)
    # "Revert hunk" from the panel: the last hunk of a CRLF file.
    patch = (home / "hunk.patch").read_bytes().decode()
    features.git_revert({"directory": str(project), "path": "dir/#1.txt", "mode": "hunk", "patch": patch})
    text = (project / "dir/#1.txt").read_bytes()
    assert text.count(b"changed\r\n") == 1 and text.endswith(b"line 38\r\nline 39\r\n"), text[-60:]

    assert server.scratch_in_use(str(project)) is True
    assert server.scratch_in_use(str(home / "nobody")) is False


if __name__ == "__main__":
    main()
