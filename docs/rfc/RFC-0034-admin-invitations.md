---
rfc: RFC-0034
number: RFC-0034
title: 管理面有效邀请清单与撤销
status: proposed
date: 2026-12-29
owner: C5a
stage: 已实现（候选，未批准、未发布）
implements_contracts:
  - schema/admin-api.yaml@1.7.0
---

# RFC-0034 · 管理面有效邀请清单与撤销

C-08 在原有签发、撤销接口旁追加设备会话专用的 `GET /admin/api/invites`。
列表仅包含由管理面签发、尚可使用的邀请，按到期时间排序。单次签发响应仍是
唯一显示配对码的机会。浏览器码用于数据面的聊天会话，不能换取管理权限。
撤销仅阻止后续兑换，已建立的会话不受影响。

升级增加可空的随机撤销编号及唯一索引，与原记录一次写入、一起销毁。
不为升级前的旧码、命令行码或安装器分配编号。升级前仍有效的浏览器码会
自然过期，维护窗口内需撤销的旧码应先在旧进程撤销。重启后有效浏览器邀请
仍可撤销，模块配对所需的内存状态不会恢复，需重新签发。
旧 Core 不支持清单时，新页面不提供签发入口，避免产生无法管理的邀请。

| 验收 | 证据入口 |
|---|---|
| A1 设备可见，匿名和浏览器不可见，响应仅含四个公开字段 | core/tests/admin/test_invitation_slots.py |
| A2 兑换、过期、重复撤销、重启、替换与来源隔离 | core/tests/admin/test_invitation_slots.py |
| A3 浏览器只读、设备模式签发和撤销、窄屏 | core/tests/e2e/test_blob_browser_owner_https.py |
