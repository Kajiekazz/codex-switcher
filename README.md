# Codex Switcher

**Windows 版 Codex 桌面端的多账号与会话管理工具。** 额度耗尽时可自动切换工作区，在原会话继续未完成的任务。离开电脑后，也能用手机查看进度、补充要求、调整下一轮的模型和思考程度。

**[下载 Windows x64](https://github.com/Kajiekazz/codex-switcher/releases/download/v0.7.12/CodexSwitcher-0.7.12-windows-x64-Setup.exe)** · **[下载 Windows ARM64](https://github.com/Kajiekazz/codex-switcher/releases/download/v0.7.12/CodexSwitcher-0.7.12-windows-arm64-Setup.exe)** · [v0.7.12 更新说明与 SHA-256](https://github.com/Kajiekazz/codex-switcher/releases/tag/v0.7.12)

Intel 和 AMD 电脑选 x64，Windows on Arm 设备选 ARM64。**v0.7.11 及更早版本需先覆盖安装一次**，后续可在「设置 → 关于与更新」直接升级。

![账号池按工作区列出剩余额度、重置时间和券数，右侧显示运行中、等待中和已暂停的会话](docs/dashboard.png)

## 主要功能

| 功能 | 可以做什么 |
| --- | --- |
| [多账号与工作区](docs/usage.md#普通账号与-team-工作区) | 独立账号池可绕过桌面端同设备账号数量限制。个人空间和 Team 工作区分别管理，支持批量导入和从垃圾箱恢复。 |
| [额度与重置券](docs/usage.md#查看额度) | 按工作区查看剩余额度、下次恢复时间和券数。支持 Free、Plus、Pro 和 Team，可手动用券或配置[自动用券](docs/usage.md#额度重置券)。 |
| [自动切号与续跑](docs/usage.md#切号后自动恢复) | 按额度和优先级[自动切换](docs/usage.md#自动切换)，可预览恢复范围、逐项查看结果。所有账号额度用尽时等待恢复，当前账号先恢复也能续跑。 |
| [多会话管理](docs/usage.md#添加会话) | 「只跑一轮」或按长期目标「持续到完成」。可自定义目标和续跑消息，批量暂停、继续或移出。开启自动恢复后，模型繁忙时每 10 秒重试。 |
| [对话与模型](docs/usage.md#查看进展与补充消息) | 查看历史、回答 Codex 提问，把文字和图片插入本轮或排到下一轮。每个会话可单独选择模型和思考程度，也可跟随 Codex。 |
| [手机远程访问](docs/usage.md#远程访问) | 手机扫码配对后，在浏览器使用同一管理页。永久模式可在重启和覆盖安装后沿用链接与配对，也可限时开放或撤销单台设备。 |
| [应用内更新](docs/usage.md#应用内更新) | 电脑或获授权的手机可发起更新。支持同版本修订、签名校验、空闲安装和失败回滚，更新时保留 Codex 会话。 |

<details>
<summary>查看会话管理界面</summary>

![会话管理中的对话进展、长期目标、暂停操作和下一轮模型与思考程度](docs/resume-queue.png)

</details>

<details>
<summary>查看手机上的账号池和对话</summary>

<p>
  <img src="docs/mobile-accounts.png" width="310" alt="手机账号池中的个人与 Team 工作区、剩余额度和恢复时间">
  <img src="docs/mobile-conversation.png" width="310" alt="手机查看会话进度、暂停任务、选择模型和思考程度、发送补充消息">
</p>

</details>

<details>
<summary>查看额度走势和最近活动</summary>

![当前账号的剩余额度走势、预计恢复时间和各工作区状态](docs/overview.png)

</details>

截图使用示例账号与会话。

## 快速开始

1. **安装并添加账号。** 先安装 Windows 版 Codex 桌面端，再运行 Switcher 安装包。首次打开按引导检测 Codex、准备登录组件、导入本机已登录的账号。在「账号池」添加其他账号。
2. **设置自动切号。** 在账号池的「自动化」中开启「自动切号」，并在设置中确认「切号后重启桌面端」已开启。重启会中断桌面端正在执行的回合。
3. **选择要恢复的会话。** 打开「会话管理 → 添加会话」。默认「只加入管理」不会发消息，也不会开启自动恢复。已有任务在跑时，点「加入自动恢复」即可登记本轮。需要立即续跑时选择「只跑一轮」或「持续到完成」。
4. **按需开启远程访问。** 在电脑上点「远程访问 → 开启远程访问」，手机扫码后在电脑上核对并允许。电脑和 Switcher 需保持运行，管理页可以关闭。

安装包无需另装 Python、Node 或 Git。托盘右键可设置开机自启，登录 Windows 后自动启动 Codex 并尝试恢复已登记的未完成任务。也可用 [Chrome / Edge 侧栏](extension/README.md) 查看额度和切换账号。

自动恢复需同时开启总开关和会话开关。续跑由 Codex 桌面端执行，会消耗当前账号额度。独立 CLI 终端中的任务需自行管理。详见[支持范围](docs/usage.md#支持范围)。

## 详细文档

| 文档 | 内容 |
|---|---|
| [使用指南](docs/usage.md) | 升级、账号与工作区、重置券、会话恢复、对话控制与远程配对 |
| [配置与数据](docs/reference.md) | 启动参数、设置优先级、环境变量、数据存储与安全 |
| [浏览器扩展](extension/README.md) | Chrome 和 Edge 安装引导、侧栏、徽章与更新 |
| [故障排查](docs/troubleshooting.md) | 服务、登录、额度、切换与续跑问题 |
| [API 参考](docs/api.md) | 本地 HTTP 接口、请求格式与确认要求 |
| [开发指南](docs/development.md) | [从源码启动](docs/development.md#本地运行)、远程组件与测试命令 |
| [打包与发布](docs/packaging.md) | Windows 安装包、[GitHub Actions](https://github.com/Kajiekazz/codex-switcher/actions/workflows/build-windows.yml) 与发布流程 |
| [更新日志](CHANGELOG.md) | [全部版本](https://github.com/Kajiekazz/codex-switcher/releases) 与变更记录 |

账号数据保存在本机，凭据使用 Windows 账户加密。远程链接和二维码仅限可信设备使用。

## 许可

MIT，见 [LICENSE](LICENSE)。
