---
rfc: RFC-0032
number: RFC-0032
title: 已配对会话的纯文本补发
status: proposed
date: 2026-12-15
owner: C2/C3/U1
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/rpc.json@1.16.0
---

# RFC-0032 · 已配对会话的纯文本补发（FR-8.34、D100）

## 为什么单独协商

`Connected` 只说明传输已通，`queued_user_v1` 和 `quote_v1` 也会给只读用户。
不能用任何一个信号启动离线发送。不能用写入探测权限。只在已明确发送且身份未改变时补发；
这不是后台发送授权，更不是审批、管理、模块调用或附件重试的授权。

## C-05 1.16.0（可选增量）

- 对**已有命名会话**发 `ui/attach` 时可带 `text_outbox_v1:true`。只有 JSON
  布尔真请求协商；无请求、创建会话均不回显。只有当前活跃的已登记原生 UI
  IK 或已配对的 UI cookie、非只读、会话仍开放、订阅有效时，才回显同名布尔真。
  明确为 false 时禁用该次附着的发送，未返回时保留用户主动在线发送但**不自动补发**。
  重新附着、断开、会话结束或凭据切换即失效；重连须重新协商。游标和快照规则不变。
- 在此订阅内发 `ui/submit` 时可带 `text_outbox_v1:true`，只允许一个纯文本 part，
  复用原 `session_id`、`client_msg_id` 和文本，结果仍是 `turn_id`、`queue_pos`。
  首次使用待发通道与之后补发都携带标记。服务端在落库前（包括用量检查、等待写锁后）
  复核此次写入最初使用的订阅和凭据，不能继承另一次挂接的授权；只读返回 `READ_ONLY_SESSION`，
  失效或未协商返回 `PERMISSION_DENIED`。浏览器页面逐次提供现有的 `params.csrf`
  （缺失或不匹配返回 `ORIGIN_MISMATCH`），原生无 Origin 的已配对 cookie 和 IK 不用。
  不更改旧版提交、授权、事件、数据库或方法集合。服务端按原会话和消息 ID 去重，
  先前已落库的重试返回同一 turn，不再生成气泡或执行第二次。
- Desktop/Web 的本地队列只在当前配对的内存中保存。等待连接的条目自动按序提交；
  10 秒无响应时显示「网络超时」，收到可核对的 `turn.queued` 或快照可确认送达。
  结果不明时暂停，用户确认重试仍用原 ID，不按正文、时间或快照缺席推断送达。
  切走会话暂停并等待明确恢复，换配对不继承。不要输出正文、配对码或 CSRF 到日志。

| 验收 | 本地证据 |
|---|---|
| A1 非布尔请求、创建、未认证、只读、模块或失效凭据不能启用补发 | `core/tests/session/test_text_outbox.py` |
| A2 切换或摘除订阅、缺少浏览器校验时不得写入 | `core/tests/session/test_text_outbox.py` |
| A3 三条消息依次提交、重连复用 ID、无重复 turn | `core/tests/session/test_text_outbox.py` |

跨仓客户端断网、计时、界面与恢复另验；本提案不代表发布通过。
