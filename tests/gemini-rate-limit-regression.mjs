import assert from "node:assert/strict"
import { mkdtempSync, readFileSync, rmSync, statSync } from "node:fs"
import { tmpdir } from "node:os"
import { dirname, join, resolve } from "node:path"
import { fileURLToPath, pathToFileURL } from "node:url"

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const state = mkdtempSync(join(tmpdir(), "custom-opencode-gemini-"))
process.env.CUSTOM_OPENCODE_STATE_DIR = state

try {
  const file = pathToFileURL(resolve(root, "config/plugins/gemini-rate-limit.js")).href
  const mod = await import(file)
  assert.equal(mod.parseRetrySeconds("Please retry in 1.2s.", null), 2)
  assert.equal(mod.quotaBucket("input_token_count"), "tpm")
  assert.equal(mod.quotaBucket("generate_requests per day"), "rpd")
  assert.equal(mod.quotaBucket("generate_requests"), "rpm")
  assert.ok(
    mod.parseRetrySeconds(
      "",
      new Headers({ "retry-after": new Date(Date.now() + 5000).toUTCString() }),
    ) <= 5,
  )

  const readState = () => JSON.parse(readFileSync(join(state, "rate-limit.json"), "utf8"))
  mod.writeRateLimitState({ active: true, seconds: 40, until: Date.now() + 40_000 })
  const live = readState()
  assert.ok(live.active && live.until > Date.now(), "fixture: a live countdown exists before plugin load")
  const original = globalThis.fetch
  const hooks = {}
  let disposed = 0
  const silent = { subscribe: () => new ReadableStream().values() }
  const noHooks = { event: silent, session: { hook: async () => ({ dispose: () => {} }) } }
  const cleanup = await mod.default.setup({
    event: silent,
    session: {
      hook: async (name, callback) => {
        hooks[name] = callback
        return {
          dispose: () => {
            disposed++
          },
        }
      },
    },
  })
  assert.deepEqual(Object.keys(hooks), ["retry"], "the native scheduler is the sole retry owner")
  assert.equal(readState().active, true, "plugin load must not wipe a live 429 countdown")
  assert.equal(readState().until, live.until)
  assert.equal(
    globalThis.fetch,
    original,
    "must not install a budget-bypassing global fetch wrapper",
  )
  let event = {
    model: { providerID: "google" },
    error: { status: 429, message: "Quota exceeded for metric: generate_requests_per_model. Please retry in 51s." },
    attempt: 1,
  }
  await hooks.retry(event)
  assert.deepEqual(event.decision, { retry: true, delay: 30000 })
  assert.equal(readState().limitedBucket, "rpm", "the panel marks the quota that was hit")
  event = { ...event, attempt: 3 }
  await hooks.retry(event)
  assert.deepEqual(event.decision, { retry: false })
  event = { model: { providerID: "openai" }, error: { status: 429 }, attempt: 1 }
  await hooks.retry(event)
  assert.equal(event.decision, undefined)
  await cleanup()
  assert.equal(disposed, 1)
  assert.equal(readState().active, true, "unload must not wipe the host's scheduled retry countdown")
  // A stale active flag (expired countdown) is cleared on the next load.
  mod.writeRateLimitState({ active: true, seconds: 5, until: Date.now() - 1000 })
  const staleCleanup = await mod.default.setup(noHooks)
  assert.equal(readState().active, false, "an expired countdown is cleared")
  await staleCleanup()
  // An inactive state is left untouched by load/unload (no write per plugin load).
  const before = statSync(join(state, "rate-limit.json")).mtimeMs
  await new Promise((resolve) => setTimeout(resolve, 20))
  await (await mod.default.setup(noHooks))()
  assert.equal(statSync(join(state, "rate-limit.json")).mtimeMs, before, "no state write for an idle load/unload")
  assert.equal(statSync(join(state, "rate-limit.json")).mode & 0o777, 0o600)

  // Usage comes from the engine's step events. Two open projects run two copies
  // of the plugin and both see every session: each step is counted once.
  const realNow = Date.now
  let now = Date.parse("2026-12-25T23:58:00Z")
  Date.now = () => now
  const load = async (directory, copy) => {
    let emit
    const events = new ReadableStream({ start(controller) { emit = (event) => controller.enqueue(event) } })
    const { default: plugin } = await import(`${file}?${copy}`)
    const stop = await plugin.setup({ ...noHooks, location: { directory }, event: { subscribe: () => events.values() } })
    return { emit, stop }
  }
  const projects = [await load("/a", "a"), await load("/b", "b")]
  const step = async (directory, id, providerID, tokens) => {
    for (const [type, data] of [["started", { model: { providerID, id: "m" } }], ["ended", { tokens }]])
      for (const { emit } of projects)
        emit({ type: `session.step.${type}`, location: { directory }, data: { sessionID: "s", assistantMessageID: id, ...data } })
    await new Promise((resolve) => setTimeout(resolve, 5))
  }
  const tokens = { input: 100, output: 9, reasoning: 0, cache: { read: 20, write: 0 } }
  await step("/a", "one", "google", tokens)
  await step("/b", "two", "google", tokens)
  await step("/a", "three", "openai", tokens)
  assert.deepEqual(readState().usage, { tokensLastMinute: 240, requestsLastMinute: 2, day: "2026-12-25", tokensToday: 240, requestsToday: 2 })
  // A restart: the minute is over, the day goes on; then midnight UTC starts a new one.
  for (const { stop } of projects.splice(0)) await stop()
  delete globalThis[Symbol.for("custom-opencode.gemini-usage")]
  now += 61_000
  projects.push(await load("/a", "restarted"))
  assert.deepEqual(readState().usage, { tokensLastMinute: 0, requestsLastMinute: 0, day: "2026-12-25", tokensToday: 240, requestsToday: 2 })
  now += 61_000
  await step("/a", "four", "google", tokens)
  assert.deepEqual(readState().usage, { tokensLastMinute: 120, requestsLastMinute: 1, day: "2026-12-26", tokensToday: 120, requestsToday: 1 })
  // Counting never hides a countdown in progress.
  mod.writeRateLimitState({ active: true, seconds: 9, until: now + 9000 })
  await step("/a", "five", "google", tokens)
  assert.equal(readState().active, true)
  for (const { stop } of projects) await stop()
  Date.now = realNow
  console.log(
    "Gemini rate-limit regression OK: single native retry owner, cleanup, private atomic state, live countdown preserved across reloads, usage counted from step events",
  )
} finally {
  rmSync(state, { recursive: true, force: true })
}
