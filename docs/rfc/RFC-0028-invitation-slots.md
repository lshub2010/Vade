---
rfc: RFC-0028
number: RFC-0028
title: 模块邀请位与首配实例绑定
status: proposed
date: 2026-12-14
owner: C5a
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/admin-api.yaml@1.3.0
---

# RFC-0028 · 模块邀请位与首配实例绑定

§31 T1、FR-9.1 要求管理面先画出邀请位，首配后原位显示节点。C-08
`POST /admin/api/invites` 对 `purpose=module` 增加可选的 `instance_id`
（`^[a-z0-9][a-z0-9-]{0,31}$`），签发时固定与模块 ID 的组合。必须由
现有具备写权限的管理员发起，沿用原有效期、单模块单张邀请和一次性凭证。
指定时 `node_id` 从签发起就是 `module_id#instance_id`；不指定时保持兼容，
返回 `module_id#pending`，实际实例名只能在 XXpsk3 验证且完成登记后确定。
未知的实例不能提前假设为 main。浏览器邀请不可传实例 ID，也不产生节点。

待接入记录只进 registry 的管理面投影，不进入认证、路由、并发配额、模型、
C-06、能力、端点或工具表。GET 和 SSE 使用已有 Node 形状，显示
`kind=module, state=pending, revoked=false`。此时只能用原 invite_id 撤销，
不能用节点操作替代撤销。已存在的正式节点优先，不允许临时占位覆盖它。
过期、撤销、尝试耗尽或写入失败会退掉占位。拓扑、日志均不携带码、
证明或邀请码句柄。重启后不会从旧数据库记录恢复尚未完成的 XXpsk3 邀请。

RFC-0023 已有的加密 `module/pair.complete` 在消费前校验绑定实例；
实例不符沿用失败计数，不写入白名单，也不能通过旧式 consume 绕过。
成功后按原密钥白名单恢复 offline，没有 manifest、连接、工具或额外权限。
同一节点只 upsert，旧通配别名先 remove 再 upsert。必须另建 IK 并完成
`module/register` 才上线。重启只从明确的 module_only 或有模块停用标记的条目恢复离线占位，
既不把原先的通用密钥臆断为模块，也不启动外部进程。

| 验收 | 本地证据 |
|---|---|
| A1 设备签名发码、限定实例、真实 WSS 配对及同 ID 的 pending→offline→online | `core/tests/e2e/test_governance_ws.py` |
| A2 旧客户端通配别名、撤销、超时、旧凭据失效、重启、无能力、既有节点优先 | `core/tests/admin/test_invitation_slots.py` |
| A3 实例不符、失败计数、单次消费、落盘失败、无敏感字段 | `core/tests/identity/test_module_bootstrap.py` |

### 管理页上的一次性展示

设备签名管理页可以在拓扑中填写精确模块与实例。只有操作员另行填写
`wss://主机:端口/ws` 并且宿主已给出 Core 身份短指纹时，才在本地画出
T6 的 `vade://pair?h=…&p=…&c=…&fp=…` 二维码；本机 URL 编码，不转发给外部服务，
不从管理地址推断数据面，也不把短指纹当作受信公钥。扫码器兼容性仍须由接收端验证。
可选 Bash 命令要求操作员再次手输短码，临时传给 SDK 的 `VADE_PAIR_CODE`，
而不把明码放进命令行、复制内容、历史记录或长期配置。密钥和短码只交给可信实例。

换码先等撤销成功，再以同一目标签发。关闭弹窗或切到后台立即移除短码及二维码；
留在本页还可凭不透明句柄撤销。过期直接移除短码与待接入占位，不留一份可读的
划线旧码。完成登记不代表进程已启动，需等 IK 注册上线才显示在线及工具。
