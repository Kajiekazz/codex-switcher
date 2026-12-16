# Codex Switcher

Windows 版 Codex 桌面端的多账号管理工具。查看各工作区还剩多少额度、何时重置，切换账号后接着跑未完成的会话。

**[下载 Windows x64](https://github.com/Kajiekazz/codex-switcher/releases/download/v0.7.11/CodexSwitcher-0.7.11-windows-x64-Setup.exe)** · **[下载 Windows ARM64](https://github.com/Kajiekazz/codex-switcher/releases/download/v0.7.11/CodexSwitcher-0.7.11-windows-arm64-Setup.exe)** · [v0.7.11 更新说明与 SHA-256](https://github.com/Kajiekazz/codex-switcher/releases/tag/v0.7.11)

Intel 和 AMD 电脑选 x64，Windows on Arm 设备选 ARM64。覆盖安装保留账号和设置。查看[全部版本](https://github.com/Kajiekazz/codex-switcher/releases)。

![账号池按工作区展示剩余额度、重置时间和券数，右侧显示会话管理摘要](docs/dashboard.png)

## 快速开始

1. 安装 Windows 版 Codex 桌面端和 Codex Switcher。首次打开 Switcher，按引导检测 Codex、准备登录组件，确认是否导入本机已登录的账号。
2. 在「账号池」添加其他账号，点「切换」核对工作区和重启选项。需要在额度耗尽时自动切换，可在「自动化」中开启「自动切号」。
3. 打开「会话管理 → 添加会话」。默认只加入管理，不发送消息。要立即续跑，选「只跑一轮」或「持续到完成」。运行中的会话也能单独开启自动恢复。

安装包不含 Codex，无需另装 Python、Node 或 Git。自动登录组件按需下载，也可手动授权。关闭网页后 Switcher 继续在后台运行，右键托盘图标可重新打开管理页、设置开机自启或退出。

## 主要功能

- **账号池**支持在同一设备管理和切换多个账号，绕过桌面端同设备账号数量限制。个人空间和 Team 工作区单独列出，可按剩余额度、重置时间或重置券数排序。误删后可从「垃圾箱」恢复。
- **[会话续跑](docs/usage.md#查看进展与补充消息)** 按状态筛选任务，查看停止原因和下一步操作。支持翻阅对话、插入本轮或排到下一轮、编辑长期目标和切换模型。切号前可预览恢复范围，切号后可查每个会话的处理结果。
- **[远程访问](docs/usage.md#远程访问)** 首次需在电脑上开启，手机扫码配对后即可打开同一管理页。默认选中永久模式，重启或更新后沿用原链接和已配对设备。也可选择限时访问。

会话续跑和自动恢复由 Codex 桌面端执行。独立 CLI 终端中的任务需自行管理。详见[支持范围](docs/usage.md#支持范围)。

<details>
<summary>查看额度概览和最近活动</summary>

![当前账号的剩余额度走势、预计恢复时间和各工作区状态](docs/overview.png)

</details>

<details>
<summary>查看会话进展和续跑操作</summary>

![会话管理列表、续跑模式、暂停操作和下一轮模型选择](docs/resume-queue.png)

</details>

截图使用示例账号与会话。

## 详细文档

| 文档 | 内容 |
|---|---|
| [使用指南](docs/usage.md) | 账号导入、Team 授权、切换工作区、重置券、续跑与远程访问 |
| [配置与数据](docs/reference.md) | 启动参数、设置优先级、环境变量、数据存储与安全 |
| [浏览器扩展](extension/README.md) | Chrome 和 Edge 安装引导、侧栏、徽章与更新 |
| [故障排查](docs/troubleshooting.md) | 服务、登录、额度、切换与续跑问题 |
| [API 参考](docs/api.md) | 本地 HTTP 接口、请求格式与确认要求 |
| [开发指南](docs/development.md) | [从源码启动](docs/development.md#本地运行)、远程组件与测试命令 |
| [打包与发布](docs/packaging.md) | Windows 安装包、[GitHub Actions](https://github.com/Kajiekazz/codex-switcher/actions/workflows/build-windows.yml) 与发布流程 |
| [更新日志](CHANGELOG.md) | 版本变更 |

账号数据保存在本机，凭据使用 Windows 账户加密。远程链接和二维码仅限可信设备使用。

## 许可

MIT，见 [LICENSE](LICENSE)。
