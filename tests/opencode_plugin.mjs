import assert from "node:assert/strict"
import { test } from "node:test"
import { checkIdle, hook, register } from "../src/sayso/opencode_assets/bridge.js"

async function fixture(run) {
  const hooks = {}
  const commands = []
  const synthetic = []
  const storage = new Map()
  const subscriptions = []
  const ctx = {
    location: { directory: process.cwd() },
    storage: {
      get: async (key) => storage.get(key),
      set: async (key, value) => { storage.set(key, value) },
      remove: async (key) => { storage.delete(key) },
    },
    event: { subscribe: async function* (options) { subscriptions.push(options) } },
    session: {
      get: async ({ sessionID }) => ({ id: sessionID, outcome: "succeeded", location: { directory: process.cwd() } }),
      hook: async (name, callback) => { hooks[name] = callback },
      synthetic: async (value) => { synthetic.push(value) },
    },
    tool: { hook: async (name, callback) => { hooks[name] = callback } },
    command: { transform: async (callback) => { callback({ add: (value) => commands.push(value) }) } },
  }
  const cleanup = await register(ctx, [], (message) => new Error(message), run)
  return { hooks, commands, synthetic, ctx, cleanup, subscriptions }
}

test("защита запрещает запись до запуска инструмента", async () => {
  const { hooks } = await fixture(async () => "решения владельца")
  await assert.rejects(hooks["execute.before"]({ tool: "patch", sessionID: "test", input: {} }), /решения владельца/)
})

test("сбой защитного процесса не разрешает запись", async () => {
  const { hooks } = await fixture(async () => { throw new Error("нет CLI") })
  await assert.rejects(hooks["execute.before"]({ tool: "write", sessionID: "test", input: {} }), /нет CLI/)
})

test("чужие инструменты не перехватываются", async () => {
  const { hooks } = await fixture(async () => { assert.fail("не должен запускаться") })
  await hooks["execute.before"]({ tool: "shell", input: {} })
})

test("ошибки черновика добавляются к успешному результату", async () => {
  const { hooks } = await fixture(async () => "исправь черновик")
  for (const content of ["изменено", [{ type: "text", text: "изменено" }]]) {
    const call = { tool: "edit", sessionID: "test", status: "completed", result: { content, metadata: { kept: true } } }
    await hooks["execute.after"](call)
    assert.match(JSON.stringify(call.result.content), /исправь черновик/)
    assert.equal(call.result.metadata.kept, true)
  }
})

test("неудачная запись не проверяет черновик", async () => {
  const { hooks } = await fixture(async () => { assert.fail("не должен запускаться") })
  await hooks["execute.after"]({ tool: "patch", status: "error" })
})

test("контекст и команда получают результат проверки пакета", async () => {
  const { hooks, commands, synthetic } = await fixture(async () => "пачка ждёт ответа")
  const call = { sessionID: "test", system: [] }
  await hooks.context(call)
  assert.match(call.system[0].text, /пачка ждёт ответа/)
  await commands[0].execute({ sessionID: "test" })
  assert.equal(commands[0].name, "sayso-check")
  assert.match(synthetic[0].text, /пачка ждёт ответа/)
  assert.equal(synthetic[0].resume, false)
})

test("чат передаёт оригинальные вопросы и структурированный ответ в хук", async () => {
  const seen = []
  const { hooks } = await fixture(async (...args) => { seen.push(args); return "оценки записаны" })
  const call = { tool: "question", status: "completed", sessionID: "test", input: { questions: [{ question: "S-1: Тест" }] },
    result: { output: { answers: [["Верно"]] }, content: "исходный ответ" } }
  await hooks["execute.after"](call)
  assert.equal(seen[0][1], "chat")
  assert.deepEqual(seen[0][2].result.output.answers, [["Верно"]])
  assert.equal(seen[0][2].input, call.input)
  assert.match(call.result.content, /исходный ответ.*\n\nоценки записаны/)
})

test("отменённый вопрос не записывает оценки", async () => {
  const { hooks } = await fixture(async () => { assert.fail("не должен запускаться") })
  await hooks["execute.after"]({ tool: "question", status: "error" })
})

test("сторонний инструмент с именем question не подписывает пакет", async () => {
  const { hooks } = await fixture(async () => { assert.fail("не должен запускаться") })
  await hooks["execute.after"]({ tool: "foreign.question", status: "completed" })
})

test("пустой content поддерживается без потери output", async () => {
  const { hooks } = await fixture(async () => "оценки записаны")
  const call = { tool: "question", status: "completed", sessionID: "test", input: {}, result: { output: { answers: [["Верно"]] } } }
  await hooks["execute.after"](call)
  assert.deepEqual(call.result.content, [{ type: "text", text: "оценки записаны" }])
  assert.deepEqual(call.result.output.answers, [["Верно"]])
})

test("завершение успешного хода проверяется без запуска модели и повторных сообщений", async () => {
  const { ctx, synthetic } = await fixture()
  const idle = { location: ctx.location, data: { sessionID: "test" } }
  await checkIdle(ctx, [], idle, async () => "устарел пакет")
  await checkIdle(ctx, [], idle, async () => "устарел пакет")
  assert.equal(synthetic.length, 1)
  assert.equal(synthetic[0].resume, false)
  await checkIdle(ctx, [], idle, async () => "")
  await checkIdle(ctx, [], idle, async () => "устарел пакет")
  assert.equal(synthetic.length, 2)
})

test("завершение чужого, прерванного или дочернего хода не перехватывается", async () => {
  const { ctx, synthetic } = await fixture()
  const reject = async () => { assert.fail("не должен запускаться") }
  await checkIdle(ctx, [], { location: { directory: "/other" }, data: { sessionID: "test" } }, reject)
  for (const change of [{ outcome: "interrupted" }, { outcome: "failed" }, { parentID: "parent" }, { location: { directory: "/moved" } }]) {
    ctx.session.get = async () => ({ id: "test", outcome: "succeeded", location: ctx.location, ...change })
    await checkIdle(ctx, [], { location: ctx.location, data: { sessionID: "test" } }, reject)
  }
  assert.equal(synthetic.length, 0)
})

test("выгрузка плагина прерывает проверку завершения", async () => {
  const { ctx, synthetic, cleanup, subscriptions } = await fixture()
  const controller = new AbortController()
  controller.abort()
  await checkIdle(ctx, [], { location: ctx.location, data: { sessionID: "test" } }, async () => { assert.fail("не должен запускаться") }, controller.signal)
  assert.equal(synthetic.length, 0)
  assert.deepEqual(subscriptions[0].types, ["session.idle"])
  assert.equal(subscriptions[0].signal.aborted, false)
  cleanup()
  assert.equal(subscriptions[0].signal.aborted, true)
})

test("мост запускает настоящий CLI без модели", async () => {
  const reason = await hook([process.env.SAYSO_TEST_PYTHON, "-m", "sayso.cli"], "guard", {
    cwd: process.cwd(), tool: "write", input: { filePath: "pins.yaml", content: "[]" },
  })
  assert.match(reason, /pins.yaml/)
})
