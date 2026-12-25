#!/usr/bin/env python3
"""Our own /api calls and plugins against the pinned OpenCode V2; no paid model is called.

Fixture backends accept any request body, so a renamed field (permission
`reply` -> `decision`, fork `boundary` -> `before`) stayed broken behind green
tests. Here the client's and the server's real functions talk to a real engine
and every refused request is a failure. The plugins run in that engine too: it
loads them differently from Node and picks the provider transport itself.
"""
from __future__ import annotations

import base64
import gzip
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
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

# Replaces every provider request after dnd-fast-tier, as the budget guard does.
REWRITE = """
import { linkProviderRequest } from './tui/lib/pending-provider-requests.js'
export default { id: 'fixture.rewrite', async setup(ctx) {
  await ctx.session.hook('http.request', event => {
    const headers = new Headers(event.request.headers)
    headers.set('x-rewritten', '1')
    event.request = linkProviderRequest(event.request, new Request(event.request, { headers }))
  })
} }
"""


class OpenAI(BaseHTTPRequestHandler):
    """The Responses API on loopback; like some accounts, it refuses the priority tier.

    It also stands in for Gemini, whose turns only have to be counted.
    """

    seen: list = []

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        self.seen.append("WebSocket")
        self.send_error(426)

    def do_POST(self) -> None:
        if "enerateContent" in self.path:  # Gemini
            return self.answer(200, "text/event-stream", {
                "candidates": [{"content": {"role": "model", "parts": [{"text": "OK"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7},
            })
        assert self.headers["content-encoding"] == "gzip", "a rewritten body must stay compressed"
        body = json.loads(gzip.decompress(self.rfile.read(int(self.headers["content-length"]))))
        self.seen.append(body)
        if body.get("service_tier"):
            return self.answer(400, "application/json", {"error": {"message": "Unsupported service_tier"}})
        message = {"type": "message", "id": "m1", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "OK", "annotations": []}]}
        usage = {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}
        self.answer(200, "text/event-stream", *(
            {"type": "response.created", "response": {"id": "r1"}},
            {"type": "response.output_item.added", "output_index": 0, "item": {**message, "content": []}},
            {"type": "response.output_text.delta", "item_id": "m1", "output_index": 0, "content_index": 0, "delta": "OK"},
            {"type": "response.output_item.done", "output_index": 0, "item": message},
            {"type": "response.completed", "response": {"id": "r1", "status": "completed", "usage": usage}},
        ))

    def answer(self, status: int, kind: str, *events: dict) -> None:
        self.send_response(status)
        self.send_header("content-type", kind)
        self.end_headers()
        sse = kind == "text/event-stream"
        self.wfile.write("".join(f"data: {json.dumps(event)}\n\n" if sse else json.dumps(event) for event in events).encode())


def install_plugins(config: Path) -> None:
    """The installer's layout, limited to the plugins that plugin_calls() exercises."""
    shutil.copy2(ROOT / "config/events.js", config)
    shutil.copytree(ROOT / "config/prompts", config / "prompts")
    shutil.copytree(ROOT / "config/plugins/tui/lib", config / "plugins/tui/lib")
    for name in ("config-manager", "context-lanes", "dnd-fast-tier", "gemini-rate-limit", "orchestrated-qwen"):
        shutil.copy2(ROOT / f"config/plugins/{name}.js", config / "plugins")
    (config / "plugins/z-rewrite.js").write_text(REWRITE)
    # context-lanes waits a few seconds for missing game skills.
    for name in ("odm-dm-policy", "yolo-dm", "odm-narrator", "dnd-session"):
        skill = config / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(f"---\nname: {name}\ndescription: fixture\n---\nfixture\n")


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
        install_plugins(config)
        openai = ThreadingHTTPServer(("127.0.0.1", 0), OpenAI)
        threading.Thread(target=openai.serve_forever, daemon=True).start()
        template = json.loads((ROOT / "config/opencode.json.template").read_text().replace("__RAG_DISABLED__", "true"))
        shipped = template["providers"]["openai"]
        local = {"baseURL": f"http://127.0.0.1:{openai.server_port}/v1", "apiKey": "fixture"}
        (config / "opencode.json").write_text(json.dumps({
            "permissions": [{"action": "fixture", "resource": "*", "effect": "ask"}],
            # Nothing listens there: a prompt is admitted, the turn itself fails.
            "providers": {"openai": {**shipped, "settings": {**shipped["settings"], **local, "encoding": "gzip"}}, "google": {
                "package": "@opencode/ai/providers/google", "settings": local, "models": {"gemini": {}},
            }, "fixture": {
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
            plugin_calls(home, project)
        except BaseException:
            print(log.read_text(errors="replace")[-3000:], file=sys.stderr)
            raise
        finally:
            os.killpg(engine.pid, signal.SIGTERM)
            engine.wait(timeout=20)
    print("API contract passed: the pinned OpenCode accepts web and server requests and runs the plugins on OpenAI turns")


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


def plugin_calls(home: Path, project: Path) -> None:
    """What reaches the provider once the installed plugins have run."""
    import server_features as features

    def turn(model: str, provider: str = "openai") -> list:
        """One chat turn; returns the OpenAI requests it made."""
        ref = {"providerID": provider, "id": model}
        # A title of our own: the engine must not ask the model for one.
        session = features._data(call("POST", "/api/session", {"location": {"directory": str(project)}, "title": "Plugins", "model": ref}))
        before = len(OpenAI.seen)
        call("POST", f"/api/session/{session['id']}/prompt", {"text": "hello"})
        deadline = time.monotonic() + 30
        while True:
            history = features._data(call("GET", f"/api/session/{session['id']}/context"))
            reply = next((row for row in history if row["type"] == "assistant" and row["time"].get("completed")), None)
            if reply:
                assert "WebSocket" not in OpenAI.seen, "OpenAI turns bypass the HTTP hooks"
                assert not reply.get("error"), reply["error"]
                return OpenAI.seen[before:]
            assert time.monotonic() < deadline, (history, OpenAI.seen[before:])
            time.sleep(0.1)

    call = features._backend_request_json
    # The tier is added and, once refused, taken back by a plugin whose request
    # another plugin has replaced in between.
    refused, accepted = turn("gpt-6-dnd-edition")
    assert refused["service_tier"] == "priority" and "service_tier" not in accepted
    assert {**refused, "service_tier": None} == {**accepted, "service_tier": None}

    # config-manager saves an orchestration, context-lanes puts its prompt on the wire.
    session = features._data(call("POST", "/api/session", {"location": {"directory": str(project)}}))
    definition = {"providerID": "openai", "id": "mine", "baseModelID": "gpt-6-luna", "prompt": "ALWAYS VERIFY THE FIXTURE"}
    call("POST", f"/api/session/{session['id']}/command", {"name": "addorchestration", "text": json.dumps(definition)})
    (request,) = turn("mine")
    assert request["model"] == "gpt-6-luna" and definition["prompt"] in json.dumps(request), list(request)

    # The Gemini panel counts the engine's step events.
    turn("gemini", "google")
    usage = json.loads((home / ".local/state/custom-opencode/rate-limit.json").read_text())["usage"]
    assert (usage["requestsToday"], usage["tokensLastMinute"]) == (1, 5), usage


if __name__ == "__main__":
    main()
