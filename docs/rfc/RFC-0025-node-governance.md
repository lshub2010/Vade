---
rfc: RFC-0025
number: RFC-0025
title: 节点治理状态与在线状态分离
status: proposed
date: 2026-12-14
owner: C2/C5a/C5b
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/admin-api.yaml@1.1.0
---

# RFC-0025 · 节点治理状态与在线状态分离（AC-20）

`GET /admin/api/nodes?governance_v1=1` 可在现有认证、现有节点视图之外返回
顶层 `disabled_ids` 字符串数组。只含同一注册表快照中已停用且未拒绝的节点，
引用 `items[].id`，不含密钥、配置或更多设备资料。无参数、旧端或其他参数值
仍返回原来的 `{items}`；未返回清单时状态未知。Node 白名单不改。实时更新沿用
`node.upsert.changes.enabled` 严格布尔和 `node.remove`。断线、无 ID 的
`resync` 和旧进程过高的游标都重拉全量；原会话失效后，不再允许读取新事件，
空闲流最迟在下一次心跳时关闭。所有写权限保持原样：浏览器管理员只能查看。

`PATCH /admin/api/nodes/{id}` 只接受布尔 `enabled`，不把字符串或整数当作布尔值。
停用停止新路由、发起原有在途排空并关连接；下个回合的工具表不包含该实例。
启用只是恢复该实例的登记资格，**不启动进程、不模拟上线**。在部署负责人或独立、
显式配置的进程管理器重新启动模块、用已配对密钥完成 IK 和登记之前，工具仍不可用。
Core 不提供 L3 进程控制。停用不是吊销。已配对实例的停用标记保存在原白名单
条目内，按模块、实例和指纹精确绑定；重启后仍拒绝注册，不影响同密钥的其它实例。
写入失败不改变路由或连接。未绑定的嵌入式临时表不产生持久记录。解除绑定需吊销，
不能靠停用。重新启用不恢复旧的会话审批缓存，也不代替新 IK 注册。

| 验收 | 本地证据 |
|---|---|
| A1 旧快照、严格布尔、离线和停用分离、重启及写入失败 | `core/tests/admin/test_node_contracts.py`、`core/tests/identity/test_module_governance.py` |
| A2 实际设备签名管理会话 + WSS 首配、UI 四轮、SDK 排空退出、部署方显式重启和新 IK | `core/tests/e2e/test_governance_ws.py` |
| A3 失效会话不可继续读取、未来游标重同步 | `core/tests/admin/test_stream_session.py`、`core/tests/admin/test_stream_cursor.py` |
| A4 面板快照、空闲、SSE 竞态及旧版无标记 | `admin-ui/test/topology-stream.test.ts` |
| A5 停用后原模块的审批缓存和过期对话框不生效 | `core/tests/policy/test_approval.py` |
