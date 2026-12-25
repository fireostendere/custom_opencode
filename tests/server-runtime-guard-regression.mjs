import assert from "node:assert/strict"
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath, pathToFileURL } from "node:url"
import { register } from "node:module"
import { gunzipSync, gzipSync, zstdCompressSync, zstdDecompressSync } from "node:zlib"

register("./opencode-plugin-stub-hooks.mjs", import.meta.url)
process.env.OPENCODE_RUNTIME_PLUGIN_TOKEN = "test-token"
// One bounded wait per user turn (production default 2000 ms).
process.env.OPENCODE_CONTEXT_HOT_PATH_WAIT_MS = "250"
process.env.OPENCODE_POLICY_HEALTH_TTL_MS = "100"
const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const source = readFileSync(resolve(root, "config/plugins/server-runtime-guard.js"), "utf8")
assert.ok(!source.includes("/internal/runtime/tool-cache"))
assert.ok(!source.includes("structuredClone(body)"), "request bodies must not be deep-cloned per step")

const calls = []
let contextFailure = false
let contextDelayMs = 0
let contextText = "fresh snapshot"
let catalogCalls = 0
let recoveredBudget = false
let delayedContextBudget = false
let contextBudgetAborted = false
let budgetState = null // null = healthy root
let approvalGranted = false
let requestBeforeFailure = null
let requestAfterGate = null
const json = (value, status = 200) =>
  new Response(JSON.stringify(value), { status, headers: { "content-type": "application/json" } })
const originalFetch = globalThis.fetch
globalThis.fetch = async (url, init) => {
  const path = String(url)
  if (contextFailure && path.endsWith("/internal/runtime/context"))
    throw new DOMException("The operation timed out.", "TimeoutError")
  calls.push({ url: path, payload: JSON.parse(init.body), at: Date.now() })
  if (path.endsWith("/internal/runtime/context"))
    return await new Promise((resolve, reject) => {
      const timer = setTimeout(() => resolve(json({ text: contextText })), contextDelayMs)
      init.signal.addEventListener("abort", () => {
        clearTimeout(timer)
        reject(init.signal.reason)
      }, { once: true })
    })
  if (delayedContextBudget && path.endsWith("/internal/runtime/context-budget"))
    return await new Promise((resolve, reject) => {
      const timer = setTimeout(() => resolve(json({ granted: false, state: "pending" })), 2100)
      init.signal.addEventListener("abort", () => {
        contextBudgetAborted = true
        clearTimeout(timer)
        reject(init.signal.reason)
      }, { once: true })
    })
  if (path.endsWith("/internal/runtime/execution-budget")) {
    const granted = recoveredBudget || approvalGranted
    return json({ granted, state: granted ? "granted" : "pending" })
  }
  if (path.endsWith("/internal/runtime/request-before") && requestBeforeFailure)
    return json({ ok: false, error: requestBeforeFailure }, 503)
  if (path.endsWith("/internal/runtime/request-after") && requestAfterGate) await requestAfterGate
  const exhausted = recoveredBudget && path.endsWith("/internal/runtime/bind")
  return json({
    maxOutputTokens: 1024,
    tools: exhausted ? 10 : 0,
    calls: exhausted ? 10 : 0,
    output_reserved: 0,
    finish_used: 0,
    started_at: Date.now(),
    limits: { toolAttempts: 10, calls: 10, outputTokens: 4096, finishTokens: 256, seconds: 60 },
    ...(path.endsWith("/internal/runtime/bind") && budgetState ? budgetState : {}),
    command: "wrapped",
    cwd: "/repo",
    shell: "/bin/sh",
    env: {
      OPENCODE_SERVER_PASSWORD: "must-not-be-regranted",
      OPENCODE_RUNTIME_PLUGIN_TOKEN: "must-not-be-regranted",
    },
  })
}
const count = (suffix, sessionID) =>
  calls.filter((entry) => entry.url.endsWith(suffix) && (!sessionID || entry.payload.sessionID === sessionID)).length
const warnings = []
const originalWarn = console.warn
console.warn = (...args) => warnings.push(args.join(" "))
const MANAGED = "Server runtime context (deduplicated, budgeted, checkpoint/RAG/repo aware):\n"
const request = (sessionID, extra = {}, url = "https://api.openai.com/v1/responses") => ({
  sessionID,
  model: { providerID: "openai", id: "gpt-6-luna" },
  request: new Request(url, {
    method: "POST",
    body: JSON.stringify({ input: [], tools: [{ type: "function", name: "ordinary_tool" }], max_output_tokens: 4096 }),
  }),
  ...extra,
})

try {
  const plugin = (
    await import(pathToFileURL(resolve(root, "config/plugins/server-runtime-guard.js")).href)
  ).default
  const hooks = {}
  const tools = []
  const ctx = {
    session: {
      hook: async (name, callback) => {
        hooks[`session:${name}`] = callback
      },
    },
    model: {
        list: async () => {
          catalogCalls += 1
          throw new Error('catalog unavailable')
        },
    },
    tool: {
      hook: async (name, callback) => {
        hooks[`tool:${name}`] = callback
      },
      transform: async (fn) => {
        await fn({
          add: (tool) => tools.push(tool),
        })
      },
    },
    shell: {
      hook: async (name, callback) => {
        hooks[`shell:${name}`] = callback
      },
    },
  }
  await plugin.setup(ctx)
  for (const [url, expected] of [
    ["https://chatgpt.com/backend-api/codex/responses", undefined],
    ["https://api.openai.com/v1/responses", 1024],
  ]) {
    const requestEvent = {
      sessionID: "ses_request_budget",
      model: { providerID: "openai", id: "gpt-6-luna" },
      request: new Request(url, {
        method: "POST",
        body: JSON.stringify({ input: [], max_output_tokens: 4096 }),
      }),
    }
    await hooks["session:http.request"](requestEvent)
    assert.equal((await requestEvent.request.json()).max_output_tokens, expected)
  }
  assert.equal(catalogCalls, 1, 'catalog refresh must be cached across hooks')
  // A body already inside the allocation is forwarded as the same Request.
  const untouched = {
    sessionID: "ses_request_budget",
    model: { providerID: "openai", id: "gpt-6-luna" },
    request: new Request("https://api.openai.com/v1/responses", { method: "POST", body: JSON.stringify({ input: [], max_output_tokens: 512 }) }),
  }
  const untouchedRequest = untouched.request
  await hooks["session:http.request"](untouched)
  assert.equal(untouched.request, untouchedRequest, "an unchanged body must not be re-serialized")
  const untouchedResponse = { request: untouched.request, response: new Response("data: [DONE]\n\n") }
  await hooks["session:http.response"](untouchedResponse)
  assert.equal(await untouchedResponse.response.text(), "data: [DONE]\n\n")

  // A ChatGPT sign-in sends zstd, not a plain JSON body. Keep an unchanged wire
  // request byte-exact; a rewritten one stays compressed, because ChatGPT
  // refuses plain bodies over ~1 MiB.
  for (const [encoding, compress, decompress] of [["zstd", zstdCompressSync, zstdDecompressSync], ["gzip", gzipSync, gunzipSync]]) {
    for (const compact of [true, false]) {
      const sessionID = `ses_encoded_${encoding}_${compact}`
      const body = compact
        ? { model: "gpt-6", input: [], instructions: "Summarize." }
        : { input: [], max_output_tokens: 4096 }
      const bytes = compress(Buffer.from(JSON.stringify(body)))
      const original = new Request(compact
        ? "https://chatgpt.com/backend-api/codex/responses/compact"
        : "https://api.openai.com/v1/responses", {
        method: "POST", body: bytes,
        headers: { "content-type": "application/json", "content-encoding": encoding,
          "content-length": String(bytes.length), "x-request-id": sessionID },
      })
      const event = request(sessionID, { request: original, kind: compact ? "compaction" : "primary" })
      await hooks["session:http.request"](event)
      assert.equal(event.request.headers.get("x-request-id"), sessionID)
      if (compact) {
        assert.equal(event.request, original, "unchanged compaction keeps its compressed Request")
        assert.equal(event.request.headers.get("content-encoding"), encoding)
        assert.deepEqual(Buffer.from(await event.request.clone().arrayBuffer()), bytes)
      } else {
        assert.equal(event.request.headers.get("content-encoding"), encoding)
        assert.equal(event.request.headers.get("content-length"), null, "rewrites must remove the stale wire length")
        const wire = decompress(Buffer.from(await event.request.clone().arrayBuffer()))
        assert.deepEqual(JSON.parse(wire.toString("utf8")), { ...body, max_output_tokens: 1024 })
      }
      assert.deepEqual(Buffer.from(await original.clone().arrayBuffer()), bytes, "decoding never consumes the original")
      const response = { sessionID, request: event.request, response: json({ usage: { output_tokens: 3 } }) }
      await hooks["session:http.response"](response)
      await response.response.text()
      await new Promise(resolve => setTimeout(resolve, 0))
      const usage = calls.filter(entry => entry.url.endsWith("/internal/runtime/request-after") && entry.payload.sessionID === sessionID)
      assert.equal(usage.length, 1, "encoded requests retain their budget accounting")
      assert.equal(usage[0].payload.usage.output, 3)
    }
  }
  const unsupportedEncoding = request("ses_unsupported_encoding")
  unsupportedEncoding.request.headers.set("content-encoding", "snappy")
  await assert.rejects(hooks["session:http.request"](unsupportedEncoding), /Unsupported provider request encoding: snappy/)

  for (const id of ['msg_turn_1', 'msg_turn_2']) {
    await hooks['session:context']({
      sessionID: 'ses_turn_budget',
      agent: 'dnd-narrator',
      model: { providerID: 'openai', id: 'gpt-6-dnd-edition' },
      messages: [{ id, role: 'user', content: [{ type: 'text', text: 'ход' }] }],
      system: [],
    })
    const event = {
      sessionID: 'ses_turn_budget',
      model: { providerID: 'openai', id: 'gpt-6-dnd-edition' },
      request: new Request('https://api.openai.com/v1/responses', {
        method: 'POST', body: JSON.stringify({ input: [], max_output_tokens: 4096 }),
      }),
    }
    await hooks['session:http.request'](event)
  }
  assert.deepEqual(
    calls.filter((entry) => entry.url.endsWith('/internal/runtime/bind') && entry.payload.sessionID === 'ses_turn_budget').map((entry) => entry.payload.turnID),
    ['msg_turn_1', 'msg_turn_2'],
    'each user message must receive a fresh root budget',
  )

  // One /bind per model step: the provider request reuses the step's binding,
  // a repeated context hook for the same step does not bind again, and media
  // payloads never inflate the transcript estimate.
  const image = { type: "media", mediaType: "image/png", data: "A".repeat(1_000_000) }
  const stepMessages = [
    { id: "msg_step", role: "user", content: [{ type: "text", text: "describe" }, image] },
  ]
  const stepContext = { sessionID: "ses_steps", agent: "build", model: { providerID: "openai", id: "gpt-6-luna" }, messages: stepMessages, system: [] }
  contextDelayMs = 0
  await hooks["session:context"](stepContext)
  await hooks["session:context"]({ ...stepContext, messages: stepMessages, system: [] })
  await hooks["session:http.request"](request("ses_steps"))
  assert.equal(count("/internal/runtime/bind", "ses_steps"), 1, "one bind per (session, turn, message count)")
  const stepBind = calls.find((entry) => entry.url.endsWith("/internal/runtime/bind") && entry.payload.sessionID === "ses_steps")
  assert.ok(stepBind.payload.activeContextTokens < 2000, `base64 media must not count by size (${stepBind.payload.activeContextTokens})`)
  assert.equal(stepBind.payload.query, "describe")
  await hooks["session:context"]({ ...stepContext, messages: [...stepMessages, { role: "assistant", content: [{ type: "text", text: "ok" }] }], system: [] })
  assert.equal(count("/internal/runtime/bind", "ses_steps"), 2, "a new step re-binds")
  // A compaction prompt (id-less user message) keeps the turn and its query.
  await hooks["session:context"]({ ...stepContext, messages: [...stepMessages, { role: "user", content: "Summarize the conversation." }], system: [] })
  const compactionBind = calls.filter((entry) => entry.url.endsWith("/internal/runtime/bind") && entry.payload.sessionID === "ses_steps").at(-1)
  assert.equal(compactionBind.payload.turnID, "msg_step")
  assert.equal(compactionBind.payload.query, "describe")

  recoveredBudget = true
  const recoveredRequest = {
    sessionID: 'ses_recovered_budget',
    model: { providerID: 'openai', id: 'gpt-6-luna' },
    request: new Request('https://api.openai.com/v1/responses', {
      method: 'POST', body: JSON.stringify({ input: [], tools: [{ type: 'function', name: 'ordinary_tool' }], max_output_tokens: 4096 }),
    }),
  }
  await hooks['session:http.request'](recoveredRequest)
  assert.deepEqual((await recoveredRequest.request.json()).tools, [{ type: 'function', name: 'ordinary_tool' }], 'approved extension must restore ordinary tools')
  recoveredBudget = false

  // A spent completion reserve fails at once with a readable message instead
  // of polling a human form for 45 s and dying on a raw BudgetExceeded.
  budgetState = { finish_used: 1 }
  const spentStarted = Date.now()
  const checksBefore = calls.filter((entry) => entry.payload.action === "check").length
  await assert.rejects(
    hooks["session:http.request"](request("ses_reserve_spent")),
    (error) => error.name === "BudgetExceeded" && /Бюджет хода исчерпан: резерв на финальный ответ/.test(error.message) && !error.message.includes("{"),
  )
  assert.ok(Date.now() - spentStarted < 1000, "spent reserve must not wait for an approval")
  assert.equal(calls.filter((entry) => entry.payload.action === "check").length, checksBefore, "no approval polling")
  assert.equal(count("/internal/runtime/request-before", "ses_reserve_spent"), 0)
  // An approval that already exists is still applied without waiting.
  approvalGranted = true
  const approved = request("ses_reserve_approved")
  await hooks["session:http.request"](approved)
  assert.deepEqual((await approved.request.json()).tools, [{ type: "function", name: "ordinary_tool" }])
  assert.ok(calls.some((entry) => entry.payload.sessionID === "ses_reserve_approved" && entry.payload.action === "apply"))
  approvalGranted = false
  // Titles, compaction and generation are never gated, polled or failed.
  for (const kind of ["title", "compaction", "generate"]) {
    const auxiliary = request(`ses_aux_${kind}`, { kind })
    const executionBefore = count("/internal/runtime/execution-budget")
    await hooks["session:http.request"](auxiliary)
    assert.equal(count("/internal/runtime/execution-budget"), executionBefore, `${kind} must skip gating`)
    const reservation = calls.filter((entry) => entry.url.endsWith("/internal/runtime/request-before")).at(-1)
    assert.equal(reservation.payload.finishOnly, false)
  }
  budgetState = null
  requestBeforeFailure = "BudgetExceeded: model call budget exhausted; durable budget checkpoint saved"
  const titleRequest = request("ses_aux_title", { kind: "title" })
  await hooks["session:http.request"](titleRequest)
  const titleResponse = { request: titleRequest.request, response: new Response("data: {}\n\n") }
  await hooks["session:http.response"](titleResponse)
  assert.equal(await titleResponse.response.text(), "data: {}\n\n", "an unreserved auxiliary request still completes")
  await assert.rejects(
    hooks["session:http.request"](request("ses_primary_exhausted")),
    (error) => error.name === "BudgetExceeded" && error.message.includes("исчерпан лимит вызовов модели") && !error.message.includes("durable"),
  )
  requestBeforeFailure = null
  // Lost bookkeeping never fails a finished provider call.
  const lost = { request: new Request("https://api.openai.com/v1/responses"), response: new Response("data: [DONE]\n\n") }
  await hooks["session:http.response"](lost)
  assert.equal(await lost.response.text(), "data: [DONE]\n\n")
  assert.ok(warnings.some((line) => line.includes("lost its request budget identity")))
  // A later hook replaced the Request after ours ran (typed-output): the one
  // pending reservation of that session is still settled, exactly once.
  const replaced = request("ses_replaced")
  await hooks["session:http.request"](replaced)
  const afterBefore = count("/internal/runtime/request-after")
  const swapped = { sessionID: "ses_replaced", request: new Request(replaced.request, { body: "{}", method: "POST" }), response: new Response("data: [DONE]\n\n") }
  await hooks["session:http.response"](swapped)
  await swapped.response.text()
  await new Promise((resolve) => setTimeout(resolve, 20))
  assert.equal(count("/internal/runtime/request-after"), afterBefore + 1, "replaced request still settles its reservation")
  const again = { sessionID: "ses_replaced", request: replaced.request, response: new Response("data: [DONE]\n\n") }
  await hooks["session:http.response"](again)
  await again.response.text()
  await new Promise((resolve) => setTimeout(resolve, 20))
  assert.equal(count("/internal/runtime/request-after"), afterBefore + 1, "a reservation is never settled twice")
  // Two calls in flight: a session count cannot tell them apart. The engine gives
  // every plugin its own copy of the helper module, so link through another copy.
  const { linkProviderRequest } = await import("../config/plugins/tui/lib/pending-provider-requests.js?another-plugin")
  const flights = [request("ses_parallel"), request("ses_parallel", { kind: "title" })]
  for (const flight of flights) await hooks["session:http.request"](flight)
  const [reserved] = calls.filter((entry) => entry.url.endsWith("/internal/runtime/request-before") && entry.payload.sessionID === "ses_parallel")
  const retyped = linkProviderRequest(flights[0].request, new Request(flights[0].request, { body: "{}" }))
  const answered = { sessionID: "ses_parallel", request: retyped, response: new Response("data: [DONE]\n\n") }
  await hooks["session:http.response"](answered)
  await answered.response.text()
  await new Promise((resolve) => setTimeout(resolve, 0))
  assert.deepEqual(
    calls.filter((entry) => entry.url.endsWith("/internal/runtime/request-after") && entry.payload.sessionID === "ses_parallel").map((entry) => entry.payload.requestID),
    [reserved.payload.requestID], "a linked replacement settles its own reservation",
  )

  // The terminal SSE chunk is delivered while the ledger write is still pending.
  let releaseAfter
  requestAfterGate = new Promise((resolve) => { releaseAfter = resolve })
  const streamed = request("ses_stream")
  await hooks["session:http.request"](streamed)
  const streamResponse = { request: streamed.request, response: new Response('data: {"usage":{"output_tokens":3}}\n\ndata: [DONE]\n\n') }
  await hooks["session:http.response"](streamResponse)
  const text = await Promise.race([
    streamResponse.response.text(),
    new Promise((_, reject) => setTimeout(() => reject(new Error("final chunk waited for request-after")), 500)),
  ])
  assert.ok(text.includes("[DONE]"))
  releaseAfter()
  requestAfterGate = null
  await new Promise((resolve) => setTimeout(resolve, 10))
  const after = calls.filter((entry) => entry.url.endsWith("/internal/runtime/request-after") && entry.payload.sessionID === "ses_stream")
  assert.equal(after.length, 1)
  assert.equal(after[0].payload.usage.output, 3)

  // Compaction consumes final text; Qwen can otherwise finish in reasoning only.
  // V2 names the session's own agent on a compaction request; only `kind` tells.
  for (const [kind, providerID, id, expected] of [
    ['compaction', 'ollama', 'qwen3.8-heretic:27b', 'none'],
    ['compaction', 'ollama', 'qwen3.8:27b', 'none'],
    ['primary', 'ollama', 'qwen3.8-heretic:27b', 'high'],
    ['compaction', 'ollama', 'gpt-oss:20b', 'high'],
    ['compaction', 'other', 'qwen3.8:27b', 'high'],
  ]) {
    const event = {
      sessionID: 'ses_compaction', agent: 'build', kind, model: { providerID, id },
      request: new Request('http://localhost:11434/v1/chat/completions', {
        method: 'POST',
        body: JSON.stringify({ messages: [{ role: 'user', content: 'Summarize the Cedar project.' }], max_tokens: 8192, reasoning_effort: 'high' }),
      }),
    }
    await hooks['session:http.request'](event)
    const body = await event.request.json()
    assert.equal(body.reasoning_effort, expected, `${kind}/${providerID}/${id}`)
    assert.equal(body.max_tokens, 1024, 'compaction must retain the output budget cap')
  }
  const toolBeforeCalls = calls.filter((entry) => entry.url.endsWith('/internal/runtime/tool-before')).length
  await hooks['tool:execute.before']({
    sessionID: 'ses_tool_fast_path',
    cwd: '/repo',
    tool: 'read',
    input: { path: 'README.md' },
  })
  const latestToolBefore = calls.filter((entry) => entry.url.endsWith('/internal/runtime/tool-before')).at(-1)
  assert.ok(latestToolBefore, 'combined tool-before call recorded')
  assert.equal(latestToolBefore.payload.countBudget, true)
  assert.equal(
    calls.filter((entry) => entry.url.endsWith('/internal/runtime/tool-before')).length,
    toolBeforeCalls + 1,
  )
  assert.equal(
    calls.filter((entry) => entry.url.endsWith('/internal/runtime/budget-tool')).length,
    0,
    'tool budget admission must not require a second runtime round trip',
  )

  const budgetTool = tools.find((tool) => tool.name === 'context_budget')
  assert.ok(budgetTool, 'context_budget tool registered')
  assert.deepEqual(budgetTool.input.properties.action.enum, ['status', 'request'])
  const budgetOutput = await budgetTool.execute({ action: 'request', tokens: 120000, reason: 'large refactor' }, { sessionID: 'ses_budget' })
  const budgetCall = calls.find((entry) => entry.url.endsWith('/internal/runtime/context-budget'))
  assert.equal(budgetCall.payload.sessionID, 'ses_budget')
  assert.equal(budgetCall.payload.action, 'request')
  assert.equal(budgetCall.payload.tokens, 120000)
  assert.ok(budgetOutput.content && typeof budgetOutput.content === 'string')
  delayedContextBudget = true
  const waitedAt = performance.now()
  await budgetTool.execute({ action: 'request', tokens: 121000, reason: 'wait for human' }, { sessionID: 'ses_budget_wait' })
  assert.ok(performance.now() - waitedAt >= 2000, 'context request must outlive the normal 1.8s control timeout')
  assert.equal(contextBudgetAborted, false, 'fresh human approval wait must not be aborted early')
  delayedContextBudget = false
  const event = {
    sessionID: "ses_shell_owner",
    cwd: "/repo",
    command: "printf ok",
    shell: "/bin/sh",
    env: {
      SAFE_VALUE: "ok",
      GEMINI_API_KEY: "secret",
      GOOGLE_API_KEY: "secret-too",
      OPENCODE_SERVER_PASSWORD: "web-secret",
      OPENCODE_BACKEND_PASSWORD: "backend-secret",
      OPENCODE_RUNTIME_PLUGIN_TOKEN: "internal-secret",
      OPENCODE_OPENAI_REFRESH: "oauth-secret",
      OPENCODE_OPENAI_ACCESS: "access-secret",
      OPENCODE_ZEN_KEY: "zen-secret",
      OPENCODE_GO_KEY: "go-secret",
      OPENCODE_WEB_PORT: "4098",
    },
  }
  await hooks["shell:create.before"](event)
  const shellCall = calls.find((entry) => entry.url.endsWith("/internal/runtime/shell"))
  assert.ok(shellCall, "shell policy call recorded")
  assert.equal(shellCall.payload.sessionID, "ses_shell_owner")
  assert.equal(event.env.SAFE_VALUE, "ok")
  assert.ok(
    !Object.hasOwn(event.env, "GEMINI_API_KEY") && !Object.hasOwn(event.env, "GOOGLE_API_KEY"),
  )
  for (const name of [
    "OPENCODE_SERVER_PASSWORD",
    "OPENCODE_BACKEND_PASSWORD",
    "OPENCODE_RUNTIME_PLUGIN_TOKEN",
    "OPENCODE_OPENAI_REFRESH",
    "OPENCODE_OPENAI_ACCESS",
    "OPENCODE_ZEN_KEY",
    "OPENCODE_GO_KEY",
  ])
    assert.ok(!Object.hasOwn(event.env, name), `${name} leaked to shell`)
  assert.equal(event.env.OPENCODE_WEB_PORT, "4098")
  assert.equal(event.command, "wrapped")

  // Runtime context: fetched once per user turn and attached to that turn's
  // user message. The system prompt and history stay byte-identical.
  const userTurn = (id, text = "fix the parser") => ({ id, role: "user", content: [{ type: "text", text }] })
  const contextStep = (sessionID, messages) => ({
    sessionID,
    agent: "build",
    model: { providerID: "openai", id: "gpt-6-luna" },
    system: [{ type: "text", text: "NATIVE SYSTEM" }],
    messages,
  })
  const contextCalls = (sessionID) => count("/internal/runtime/context", sessionID)
  contextDelayMs = 50
  const turnOne = [userTurn("msg_ctx_1")]
  const first = contextStep("ses_context_turn", turnOne)
  await hooks["session:context"](first)
  assert.deepEqual(first.system, [{ type: "text", text: "NATIVE SYSTEM" }], "system prompt must stay untouched")
  assert.equal(first.messages.at(-1).content[0].text, `${MANAGED}fresh snapshot`)
  assert.equal(first.messages.at(-1).content[1].text, "fix the parser", "user bytes are preserved after the block")
  assert.equal(turnOne[0].content.length, 1, "the host transcript object is never mutated")
  const firstBlock = JSON.stringify(first.messages)
  contextText = "changed snapshot"
  const secondStep = contextStep("ses_context_turn", [...turnOne, { role: "assistant", content: [{ type: "text", text: "reading" }] }, { role: "tool", content: [{ type: "tool-result", id: "c1", name: "read", result: { type: "text", value: "file" } }] }])
  await hooks["session:context"](secondStep)
  assert.equal(JSON.stringify(secondStep.messages.slice(0, 1)), firstBlock, "the block is frozen for the whole turn")
  assert.equal(contextCalls("ses_context_turn"), 1, "no refresh inside a turn")
  const normalContextCall = calls.find((entry) => entry.url.endsWith("/internal/runtime/context") && entry.payload.sessionID === "ses_context_turn")
  assert.equal(normalContextCall?.payload.contextClass, "normal")
  // Idempotent on a re-observed event: exactly one block.
  await hooks["session:context"](secondStep)
  assert.equal(JSON.stringify(secondStep.messages).split(MANAGED.slice(0, 22)).length - 1, 1)
  // A new user message starts a new turn with a fresh envelope.
  const nextTurn = contextStep("ses_context_turn", [...turnOne, { role: "assistant", content: [{ type: "text", text: "done" }] }, userTurn("msg_ctx_2", "and the tests")])
  await hooks["session:context"](nextTurn)
  assert.equal(contextCalls("ses_context_turn"), 2)
  assert.equal(nextTurn.messages.at(-1).content[0].text, `${MANAGED}changed snapshot`)
  assert.equal(nextTurn.messages[0].content.length, 1, "earlier turns carry no block")
  contextText = "fresh snapshot"

  // A slow envelope never appears mid-turn: the first step waits once, then
  // the empty result is frozen until the next user message.
  contextDelayMs = 400
  const slowTurn = [userTurn("msg_slow_1")]
  const slow = contextStep("ses_context_slow", slowTurn)
  const slowStarted = Date.now()
  await hooks["session:context"](slow)
  const waited = Date.now() - slowStarted
  assert.ok(waited >= 200 && waited < 380, `first step waits once for the bounded budget (${waited} ms)`)
  assert.equal(slow.messages.at(-1).content.length, 1, "unfinished context must not inject partial data")
  await new Promise((resolve) => setTimeout(resolve, 450))
  const slowSecond = contextStep("ses_context_slow", [...slowTurn, { role: "assistant", content: [{ type: "text", text: "step" }] }])
  const warmStarted = Date.now()
  await hooks["session:context"](slowSecond)
  assert.ok(Date.now() - warmStarted < 80, "later steps of the turn never wait")
  assert.equal(slowSecond.messages[0].content.length, 1, "a late envelope must not change the prefix mid-turn")
  assert.equal(contextCalls("ses_context_slow"), 1)
  contextDelayMs = 50
  const slowNext = contextStep("ses_context_slow", [...slowTurn, userTurn("msg_slow_2")])
  await hooks["session:context"](slowNext)
  assert.equal(slowNext.messages.at(-1).content[0].text, `${MANAGED}fresh snapshot`)

  // Compaction/generate prompts are id-less user messages: no enrichment.
  const compaction = contextStep("ses_context_compaction", [userTurn("msg_c1"), { role: "user", content: [{ type: "text", text: "Summarize." }] }])
  await hooks["session:context"](compaction)
  assert.equal(contextCalls("ses_context_compaction"), 0)
  assert.equal(compaction.messages.at(-1).content.length, 1)

  // Adapters without a user message keep a frozen typed system block.
  const legacy = { sessionID: "ses_context_legacy", model: { providerID: "openai", id: "gpt-6-luna" }, system: [] }
  await hooks["session:context"](legacy)
  assert.equal(legacy.system.at(-1)?.text, `${MANAGED}fresh snapshot`)

  const contextCallsBeforeBare = calls.filter((entry) =>
    entry.url.endsWith('/internal/runtime/context'),
  ).length
  const bareDnd = {
    sessionID: 'ses_dnd_bare',
    agent: 'dnd-narrator',
    model: { providerID: 'openai', id: 'gpt-6.2-sol' },
    system: [
      { type: 'text', text: 'keep-this-non-runtime-part' },
      {
        type: 'text',
        text: 'Server runtime context (deduplicated, budgeted, checkpoint/RAG/repo aware):\nstale engineering context',
      },
    ],
  }
  await hooks['session:context'](bareDnd)
  assert.deepEqual(
    bareDnd.system.map((item) => item.text),
    ['keep-this-non-runtime-part'],
    'bare lane must evict any previously cached runtime enrichment',
  )
  assert.equal(
    calls.filter((entry) => entry.url.endsWith('/internal/runtime/context')).length,
    contextCallsBeforeBare,
    'bare lane must not request repo/RAG runtime context',
  )

  // A failed index/RAG refresh is logged (rate-limited), injects nothing, and
  // backs off instead of re-querying a failing endpoint on every turn.
  contextFailure = true
  warnings.length = 0
  const failed = contextStep("ses_context_timeout", [userTurn("msg_fail_1")])
  await hooks["session:context"](failed)
  assert.equal(failed.messages.at(-1).content.length, 1)
  const failedAgain = contextStep("ses_context_timeout_2", [userTurn("msg_fail_2")])
  await hooks["session:context"](failedAgain)
  assert.equal(warnings.filter((line) => line.includes("runtime context unavailable")).length, 1, "failures are logged with rate limiting")
  contextFailure = false
  const beforeBackoff = contextCalls("ses_context_timeout")
  const backoff = contextStep("ses_context_timeout", [userTurn("msg_fail_1"), userTurn("msg_fail_3")])
  await hooks["session:context"](backoff)
  assert.equal(contextCalls("ses_context_timeout"), beforeBackoff, "a failing session backs off")
  assert.equal(backoff.messages.at(-1).content.length, 1)
  const requestAfterContextTimeout = {
    sessionID: 'ses_context_timeout',
    model: { providerID: 'openai', id: 'gpt-6-luna' },
    request: new Request('https://api.openai.com/v1/responses', {
      method: 'POST',
      body: JSON.stringify({ input: [], max_output_tokens: 4096 }),
    }),
  }
  await hooks['session:http.request'](requestAfterContextTimeout)
  assert.equal((await requestAfterContextTimeout.request.json()).max_output_tokens, 1024)

  // Any 2xx refreshes sidecar health: `ensure` is not re-spawned while calls succeed.
  const scratch = mkdtempSync(join(tmpdir(), "guard-ensure-"))
  try {
    const counter = join(scratch, "count")
    const command = join(scratch, "ensure.sh")
    writeFileSync(command, `#!/bin/sh\necho "$1" >> '${counter}'\n`)
    chmodSync(command, 0o700)
    process.env.OPENCODE_POLICY_COMMAND = command
    // Let the 100 ms health TTL lapse so the first call runs one speculative ensure.
    await new Promise((resolve) => setTimeout(resolve, 150))
    for (let index = 0; index < 5; index += 1) {
      await hooks["tool:execute.before"]({ sessionID: "ses_health", tool: "read", input: {} })
      await new Promise((resolve) => setTimeout(resolve, 60))
    }
    await new Promise((resolve) => setTimeout(resolve, 100))
    let spawned = 0
    try {
      spawned = readFileSync(counter, "utf8").trim().split("\n").filter(Boolean).length
    } catch {}
    assert.equal(spawned, 1, `ensure must run once at first use, not per health TTL (${spawned})`)
  } finally {
    delete process.env.OPENCODE_POLICY_COMMAND
    rmSync(scratch, { recursive: true, force: true })
  }
  console.log(
    "Server runtime guard regression OK: per-turn frozen user-message context, one bind per step, fast readable budget failures, ungated auxiliary requests, non-blocking usage, lost-identity passthrough, health reuse, shell policy, secret scrub",
  )
} finally {
  globalThis.fetch = originalFetch
  console.warn = originalWarn
}
