import { chmodSync, mkdirSync, readFileSync, renameSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"
import { startEvents } from "../events.js"

const STATE_DIR =
  process.env.CUSTOM_OPENCODE_STATE_DIR || join(homedir(), ".local", "state", "custom-opencode")
const STATE_FILE = join(STATE_DIR, "rate-limit.json")
const DEFAULT_LIMITS = { tpm: 2000000, rpm: 1000, rpd: 4000000 }
const MINUTE_MS = 60_000
let stateWrite = 0

// Every open project runs its own copy of this plugin, so the counters live on
// globalThis; the day's totals also survive a restart through the state file.
const usage = (globalThis[Symbol.for("custom-opencode.gemini-usage")] ??= (({ day, tokensToday = 0, requestsToday = 0 }) =>
  ({ recent: [], day, tokensToday, requestsToday }))(readRateLimitState()?.usage ?? {}))

function ensureStateDir() {
  mkdirSync(STATE_DIR, { recursive: true, mode: 0o700 })
  chmodSync(STATE_DIR, 0o700)
}

export function getUsageSnapshot() {
  const now = Date.now()
  const day = new Date(now).toISOString().slice(0, 10)
  usage.recent = usage.recent.filter((request) => now - request.time <= MINUTE_MS)
  if (usage.day !== day) Object.assign(usage, { day, tokensToday: 0, requestsToday: 0 })
  const { recent, ...today } = usage
  return {
    tokensLastMinute: recent.reduce((sum, request) => sum + request.tokens, 0),
    requestsLastMinute: recent.length,
    ...today,
  }
}

function countRequest(tokens) {
  getUsageSnapshot() // starts a new day when needed
  usage.recent.push({ time: Date.now(), tokens })
  usage.tokensToday += tokens
  usage.requestsToday += 1
}

export function writeRateLimitState(data) {
  try {
    ensureStateDir()
    const merged = {
      active: false,
      seconds: 0,
      provider: "google",
      planType: "Pay-as-you-go (Standard)",
      limits: DEFAULT_LIMITS,
      usage: getUsageSnapshot(),
      ...data,
    }
    const temporary = `${STATE_FILE}.tmp-${process.pid}-${++stateWrite}`
    writeFileSync(temporary, JSON.stringify(merged), { encoding: "utf8", mode: 0o600 })
    renameSync(temporary, STATE_FILE)
  } catch {}
}

export function readRateLimitState() {
  try {
    const value = JSON.parse(readFileSync(STATE_FILE, "utf8"))
    return value && typeof value === "object" ? value : null
  } catch {
    return null
  }
}

const liveCountdown = (state) =>
  state?.active === true && Number(state.until) > Date.now() ? state : null

// A live countdown rewrites the file every second, usage included.
function writeUsage() {
  if (!liveCountdown(readRateLimitState())) writeRateLimitState({ active: false, seconds: 0 })
}

export function parseRetrySeconds(text, headers) {
  let seconds = 0
  if (text) {
    const match = /retry in ([0-9]+(?:\.[0-9]+)?)s/i.exec(text)
    if (match) seconds = Math.ceil(parseFloat(match[1]))
    else {
      const delayMatch = /"retryDelay"\s*:\s*"([0-9]+)s"/i.exec(text)
      if (delayMatch) seconds = parseInt(delayMatch[1], 10)
    }
  }
  if (!seconds && headers?.get) {
    const retryAfter = headers.get("retry-after")
    if (retryAfter) {
      const numeric = Number(retryAfter)
      seconds = Number.isFinite(numeric)
        ? Math.ceil(numeric)
        : Math.ceil((Date.parse(retryAfter) - Date.now()) / 1000)
    }
  }
  return Number.isFinite(seconds) && seconds > 0 ? seconds : 60
}

export function quotaBucket(text) {
  const value = String(text).toLowerCase()
  if (value.includes("token")) return "tpm"
  if (value.includes("day") || value.includes("daily")) return "rpd"
  return value.includes("request") ? "rpm" : "tpm"
}

// Native V2 accepts a plain JS manifest; no runtime SDK dependency is needed.
export default {
  id: "gemini-rate-limit",
  setup: async (ctx) => {
    // Exactly one retry owner: the native scheduler. Global fetch wrappers
    // replay outside request hooks and otherwise evade the root-call budget.
    let timer
    const countdown = ({ until, total, limitedBucket, message }) => {
      clearInterval(timer)
      const render = () => {
        const remaining = Math.max(0, Math.ceil((until - Date.now()) / 1000))
        writeRateLimitState({
          active: remaining > 0,
          provider: "google",
          seconds: remaining,
          total,
          until,
          limitedBucket,
          ...(remaining > 0 ? { message: message(remaining) } : {}),
        })
        if (!remaining) clearInterval(timer)
      }
      render()
      timer = setInterval(render, 1000)
      timer.unref?.()
    }
    // A plugin (re)load must not wipe a live 429 countdown owned by the host's
    // scheduled retry: resume it until expiry. Only a stale active flag is cleared.
    const existing = readRateLimitState()
    if (liveCountdown(existing))
      countdown({
        until: Number(existing.until),
        total: existing.total,
        limitedBucket: existing.limitedBucket,
        message: (remaining) => `Лимит Gemini (429): повтор через ${remaining}с…`,
      })
    else if (existing?.active || existing?.usage?.requestsLastMinute) writeUsage()
    const registration = await ctx.session.hook("retry", async (event) => {
      if (event.model?.providerID !== "google") return
      const status = Number(event.error?.status)
      if (status !== 429) return
      if (Number(event.attempt) >= 3) {
        event.decision = { retry: false }
        return
      }
      const message = String(event.error?.message || "")
      const seconds = Math.max(1, Math.min(30, parseRetrySeconds(message, null) || 5))
      const until = Date.now() + seconds * 1000
      event.decision = { retry: true, delay: seconds * 1000 }
      countdown({
        until,
        total: seconds,
        limitedBucket: quotaBucket(message),
        message: (remaining) => `Лимит Gemini (429): повтор через ${remaining}с…`,
      })
    })
    const steps = new Set()
    let expiry
    const stop = startEvents(ctx, (event) => {
      // Every open project sees the events of all sessions: count each step once.
      if (event.location && event.location.directory !== ctx.location?.directory) return
      const { assistantMessageID: step, model, tokens } = event.data ?? {}
      if (event.type === "session.step.started" && model?.providerID === "google") steps.add(step)
      else if (["session.step.ended", "session.step.failed"].includes(event.type) && steps.delete(step)) {
        // Google limits input tokens, and cached ones are input too.
        countRequest((tokens?.input ?? 0) + (tokens?.cache?.read ?? 0) + (tokens?.cache?.write ?? 0))
        writeUsage()
        clearTimeout(expiry)
        expiry = setTimeout(writeUsage, MINUTE_MS + 1000)
        expiry.unref?.()
      }
    })
    return async () => {
      stop()
      clearTimeout(expiry)
      clearInterval(timer)
      // The host still performs a scheduled retry after unload: keep a live
      // countdown for the next instance; clear only an expired active flag.
      const current = readRateLimitState()
      if (current?.active) writeUsage()
      await registration.dispose()
    }
  },
}

if (process.env.GEMINI_RATE_LIMIT_SELF_CHECK) {
  const sample =
    "* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_paid_tier_input_token_count, limit: 2000000, model: gemini-3.8-flash\\nPlease retry in 51.86177085s."
  const seconds = parseRetrySeconds(sample, null)
  if (seconds !== 52) throw new Error(`Expected 52 seconds, got ${seconds}`)
  console.log("gemini-rate-limit self-check OK")
}
