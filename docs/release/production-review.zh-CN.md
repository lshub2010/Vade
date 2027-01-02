# Vade 主仓生产复审索引

本轮从 `dev_gingshan` 提交到 `debug`。复审以 [REQ-001](../requirements.md) 的修订后条款和 [F1 验收要求](../agents/60-F1-integration.md) 为准。合入评审、发布审批和生产切流分开执行。核对当前提交的 CI 与 PR 实测记录，不能用旧版本的报告代签。

## 使用方式

下表给出每项的核查入口与仍需收集的证据。文件名以 [core/tests](../../core/tests) 为根，省略 `test_` 与 `.py`。例如 `admin/bind` 对应 `core/tests/admin/test_bind.py`。独立模块指配套仓库的 `tests` 目录。客户端需明确待测版本、设备、平台和构建类型。写有“待测”的场景需要额外环境或独立验收。每个测试文件只证明其断言覆盖的部分，不据此给整项签字。

| 条款 | 验收对象 | 核查入口与补证 |
|---|---|---|
| AC-1 | 异机动态注册 | `e2e/ui_modules_ws`，另待跨机验证新增模块后直接调用 |
| AC-2 | 模块意外离线 | `router/dispatch`、`e2e/sdk_reconnect_ws`，待进程强停后继续同一会话 |
| AC-3 | 工具参数保密 | `e2e/g5_wire_capture` 检查双向 WebSocket 载荷与明文对照，待目标拓扑独立抓包 |
| AC-4 | 撤销信任 | `identity/revoke_closes_all_live`、`admin/node_governance`，核对重连拒绝与重启后状态 |
| AC-5 | 高风险工具超时 | `policy/timeout` 核对未执行、审计与同轮继续，按 D111 |
| AC-6 | 独立自测 | 逐仓核对本地入口，七仓单测之外仍需逐个验收独立启动 |
| AC-7 | 更换 UI | 待两套客户端连接同一 Core，对比会话和权限 |
| AC-8 | 节点管理 | `admin/node_governance`、管理前端 `node-controls`，待实际页面联调 |
| AC-9 | 两种启动方式 | 待逐模块比对同版本自测与注册后的工具清单、返回值 |
| AC-10 | 双端同步 | `session/attach_reentry`，待手机与桌面测量 500 ms 指标 |
| AC-11 | 断网恢复 | `e2e/session_disconnect`、`session/attach_bounds`，待手机断网 30 秒重放 |
| AC-12 | 消息顺序 | `session/fifo_history`、`session/queue`，待双端交替提交 |
| AC-13 | 外观组合 | 客户端待测三种皮肤与三种底栏组合 |
| AC-14 | 平台效果 | 待 iOS 26、Android 13+ 真机验证 |
| AC-15 | 跨平台外观 | 逐平台记录 27 个组合的支持情况和降级表现 |
| AC-16 | 文件与网络边界 | FS、Web 模块 `test_tools.py`，核对允许目录、符号链接和保留地址限制 |
| AC-17 | 布局持久化 | `admin/layout_public_view`、`admin/admin_flood_and_layout`，待双端刷新核对 |
| AC-18 | 拓扑断连 | `admin/observed_module_peer`、前端 `topology-stream`，待实测 1 秒显示时限 |
| AC-19 | 管理响应脱敏 | `admin/no_secrets`、`audit/redact`，新增路由需同时复查 |
| AC-20 | 停用立即生效 | `identity/module_governance`、`admin/node_governance`，核对下一轮实际工具表 |
| AC-21 | 多实例故障隔离 | MCP Bridge `test_ac21_health.py`、`transport/rpc_observability`，待真实多上游故障 |
| AC-22 | 技能注入 | `test_skill/render`、`integration/skill_budget` |
| AC-23 | 跨会话合并 | Memory `test_evolve_consolidate.py`，核对全局去重 |
| AC-24 | 冲突与替代链 | Memory `test_persistence.py`、`test_tools.py`，核对双向引用及召回 |
| AC-25 | 技能再次演化 | `events/revision_sync`、Memory `test_evolve_skillgen.py`，待两次任务完整回放 |
| AC-26 | 关闭演化 | `integration/c3d_registration_chain`、`events/deliver` |
| AC-27 | 订阅声明 | `events/subscribe` |
| AC-28 | 会话去重范围 | Memory `test_session_policy.py`、`test_persistence.py` |
| AC-29 | 风险等级保护 | `registry/table`、`policy/configured_risk`，核对旧能力表保留 |
| AC-30 | 浏览器审批权限 | `policy/approval`、`e2e/native_approval_ws` |
| AC-31 | 演化订阅白名单 | `events/subscribe`、`integration/c3d_registration_chain` |
| AC-32 | 提示构造一致性 | `loop/prompt_layers`、`test_skill/hook`，核对摘要与实际技能 |
| AC-33 | 跨域限制 | `admin/admin_hardening`、`admin/remote_plane_policy`，待真实浏览器双源验证 |
| AC-34 | 一次性配对码 | `identity/pairing`、`identity/pairing_hardening` |
| AC-35 | 加密状态显示 | `admin/node_contracts`，待实际拓扑核对两类锁图标 |
| AC-36 | 凭据决定写权限 | 按 AMEND-18 与 AC-60，见 `admin/browser_readonly` |
| AC-37 | 初始化入口 | 原要求由 AMEND-14 替换，核对 AC-39、40、57 |
| AC-38 | 换钥连续性 | Rust `protocol/core/tests/interop_rust.rs` 与 `negative.rs`，待确认换钥前后各千帧计数 |
| AC-39 | 初始化令牌 | `test_admin_listener.py`、`admin/admin_cli_offline_lock`，核对轮换和固定令牌 |
| AC-40 | 远程配置门槛 | `test_admin_start_preflight.py`、`test_startup_security.py` |
| AC-41 | 未初始化重启 | `test_admin_listener.py`、`tools/smoke_linux_service.py`，另核对显式固定令牌 |
| AC-42 | 初始化后清理 | `test_admin_listener.py`，核对旧令牌文件清除和重定向 |
| AC-43 | 独占数据目录 | `test_admin_start_preflight.py`、Linux 安装包双进程演练 |
| AC-44 | 设置权限 | `admin/passwords`、`admin/skills`、`admin/config_plane`，待页面逐项确认 |
| AC-45 | 技能三种来源 | `admin/skill_zip`、`test_skill/install`、`test_skill/local_zip`，待全部来源联调 |
| AC-46 | 记忆晋升与归档 | `admin/memory`、前端 `memory-versions`，核对召回和审计 |
| AC-47 | 管理入口 | 按 AMEND-17 和后续原生入口裁定，核对 AC-51 至 53 |
| AC-48 | 离线初始化 | `admin/admin_cli_offline_lock`、`admin/admin_api`，核对运行中拒绝 |
| AC-49 | 安装待审 | `admin/skills`、`admin/skill_zip`，核对批准前无法激活 |
| AC-50 | 安装期禁执行 | `test_skill/local_zip`、`admin/skill_zip` |
| AC-51 | 管理页面资源 | 待按实际交付入口核对本地资源、桥接面与证书错误处理 |
| AC-52 | 签名确认 | 待原生端验证输入限制、来源与用户取消 |
| AC-53 | 浏览器只读 | `admin/browser_readonly`，待双网络位置与前端按钮实测 |
| AC-54 | 设备绑定 | `admin/bind`，待真机扫码、硬件密钥及客户端指纹核验 |
| AC-55 | 普通用户流程 | 核对 `docs/QUICKSTART.md`、管理前端文案及 `python -m vade admin --help` 开发者标记 |
| AC-56 | 仅手机初始化 | 待手机从零绑定并打开拓扑，记录全流程 |
| AC-57 | 远程解锁 | `admin/remote_plane_policy`、`admin/admin_api`、`test_admin_listener.py` |
| AC-58 | 绑定问候校验 | `admin/bind` 仅覆盖服务端，待客户端验证异常问候时中止 |
| AC-59 | 绑定票消费 | `admin/bind`，核对失败后可用和成功后不可复用 |
| AC-60 | 回环只读 | `admin/browser_readonly`、`admin/admin_hardening` |
| AC-61 | 刷新令牌隔离 | 前端 `webview-session`、`browser-session`，待真机存储及页面上下文核对 |
| AC-62 | 百轮记忆预算 | Memory `test_amend19_acceptance.py` 的百轮用例 |
| AC-63 | 定期复盘 | 同一文件的 25 轮用例，核对两次复盘和输入预算 |
| AC-64 | 短会话跳过 | Memory `test_evolve_summarize.py` 的三轮用例 |
| AC-65 | 满容量重试 | Memory `test_amend19_acceptance.py`，核对可归档及无可归档两条路径 |
| AC-66 | 有证据的教训 | Memory `test_amend19_acceptance.py`、`test_lesson_checks.py`，另核对真实证据链 |
| AC-67 | 缺失必填段落 | `test_skill/loader` 参数化校验 |
| AC-68 | 目录与正文预算 | `integration/skill_budget`，核对真实请求中注入的文本 |
| AC-69 | 热配置持久化 | `admin/config_plane`，核对审计、覆盖文件、重新加载与页面 |

## 不单独编号的修订

- AMEND-21 至 23 的客户端条款按 [需求 §8](../requirements.md) 各行判据另验。把客户端版本、对应 Core 提交和协议版本记在同一份记录中。原生入口取代某个旧入口时记录裁定依据，避免把未运行的旧用例计为成功。
- AMEND-24 的普通工具审批超时按 AC-5 处理。任务、结构化输入和模块页面动作分别核对。
- AMEND-25 按 [RFC-0031](../rfc/RFC-0031-local-module-install.md) 复审。检查 `admin/local_modules`、`admin/local_profiles`，并在隔离主机上分别运行 `admin/local_echo_live` 与 `admin/public_profile_live`。记录输入来源、验证结果与实际跳过项。不得放宽固定摘要或把其他构建的结果计入原用例。

## 云端集成检查

普通推送和 PR 的 `cloud-smoke` 作业运行以下检查。验收时核对本次提交的日志，
并将目标设备、实际模型和生产代理列为单独的验收项。

- 在 Xvfb 上运行真实 Chrome。仅在临时用户目录信任测试证书，保留浏览器沙箱。
  覆盖附件归属、只读管理登录、拒绝写操作、退出和签名设备会话下的邀请签发与撤销。
  390 像素宽度用于验证页面布局，设备凭据由隔离测试进程投影，仍需验证原生宿主和硬件密钥。
- 在临时 GitHub 托管机上以测试账号加载包内 systemd unit，隔离路径，保留启动预检、沙箱与权限设置。核查启动、重启、密钥一致、双端口和正常停服。不会启用开机启动。
- 使用生产 Compose 配置、当前 Linux 包和锁定依赖构建镜像。测试覆盖文件禁用宿主端口映射和自动重启。两个进程以非特权身份分别挂载数据卷，
  通过 Docker 内部网络完成 WSS 模块注册和心跳。替换 Core 容器后沿用原卷并再次验证。
  可在临时 Docker 主机执行 `bash tools/smoke_oci.sh /path/to/vade-core-local-linux-x86_64.tar.gz /path/to/wheels`。
- 从离线安装目录运行 `deploy/check_service.py`，核对正常监听及端口互换两个方向，
  重启、冷恢复后重复。操作说明见[部署指南](../DEPLOYMENT.zh-CN.md#12-健康检查)。

## 复现与放行

在仓库根目录，按当前 [CI](../../.github/workflows/ci.yml) 准备环境与匹配的协议库。使用隔离的非特权 Linux 测试账号和临时数据，禁止携带实际服务凭据。

```bash
export PYTHONPATH=core:protocol/core/python
python -m pytest core/tests -q -rs
PYTHONPATH=core:protocol/core/python:sdk/python python -m pytest sdk/python/tests tools -q -rs
PYTHONPATH=core:protocol/core/python:sdk/python python tools/soak_modules.py --count 50 --seconds 1800
(cd protocol/core && cargo test --locked && cargo bench --locked --bench aead)
(cd admin-ui && npm ci && npm test && npm run build)
python tools/check_contracts.py
python docs/check_docs.py
python tools/check_ledger.py
```

- NFR-1 的 CPU 时间和峰值常驻内存含同一进程中的 Core 与 50 个 SDK 客户端。记录时长、客户端数与累计确认次数。NFR-2、3 记录本机分位数。NFR-4、5 复查 `e2e/sdk_reconnect_ws` 的重连、并行调用和超时结果。
- NFR-6 核对密钥权限、日志及最终解包目录。NFR-7 按目标平台重新验证。Windows 兼容性子集不代表原生 Windows Core 可部署。
- 执行[生产预检、冷备与恢复](../DEPLOYMENT.zh-CN.md)，实测目标机 systemd 或容器、真实模型和配套客户端。记录每一项的版本、环境、预期、实际结果、脱敏证据和复核人。证据不全时保留原服务与备份，不切换流量。
