import test from "node:test"
import assert from "node:assert/strict"
import { connect, verifyListener } from "./transport.mjs"
import { fakeClient, selfTest } from "./self-test.mjs"

test("only a Switcher listener with the correct proof can be attached", selfTest)

test("invalid input is rejected before any request", () => {
  for (const value of [{}, {port: 8787}, {port: "80", proof: "a".repeat(64)}]) {
    assert.throws(() => verifyListener(value))
  }
})

test("transient disconnect does not rotate the invite; a fresh session does", async () => {
  const issued = []
  for (let i = 0; i < 2; i++) {
    const events = [], client = fakeClient()
    const session = connect({ client, port: 12345, notify: e => events.push(e) })
    await new Promise(resolve => setImmediate(resolve))
    client.emit({ type: "disconnected" })
    client.emit({ type: "connected" })
    await session.stop()
    assert.deepEqual(events.map(e => e.type), ["ready", "reconnecting", "connected", "stopped"])
    assert.equal(client.closeCount, 1)
    issued.push(events[0].url)
  }
  assert.notEqual(...issued)
})

test("cancellation and timeout during provisioning dispose without sharing", async () => {
  for (const cancel of [true, false]) {
    const client = fakeClient(), events = []
    client.tunnel.connect = ({ signal }) => new Promise((_, reject) => {
      signal.addEventListener("abort", () => reject(new Error("private diagnostic")))
    })
    const session = connect({ client, port: 12345, notify: e => events.push(e), timeout: 50 })
    if (cancel) await session.stop()
    const reason = await session.done
    assert.equal(reason, cancel ? "stopped" : "timeout")
    assert.deepEqual(events, [{ type: reason }])
    assert.equal(client.disposed, 1)
  }
})

test("reject unexpected addresses and never serialize SDK errors", async () => {
  for (const mode of ["invalid","error","closed"]) {
    const client = fakeClient(), events = []
    const attach = client.tunnel.connect
    client.tunnel.connect = async options => {
      if (mode === "error") throw new Error("private detail")
      const link = await attach(options)
      if (mode === "invalid") link.tunnel.hostname = "other.invalid"
      return link
    }
    const session = connect({ client, port: 12345, notify: e => events.push(e) })
    if (mode === "closed") client.end()
    assert.equal(await session.done, "failed")
    assert.equal(events.at(-1).type, "failed")
    if (mode !== "closed") assert.deepEqual(events, [{ type: "failed" }])
    assert.equal(client.disposed, 1)
  }
})

test("a saved full URL and QR survive a worker restart and local port change", async () => {
  async function launch(port, resumeUrl) {
    const client = fakeClient(), events = []
    const session = connect({ client, port, resumeUrl, notify: e => events.push(e) })
    await new Promise(resolve => setImmediate(resolve))
    await session.stop()
    assert.equal(client.target, "127.0.0.1:" + port)
    assert.equal(events[0].type, "ready")
    return events[0]
  }
  const initial = await launch(12345)
  assert.deepEqual(await launch(12346, initial.url), initial)
  assert.notEqual((await launch(12347)).url, initial.url)
})

test("a replacement tunnel does not inherit a saved link", async () => {
  const client = fakeClient(), events = []
  const resumeUrl = "https://" + "a".repeat(32) + ".changed.opentunnel.xyz/#" + "b".repeat(43)
  const session = connect({ client, port: 12345, resumeUrl, notify: e => events.push(e) })
  assert.equal(await session.done, "address_changed")
  assert.deepEqual(events, [{ type: "address_changed" }])
  assert.equal(client.closeCount, 1)
  for (const value of [null, "", "https://other.invalid/", resumeUrl + "?extra", resumeUrl.slice(0, -1)]) {
    assert.throws(() => connect({ client, port: 12345, resumeUrl: value, notify() {} }))
  }
})
