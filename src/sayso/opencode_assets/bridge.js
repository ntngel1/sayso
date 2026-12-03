import { spawn } from "node:child_process"
import { createHash } from "node:crypto"

export function hook(command, action, event) {
  return new Promise((resolve, reject) => {
    const child = spawn(command[0], [...command.slice(1), "hook", action, "--opencode"], {
      cwd: event.cwd,
      stdio: ["pipe", "pipe", "pipe"],
    })
    let output = ""
    let error = ""
    const timer = setTimeout(() => child.kill("SIGKILL"), 30000)
    child.stdout.on("data", (data) => { output += data })
    child.stderr.on("data", (data) => { error += data })
    child.on("error", (error) => { clearTimeout(timer); reject(error) })
    child.stdin.on("error", () => {})
    child.on("close", (code) => {
      clearTimeout(timer)
      try {
        const result = JSON.parse(output)
        if (code !== 0) throw new Error(result.reason || error || `sayso: код ${code}`)
        resolve(result.reason || result.context || "")
      } catch (error) { reject(error) }
    })
    child.stdin.end(JSON.stringify(event))
  })
}

export async function checkIdle(ctx, command, idle, run = hook, signal) {
  if (idle.location?.directory !== ctx.location.directory || signal?.aborted) return
  const session = await ctx.session.get({ sessionID: idle.data.sessionID })
  if (session.parentID || session.outcome !== "succeeded" || session.location.directory !== ctx.location.directory) return
  const reason = await run(command, "stop", { cwd: session.location.directory, sessionID: session.id })
  const key = `stop/${session.id}`
  if (!reason) {
    await ctx.storage.remove(key)
    return
  }
  const hash = createHash("sha256").update(reason).digest("hex")
  if (signal?.aborted || await ctx.storage.get(key) === hash) return
  await ctx.session.synthetic({ sessionID: session.id, text: `Проверка sayso после завершения хода:\n${reason}`, resume: false })
  await ctx.storage.set(key, hash)
}

export async function register(ctx, command, deny, run = hook) {
  const event = async (sessionID, tool, input) => {
    const session = await ctx.session.get({ sessionID })
    return { cwd: session.location.directory, sessionID, tool, input }
  }
  await ctx.tool.hook("execute.before", async (call) => {
    if (!["patch", "apply_patch", "write", "edit", "multiedit"].includes(call.tool.split(".").at(-1))) return
    const reason = await run(command, "guard", await event(call.sessionID, call.tool, call.input))
    if (reason) throw deny(reason)
  })
  await ctx.tool.hook("execute.after", async (call) => {
    const tool = call.tool.split(".").at(-1)
    if (tool === "question" && call.tool !== "question") return
    if (call.status !== "completed" || !["patch", "apply_patch", "write", "edit", "multiedit", "question"].includes(tool)) return
    const reason = await run(command, tool === "question" ? "chat" : "draft", {
      ...await event(call.sessionID, call.tool, call.input), result: call.result,
    })
    if (reason) {
      const content = call.result.content
      call.result = { ...call.result, content: typeof content === "string" ? `${content}\n\n${reason}` : [...(content || []), { type: "text", text: reason }] }
    }
  })
  await ctx.session.hook("context", async (call) => {
    const reason = await run(command, "stop", await event(call.sessionID))
    if (reason) call.system.push({ type: "text", text: `Проверка sayso: устрани проблемы перед завершением хода.\n${reason}` })
  })
  await ctx.command.transform((editor) => {
    editor.add({
      name: "sayso-check",
      description: "Проверить актуальность пакета sayso и раунды без ответа",
      execute: async ({ sessionID }) => {
        const reason = await run(command, "stop", await event(sessionID))
        await ctx.session.synthetic({ sessionID, text: reason || "Проверка sayso: проблем пакета не найдено.", resume: false })
      },
    })
  })
  const controller = new AbortController()
  void (async () => {
    try {
      for await (const idle of ctx.event.subscribe({ types: ["session.idle"], signal: controller.signal })) {
        try { await checkIdle(ctx, command, idle, run, controller.signal) }
        catch (error) { if (!controller.signal.aborted) console.warn(`sayso: проверка завершения не выполнена: ${error.message}`) }
      }
    } catch (error) {
      if (!controller.signal.aborted) console.warn(`sayso: подписка на завершение сессии прервана: ${error.message}`)
    }
  })()
  return () => controller.abort()
}
