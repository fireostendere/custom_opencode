import { startEvents } from "../events.js"

const GRACE_MIN = 30
// A session that never reports idle (crash, lost event) cannot pin the machine awake forever.
const STALE_BUSY_MS = 6 * 60 * 60_000
// Every open project, and the D&D watcher, evaluates its own copy of this module
// and sees the events of all sessions, so the one keeper lives on globalThis.
const shared = (globalThis[Symbol.for("custom-opencode.keep-awake")] ??= {
  keeper: null,
  warned: false,
  // Only the last plugin instance out releases.
  instances: 0,
  // The keeper lives while ANY session is busy: parallel sessions and
  // subagents finish independently and one idle session must not release it.
  busy: new Map(),
  // Named holds from other plugins (the D&D watcher waiting for players) keep
  // the machine awake while no session is busy.
  holds: new Set(),
})
const { busy, holds } = shared

function alive(process) {
  return !!process && process.exitCode === null && process.signalCode === null
}

function powershellCmd() {
  const ps = `
Add-Type -Namespace W -Name K -MemberDefinition '[DllImport("kernel32.dll")] public static extern uint SetThreadExecutionState(uint f);'
$end = (Get-Date).AddMinutes(${GRACE_MIN})
while ((Get-Date) -lt $end) {
  [void][W.K]::SetThreadExecutionState([uint32]2147483649)
  Start-Sleep -Seconds 60
}`
  return ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps]
}

export function classify(type) {
  if (type === "session.execution.started") return "busy"
  if ([
    "session.idle",
    "session.execution.succeeded",
    "session.execution.failed",
    "session.execution.interrupted",
  ].includes(type)) return "idle"
  return "ignore"
}

function ensureKeeper() {
  if (!alive(shared.keeper)) shared.keeper = null
  if (shared.keeper) return

  try {
    shared.keeper = Bun.spawn(powershellCmd(), { stdin: "ignore", stdout: "ignore", stderr: "ignore" })
  } catch (error) {
    if (!shared.warned) {
      shared.warned = true
      console.warn(`[keep-awake] cannot spawn powershell.exe: ${error?.message ?? error}`)
    }
  }
}

function releaseKeeper() {
  if (alive(shared.keeper)) {
    try { shared.keeper.kill() } catch {}
  }
  shared.keeper = null
}

export function observe(event, now = Date.now()) {
  const kind = classify(event?.type)
  const id = String(event?.data?.sessionID || "")
  if (kind === "busy") busy.set(id, now)
  else if (kind === "idle") busy.delete(id)
  // Also on the renew tick (event null): a lost idle event must still expire.
  for (const [session, since] of busy) if (now - since > STALE_BUSY_MS) busy.delete(session)
  return busy.size > 0 || holds.size > 0
}

// Idempotent; callers re-assert their hold periodically, which also respawns
// the keeper after its GRACE_MIN script exits.
export function holdAwake(key) {
  holds.add(String(key))
  ensureKeeper()
}

export function releaseAwake(key) {
  holds.delete(String(key))
  if (!busy.size && !holds.size) releaseKeeper()
}

// Native V2 accepts a plain JS manifest; no runtime SDK dependency is needed.
export default {
  id: "keep-awake",
  setup(ctx) {
    shared.instances += 1
    const sync = (awake) => (awake ? ensureKeeper() : releaseKeeper())
    const stop = startEvents(ctx, (event) => {
      if (classify(event?.type) !== "ignore") sync(observe(event))
    })
    // The keeper script exits after GRACE_MIN; renew it for long busy turns.
    const renew = setInterval(() => sync(observe(null)), 5 * 60_000)
    renew.unref?.()
    return () => {
      stop()
      clearInterval(renew)
      if (--shared.instances > 0) return
      busy.clear()
      releaseKeeper()
    }
  },
}

if (process.env.KEEP_AWAKE_SELF_CHECK) {
  const cases = [
    ["session.execution.started", "busy"],
    ["session.idle", "idle"],
    ["session.execution.failed", "idle"],
    ["session.updated", "ignore"],
  ]
  for (const [input, want] of cases) {
    const got = classify(input)
    if (got !== want) throw new Error(`classify(${JSON.stringify(input)}) = ${got}, want ${want}`)
  }
  observe({ type: "session.execution.started", data: { sessionID: "lost" } }, 0)
  if (!observe(null, 1) || observe(null, STALE_BUSY_MS + 1)) throw new Error("renew tick must expire a stale busy session")
  console.log("keep-awake self-check OK")
}
