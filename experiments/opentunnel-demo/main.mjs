import { spawn } from "node:child_process"
import { join } from "node:path"
import { startDemo } from "./server.mjs"
import { openClient } from "./tunnel.mjs"
import { controllerScript } from "./control.mjs"
import { selfTest } from "./self-test.mjs"

async function run() {
  const args = process.argv.slice(2)
  if (args.length === 1 && args[0] === "--self-test") {
    await selfTest()
    console.log("PASS: offline loopback, simulated tunnel, QR, read-only sample, disconnect")
    return
  }
  if (args.length) throw new Error("Only --self-test is supported")
  const app = await startDemo({ clientFactory: openClient, controllerScript })
  console.log("Switcher  /  OpenTunnel 连接测试")
  console.log("本机控制台 " + app.base)
  console.log("若浏览器没有打开，请复制上面的本机地址。测试时请保留此窗口。")
  console.log("按 Ctrl+C 退出，或直接关闭窗口。")
  for (const signal of ["SIGINT", "SIGTERM"]) {
    process.once(signal, () => { void app.close().then(() => process.exit(0)) })
  }
  if (process.platform === "win32") {
    const explorer = join(process.env.SystemRoot || "C:\\Windows", "explorer.exe")
    const child = spawn(explorer, [app.base], { detached: true, windowsHide: true, stdio: "ignore" })
    child.on("error", () => console.log("请使用上方的本机地址打开浏览器。"))
    child.unref()
  }
}

run().catch(error => {
  if (process.argv.includes("--self-test")) console.error(error)
  else console.error("无法打开本机测试页，请重新运行。")
  process.exitCode = 1
})
