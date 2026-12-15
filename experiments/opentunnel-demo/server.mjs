import { randomBytes } from "node:crypto"
import { createServer } from "node:http"
import { once } from "node:events"
import qrcode from "qrcode-generator"
import { publicAddress } from "./tunnel.mjs"
import { controlPage, samplePage } from "./pages.mjs"

const TTL = 10 * 60_000
const CONNECT_TIMEOUT = 2 * 60_000
const LOCAL = "127.0.0.1"

function reply(res, status, body = "", type = "text/plain", local = false) {
  const csp = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
  res.writeHead(status, {
    "Content-Type": type + "; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": local ? csp + "; script-src 'self'; connect-src 'self'; img-src 'self'" : csp,
  })
  res.end(body)
}

async function listen(handler) {
  const server = createServer({ maxHeaderSize: 8192 }, handler)
  server.maxConnections = 32
  server.keepAliveTimeout = 3000
  server.requestTimeout = 10_000
  server.headersTimeout = 10_000
  server.listen({ host: LOCAL, port: 0, exclusive: true })
  await once(server, "listening")
  return server
}

function shut(server) {
  if (!server?.listening) return
  server.close()
  server.closeAllConnections?.()
}

function makeQR(address) {
  const code = qrcode(0, "M")
  code.addData(address)
  code.make()
  return code.createSvgTag({ cellSize: 6, margin: 24, scalable: true })
}

export async function startDemo({ clientFactory, controllerScript, ttl = TTL, timeout = CONNECT_TIMEOUT }) {
  let current
  let phase = "idle"
  let hits = 0
  let failure = ""
  let closing = Promise.resolve()

  // Stop serving immediately. Keep the port reserved until the SDK stops forwarding.
  function stop(reason = "stopped", message = "") {
    const run = current
    if (!run) return closing
    current = undefined
    phase = reason
    failure = message
    clearTimeout(run.timer)
    // The SDK also closes an attached link when its signal is aborted.
    // Abort only a pending attach and await it before disposing the runtime.
    if (!run.connection) run.abort.abort()
    closing = (async () => {
      try {
        const link = run.connection ?? await run.attaching
        await link?.close()
      } catch { /* Already detached or cancelled before attachment. */ }
      try {
        await run.client?.dispose()
      } catch { /* The aborted attach may have disposed itself. */ }
      shut(run.site)
    })()
    return closing
  }

  function expired() {
    if (current?.deadline && Date.now() >= current.deadline) void stop("expired")
  }

  async function start() {
    if (current) return
    const run = { abort: new AbortController() }
    current = run
    phase = "connecting"
    failure = ""
    hits = 0
    const fail = () => {
      if (current === run) void stop("failed", "连接中断，请检查网络后重试。")
    }
    try {
      await closing
      if (current !== run) return
      run.timer = setTimeout(() => {
        if (current === run) void stop("failed", "连接超时，请检查网络后重试。")
      }, timeout)
      // Only this private, dedicated sample server is a forwarding target.
      // It knows no account, filesystem, management or other application routes.
      run.site = await listen((req, res) => {
        expired()
        if (current !== run || !run.address || req.url !== "/") return reply(res, 404)
        if (req.method !== "GET" && req.method !== "HEAD") return reply(res, 405)
        if (req.method === "GET") hits++
        reply(res, 200, samplePage, "text/html")
      })
      if (current !== run) return shut(run.site)
      const route = randomBytes(16).toString("hex")
      run.client = clientFactory()
      run.attaching = run.client.tunnel.connect({
        profile: "switcher-demo",
        routes: { [route]: `${LOCAL}:${run.site.address().port}` },
        signal: run.abort.signal,
        onRouteConflict: "fail",
        onEvent(event) {
          if (current !== run || !run.address) return
          if (event.type === "disconnected" || event.type === "reconnecting") phase = "reconnecting"
          if (event.type === "connected") phase = "ready"
        },
      })
      const link = await run.attaching
      if (current !== run) return
      run.connection = link
      link.closed.then(fail, fail)
      run.address = publicAddress(link, route)
      run.qr = makeQR(run.address)
      phase = "ready"
      clearTimeout(run.timer)
      run.deadline = Date.now() + ttl
      run.timer = setTimeout(() => {
        if (current === run) void stop("expired")
      }, ttl)
    } catch {
      if (current === run) void stop("failed", "未能建立连接，请检查网络、系统时间和 OpenTunnel 服务后重试。")
    }
  }

  function state() {
    expired()
    return {
      phase, hits, failure,
      address: current?.address || "",
      seconds: current?.deadline ? Math.max(0, Math.ceil((current.deadline - Date.now()) / 1000)) : 0,
    }
  }

  const local = await listen((req, res) => {
    if (req.headers.host !== host) return reply(res, 403)
    if (req.method === "GET") {
      if (req.url === "/") return reply(res, 200, controlPage, "text/html", true)
      if (req.url === "/control.js") return reply(res, 200, controllerScript, "text/javascript")
      if (req.url === "/state") return reply(res, 200, JSON.stringify(state()), "application/json")
      expired()
      if (req.url === "/qr.svg" && current?.qr) return reply(res, 200, current.qr, "image/svg+xml")
      return reply(res, 404)
    }
    if (req.method !== "POST" || req.headers.origin !== base || req.headers["x-demo"] !== "1") {
      return reply(res, 403)
    }
    if (req.url === "/start") void start()
    else if (req.url === "/stop") void stop()
    else return reply(res, 404)
    return reply(res, 204)
  })
  const host = `${LOCAL}:${local.address().port}`
  const base = `http://${host}`
  return { base, close: async () => { shut(local); await stop() } }
}
