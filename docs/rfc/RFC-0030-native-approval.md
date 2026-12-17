---
rfc: RFC-0030
number: RFC-0030
title: 原生 UI 的逐会话一次审批
status: proposed
date: 2026-12-15
owner: C2/C3/C5a
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/rpc.json@1.15.0
  - schema/events.json@2.4.0
---

# RFC-0030 · 原生 UI 的一次审批（FR-8.51、FR-8.53）

## 登记与撤销

在可信渠道核对设备生成的 **Noise X25519 公钥**。文件只含一行 64 个小写
十六进制字符。不要复制私钥、浏览器 cookie 或管理签名密钥。公钥持有人可
对其已附着会话的高风险请求作一次决定，不能取得管理或模块权限。

停掉 Core，使用实际的数据目录。两条命令分别是登记和日后撤销，**不要连续执行**：

```sh
python -m vade admin trust-ui --data-dir /path/to/data --pubkey-file /path/to/device.pub
```

保存返回的 `device_id`（`ui-` 加公钥 SHA-256 的前 16 位小写 hex）。重启后，
设备按现有 WSS、证书与 Core 静态密钥校验流程进行 IK。管理面密钥登记与此无关。
丢失设备时停服，替换下例的占位 ID，执行后重启：

```sh
python -m vade admin revoke-ui --data-dir /path/to/data --id ui-0123456789abcdef
```

两条命令持有 Core 实例锁。授权表分开持久化 UI 与模块，拒绝冲突与不一致记录。
撤销先删除该设备的 blob 令牌；在线内部撤销亦关闭现有连接。旧版本不认识 UI
记录，回滚前应备份数据目录；旧版本改写白名单后可能需要重新登记。

## C-05 增量与失效规则

- 仅已登记、完整 IK 静态公钥匹配的连接对**已有非空** `session_id` 发
  `ui/attach` 并传布尔值 `native_approval_v1:true` 时，Core 返回同名 true、
  `approval_lease`（随机 32 位小写 hex）和当前会话的权威快照，即使请求带
  `last_seq`。无回显、旧版 Core、空会话创建、模块、浏览器或只读会话均不可审批。
  脱敏限于 UI 网络投影，不改变 Core 自身历史、审计和数据库的保留语义。
  其他连接看到的待批参数为 `{}` 且标记 `args_truncated:true`。新租约仅在这个
  活跃的连接、会话、订阅内有效；重新附着、掉线、撤销、替换和分离均使旧租约失效。
  不保存、不打印、不重试租约。重连以新快照为准，不重放旧决定。
- 原生 `approval/decide` 必须显式传 `session_id`、`approval_lease`、
  `request_id`、`scope:"once"` 和 `decision:"approve"|"deny"`。
  客户端须先显示完整工具名、参数、风险与截止时间，裁剪、类型异常或过期即禁用。
  Core 在决定锁内复核当前订阅、会话、完整请求与实际截止时间，拒绝会话授权。
  无效权限为 `APPROVER_INVALID`，已解决为 `INVALID_ARGUMENT`，未知请求为
  `NOT_FOUND`。`{ok:true}` 只确认收件，终态以 `turn.approval_resolved` 为准。
  `expires_at` 始终是原始 Unix 毫秒，计时以单调时钟为准。超时拒绝本次工具，
  允许本轮继续（D111），不把拒绝当作回合中断。
- C-19 的页面调用不是回合。高风险页面请求绑定发起订阅，不能从另一设备或
  再次附着的同一设备批准或兑现。只在用户确认且收到成功 ACK 后，以原
  `call_id`、`approval_id`、会话、模块/实例、页面、工具和精确参数兑现一次。
  既有策略版本及截止时间检查继续生效。页面请求不进入回合快照或回合审批事件。
  既有可信本地管理员通道不通过本功能获得任何新权限。

## C-06 2.4.0：同一审批事件在 UI 上的显示

原始 `turn.approval_required` 和 Core 内部读取仍使用完整 `args`，不替换为摘要。
仅在发往 UI 的副本上可出现 `args_truncated:true`。未取得本次原生审批权限的
订阅（包括旧版客户端、浏览器与模块）在实时事件、回放及重新附着的
`snapshot.pending_approvals` 里收到 `args:{}` 和该标记。这个空对象表示
**参数被遮蔽**，不能解释为没有参数。已授权订阅的快照也可能因帧大小而裁剪，
任何缺失或裁剪的请求都不可审批。

旧客户端可忽略新增的可选字段，仍按原序处理状态和终态，但不得从空对象、旧版
Core 未携带标记或事件本身推断审批权限。新版客户端只有同时持有本次附着的
授权回显与有效租约、看到完整未过期的请求时才显示可操作的审批。没有改变事件
名称、原始必需字段、状态枚举、内部持久化格式或已签名的管理通道。

| 验收 | 本地证据 |
|---|---|
| A1 命名空间隔离、实例锁、密钥和 blob 令牌撤销 | `core/tests/identity/test_native_ui.py` |
| A2 IK 与浏览器、模块权限隔离，跨会话、租约轮换、一次决定、超时后继续、撤销重启 | `core/tests/e2e/test_native_approval_ws.py` |
| A3 页面请求不可继承，匹配并仅兑现一次、在线撤销 | `core/tests/e2e/test_native_approval_ws.py` |

本地回环用合成模型与内存预览夹具，不代表 Android 真机、Desktop 或公开发布的验收。
