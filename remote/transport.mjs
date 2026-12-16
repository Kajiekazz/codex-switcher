import { randomBytes, createHmac } from "node:crypto"
import { request } from "node:http"
import qrcode from "qrcode-generator"

function qrMatrix(text) {
  const qr = qrcode(0, "M")
  qr.addData(text)
  qr.make()
  const size = qr.getModuleCount()
  return Array.from({ length: size }, (_, y) =>
    Array.from({ length: size }, (_, x) => qr.isDark(y, x) ? "1" : "0").join(""))
}

// Verify that the ephemeral listener belongs to this Switcher instance.
// There is no user-configurable destination, command or fallback to port 8787.
export function verifyListener({ port, proof }) {
  if (!Number.isInteger(port) || port < 1 || port > 65535 || !/^[0-9a-f]{64}$/.test(proof)) {
    throw new Error("Missing Switcher listener")
  }
  const challenge = randomBytes(24).toString("hex")
  const expected = createHmac("sha256", proof).update(challenge).digest("hex")
  return new Promise((resolve, reject) => {
    const req = request({
      host: "127.0.0.1", port, path: "/_switcher/ready", method: "GET", agent: false,
      headers: { "X-Switcher-Challenge": challenge },
    }, res => {
      res.resume()
      if (res.statusCode === 204 && res.headers["x-switcher-proof"] === expected) resolve()
      else reject(new Error("Not a Switcher listener"))
    })
    req.setTimeout(3000, () => req.destroy(new Error("Local listener timeout")))
    req.on("error", reject)
    req.end()
  })
}

export function connect({ client, port, notify, resumeUrl, timeout = 120000 }) {
  const saved = typeof resumeUrl === "string" &&
    /^https:\/\/([0-9a-f]{32})\.[a-z0-9-]{1,63}\.opentunnel\.xyz\/#([A-Za-z0-9_-]{43})$/.exec(resumeUrl)
  if (resumeUrl !== undefined && !saved) throw new Error("Invalid saved Switcher link")
  const route = saved ? saved[1] : randomBytes(16).toString("hex")
  const abort = new AbortController()
  let link, stopped = false, finish
  const done = new Promise(resolve => { finish = resolve })
  const timer = setTimeout(() => { void stop("timeout") }, timeout)
  const attaching = client.tunnel.connect({
    profile: "switcher-remote",
    routes: { [route]: "127.0.0.1:" + port },
    signal: abort.signal,
    onRouteConflict: "fail",
    onEvent(event) {
      if (stopped || !link) return
      if (event.type === "disconnected" || event.type === "reconnecting") notify({ type: "reconnecting" })
      if (event.type === "connected") notify({ type: "connected" })
    },
  })
  async function stop(reason = "stopped") {
    if (stopped) return done
    stopped = true
    clearTimeout(timer)
    notify({ type: reason })
    if (!link) abort.abort()
    try { await (link || await attaching).close() } catch { /* Interrupted attach. */ }
    try { await client.dispose() } catch { /* Runtime already disposed. */ }
    finish(reason)
    return done
  }
  const fail = () => { void stop("failed") }
  void attaching.then(connection => {
    if (stopped) return
    link = connection
    link.closed.then(fail, fail)
    const host = link.tunnel.hostname
    const base = link.urls[route]
    if (!/^[a-z0-9-]+\.opentunnel\.xyz$/.test(host) || base !== "https://" + route + "." + host) return fail()
    // A replaced tunnel identity must never inherit the old device approvals.
    const url = base + "/#" + (saved ? saved[2] : randomBytes(32).toString("base64url"))
    if (saved && url !== resumeUrl) return void stop("address_changed")
    const qr = qrMatrix(url)
    clearTimeout(timer)
    notify({ type: "ready", url, qr })
  }).catch(fail)
  return { done, stop }
}
