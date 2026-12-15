# Switcher 外网连接测试

这是单独的 Windows 测试程序。它只展示固定的额度和任务示例，不读取 Switcher、Codex 或 OpenCode 的数据，也不需要先启动这些软件。

1. 解压对应架构的压缩包，双击 `Switcher-OpenTunnel-Demo-x64.exe` 或 ARM64 版。请保留程序窗口。
2. 在自动打开的本机页面点击「开始 10 分钟测试」。若没有打开浏览器，请复制程序窗口里的本机地址。
3. 手机关闭 Wi-Fi，使用移动网络扫码。也可以点「复制完整链接」，把复制的整条 HTTPS 地址发到自己的手机打开。二维码和链接相同，无需配对码。
4. 看到「已打开测试页」后，刷新一次，观察电脑上的页面请求计数。计数包含浏览器预览等请求，不能用于判断设备身份。
5. 点「断开连接」或关闭 EXE。10 分钟到期也会停止转发。关闭控制台网页本身不会停止转发。

程序仅在点击开始后连接 [OpenTunnel](https://github.com/anomalyco/opentunnel)。拿到链接的人都能查看固定示例。每次开始都会生成新的随机地址。首次连接可能因证书签发而稍慢。隧道资料单独保存在 `%LOCALAPPDATA%\SwitcherOpenTunnelDemo\opentunnel`，请勿分享该目录。程序不会修改防火墙或安装服务。

## 构建与离线验证

GitHub Actions 在对应架构的 Windows 上用 Bun 1.4.4 编译，依赖版本见锁文件。运行 EXE 无需安装 Node、Bun 或 Rust。开发时可使用 `npm ci --ignore-scripts`、`npm test` 和 `bun run build.mjs`。

运行 `EXE文件名 --self-test` 仅验证回环服务、模拟连接、二维码生成、示例页面和断开流程。该模式不申请证书、不创建公网链接。真实外网可达性需另行扫码验证。
