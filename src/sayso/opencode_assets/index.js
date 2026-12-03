import { readFile } from "node:fs/promises"
import { register } from "./bridge.js"

export default {
  id: "sayso",
  async setup(ctx) {
    const command = JSON.parse(await readFile(new URL("./command.json", import.meta.url), "utf8"))
    return register(ctx, command, (message) => new Error(message))
  },
}
