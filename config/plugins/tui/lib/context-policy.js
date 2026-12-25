import { isHardwareLane } from "./hardware-core.js"

const VALID = new Set(["bare", "lite", "normal", "full"])
// config-manager and /contextclass write these, other plugins read them. The engine
// evaluates this module anew for every plugin, so only globalThis is shared.
const { managed, sessions } = (globalThis[Symbol.for("custom-opencode.context-policy")] ??= {
  managed: new Map(),
  sessions: new Map(),
})
let overrideRaw = null
let overrides = {}

const AGENT_DEFAULTS = new Map([
  ["title", "bare"],
  ["summary", "bare"],
  ["fast-reader", "lite"],
  ["sol-fast-reader", "lite"],
  ["dnd-narrator", "bare"],
  ["dnd-narrator-high", "bare"],
  ["dnd-narrator-max", "bare"],
  ["dnd-planner", "bare"],
  ["dnd-memory", "bare"],
  ["dnd-reader", "bare"],
])

const MODEL_DEFAULTS = new Map([
  ["bailian-cli/qwen3.8-orchestrated", "full"],
  ["openai/gpt-6.2-sol-orchestrated", "full"],
  ["openai/gpt-6.2-astra-orchestrated", "full"],
  ["openai/gpt-6-dnd-edition", "bare"],
  ["bailian-cli/qwen3.8-flash", "lite"],
])

export function normalizeContextClass(value, fallback = "normal") {
  const resolved = String(value || "").trim().toLowerCase()
  return VALID.has(resolved) ? resolved : fallback
}

function modelKey(event) {
  const provider = String(event?.model?.providerID || "")
  const model = String(event?.model?.id || event?.model?.modelID || "")
  return provider && model ? `${provider}/${model}` : ""
}

function configuredOverrides() {
  const raw = String(process.env.OPENCODE_CONTEXT_CLASS_OVERRIDES || "").trim()
  if (raw === overrideRaw) return overrides
  overrideRaw = raw
  overrides = {}
  if (!raw) return overrides
  try {
    const value = JSON.parse(raw)
    if (!value || typeof value !== "object" || Array.isArray(value)) return overrides
    for (const [key, item] of Object.entries(value)) {
      const resolved = normalizeContextClass(item, "")
      if (resolved) overrides[String(key)] = resolved
    }
  } catch {
    // Invalid optional overrides never break inference; the regression suite
    // verifies explicit registry policy instead.
  }
  return overrides
}

export function syncManagedOrchestrations(orchestrations = {}) {
  managed.clear()
  for (const [key, raw] of Object.entries(orchestrations || {})) {
    if (!raw || typeof raw !== "object") continue
    const providerID = String(raw.providerID || key.split("/", 1)[0] || "")
    const id = String(raw.id || key.slice(key.indexOf("/") + 1) || "")
    const prompt = String(raw.prompt || "").trim()
    if (!providerID || !id || !prompt) continue
    managed.set(`${providerID}/${id}`, {
      ...raw,
      providerID,
      id,
      prompt,
      contextClass: normalizeContextClass(raw.contextClass, "full"),
    })
  }
}

export function managedOrchestration(event) {
  return managed.get(modelKey(event)) || null
}

/** These agents already receive the trusted, output-specific ODM role prompt.
 * They are not the direct interactive DM: replacing their system instructions
 * with that DM's tool-use prompt breaks JSON answers and adds duplicate skills.
 */
export function isIsolatedNarratorRole(event) {
  return /^narrator-(referee|writer|ask|actor)$/.test(String(event?.agent || ""))
}

/** Read-only research agents (fast-reader, sol-fast-reader, ...) build nothing:
 * the implementation-minimality policy is pure prompt overhead for them. */
export function isReaderAgent(event) {
  return /(?:^|-)reader$/.test(String(event?.agent || ""))
}

export function isDndLane(event) {
  const agent = String(event?.agent || "")
  const modelID = event?.model?.id || event?.model?.modelID
  return (
    (event?.model?.providerID === "openai" && modelID === "gpt-6-dnd-edition") ||
    agent.startsWith("dnd-") ||
    agent.startsWith("narrator-")
  )
}

export function setSessionContextClass(sessionID, value) {
  const id = String(sessionID || "")
  if (!id) throw new Error("sessionID required")
  const requested = String(value || "").trim().toLowerCase()
  if (!requested || requested === "auto") {
    sessions.delete(id)
    return "auto"
  }
  const resolved = normalizeContextClass(requested, "")
  if (!resolved) throw new Error("context class must be bare, lite, normal, full or auto")
  sessions.set(id, resolved)
  if (sessions.size > 1024) sessions.delete(sessions.keys().next().value)
  return resolved
}

export function resolveContextClass(event) {
  if (isDndLane(event) || isHardwareLane(event)) return "bare"
  const sessionID = String(event?.sessionID || "")
  if (sessionID && sessions.has(sessionID)) return sessions.get(sessionID)

  const key = modelKey(event)
  const item = managed.get(key)
  if (item?.contextClass) return item.contextClass

  const configured = configuredOverrides()
  if (configured[key]) return configured[key]

  const agent = String(event?.agent || "")
  if (AGENT_DEFAULTS.has(agent)) return AGENT_DEFAULTS.get(agent)
  if (MODEL_DEFAULTS.has(key)) return MODEL_DEFAULTS.get(key)

  const provider = String(event?.model?.providerID || "")
  const model = String(event?.model?.id || event?.model?.modelID || "")
  if (provider === "ollama") return "lite"
  if (provider === "bailian-cli" && /(?:^|[-_.])flash(?:$|[-_.])/i.test(model)) return "lite"

  return normalizeContextClass(process.env.OPENCODE_CONTEXT_DEFAULT_CLASS, "normal")
}

export function resolveContextPolicy(event) {
  if (isDndLane(event))
    return {
      contextClass: "bare",
      lane: "dnd",
      clearNative: !isIsolatedNarratorRole(event),
      engineering: false,
      ponytail: false,
      planPrompt: false,
      runtime: false,
      runtimeBudgetChars: 0,
      semanticRepo: false,
      rag: false,
      planning: false,
      codingPromptStack: false,
      repoContext: false,
      automaticReview: false,
      automaticSubagents: false,
      genericTools: false,
      dndMinimalContext: !isIsolatedNarratorRole(event),
    }
  if (isHardwareLane(event))
    return {
      contextClass: "bare",
      lane: "hardware",
      // Keep project/user instructions. Only the owned automatic coding stack
      // is removed by context-lanes; hardware evidence is fetched explicitly.
      clearNative: false,
      engineering: false,
      ponytail: false,
      planPrompt: false,
      runtime: false,
      runtimeBudgetChars: 0,
      semanticRepo: false,
      rag: false,
      automaticReview: false,
      automaticSubagents: false,
      dndMinimalContext: false,
    }
  const contextClass = resolveContextClass(event)
  if (contextClass === "bare")
    return {
      contextClass,
      clearNative: true,
      engineering: false,
      ponytail: false,
      planPrompt: false,
      runtime: false,
      runtimeBudgetChars: 0,
      semanticRepo: false,
      rag: false,
    }
  if (contextClass === "lite")
    return {
      contextClass,
      clearNative: true,
      engineering: "lite",
      ponytail: false,
      planPrompt: false,
      runtime: true,
      runtimeBudgetChars: 4000,
      semanticRepo: false,
      rag: false,
    }
  if (contextClass === "full")
    return {
      contextClass,
      clearNative: false,
      engineering: "full",
      ponytail: !isReaderAgent(event),
      planPrompt: true,
      runtime: true,
      runtimeBudgetChars: 24000,
      semanticRepo: true,
      rag: true,
    }
  return {
    contextClass: "normal",
    clearNative: false,
    engineering: "full",
    ponytail: !isReaderAgent(event),
    planPrompt: true,
    runtime: true,
    runtimeBudgetChars: 12000,
    semanticRepo: true,
    rag: true,
  }
}
