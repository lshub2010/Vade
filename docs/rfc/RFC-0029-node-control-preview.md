---
rfc: RFC-0029
number: RFC-0029
title: 模块治理影响预览与有条件操作
status: proposed
date: 2026-12-14
owner: C5a
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/admin-api.yaml@1.4.0
---

# RFC-0029 · 模块治理影响预览与有条件操作

FR-9.1、§32 T5 要求操作前能确认影响范围，不能等修改完才知道。设备签名会话
显式查询 `GET /admin/api/nodes?governance_v1=1&governance_v2=1` 时，列表外层
额外返回 `governance_v2:true`。旧接口和浏览器只读查询不变。只有设备授权管理员
可 GET `/admin/api/nodes/{id}/governance`。仅限 module / module_key，待接入不算
已登记，吊销、拒绝、UI 设备和浏览器不获得控制权。不返回完整 manifest、连接 ID、
密钥、指纹、地址、原始配置或消息。

- `impact` 给当前实例已登记的工具，停用时仍能确认将来**可能**恢复的工具。没有
  会话统计时 `sessions_affected=null`，不得当作零。PATCH 的旧 `impact` 仍是当前
  有效工具表快照。断连不撤销配对；停用持久但不解绑；启用不会启动进程。
- `revocation` 展示同一密钥会被解绑的全部实例 ID、按 module_id/tool 去重的已知
  工具。签名前必须逐项可见。无效遗留标识、超过 64 个实例或 256 个工具时拒绝
  预览，不截断后继续。吊销成功后该密钥下的绑定全部移除，需要另行配对。
- `module_node_ids` 是同模块实例的影响范围，与密钥作用域不同。风险按同一模块的
  同名工具上调，不能低于任一已登记实例的有效下限。并发覆盖只可限制为单实例准入
  或恢复原声明，有其他登记实例时不强制踢出。保留原 manifest，不把仅广播的
  mirrored 变成可路由工具，也不放宽声明的最大实例数。上调与收紧仅本次运行有效。
- 预览的 `etag` 绑定进程、实例、声明、连接、同密钥绑定、同模块变更及工具范围；
  单纯心跳、RTT、瞬时健康和其他模块不影响它。PATCH、POST disconnect/revoke
  提交原唯一 `If-Match`。旧调用者未提供时保留兼容，提供时在同一注册表锁内校验。
  过时返回 409 TOOL_CONFLICT，重新读取并确认，不作静默降级或重试。布局标签
  使用原有布局版本，不与新版治理提交混用。受控写操作不改变原身份与审计要求。

| 验收 | 本地证据 |
|---|---|
| A1 老端、只读会话、工具名和密钥绑定范围、心跳、重连与旧预览拒绝 | `core/tests/admin/test_node_governance.py` |
| A2 批量上调、限制准入、声明边界和失败不部分生效 | `core/tests/admin/test_node_governance.py` |
| A3 实际配对、受信设备预览、停用排空和显式重新接入 | `core/tests/e2e/test_governance_ws.py` |
