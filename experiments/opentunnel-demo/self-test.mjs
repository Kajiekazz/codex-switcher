import assert from "node:assert/strict"
import { request } from "node:http"
import { create, OpenTunnelStorage } from "@opentunnel/client"
import { startDemo } from "./server.mjs"
import { controllerScript } from "./control.mjs"

// Only used by --self-test and unit tests. All traffic stays on loopback.
export function local(url, method = "GET", headers = {}) {
  const parsed = new URL(url)
  assert.equal(parsed.hostname, "127.0.0.1")
  assert.equal(parsed.protocol, "http:")
  return new Promise((resolve, reject) => {
    const req = request(parsed, { method, headers, agent: false }, res => {
      let body = ""
      res.setEncoding("utf8")
      res.on("data", part => { body += part })
      res.on("end", () => resolve({ status: res.statusCode, body, headers: res.headers }))
      res.on("error", reject)
    })
    req.setTimeout(5000, () => req.destroy(new Error("Loopback request timed out")))
    req.on("error", reject)
    req.end()
  })
}

export function fakeClient() {
  const fake = {
    connects: 0,
    disposals: 0,
    closes: 0,
    tunnel: {
      async connect(options) {
        fake.connects++
        const [route] = Object.keys(options.routes)
        assert.match(route, /^[a-f0-9]{32}$/)
        assert.equal(Object.keys(options.routes).length, 1)
        assert.match(options.routes[route], /^127\.0\.0\.1:\d+$/)
        fake.target = "http://" + options.routes[route]
        fake.address = `https://${route}.offline.opentunnel.xyz`
        fake.emit = options.onEvent
        const closed = new Promise(resolve => { fake.end = resolve })
        const close = async () => { fake.closes++; fake.end() }
        options.signal.addEventListener("abort", close, { once: true })
        return {
          tunnel: { hostname: "offline.opentunnel.xyz" },
          urls: { [route]: fake.address },
          closed,
          close,
        }
      },
    },
    dispose: async () => { fake.disposals++ },
  }
  return fake
}

export function controls(base) {
  const state = async () => JSON.parse((await local(base + "/state")).body)
  const send = async command => {
    const res = await local(base + "/" + command, "POST", { Origin: base, "X-Demo": "1" })
    assert.equal(res.status, 204)
  }
  const waitFor = async phase => {
    for (let n = 0; n < 100; n++) {
      const snapshot = await state()
      if (snapshot.phase === phase) return snapshot
      await new Promise(resolve => setTimeout(resolve, 20))
    }
    throw new Error("Unexpected state while waiting for " + phase)
  }
  return { state, send, waitFor }
}

export async function selfTest() {
  // Exercise the bundled SDK and its runtime with an empty in-memory store.
  // No provisioning, saved profile or external connection is involved.
  const sdk = create({ store: OpenTunnelStorage.memory() })
  try {
    assert.deepEqual(await sdk.profile.list(), [])
  } finally {
    await sdk.dispose()
  }
  const fake = fakeClient()
  const app = await startDemo({ clientFactory: () => fake, controllerScript })
  const { base } = app
  const { waitFor, send, state } = controls(base)
  try {
    assert.equal((await state()).phase, "idle")
    assert.match((await local(base)).body, /复制完整链接/)
    assert.equal((await local(base + "/control.js")).body, controllerScript)
    assert.equal((await local(base + "/start", "POST")).status, 403)
    assert.equal(fake.connects, 0)
    await send("start")
    const active = await waitFor("ready")
    assert.equal(active.address, fake.address)
    assert.ok(active.seconds > 0 && active.seconds <= 600)
    assert.notEqual(base, fake.target)
    assert.match((await local(base + "/qr.svg")).body, /<svg/)
    assert.match((await local(fake.target)).body, /固定示例/)
    assert.equal((await state()).hits, 1)
    for (const path of ["/state", "/control.js", "/qr.svg", "/api/accounts", "/start", "/stop"]) {
      assert.equal((await local(fake.target + path)).status, 404)
    }
    assert.equal((await local(fake.target, "POST")).status, 405)
    await send("stop")
    assert.equal((await waitFor("stopped")).address, "")
    assert.equal((await local(base + "/qr.svg")).status, 404)
    assert.equal(fake.disposals, 1)
    assert.equal(fake.closes, 1)
  } finally {
    await app.close()
  }
}
