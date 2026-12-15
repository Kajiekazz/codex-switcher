import assert from "node:assert/strict"
import { createHmac, randomBytes } from "node:crypto"
import { createServer } from "node:http"
import { once } from "node:events"
import { connect, verifyListener } from "./transport.mjs"

export function fakeClient() {
  const client = {
    closeCount: 0, disposed: 0,
    tunnel: {
      async connect(options) {
        const [route] = Object.keys(options.routes)
        assert.equal(Object.keys(options.routes).length, 1)
        assert.match(route, /^[0-9a-f]{32}$/)
        assert.match(options.routes[route], /^127\.0\.0\.1:\d+$/)
        client.target = options.routes[route]
        assert.equal(options.profile, "switcher-remote")
        client.emit = options.onEvent
        const closed = new Promise(resolve => { client.end = resolve })
        const close = async () => { client.closeCount++; client.end() }
        options.signal.addEventListener("abort", close, { once: true })
        return { tunnel: { hostname: "offline.opentunnel.xyz" },
          urls: { [route]: "https://" + route + ".offline.opentunnel.xyz" }, closed, close }
      },
    },
    async dispose() { client.disposed++ },
  }
  return client
}

export async function selfTest() {
  const proof = randomBytes(32).toString("hex")
  const site = createServer((req, res) => {
    assert.equal(req.url, "/_switcher/ready")
    const challenge = req.headers["x-switcher-challenge"]
    res.writeHead(204, { "X-Switcher-Proof": createHmac("sha256", proof).update(challenge).digest("hex") })
    res.end()
  })
  site.listen(0, "127.0.0.1")
  await once(site, "listening")
  const port = site.address().port
  try {
    await assert.rejects(verifyListener({ port, proof: "0".repeat(64) }))
    await verifyListener({ port, proof })
    const events = []
    const client = fakeClient()
    const session = connect({ client, port, notify: event => events.push(event) })
    try {
      await new Promise(resolve => setImmediate(resolve))
      const ready = events[0]
      assert.equal(ready.type, "ready")
      assert.match(ready.url, /^https:\/\/[0-9a-f]{32}\.offline\.opentunnel\.xyz\/#[A-Za-z0-9_-]{43}$/)
      assert.ok(ready.qr.length > 20 && ready.qr.every(row => row.length === ready.qr.length))
      assert.equal(client.target, "127.0.0.1:" + port)
    } finally { await session.stop() }
    assert.equal(client.disposed, 1)
    assert.equal(client.closeCount, 1)
  } finally { site.close() }
}
