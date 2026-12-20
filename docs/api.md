# API 参考

[返回首页](../README.md) · [使用指南](usage.md) · [配置与数据](reference.md) · [开发](development.md) · [常见问题](troubleshooting.md)

## 请求约定

默认地址为 `http://127.0.0.1:8787`。请求体使用 JSON 对象，默认最大 1 MiB。任务消息最大 6 MiB，更新请求最大 2 KiB。普通 API 响应为 JSON，`GET /api/theme/events` 返回 SSE。服务允许 `GET`、`POST`、`OPTIONS` 跨域请求，未配置独立 API 身份认证，使用范围见[安全边界](reference.md#数据目录与安全边界)。

需要确认的接口必须传入 JSON 布尔值 `"confirm":true`，字符串 `"true"` 不等价。各 POST 的确认要求见下表。除 HTTP 状态外，还应检查 `ok`、嵌套结果和 `error`，部分上游失败仍以 HTTP 200 返回。

```powershell
Invoke-RestMethod 'http://127.0.0.1:8787/api/health'
Invoke-RestMethod 'http://127.0.0.1:8787/api/quota?force=1'
```

## 远程访问

以下接口仅供本机管理页使用。请求须带 `X-Switcher-Remote: dashboard`。写入还需同源 `Origin`、JSON 请求体和 `confirm=true`。控制接口不允许跨域，也不通过远程连接开放。

| 路径 | 方法 | 作用 |
|---|---|---|
| `/api/remote/status` | GET | 状态、到期时间和待确认设备数量，不含邀请链接 |
| `/api/remote/details` | GET | 远程访问窗口使用的完整链接、二维码和设备列表 |
| `/api/remote/start` | POST | 开启连接。`minutes` 默认整数 `0`，表示永久。临时访问可选 10、60、480、1440 |
| `/api/remote/stop` | POST | 断开连接、清除保存的链接并撤销所有设备授权 |
| `/api/remote/approve` | POST | 允许 `device_id` 对应的待确认设备 |
| `/api/remote/revoke` | POST | 拒绝待确认请求或撤销已授权设备，传 `device_id` |
| `/api/remote/update-permission` | POST | 仅本机为永久配对设备调整更新权限（默认允许），传 `device_id` 和布尔值 `allow` |

永久连接返回 `minutes: 0`、`expires: null`。成功保存后返回 `persistent: true`，重启时自动尝试恢复。临时连接的 `expires` 是到期时间的 Unix 毫秒时间戳。首次开启和每台新设备的授权仍需本机确认。

状态 `retrying` 表示原链接将自动重连。`address_changed` 表示隧道地址不匹配，`storage_error` 表示无法读取或保存配置，这两种状态均不会开放访问。`reset_failed` 表示当前连接已断开但持久记录尚未删除，应重试清除。

已授权设备复用原管理页和业务接口，继续执行各接口的确认检查。[使用指南](usage.md#远程访问)列出了仅限本机的操作。

## 应用内更新

仅供管理页使用，要求同源和 `X-Switcher-Update: dashboard`。POST 使用 JSON 并传 `confirm:true`。安装版以外的环境显示版本信息和发布页链接。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/updates/status` | 返回当前构建 `installed`、目标 `target`、阶段 `phase`、`job`、下载进度、最近记录和当前设备权限 |
| POST | `/api/updates/check` | 后台检查正式发布，已配对的设备可用 |
| POST | `/api/updates/settings` | 本机传 `values`。可选布尔字段为 `check`、`download`、`idle_install` |
| POST | `/api/updates/download`、`/api/updates/skip`、`/api/updates/later`、`/api/updates/remind` | 本机传 `target`，取状态中的 `target.id`，分别只下载、跳过、延后一天、恢复提醒 |
| POST | `/api/updates/install` | 传 `target`，由电脑执行下载、校验和安装。仅限本机和获更新授权的永久配对设备 |
| POST | `/api/updates/cancel` | 传 `job`，取状态中的 `job.job`。交接前由本机或发起设备取消 |
| POST | `/api/updates/activity` | 本机管理页通过 `tab`、`dirty`、`draft` 报告操作和草稿状态，不上传输入内容 |

断线后只读状态和历史，按任务编号核对结果。不要重放安装请求。客户端不能指定包地址、目标目录、命令或参数。

## 状态与配置

| 方法 | 路径 | 参数或请求体示例 | 返回内容 / 条件 |
|---|---|---|---|
| GET | `/api/health` | — | 版本、功能开关、监控状态、额度地址 |
| GET | `/api/health?quick=1` | — | 只检查进程和 HTTP 服务，返回 `service`、`service_pid`、版本、桌面启动器标记和手动重启状态 `desktop_restarting` |
| GET | `/api/status` | — | 当前凭据状态、账号池统计、自动切换状态 |
| GET | `/api/config` | — | 路径、端口、功能开关、CLI 路径 |
| GET | `/api/settings` | — | 设置分组、字段、值、来源、掩码密钥、重启标记 |
| POST | `/api/settings` | `{"confirm":true,"values":{"enable_login":true},"clear":["login_driver"]}` | 需确认；返回 `changed`、`cleared`、`restart_required` |
| POST | `/api/switching/toggle` | `{"key":"enable_auto_switch","value":true,"confirm":true}` | 需确认；仅设置自动切换，手动切换没有总开关 |
| GET | `/api/theme` | — | 当前主题、更新时间、支持主题 |
| POST | `/api/theme` | `{"theme":"dark"}` | 无需确认；支持 `light`、`dark`、`auto` |
| GET | `/api/theme/events` | — | SSE；先发送当前主题，后续推送更新 |

`clear` 删除持久设置，使其回退到环境变量或默认值。直接调用设置 API 时，保留原密钥应省略对应字段，空字符串并不表示“不修改”。

## 首次引导与安装版

| 方法 | 路径 | 参数或请求体示例 | 返回内容 / 条件 |
|---|---|---|---|
| GET | `/api/setup/status` | — | 引导步骤、组件模式、本地账号公开信息与指纹、账号授权数；只检测，不导入或下载 |
| POST | `/api/setup/progress` | `{"confirm":true,"step":2,"browser_mode":"manual","local_selected":true}` | 保存步骤（0–3）及选择；组件模式为 `auto`、`manual`、`local` |
| POST | `/api/setup/codex` | `{"confirm":true}` | 打开本机文件选择器；可传 `path` 指定有效 `codex.exe`，取消不清除旧路径 |
| POST | `/api/setup/browser` | `{"confirm":true,"source_id":"auto"}` | 测速后下载/重试专用浏览器，复用进行中任务与已安装版本；也可选择状态接口返回的下载源 ID，未知 ID 返回 400 |
| POST | `/api/setup/import` | `{"confirm":true,"import_local":true,"local_fingerprint":"检测返回的指纹"}` | 可附带 `text`；导入本地账号或文本并返回 `setup` 与登录任务。本地账号变化时拒绝；自动模式要求先准备组件 |
| POST | `/api/setup/finish` | `{"confirm":true,"action":"later"}` | `complete` 要求已检测到 Codex 且至少一个账号完成授权；`later` 保存稍后设置 |
| GET | `/api/app/startup` | — | 当前用户 Windows 自启注册状态；`recovery` 为本次开机恢复状态，普通启动为 `null` |
| POST | `/api/app/startup` | `{"confirm":true,"enabled":true}` | 立即更新当前用户自启项；`enabled` 必须为布尔值，默认关闭 |

新写接口只接受本机页面 Origin 或没有 Origin 的本机客户端。维护命令 `--exit` 使用 `/api/app/exit` 请求当前安装版自身退出，除 `confirm=true` 外还需匹配当前实例的私有令牌；普通网页不能直接调用。安装器直接通知正在运行的原生托盘退出，无需执行可能已损坏的旧文件。健康检查含 `desktop_launcher` 与 `service_pid`，用于识别原生启动器和已有服务。

## 账号与凭据快照

| 方法 | 路径 | 参数或请求体示例 | 返回内容 / 条件 |
|---|---|---|---|
| GET | `/api/accounts` | — | 账号公开信息、`profiles[]`、`profile_count`、登录状态、并发数和垃圾箱条目数 `trash_count` |
| GET | `/api/snapshots` | — | 当前登录信息、账号池内的授权列表和切换状态 |
| POST | `/api/accounts/import` | `{"text":"account@example.com\|your-password"}` | 无需确认；批量新增或更新，返回逐行错误与排队结果 |
| POST | `/api/accounts/add` | `{"email":"account@example.com","password":"your-password","priority":100}` | 无需确认；可附带 `totp`、`tags`、`note`、`disabled` |
| POST | `/api/accounts/update` | `{"email":"account@example.com","note":"备用账号","disabled":false}` | 无需确认；更新已有账号的凭据或元数据 |
| POST | `/api/accounts/delete` | `{"email":"account@example.com","confirm":true}` | 将账号、所有工作区授权和采样移入垃圾箱，保留当前 `auth.json` |
| GET | `/api/accounts/trash` | — | 本机垃圾箱列表，含 `trash_id`、类型、邮箱、工作区数量和移入时间 |
| POST | `/api/accounts/trash/restore` | `{"trash_id":"…","confirm":true}` | 恢复指定条目，冲突时返回 409，保留两份记录 |
| POST | `/api/accounts/trash/purge` | `{"trash_id":"…","confirm":true}` | 彻底删除指定条目，保留当前登录和切号备份 |
| POST | `/api/profiles/update` | `{"confirm":true,"profile_id":"profile_…","priority":150,"disabled":false}` | 需确认；更新工作区优先级、停用状态，可附带 `workspace_name` |
| POST | `/api/profiles/delete` | `{"confirm":true,"profile_id":"profile_…"}` | 将该工作区授权和采样移入垃圾箱，保留其他工作区和账号资料 |
| POST | `/api/accounts/reorder` | `{"emails":["first@example.com","second@example.com"]}` | 无需确认；依次赋值 `priority` 为 100、99…，最低 1 |

移除成功后会返回 `deleted.trash_id`。垃圾箱的 `kind` 可取 `account`、`profile` 和 `legacy`，分别表示完整账号、单个工作区和旧版遗留授权。垃圾箱接口仅接受本机访问，浏览器请求须同源。恢复和彻底删除均需 JSON 请求体，记录已处理时返回 404。正在切号或登录时，移除相关记录会返回 409。

账号查询不返回密码或 TOTP 密钥。`add` 中密码可省略，默认为空；启用自动登录时会尝试排队登录，未保存密码则转为手动授权。`update` 中空密码和空 `totp` 保留原凭据，删除 TOTP 使用 `"clear_totp":true`；空 `tags`、`note` 可清空对应元数据。`totp` 接受 base32 或 `otpauth://`，备注最多保留 200 字。

账号池的「查看凭证」通过 `POST /api/accounts/credentials` 按邮箱读取单个账号的密码、TOTP 密钥和当前 2FA 验证码。`verification` 提供验证码和到期时间（Unix 秒）；`code_only:true` 只刷新验证码，不返回密码和密钥。仅接受本机回环连接和与请求地址一致的浏览器 Origin，响应禁止缓存和跨域读取。

重复文本导入保留未提供的密码、TOTP 和元数据；本地导入保留已有资料及邮箱大小写，不覆盖当前 `auth.json`。本地账号检测仅支持可识别身份的 ChatGPT 文件凭据，API key、损坏文件和不能刷新的过期凭据不会作为可导入账号。

`profiles[]` 和 `/api/snapshots` 的每条工作区记录包含 `profile_id`、`email`、`user_id`、`workspace_id`（兼容字段 `account_id`）、`workspace_name`、`plan`、`priority`、`disabled` 和快照时间。`profile_id` 是 Switcher 内部身份标识，`workspace_id` 是官方授权返回的工作区 ID，两者不能互换；字段缺失时可能为 `null`。查询不返回授权令牌。

邮箱资料按账号共用，快照和采样按用户＋工作区隔离。旧库首次迁移前在同目录自动保存 `accounts.sqlite3.pre-workspaces.bak`，迁移不改写当前 Codex 凭据。工作区授权与可用权限取决于企业策略。

`reorder` 要求邮箱列表非空、无重复且均已存在。同套餐且窗口相同的账号优先比较剩余额度；跨套餐或窗口不同按优先级和快照时间选择。

## 登录

| 方法 | 路径 | 参数或请求体示例 | 返回内容 / 条件 |
|---|---|---|---|
| GET | `/api/login/status` | — | 登录开关、驱动、并发数、会话公开信息 |
| GET | `/api/login/session/<id>` | `<id>` 为返回的会话 ID | 单个登录会话，不存在时 404 |
| POST | `/api/accounts/login` | `{"email":"account@example.com"}` | 本次可选 `system_browser:true`，在系统浏览器完成官方授权。未指定时沿用默认登录方式 |
| POST | `/api/login/start` | `{"email":"account@example.com"}` | 无需确认；直接创建或复用登录会话 |
| POST | `/api/login/cancel` | `{"session_id":"session-id"}` | 无需确认；取消会话，不存在时 404 |
| POST | `/api/login/manual` | `{"confirm":true,"session_id":"session-id"}` | 请求正在运行的自动化任务交由用户接管；任务已结束返回 409 |
| POST | `/api/login/code` | `{"confirm":true,"session_id":"session-id","challenge_id":"current-step-id","email":"account@example.com","code":"123456"}` | 提交当前邮箱／验证器验证码；格式错误 400，账号或步骤失效、重复提交、任务结束 409；限制本地来源 |
| POST | `/api/accounts/totp/setup` | `{"confirm":true,"email":"account@example.com"}` | 在同一账号队列中配置 TOTP，复用登录进度接口；不创建设备码 CLI，不覆盖已有密钥或重新绑定已启用验证器 |
| POST | `/api/accounts/totp/import` | `{"confirm":true,"email":"account@example.com","totp":"绑定密钥或 otpauth 链接"}` | 手动导入密钥；也可使用 `image` 提供绑定二维码的 base64 / data URL。只返回公开账号信息，不声称官方已启用 MFA |

导入响应的 `login_tasks[]` 返回与手动登录相同的任务信息；`session.id` 在排队阶段就存在。重复请求同一身份会复用排队或登录中的任务，查看 `/api/login/session/<id>` 不会启动登录。公开历史记录包括 `source`、`phase`、`attempt` 和 `attempt_errors`；设备码生成失败也会落盘。新导入账号首次认证串行执行，已有凭据的普通账号按并发设置调度；Team 浏览器 OAuth 授权排队使用本机回调端口。

设备授权退出时，`error` 区分 `device_network_error`、`device_request_expired`、`device_request_rejected`、`device_approval_declined` 和 `device_rate_limited`。原因不明时保留 `cli_failed`。短信验证转为手动处理时，`attempt_errors` 会保留对应步骤和错误类型。会话响应不再返回 CLI 输出尾部 `log_tail`。

`/api/accounts/login` 和 `/api/login/start` 接受以下可选字段，触发登录的 `accounts/add`、`accounts/update`、`accounts/import` 和 `setup/import` 同样支持传入：

| 字段 | 含义 |
|---|---|
| `identity_type` | `personal`（默认）保留设备码登录；`team` 使用浏览器 OAuth 授权和本机回调 |
| `profile_id` | 重新授权已有工作区；服务从记录确定身份及工作区，回调结果必须匹配 |
| `workspace_id` | 指定目标官方工作区；与 `profile_id` 同时提供时必须一致，不传则在授权过程中选择 |

公开会话返回 `identity_type`、`login_method`（`device` / `browser`）、`profile_id`、`workspace_id`；新工作区在授权保存后才获得 `profile_id`。自动化会选择与目标 ID 匹配的工作区；未指定目标且只有一个可明确识别的 Team 选项时自动选择，存在歧义则等待用户处理。成功后校验授权身份，工作区不匹配或选择 Team 却返回个人授权会失败并保留原快照。

开始登录需要启用登录助手、账号存在并能找到 Codex CLI；自动填写要求已保存密码，无密码时自动转为手动授权，可在浏览器完成 SSO。登录助手未启用时返回 `423 login_disabled`。登录在隔离目录生成凭据，成功后保存加密快照，不自动切换当前账号。

公开任务的 `purpose` 区分 `login` 和 `totp_setup`，`status:"waiting_for_input"` 与 `needs_input:true` 表示仍在等待手动处理；该账号保持占用，但释放自动登录调度名额。窗口总数不超过登录并发数加 4。TOTP 只支持 SHA-1 / 6 位 / 30 秒；二维码须匹配目标账号。提交绑定码前将候选密钥加密暂存，只有确认官方已启用才作为已配置密钥使用；中断时不丢弃待确认密钥。任务历史和响应均不包含密钥或绑定二维码。

可代填的验证码步骤通过 `session.challenge` 返回 `id`、`kind`（`email` 或 `authenticator`）、`length`、`submitting`、`error`；页面变化或重试时会更换 ID。`/api/login/code` 返回 `accepted:true` 仅表示收到输入，验证及授权仍在进行。验证码只在内存中短暂传递，状态响应、任务历史及日志不包含输入值。

## 额度与自动切换

`/api/quota` 与 `/api/accounts/quotas` 可传 `background=1` 立即读取缓存，并在后台合并同身份的刷新请求。额度中的 `pending` / `refreshing` 表示正在等待新数据，`stale` 和 `cache_age_seconds` 描述缓存状态，`fetched_at` 是实际探测时间；尚无结果时为 `quota_pending`。刷新失败可保留上次成功值并附带 `refresh_error`，仅供界面展示；未传 `background=1` 的调用仍等待有效缓存或新的探测结果，失败不会被旧成功值掩盖。`force=1&background=1` 只在首次刷新操作传入，后续轮询不重复强制刷新。

当前额度响应的顶层 `pending` 为布尔值；账号池的顶层 `pending` 为等待更新的工作区 ID 数组。额度条目的 `pending` 包含等待刷新名额的情况，`refreshing` 表示已安排刷新请求。

失败条目的 `retry_after_seconds` 表示距下次后台自动重试的秒数。授权错误退避 300 秒，其他错误按 30 / 60 / 120 / 240 / 300 秒延长；若自定义缓存时间更长，则沿用较长时间。`force=1` 可立即重试，同步决策不受显示退避影响。凭据变化、缓存失效和成功查询会清除退避状态。

额度对象的 `allowed`、`limit_reached` 支持 `null` 表示未知；`availability` 为 `available`、`exhausted` 或 `unknown`。`window_states` 分别描述两个窗口是否 `known`、`not_applicable` 或 `unknown`。未知状态不触发切换或额度恢复续跑；自动选择只接受接口明确允许的候选。模型目录预检及执行反馈见[使用指南](usage.md#查看额度)。

| 方法 | 路径 | 参数或请求体示例 | 返回内容 / 条件 |
|---|---|---|---|
| GET | `/api/quota` | `?profile_id=profile_…&force=1` | 默认查当前身份；`force=1` 跳过缓存，唯一邮箱仍可用 `email` 指定 |
| GET | `/api/accounts/quotas` | 可选 `?force=1` / `?background=1` | `quotas` 按 `profile_id` 返回；唯一邮箱附带兼容键，默认缓存 15 秒，无快照账号列入 `skipped` |
| GET | `/api/quota/history` | `?profile_id=profile_…&hours=6` | 按工作区身份读取采样；默认当前身份，兼容唯一 `email`，小时数默认 24，限制 1–168 |
| GET | `/api/auto-switch/status` | — | 策略、最近结果、冷却、熔断、频率计数、`auto_reset.gate` |
| POST | `/api/quota/reset` | `{"confirm":true,"profile_id":"profile_…"}` | 需确认；手动提交用券，由上游判断实际结果 |
| POST | `/api/switch` | `{"profile_id":"profile_…","confirm":true,"restart_desktop":true}` | 始终可用，需确认；目标需有可解析且身份匹配的快照 |

额度、切换及用券接口优先读取 `profile_id`；旧客户端使用 `email` 时，仅在其对应唯一工作区时解析。多工作区邮箱返回 `workspace_required`，不会猜选目标：切换和历史接口为 HTTP 409，额度错误位于 `quota.error`，用券错误位于 `result.error`。调用方仍应检查各层 `ok`。

个人与 Team 身份共用自动切换候选池，各工作区独立检查额度、冷却和模型权限。Team 或跨套餐权限未确认时返回/记录 `model_access_unknown` 原因，不按套餐名称推断可用。

`/api/quota/reset` 可选 `profile_id`、唯一 `email`、`credit_id`；不传时使用当前账号并选择最早到期的可用券。成功后尝试刷新额度，响应含 `result`、`quota` 和独立的 `auto_resume` 结果。当前账号额度可用时尝试恢复已标记的额度中断会话；其他账号返回 `not_current_account`。恢复失败不改变已完成的用券结果。手动消费不要求启用自动用券，也不应用其自动策略阈值。

失败时，响应顶层 `error` 和 `message` 可直接用于展示。`result.phase` 区分授权、查券和提交兑换。返回 `consume_unconfirmed` 时，先刷新券数和额度确认实际结果，再决定是否重试。

上游查询路径默认 `/backend-api/wham/rate-limit-reset-credits`，消费路径追加 `/consume`。消费使用 `credit_id` 和程序生成的幂等 UUID `redeem_request_id`；本地接口不接受自定义幂等 ID。上游错误可能包括 `nothing_to_reset`、`no_credit`、`already_redeemed`。

`/api/switch` 的结果同时返回 `previous_profile_id` 和 `target_profile_id`；省略 `restart_desktop` 时使用服务配置，明确布尔值可覆盖本次行为。凭据切换成功但重启失败时，响应仍可能成功，应检查 `switch.desktop_restart`。`switch.auto_resume` 返回切号后的续跑结果：`job` 表示已提交任务，`skipped` 说明未启动原因，`ok:false` 表示续跑失败；这些结果不改变已完成的账号切换。

重启结果包含 `restart_confirmed`，旧进程未退出时返回 `restart_not_confirmed`，自动续跑返回 `desktop_restart_failed`。自动切换的 `execution_limit_reached` 触发原因表示真实回合报告额度不足，但通用额度接口仍显示可用。`quota_recovery` 暴露恢复的等待状态、次数和下次重试时间。

## 目标与续跑

| 方法 | 路径 | 参数或请求体示例 | 返回内容 / 条件 |
|---|---|---|---|
| GET | `/api/goals` | 可选 `?subagents=1&inspect=id1&inspect=id2` | 目标、会话、执行状态与续跑记录。`inspect` 可指定最多 30 个已加载的会话，供选择器核对当前回合 |
| POST | `/api/goals/resume` | `{"thread_ids":["thread-id"],"dry_run":true}` | 默认预览，无需确认；无需额外启用续跑功能 |
| POST | `/api/goals/register` | `{"confirm":true,"thread_id":"thread-id","turn_id":"turn-id"}` | 登记正在执行的回合，返回 `thread_ids` 和 `mode`。不修改目标或排队 |
| POST | `/api/goals/auto-resume` | `{"thread_id":"thread-id","enabled":true}` | 只修改会话的自动恢复偏好。`enabled` 必须为布尔值。保留管理记录、模式、暂停状态和当前回合 |
| POST | `/api/goals/cancel-queued` | `{"confirm":true,"thread_ids":["thread-id"]}` | 撤回 Switcher 创建的待执行消息，返回逐会话结果；不会停止正在执行的回合 |
| POST | `/api/goals/pause` | `{"confirm":true,"thread_ids":["thread-id"],"expected_turns":{"thread-id":"turn-id"}}` | 允许本轮结束，暂停后续恢复和长期目标，撤回续跑消息。可选 `expected_turns` 用于核对运行中的回合，空闲传 `null` |
| POST | `/api/goals/interrupt` | `{"confirm":true,"thread_ids":["thread-id"],"expected_turns":{"thread-id":"turn-id"}}` | 立即停止指定回合，保留暂停的任务 |
| POST | `/api/goals/remove` | `{"confirm":true,"thread_ids":["thread-id"],"expected_turns":{"thread-id":null}}` | 停止并移除任务。运行中需传对应回合 ID，空闲时传 `null`，保留 Codex 原会话 |
| POST | `/api/goals/cancel` | `{"confirm":true,"thread_ids":["thread-id"]}` | 需确认；停止指定线程的投递，省略或传空数组时取消当前续跑任务；已排进队列的消息不会撤回 |
| POST | `/api/goals/create` | `{"thread_ids":["thread-id"],"objective":"完成当前任务","status":"paused","confirm":true}` | 需确认；通过 app-server 创建目标，已有目标会跳过 |

`/api/goals/cancel-queued` 的逐会话 `state` 为 `cancelled`、`cancelling`、`already_removed`、`no_owned_message` 或 `failed`。`already_removed` 不证明执行，也不表示停止；`owned_queue:true` 仅授予撤回该条 Switcher 消息的能力。

实际投递需同时设置 `dry_run:false`、`confirm:true`；一次最多选择 10 个会话，同一时间只处理一批投递，各会话的实际回合允许并行执行：

```json
{
  "thread_ids": ["thread-id"],
  "dry_run": false,
  "confirm": true,
  "continue_once": false,
  "restart_desktop": false
}
```

页面默认选择单次：`continue_once:true` 先暂停已有激活／额度受限目标，或补建为暂停，再发送一条消息；当前一轮结束后不自动推进。持续模式显式使用 `continue_once:false`：补建或恢复激活目标，由目标跨回合推进。已有目标描述保留，已完成、受阻和预算受限目标不重新激活。为兼容旧客户端，API 省略该参数仍按持续模式处理，新客户端应显式发送。结果逐会话返回 `continue_once`；自动恢复沿用会话保存的模式，批量任务可包含不同模式。自动目标只要求完成本会话已授权、尚未完成的任务，不扩展范围。

手动请求会跳过已确认正在运行的会话，`job.skipped_running` 返回被跳过的 ID；全部正在运行时返回 `job.noop:true` 和 `state:"already_running"`，不新建投递历史或改写续跑模式。此结果是正常状态，不是会话失败。

补建失败仍尝试调用 `thread/queue/add` 发送「继续」，`goal_creation_error` 独立记录警告，不将正常入队误报为失败；单次模式若无法确认已暂停目标自动推进，则不投递。`goal_created:true` 表示本次已确认补建成功。补建成功但入队失败时，新目标暂停保留，重试时复用。真实执行仍由已运行的 Codex 桌面端负责，`active` 或目标创建成功均不作为回合执行证据。

`restart_desktop:true` 在请求校验通过且任务预留后，由工作线程重启桌面端；重启失败时任务失败，不投递队列消息。`takeover_desktop` 为旧参数，仍接受布尔值但已无效果（不会再关闭或接管桌面端），传入时任务日志会记录一条说明。预览不会重启桌面端，也不会写队列。这些选项均须使用 JSON 布尔值。

逐目标结果里，`ok:true` 表示消息已进入队列；兼容字段 `delivered:true` 仅表示观察到队列行消失（属于投递状态，不作为执行结果），`pending:true` 表示仍留在队列中（任务整体仍算 `done`）。执行、编辑和删除都可能导致出队，不能据此确认回合开始。`owned_queue` 表示该条消息由 Switcher 创建，`queued_id` 是队列行 ID，`delivered_at` 是观察到出队的时间。`start_timeout_seconds` 是任务内观察等待的秒数。`wake.ok:true` 仅表示已发出后台唤醒请求，不是桌面端接收或执行确认。

`last_resume[thread_id].execution` 与任务逐会话结果中的 `execution` 是本次续跑的回合回执，独立于 `ok` / `delivered`。状态为 `queued`、`confirming`、`running`、`started`（确认开始但写锁未确认）、`completed`、`failed`、`interrupted`、`unconfirmed` 或 `cancelled`。匹配后提供 `turn_id`、`message_id`、`started_at`、`completed_at` 与可选 `error_code`。

回执使用投递前文件位置、投递时间、新队列回合和初始消息摘要关联；出现多个候选时保留未确认，手动回合、旧回合和其他内容不会冒充本次执行。后台观察独立于投递任务存活，出队后继续跟踪到回合结束，重启后恢复。`execution_watch.active` 让页面在队列清空后仍更新结果。出队超过 90 秒仍缺少匹配证据时转为 `unconfirmed`，不会重新投递；迟到的有效证据仍可更新结果。

任务结束后，若 `pending` 仍为真，队列看护会继续只读检查 `~/.codex/queue_1.sqlite`，按 15/30/60/120/300/600 秒退避重发唤醒；行消失时把 `pending` 改成 `false`、`delivered` 改成 `true` 并写回历史。`/api/goals` 的 `queue_watch` 返回 `{enabled, pending, entries[]}`，每条 entry 含 `thread_id`、`queued_id`、`attempts`、`last_wake_at`、`next_wake_at`、`expires_at`、`pending` / `delivered`、`error`；`last_resume[thread_id]` 同时带上 `queued_id`、`pending`、`delivered`、`delivered_at`、`queue_expired`、`queue_abandoned`、`wake` 与 `watch`。超过 TTL 仍未取走时标记 `error:"queue_ttl_expired"`、`queue_expired:true`，不再重试。

会话被归档时，`threads.archived` 为真，归档会话不会执行任何消息，因此投递会直接跳过：结果带 `queue_abandoned:true`、`pending:false`、`delivered:false`（页面显示「未续跑 · 会话已归档」）。看护也会对已归档会话的滞留行停止唤醒并标 `error:"thread_archived"`。这既不是投递成功也不是已续跑，看护不会删除该队列行；用户可显式撤回由 Switcher 创建的消息。`state_5.sqlite` 读不到或没有 `archived` 列时按「无法判断」处理，行为与普通会话一致。

任务状态为 `running`、`done`、`partial`、`failed`、`cancelled`；`done` 表示本次操作成功执行，目标最终状态仍需查看 `status_after`。部分目标失败返回 `partial`，全部失败返回 `failed`。取消结果以 `cancelled:true` 和 `error:"cancelled"` 保存在逐目标记录中；用户跳过队列项使用 `skipped_by_user:true`。

`pending_resume` 单独保留 Switcher 的待执行消息，因此预览或后续失败不会丢失撤回能力。`execution[thread_id]` 返回会话的回合证据，与投递结果分开判断；`capacity_limited:true` 表示当前回合有模型容量不足证据，和 `usage_limited` 分开。`capacity_recovery` 返回后台观察器的 `running`、逐会话 `entries` 和 `error`；每条记录包含失败回合 `failure`、尝试数 `attempts`、下次允许重试的 Unix 时间 `after`、状态 `state` 及已提交时的 `job_id`。此类请求使用 `started_via:"capacity_recovery"`，来源标为「模型繁忙重试」。

会话列表的 `sessions.total` 为过滤后符合条件的去重会话数，`shown` 为实际加载数，`raw_total` 包含隐藏内部会话，`truncated` 表示普通会话超过加载上限。置顶和已有目标的会话不占普通会话的加载限额。数据库读取失败通过 `error` / `sessions_error` 返回，不能据此认定会话已被删除。

自动恢复逐会话开启；设置中的总开关默认开启，已保存的关闭选择保留。切号前保存回合证据，仅恢复明确额度受限、模型容量不足或被本次重启打断的会话；主动暂停、完成和空闲会话跳过。切号期间已结束或已自行恢复的回合也会跳过。创建目标一次最多 50 个，`status` 为 `paused`（默认）或 `active`；省略目标描述时使用「直到完成任务」，描述最多 400 字。创建目标不会启动回合，部分失败返回 HTTP 207，详见 `created`、`skipped`、`errors`。

登记时核对当前回合，已变化时返回 HTTP 409。目标活跃时使用持续模式，其他情况使用单次模式。登记跟随会话，单次模式只补中断的一轮。切号快照和实际投递会再次核对回合。`resume_queue.switch_preview` 返回每个会话的预计恢复决定。`switch_history` 列出切换决定，`control_history` 保留重新续跑或重试前的暂停错误，两者共用最近 300 条记录。

任务详情与操作要求本机同源管理页或已授权的远程设备，并携带 X-Switcher-Task 请求头，值为 dashboard。POST 请求使用 JSON，须传 confirm=true 和 thread_id。

计划模式等待用户输入时，`execution[thread_id].waiting_for_input` 为 `true`，回合保持 `running`。详情里的计划提问消息和 `pending_questions` 对应条目带有 `reply_via: "desktop"`。选项说明 `descriptions` 与 `options` 按下标对应。当本机 Codex 服务已加载会话且能核对原题时，当前题组另有 `answer_token`。它只标识这一次提问，刷新不触发提交。没有该字段时请回到原窗口确认。回答同步到对话后或原回合结束时，待答提示消失。

普通提问在回合运行期间通过 `can_queue` 标示能否选择下一轮。若 `can_steer` 为 `false`，当前没有可插入本轮的桌面连接。连接建立前失败返回 `answer_not_sent`，详情保留 `not_sent: true`，可在核对题目后重试。写入后丢失回执返回 `delivery_unknown`，详情显示 `submitted: "unknown"`，更换发送方式也无法重复提交。

| 方法 | 路径 | 字段与用途 |
| --- | --- | --- |
| GET | `/api/tasks/detail` | `thread_id` 指定已管理的会话，返回最多 32 条近期可见消息、目标版本、模型偏好、思考程度、待发队列和消息回执。带 `before` 时只返回更早的消息页 |
| GET | `/api/tasks/models` | 各模型返回可选思考档位 `efforts` 和默认值 `default_effort`。可用 `force=1` 刷新 |
| POST | `/api/tasks/manage` | `thread_ids` 最多 50 个。`action` 取 `add`、`detach`、`mode`、`cancel_retry` 或 `follow_turn`。前两项只加入或移出管理，移出同时关闭自动恢复。模式取 `mode:"once"` 或 `mode:"continuous"`。取消重试只接受一个会话，`failure` 须匹配当前的 `retry_failure`。`follow_turn` 仅登记一个当前运行的新回合，须传 `turn_id` 和原暂停的 `paused_at` |
| GET | `/api/tasks/image` | 传 `thread_id`、消息 `images` 中的临时标识 `id`，可选 `size=large`。返回 WebP 数据 URL，不接收文件名或图片地址 |
| POST | `/api/tasks/answer` | 根据详情的 `pending_questions` 提交 `message_id`、`turn_id`、`turn_state` 和 `answers`。以每题的 `id` 为键、回答文本为值。运行时 `mode` 默认 `steer`，指定 `queue` 可排到下一轮。原回合已结束时仅支持 `queue`。问题已回答或原回合变化时拒绝投递。计划题需要 `mode:"plan"` 和详情返回的 `answer_token`，否则返回 `desktop_answer_required`。后端再次核对原请求，收到原回合的答案记录才返回 `accepted`。不会插入消息或排队 |
| POST | `/api/tasks/message` | `text`、`request_id`、`mode`。可选 `images` 为 PNG、JPEG、WebP 或静态 GIF 的 Base64 数据 URL 数组，最多 4 张，原始字节合计不超过 4 MiB。有图片时允许空文本。`steer` 另需 `turn_id`。`queue` 可传 `observed_turn` 核对此时的活动回合，空闲传 `null` |
| POST | `/api/tasks/withdraw` | 传 `request_id` 撤回指定补充消息，传 `source:"resume"` 和 `queued_id` 撤回续跑消息。`all_owned:true` 撤回本会话中 Switcher 创建的全部待发消息 |
| POST | /api/tasks/registration | action 取 pause、unpause、unregister 或 stop。stop 另需 turn_id |
| POST | `/api/tasks/model` | 每次只传一项。`model` 设置模型。`effort` 设置思考档位。`cancel_pending_effort` 撤销指定待应用档位。后两项须附 `expected_model`。模型或思考档位传空字符串恢复跟随 Codex |
| POST | /api/tasks/goal | objective 最多 400 字，goal_revision 用于核对修改前版本。传 discard=true 撤销待应用修改 |
| POST | /api/tasks/nudge | text 最多 2000 字，留空恢复默认续跑消息 |

`current_model` 和 `current_effort` 来自 Codex 会话记录。`model` 和 `effort` 是 Switcher 确认过的会话选择。若写入返回 `state="deferred"`，详情中的 `pending_effort` 和 `pending_effort_model` 表示尚未生效的档位及对应模型。下次由 Switcher 续跑或空闲发送前再尝试。已在 Codex 中改动模型或档位时，保留新的选择。

消息页中的 `messages[].id` 用于在同一会话中合并分页和增量更新。`before` 为下一页游标，值为 `null` 时已到最早记录。单次最多读取 8 MiB，长段工具记录可能返回空页和非空游标。游标仅适用于原会话和当前服务实例。收到 `history_changed` 后请从最新一页重新加载。

消息回执中的 `request_id` 标识原消息，`turn_id` 标识插入或已匹配的执行回合。`observed_turn` 是排队时观察到的回合。`current:true` 表示仍需在当前对话中提示。原回合已结束或无法确定所属回合的旧插入回执仅供查阅，客户端不会自动重发。

`/api/goals/resume` 可传 `continuation_modes`，以会话 ID 为键，值为 `once` 或 `continuous`，一次最多 10 个。传 `preserve_preferences:true` 时，只执行已管理会话，保留下次模式和自动恢复偏好。取消排队可在 `/api/goals/cancel-queued` 传 `expected_requests`，以会话 ID 为键，值为 `{"queued_id":"..."}` 或尚在投递的 `{"job_id":"..."}`。请求已变化时返回 `request_changed`，不撤回后来的消息。

`resume_queue` 按会话合并，`parallel:true` 表示各会话可以并行执行。

- 列表、详情和筛选使用 `display.group`、`display.label`、`display.reason` 及 `actions[]`。`display_counts` 分别统计 `running`、`waiting`、`attention`、`paused`、`idle`、`recent`。旧版的 `group` 和 `counts` 保留原投递语义。
- `recovery.enabled` 记录会话偏好，`effective` 表示当前设置是否生效，`eligible` 和 `reason` 与切号预览一致。`recovery.mode` 为符合条件的会话本次实际恢复模式。实际切号前会再次核对。
- `items[]` 为实际续跑请求，保留已管理会话、全部待处理及已暂停任务，以及最近 20 个未单独保留的已结束会话。只读预览不入列。`counts` 按 `waiting`、`running`、`attention`、`recent` 分组，`active` 只统计等待中和运行中的会话。
- `registrations[]` 包含当前未关联 Switcher 续跑请求的受管会话。`registration_only:true` 不代表开启自动恢复，实际偏好读取 `recovery.enabled`。正在执行的 Codex 回合会计入 `display_counts.running`。`different_turn:true` 表示无法确认新旧回合的顺序。
- `mode` 是下次续跑使用的模式，`continue_once` 描述当前或最近一次请求。`origin` 区分 `codex` 和 `switcher`。模型繁忙时，`retry_at` 是下次重试的 Unix 秒数，`retry_failure` 标识具体失败回合。
- 任务包含 `thread_id`、标题、项目、`source`、`group`、`state`、`label`、当前目标及最近 10 次 `attempts`。操作由 `can_cancel`、`can_pause`、`can_retry`、`can_resume`、`can_interrupt` 和 `can_remove` 决定。目标触发的后续回合可延续同一任务，手动开启的其他回合不属于原请求。

暂停、中断和删除一次最多处理 50 个明确的会话 ID。逐项结果包含 `goal_paused`、`queue`、`state` 及可选 `error`，部分失败返回 HTTP 207。暂停先保存到 `resume-pauses.json`，只约束原任务。正在收尾时返回 `after_turn:true` 和 `state:"finishing"`。本轮结束后显示 `paused`。若桌面端中断失败但已确认该回合结束、目标已暂停且没有待撤消息，则返回 `pause_reconciled:true`，原错误保留在 `pause.error`。

开启会话和全局自动恢复后，服务会比对 `execution[thread_id]` 的 `turn_id`、`turn_started_at`、`trigger` 和原暂停记录。确认是暂停后手动发起的新回合时，原暂停错误转入 `control_history`，只登记新回合，不投递额外消息。旧目标仍暂停时，`recovery.mode` 为 `once`。排队消息和自动推进不会自动解除暂停。手动操作 `follow_turn` 时，原暂停或回合变化会返回 `pause_changed` 或 `turn_changed`。

立即停止和删除会核对 `expected_turns`，再向桌面端请求中断对应回合。旧的删除客户端省略此字段时，服务以第一次读取的回合为准。目标回合变化或桌面端未确认时保留任务。结果包含 `removed`、`stopped`、`turn_id`、`evidence` 等字段。只有删除才会清除该任务的自动恢复登记并保存 `removed_job_id`。原会话和投递历史不受影响。

`/api/health` 和 `/api/goals` 的 `session_api_version:6` 用于页面兼容检查。版本不足表示后台仍在运行旧代码；更新文件后须重启服务，单独刷新页面不会重新加载 Python 后端。

## 桌面端、短信与扩展

| 方法 | 路径 | 参数或请求体示例 | 返回内容 / 条件 |
|---|---|---|---|
| GET | `/api/desktop/status` | `background=1`、`force=1`（可选） | 桌面客户端状态；后台模式立即返回最近快照并按需检测 |
| GET | `/api/desktop/processes` | `background=1`、`force=1`（可选） | 桌面端、app-server、独立 CLI 等相关进程；支持后台快照 |
| POST | `/api/desktop/restart` | `{"confirm":true}` | 需确认；强制请求重启桌面端，独立于自动重启配置 |
| GET | `/api/sms/status` | 可选 `?balance=1` | 平台、余额、号码、最近短信与事件；`balance=1` 强制刷新余额 |
| GET | `/api/sms/manual` | 仅限本机管理页 | 手动订单、当前状态、剩余秒数和 `revision`。只读内存，不向平台取号或查余额 |
| POST | `/api/sms/manual` | `{"action":"acquire","revision":"上次读取的值","confirm":true}` | `acquire` 取一个号码、`release` 申请释放当前号码、`clear` 清除已结束的订单 |
| POST | `/api/sms/test` | `{"confirm":true}` | 需确认；取号后安排释放，暂时占用平台额度 |
| POST | `/api/sms/cancel` | `{"confirm":true,"activation_id":"activation-id"}` | 仅处理登录和测试占用的号码，省略 ID 时处理两类全部号码 |
| GET | `/api/extension/status` | — | 扩展版本、派生 ID、Chrome 路径、配置目录检测结果 |
| POST | `/api/extension/install` | `{"target":"path","copy":true}` | 无需确认；默认复制扩展路径，`target:"url"` 复制扩展管理页地址 |

桌面展示接口不带 `background` 时保持实时查询。带 `background=1` 时共用 15 秒快照，并返回顶层 `pending`、`fetched_at`、`cache_age_seconds` 和 `refresh_error`；首次检测期间 `desktop` 或 `processes`/`counts` 为 `null`，表示尚未确认。刷新失败保留上次成功值；`force=1` 请求新检测，合并正在执行的探测。此缓存仅用于展示，切号、启动、关闭及重启的判断仍使用实时结果。

手动取号仅在本机同源页面开放。读写均需 `X-Switcher-Sms: dashboard`，写入还需同源 `Origin` 和 JSON 请求体。一个 Switcher 实例同时保留一笔手动订单。状态或配置已变化时返回 HTTP 409，请重新读取并核对订单，勿自动重复下单。短信和号码不写入历史记录，订单结束后 5 分钟清除。

桌面端重启只处理 `ChatGPT` 进程树，不关闭独立终端中的 Codex CLI。号码释放和退款结果以平台记录为准。扩展安装接口不启动浏览器，也不执行静默安装；`copy:false` 可只获取信息。

## 常见错误

| HTTP 状态 | 示例错误码 | 含义 |
|---|---|---|
| `400` | `bad_request`、`confirmation_required`、`invalid_settings` | JSON、参数或确认条件不满足 |
| `403` | `goal_resume_disabled` | 续跑未启用 |
| `404` | `account_not_found`、`snapshot_not_found`、`session_not_found` | 对象不存在 |
| `409` | `already_active`、`workspace_required`、`job_running` | 目标身份已生效、邮箱对应多个工作区，或已有续跑任务 |
| `422` | `target_snapshot_invalid`、`snapshot_email_mismatch`、`snapshot_identity_mismatch` | 目标凭据不可用或身份不匹配 |
| `423` | `switching_disabled`、`login_disabled` | 切换执行器不可用，或登录助手未启用 |
| `500` | `backup_failed`、`write_failed`、`verify_failed`、`internal_error` | 文件操作或服务内部错误 |

错误状态按具体接口区分，例如 `/api/login/start` 对部分登录错误统一返回 400，`/api/accounts/login` 对账号不存在返回 404。额度查询还需检查嵌套 `quota.ok` 和 `quota.error`。
