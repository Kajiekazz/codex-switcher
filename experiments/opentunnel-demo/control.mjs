export const controllerScript = `
"use strict"
const el = (id) => document.getElementById(id)
const labels = {
  idle: ["尚未开启", "测试只展示固定的额度和任务示例，不会读取 Switcher 数据。"],
  connecting: ["正在连接", "首次申请证书可能需要一点时间，连接成功后会在这里显示二维码。"],
  ready: ["已连接", "二维码和下方链接指向同一个示例页，无需输入配对码。"],
  reconnecting: ["正在重连", "网络暂时中断，重连不会延长测试时间。"],
  failed: ["连接失败", ""],
  expired: ["测试已到期", "旧链接已停止转发。重新测试会生成新链接。"],
  stopped: ["已断开", "可以直接关闭此页面和程序。"],
  offline: ["本机程序未连接", "请确认 EXE 窗口仍在运行。重新双击 EXE 后请使用新打开的页面。"]
}
let revision = 0
let address = ""
function render(s) {
  const [label, hint] = labels[s.phase]
  el("state").textContent = label
  el("state").className = "dot " + (s.phase === "ready" ? "live" : "dim")
  el("info").textContent = s.failure || hint
  el("count").textContent = s.seconds ? Math.floor(s.seconds / 60) + ":" + String(s.seconds % 60).padStart(2, "0") : ""
  const active = ["connecting", "ready", "reconnecting"].includes(s.phase)
  el("start").hidden = active || s.phase === "offline"
  el("actions").hidden = !active
  el("stop").textContent = s.phase === "connecting" ? "取消连接" : "断开连接"
  el("share").hidden = !s.address
  el("hits").textContent = s.hits ? "页面请求 " + s.hits + " 次" : "等待访问"
  if (address !== s.address) {
    address = s.address || ""
    el("address").textContent = address
    el("result").textContent = ""
    if (address) {
      el("address").href = address
      el("qr").src = "/qr.svg"
    } else {
      el("address").removeAttribute("href")
      el("qr").removeAttribute("src")
    }
  }
}

async function sync(action) {
  const rev = ++revision
  const request = async (path, options) => {
    const response = await fetch(path, { ...options, cache: "no-store", signal: AbortSignal.timeout(4000) })
    if (!response.ok) throw new Error()
    return response
  }
  try {
    if (action) await request("/" + action, { method: "POST", headers: { "X-Demo": "1" } })
    const state = await (await request("/state")).json()
    if (rev === revision) render(state)
  } catch {
    if (rev === revision) render({ phase: "offline", address: "" })
  } finally {
    if (rev === revision) setTimeout(() => { if (rev === revision) sync() }, 1000)
  }
}
for (const action of ["start", "stop"]) el(action).onclick = () => sync(action)
el("copy").onclick = async () => {
  if (!address) return
  try {
    await navigator.clipboard.writeText(address)
    el("result").textContent = "已复制完整链接"
  } catch {
    const range = document.createRange()
    range.selectNodeContents(el("address"))
    const selection = window.getSelection()
    selection.removeAllRanges()
    selection.addRange(range)
    el("result").textContent = "已选中完整链接，请按 Ctrl+C 复制"
  }
}
sync()
`
