# 开发指南

[返回首页](../README.md) · [使用指南](usage.md) · [配置与数据](reference.md) · [API](api.md) · [常见问题](troubleshooting.md)

## 本地运行

基础服务使用 Python 标准库，依赖 Windows DPAPI。登录和任务续跑需要可用的 Codex CLI；自动登录使用 Playwright，绑定二维码在本机通过 Pillow 与 ZXing 解析。完整构建和测试依赖见 `packaging/requirements-build.txt`。

安装版和 `switcher.pyw` 提供原生托盘与后台服务生命周期，启动后用默认浏览器打开管理页。打包、原生架构校验与 GitHub Actions 见[打包与发布](packaging.md)。

源码运行时，计划提问的原题提交需要安装 wsproto 和 h11，版本见打包依赖。程序只连接已经运行的本机 Codex 服务。缺少依赖或服务未开放连接时，网页保留草稿和原会话确认入口。

在仓库根目录运行：

```powershell
python service.py
```

`python service.py` 是前台调试入口，启动错误输出到原终端，按 `Ctrl+C` 停止。它默认关闭登录与自动切换，需要时在页面设置开启；已保存设置仍优先于环境变量。手动切换和续跑始终可用。

需要验证安装版的托盘、首次引导与服务生命周期时，使用源码启动器：

```powershell
pythonw switcher.pyw
```

启动器默认启用登录助手，使用 Playwright 驱动；退出使用托盘菜单或 `pythonw switcher.pyw --exit`。日志写入当前数据目录的 `logs/app.log`。前台服务和托盘启动器分别管理自身生命周期，切换方式前先退出已有实例。

自动切号、自动重启、自动用券等开关在设置中调整，见[配置参考](reference.md#启动参数)。「持续到完成」默认开启该会话的自动恢复，统一暂停开关位于设置。续跑先补建缺失目标，失败时仍投递「继续」并单独记录警告。控制台 HTML 在请求时读取，修改 `dashboard.html` 后刷新页面即可；修改服务端 Python 代码后重启服务。

## 远程访问

源码运行时，在根目录准备 Node.js 24、npm 和上面的 Python 构建依赖。只使用本地服务可以跳过。安装版随包提供远程组件。

```powershell
npm.cmd ci --prefix remote --ignore-scripts --no-audit --no-fund
node remote/build.mjs
node --test remote/server.test.mjs
python packaging/check_remote.py
```

`remote_access.py` 管理启停、恢复和重试，`remote_state.py` 保存永久连接配置，`remote_gate.py` 负责设备确认和请求授权。通过确认后，请求交给原有的 `api.py` 和 `dashboard.html`。添加接口时同步检查其权限和敏感字段。

浏览器联测需要已安装 Chrome。脚本拦截网络请求，使用临时目录、示例账号和本机回环服务验证二维码、授权、数据同步、应用与浏览器重启、撤销及断开，不会开通真实公网链接。

## 测试

运行全部单元测试：

```powershell
python -m pip install -r packaging/requirements-build.txt
python -m unittest discover -s tests
```

前端行为回归使用 Node.js 内置测试工具，不需要安装 npm 依赖：

```powershell
$testFiles = @(Get-ChildItem tests -Filter 'test_*.js' | ForEach-Object FullName)
node --test @testFiles
```

按修改范围运行相关文件，例如重置券或续跑投递逻辑：

```powershell
python -m unittest discover -s tests -p "test_quota_reset.py" -v
python -m unittest discover -s tests -p "test_resume_queue.py" -v
```

现有切换和 API 测试使用临时路径、伪凭据及测试替身验证文件操作和上游交互。新增涉及账号、登录或续跑的测试时，沿用隔离目录和凭据路径的方式，不依赖个人账号。单元测试不等同于真实账号授权或切换验证。

网页交互回归使用隔离浏览器、模拟会话与回环服务。先准备 Playwright 可用的浏览器及 `remote` 的 npm 依赖。

```powershell
python packaging/check_tasks.py
python packaging/check_task_media.py
python packaging/check_remote.py
python packaging/check_update_ui.py
```

`check_task_media.py` 覆盖提问、图片、切换会话和回合变化。`check_update_ui.py` 模拟安装请求丢失响应、重新连接、设备权限和升级结果。安装器联测见[发布清单与校验](packaging.md#发布清单与校验)。

## 更新文档截图

在仓库根目录运行以下命令，使用示例数据生成桌面管理页、手机账号池与对话、浏览器侧栏截图。

```powershell
python packaging/capture_docs.py
```

默认更新 `docs/dashboard.png`、`docs/overview.png`、`docs/resume-queue.png`、`docs/mobile-accounts.png`、`docs/mobile-conversation.png`、`docs/extension-setup.png` 和 `docs/sidepanel.png`。脚本同时检查页面跳转、详情展开、切换确认和窄屏布局。预览可追加 `--output work/docs-preview`。需要 Python Playwright 和已安装的 Chromium（项目登录组件下载的浏览器或系统 Chrome），脚本不会下载浏览器。

截图使用当前 HTML / JavaScript、固定时间和示例账号数据。脚本拦截全部网络请求，以预设响应替代 API，并拒绝写请求和未知请求；无需启动本地服务，不连接真实账号池或执行切换、续跑。

## 目录与模块

| 文件或目录 | 职责 |
|---|---|
| `service.py` | 服务入口 |
| `switcher.pyw` / `codex_switcher/application.py` / `codex_switcher/windows_ui.py` | 原生启动器、单实例、后台服务与托盘 |
| `codex_switcher/onboarding.py` / `codex_switcher/startup.py` / `codex_switcher/components.py` | 首次引导、当前用户自启、组件下载与下载源测速 |
| `codex_switcher/startup_recovery.py` | 开机启动 Codex 并恢复选定任务 |
| `codex_switcher/totp_setup.py` | 绑定码解析、参数和账号校验、官方启用状态确认 |
| `packaging/` / `.github/workflows/` | 安装包构建、架构校验和自动发布 |
| `codex_switcher/api.py` | HTTP 路由与服务组装 |
| `codex_switcher/dashboard.html` | Web 控制台、样式与交互 |
| `codex_switcher/accounts.py` | 导入解析、邮箱脱敏、TOTP、元数据规范化 |
| `codex_switcher/auth_state.py` | 凭据公共身份信息解析 |
| `codex_switcher/identity.py` / `codex_switcher/model_access.py` | 个人与工作区身份隔离、模型权限检查 |
| `codex_switcher/config.py` | 路径、开关、默认值与配置优先级 |
| `codex_switcher/settings.py` / `ui_prefs.py` | 设置校验与持久化、共享主题 |
| `codex_switcher/dpapi.py` / `store.py` | DPAPI、SQLite 账号池、加密快照和额度采样 |
| `codex_switcher/switcher.py` | 凭据备份、原子替换、校验、回滚及切换后回调 |
| `codex_switcher/quota.py` / `trend.py` | 额度与重置券交互、缓存、消耗预测 |
| `codex_switcher/auto_switch.py` | 候选选择、冷却、限频、熔断与自动用券 |
| `codex_switcher/login.py` / `sms.py` | 登录驱动、登录队列、接码平台与号码生命周期 |
| `codex_switcher/appserver.py` | Codex app-server 进程与协议 |
| `codex_switcher/goals.py` / `goal_resume.py` | 会话与目标读取、续跑投递、历史与暂停 |
| `codex_switcher/resume_queue.py` | 按会话合并的续跑看板、目标后续回合状态 |
| `codex_switcher/desktop.py` | 桌面客户端检测与重启 |
| `codex_switcher/extension_install.py` | 扩展检测与路径复制 |
| `extension/` | Manifest V3 扩展、侧边栏、后台徽章及图标 |
| `legacy/` | 已归档的 Tampermonkey 面板 |
| `tests/` | Python 单元测试与 Node.js 前端回归测试 |

修改扩展后在 `chrome://extensions` 重新加载，详见[扩展说明](../extension/README.md)。调整路由时同步更新 [API 参考](api.md)；调整配置时核对 `config.py`、`settings.SPEC` 和[配置参考](reference.md)的默认值与生效方式。

## 本地数据

凭据库、日志、登录截图和浏览器数据不属于源代码。`.gitignore` 排除了 `data/`、`work/`、`shots/`、日志、SQLite、JSONL 等文件；提交前仍需检查暂存内容，尤其是自行生成的 JSON、截图和导出文件。存储格式及 DPAPI 边界见[数据目录说明](reference.md#数据目录与安全边界)。
