import test from "node:test"
import assert from "node:assert/strict"
import { startDemo } from "./server.mjs"
import { controllerScript } from "./control.mjs"
import { selfTest, fakeClient, controls, local } from "./self-test.mjs"
import { publicAddress } from "./tunnel.mjs"

async function fixture(t, options = {}, client = fakeClient()) {
  const app = await startDemo({ clientFactory: () => client, controllerScript, ...options })
  t.after(() => app.close())
  return { ...controls(app.base), base: app.base, client }
}

test("offline executable smoke test", selfTest)

test("only deliberate local actions start forwarding", async t => {
  const { base, client } = await fixture(t)
  assert.equal((await local(base, "GET", { Host: "other.invalid" })).status, 403)
  for (const headers of [{ Origin: base }, { Origin: "https://other.invalid", "X-Demo": "1" }]) {
    assert.equal((await local(base + "/start", "POST", headers)).status, 403)
  }
  assert.equal((await local(base + "/start?port=8787", "POST", { Origin: base, "X-Demo": "1" })).status, 404)
  assert.equal(client.connects, 0)
})

test("serve one URL per run and maintain it across transient disconnects", async t => {
  const { send, waitFor, state, client } = await fixture(t)
  await Promise.all([send("start"), send("start")])
  const first = await waitFor("ready")
  assert.equal(client.connects, 1)
  client.emit({ type: "disconnected" })
  assert.equal((await waitFor("reconnecting")).address, first.address)
  client.emit({ type: "connected" })
  assert.equal((await waitFor("ready")).address, first.address)
  assert.equal((await local(client.target, "HEAD")).body, "")
  assert.equal((await state()).hits, 0)
  await send("stop")
  await send("start")
  assert.notEqual((await waitFor("ready")).address, first.address)
  assert.equal(client.connects, 2)
  client.end()
  assert.equal((await waitFor("failed")).address, "")
})

test("timeout cancels unfinished provisioning and permits retry", async t => {
  const client = fakeClient()
  const original = client.tunnel.connect
  let aborted = false
  client.tunnel.connect = ({ signal }) => new Promise((_, reject) => {
    signal.addEventListener("abort", () => { aborted = true; reject(new Error("private error")) })
  })
  const { send, waitFor } = await fixture(t, { timeout: 250 }, client)
  await send("start")
  const result = await waitFor("failed")
  assert.ok(aborted)
  assert.match(result.failure, /超时/)
  assert.doesNotMatch(JSON.stringify(result), /private error/)
  client.tunnel.connect = original
  await send("start")
  await waitFor("ready")
})

test("cancelling in-flight provisioning finishes SDK cleanup before disposing", async t => {
  const client = fakeClient()
  const events = []
  client.tunnel.connect = ({ signal }) => new Promise((_, reject) => {
    events.push("connecting")
    signal.addEventListener("abort", () => {
      setTimeout(() => { events.push("cancelled"); reject(new Error("cancelled")) }, 30)
    })
  })
  client.dispose = async () => { events.push("disposed") }
  const { base, send, waitFor } = await fixture(t, {}, client)
  await send("start")
  await waitFor("connecting")
  for (let i = 0; !events.length && i < 50; i++) await new Promise(resolve => setTimeout(resolve, 10))
  await send("stop")
  assert.equal((await waitFor("stopped")).address, "")
  assert.equal((await local(base + "/qr.svg")).status, 404)
  for (let i = 0; events.length < 3 && i < 50; i++) await new Promise(resolve => setTimeout(resolve, 10))
  assert.deepEqual(events, ["connecting", "cancelled", "disposed"])
})

test("expiration closes the sample port and removes the link and QR", async t => {
  const { send, waitFor, client, base } = await fixture(t, { ttl: 300 })
  await send("start")
  await waitFor("ready")
  const expired = await waitFor("expired")
  assert.equal(expired.address, "")
  assert.equal((await local(base + "/qr.svg")).status, 404)
  await assert.rejects(local(client.target))
  assert.equal(client.disposals, 1)
})

test("checked address exactly matches the SDK URL without query strings or fragments", () => {
  const tunnel = { hostname: "example.opentunnel.xyz" }
  const address = "https://demo.example.opentunnel.xyz"
  assert.equal(publicAddress({ tunnel, urls: { demo: address } }, "demo"), address)
  for (const demo of [address + "#extra", address + "?q", "http://demo.example.opentunnel.xyz", "https://other.invalid"]) {
    assert.throws(() => publicAddress({ tunnel, urls: { demo } }, "demo"))
  }
  assert.throws(() => publicAddress({ tunnel: { hostname: "other.invalid" }, urls: { demo: "https://demo.other.invalid" } }, "demo"))
})
