import { startEvents } from "../events.js"

const IDLE_MIN_MS = 60_000
const ASK_DEDUPE_MS = 10_000
const FOCUS_APPS = (process.env.NOTIFY_WIN_FOCUS_APPS ?? "WindowsTerminal,OpenConsole,ConHost,Code")
  .split(",").map((value) => value.trim()).filter(Boolean)

// PowerShell treats U+2018/2019/201A/201B like ' inside single-quoted strings.
export function psQuote(value) {
  return String(value ?? "").slice(0, 200).replace(/['\u2018\u2019\u201A\u201B]/g, "$&$&")
}

// Untrusted text never enters the script source: it is truncated, then passed
// as base64 (alphabet [A-Za-z0-9+/=]) and decoded inside PowerShell.
function psText(value, limit) {
  const text = Array.from(String(value ?? "")).slice(0, limit).join("")
  return `([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('${Buffer.from(text, "utf8").toString("base64")}')))`
}

export function toastScript(title, message) {
  const apps = FOCUS_APPS.filter((name) => /^[A-Za-z0-9_.-]{1,64}$/.test(name)).map((name) => `'${psQuote(name)}'`).join(",")
  return `
Add-Type -Namespace F -Name W -MemberDefinition '[DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow(); [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint p); [DllImport("shell32.dll")] public static extern int SHQueryUserNotificationState(out int s);'
$ns = [int]0
[void][F.W]::SHQueryUserNotificationState([ref]$ns)
if ($ns -ne 5) { exit }
$h = [F.W]::GetForegroundWindow()
$fgpid = [uint32]0
[void][F.W]::GetWindowThreadProcessId($h, [ref]$fgpid)
$fg = (Get-Process -Id $fgpid -ErrorAction SilentlyContinue).ProcessName
if (@(${apps}) -contains $fg) { exit }
$m = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$xml = $m::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $xml.GetElementsByTagName('text')
[void]$t.Item(0).AppendChild($xml.CreateTextNode(${psText(title, 100)}))
[void]$t.Item(1).AppendChild($xml.CreateTextNode(${psText(message, 200)}))
$m::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe').Show([Windows.UI.Notifications.ToastNotification]::new($xml))`
}

function toast(title, message) {
  const ps = toastScript(title, message)
  try {
    Bun.spawn(["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps], {
      stdin: "ignore", stdout: "ignore", stderr: "ignore",
    })
  } catch {}
}

// Native V2 accepts a plain JS manifest; no runtime SDK dependency is needed.
export default {
  id: "notify-win",
  async setup(ctx) {
    // Per session: concurrent sessions used to share one clock, so a short
    // run reported another's duration and reset it.
    const busySince = new Map()
    let lastAskAt = 0

    async function describe(sessionID) {
      try {
        const session = await ctx.session.get({ sessionID })
        return { title: (session.title ?? "").slice(0, 80), subagent: Boolean(session.parentID) }
      } catch {
        return { title: "" }
      }
    }

    const permission = await ctx.permission.hook("evaluate", ({ action, resources, effect }) => {
      const now = Date.now()
      // Evaluate runs for every tool call; only a real prompt to the user toasts.
      if (effect !== "ask") return
      if (now - lastAskAt < ASK_DEDUPE_MS) return
      lastAskAt = now
      toast("opencode: ждёт разрешения", `${action}${resources?.[0] ? ` — ${resources[0]}` : ""}`)
    })

    const stop = startEvents(ctx, async (event) => {
      // Every open project runs this plugin and sees all sessions: one toast, not one per project.
      if (event.location && event.location.directory !== ctx.location?.directory) return
      const sessionID = event.data?.sessionID
      if (event.type === "session.execution.started") {
        if (!busySince.has(sessionID)) busySince.set(sessionID, Date.now())
      } else if (event.type === "session.execution.succeeded") {
        const startedAt = busySince.get(sessionID)
        busySince.delete(sessionID)
        const duration = startedAt ? Date.now() - startedAt : 0
        if (duration < IDLE_MIN_MS) return
        const { title, subagent } = await describe(sessionID)
        if (subagent) return
        toast("opencode: джоба завершилась", `${title ? `${title} · ` : ""}работала ${Math.round(duration / 60_000)} мин`)
      } else if (event.type === "session.execution.failed") {
        busySince.delete(sessionID)
        toast("opencode: ошибка в джобе", (await describe(sessionID)).title || "сессия упала с ошибкой")
      } else if (event.type === "session.execution.interrupted" || event.type === "session.deleted") {
        busySince.delete(sessionID)
      }
    })

    return async () => {
      stop()
      await permission.dispose()
    }
  },
}

if (process.env.NOTIFY_WIN_SELF_CHECK) {
  if (psQuote("it's") !== "it''s") throw new Error("apostrophe not doubled")
  if (psQuote("it\u2019s") !== "it\u2019\u2019s") throw new Error("typographic quote not doubled")
  if (psQuote("x".repeat(300)).length !== 200) throw new Error("length cap")
  if (toastScript("t\u2019); calc; (\u2019", "m").includes("calc")) throw new Error("title leaked into script source")
  if (psQuote(undefined) !== "") throw new Error("undefined -> empty")
  console.log("notify-win self-check OK")
}
