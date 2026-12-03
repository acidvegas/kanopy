// kanopy - Developed by acidvegas in TypeScript (https://github.com/acidvegas)
// agents/opencode.ts

// Adds the kanopy project and open tasks for the session's directory to the system prompt, fetched once per session.
// After a git commit, appends the open checklist items it may have finished to the shell result (nothing when none apply).
import { Plugin } from "@opencode/plugin"
import { execFileSync } from "node:child_process"
import { readFileSync } from "node:fs"
import { homedir } from "node:os"

const BASE  = process.env.KANOPY_API ?? "http://127.0.0.1:8000"
const TOKEN = `${homedir()}/.config/opencode/secrets/kanopy.token`
const UA    = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/154.0.0.0 Safari/537.36"
const tilde = (dir: string) => dir === homedir() || dir.startsWith(homedir() + "/") ? "~" + dir.slice(homedir().length) : dir // as ~/..., so a kanopy on another machine matches ~/ project folders
const ask   = (query: Record<string, string>) => fetch(`${BASE}/api/context?${new URLSearchParams(query)}`, { headers: { "X-Key": readFileSync(TOKEN, "utf8").trim(), "User-Agent": UA }, signal: AbortSignal.timeout(3_000) }).then(async (resp) => resp.ok ? (await resp.text()).trim() : "")

export default Plugin.define({
  id: "kanopy",
  setup: async (ctx) => {
    const briefs    = new Map<string, Promise<string>>()
    const committed = new Set<string>() // sessions that already got the full open-task list after a commit
    const directory = async (sessionID: string) => ((await ctx.session.get({ sessionID })) as { location?: { directory?: string } })?.location?.directory

    const brief = (sessionID: string) => {
      if (!briefs.has(sessionID))
        briefs.set(sessionID, (async () => {
          try {
            const cwd = await directory(sessionID)
            return cwd ? await ask({ cwd: tilde(cwd) }) : ""
          } catch {
            return ""
          }
        })())
      return briefs.get(sessionID)!
    }

    const add = async (event: { sessionID: string; system: { type: string; text: string }[] }) => {
      const text = await brief(event.sessionID)
      if (text) event.system.push({ type: "text", text })
    }

    await ctx.session.hook("context", add)

    await ctx.tool.hook("execute.after", async (event) => {
      if (event.tool !== "shell" || event.status !== "completed" || !String((event.input as { command?: unknown })?.command ?? "").includes("git commit")) return
      try {
        const cwd = await directory(event.sessionID)
        if (!cwd) return
        const git = (...args: string[]) => execFileSync("git", args, { cwd, encoding: "utf8", timeout: 3_000 })
        const [stamp, ...message] = git("log", "-1", "--format=%ct%n%B").split("\n")
        if (Date.now() / 1000 - Number(stamp) > 120) return // no commit just now: it failed or was only mentioned
        const first = committed.has(event.sessionID) ? "0" : "1"
        committed.add(event.sessionID)
        const note = await ask({ cwd: tilde(git("rev-parse", "--show-toplevel").trim()), commit: message.join("\n").trim(), first })
        if (!note) return
        const content = event.result.content
        event.result = { ...event.result, content: typeof content === "string" || content === undefined ? `${content ?? ""}\n\n${note}` : [...content, { type: "text", text: `\n\n${note}` }] }
      } catch {}
    })
  },
})
