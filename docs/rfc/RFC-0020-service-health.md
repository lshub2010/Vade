---
rfc: RFC-0020
number: RFC-0020
title: 模块自报服务健康
status: proposed
date: 2026-12-14
owner: C2
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/rpc.json@1.11.0
---

# RFC-0020 · 模块服务健康与传输存活分离（AC-21）

C-05 第 16 块在 `module/heartbeat.params` 追加可选 `service_health`。取值仅
`ok`、`degraded`、`offline`、`unknown`，不接受任意文字、地址或诊断详情。省略时只看
原有传输状态。旧版 SDK 不需要升级或注册额外工具。

SDK 的 `ModuleApp.set_service_health(status)` 仅更新下一次心跳的快照，不执行回调或
阻塞心跳。模块自己判断上游状态、保留原工具并重试；Core 不连接上游，也不猜故障原因。
只有已注册、以模块密钥认证的当前连接可以报告自己的状态。跨实例和过期连接不得影响
新记录。非模块携带此字段返回 `PERMISSION_DENIED`，非法枚举返回 `INVALID_ARGUMENT`。

C-08 的 `NodeView.state` 复用旧枚举：在传输存活时 `offline` 投影为离线，
`unknown` 和 `degraded` 投影为降级，`ok` 不掩盖故障。停用、拒绝、实际离线的节点
不因自报而复活。展示状态不是路由、授权或 `module.status.online` 的新来源。
新连接不得继承旧实例的自报值。

| 验收 | 本地证据 |
|---|---|
| A1 仅本人、只能枚举、不能覆盖相邻实例 | `core/tests/transport/test_rpc_observability.py` |
| A2 SDK 正常心跳与旧字段兼容 | `sdk/python/tests/test_transport.py` |
| A3 拓扑可见且不改变路由 | `core/tests/e2e/test_ui_modules_ws.py`；外部模块部署另验 |
