import { create, OpenTunnelStorage } from "@opentunnel/client"
import { createInterface } from "node:readline"
import { connect, verifyListener } from "./transport.mjs"

async function main() {
  if (process.argv[2] === "--self-test") {
    const client = create({ store: OpenTunnelStorage.memory() })
    try {
      if ((await client.profile.list()).length) throw new Error()
    } finally { await client.dispose() }
    const { selfTest } = await import("./self-test.mjs")
    await selfTest()
    console.log("PASS remote offline")
    return
  }
  if (process.argv.length !== 2 || !process.env.SWITCHER_REMOTE_DATA) throw new Error()
  const inbox = createInterface({ input: process.stdin, crlfDelay: Infinity })
  let session, stopped = false
  function stop() {
    if (stopped) return
    stopped = true
    setTimeout(() => process.exit(0), 1500).unref()
    if (session) void session.stop()
  }
  process.stdout.on("error", stop)
  process.stdin.on("error", stop)
  inbox.on("close", stop)
  for (const signal of ["SIGINT", "SIGTERM"]) process.once(signal, stop)
  const { value, done } = await inbox[Symbol.asyncIterator]().next()
  if (done || stopped) return
  const init = JSON.parse(value)
  await verifyListener(init)
  if (stopped) return
  const store = OpenTunnelStorage.xdg({ env: { XDG_DATA_HOME: process.env.SWITCHER_REMOTE_DATA } })
  const client = create({ api: "https://opentunnel.xyz", store })
  session = connect({
    client, port: init.port, resumeUrl: init.resumeUrl,
    notify(event) {
      if (!stopped) process.stdout.write(JSON.stringify(event) + "\n")
    },
  })
  const reason = await session.done
  inbox.close()
  process.stdin.destroy()
  process.exitCode = reason === "stopped" ? 0 : 1
}

// Do not write URLs, account data or SDK exceptions to logs.
main().catch(() => {
  process.stdout.write('{"type":"failed"}\n', () => process.exit(1))
})
