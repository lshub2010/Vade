---
rfc: RFC-0022
number: RFC-0022
title: 同会话已附着设备的即时用户消息
status: proposed
date: 2026-12-14
owner: C2/C3
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/rpc.json@1.13.0
  - schema/events.json@2.2.0
---

# RFC-0022 · 同会话即时用户消息（AC-10）

目标：一端提交后，另一端已在同一会话中，无须等首个模型 token、轮询、另开连接
或人为重进会话，即能看到用户刚发送的内容。只影响客户端已有权读取的消息，
不用新的传输、事件类型、角色、订阅或授权。

## 协商（C-05 第 18 块）

`ui/attach.params.queued_user_v1: true` 请求，`result.queued_user_v1: true` 确认。
只有字面布尔值 true 有效。需要带设备身份的已认证 UI 连接
（`browser_session` 或 `device_key`）。只读用户仍只读。模块不能以此取得正文。
每条连接与会话独立；分离、丢弃或未声明该能力的重新附着均取消。旧端无回显时按旧
指针处理，不自动重发。与 `quote_v1` 分开协商，不能用其一推断另一项。

## 帧（C-06 第 11 块）

见[普通提交的完整示例](fixtures/RFC-0022-turn.queued.json)。
`turn.queued.payload` 仅可在 `reason=submit|edit_resubmit` 时附加以下可选字段：

- `user_message`：已提交事务中由 `user_message_id` 指向的同会话、同回合用户输入，
  形状同 `snapshot.messages[]`。文本行可省略 `parts`，此时使用 `content`。
  有图片或文件时保留顺序，只含正常快照元数据，不附加文件内容或凭据。
  未协商 `quote_v1` 时按 RFC-0019 投影成惰性文本。编辑后的消息序号仍是事务
  首事件 `message.edited` 的序号，不要依此制造另一条用户消息。
- `user_message_truncated: true`：C-01 上限 65,519 字节按整个 JSON-RPC 通知的
  紧凑 UTF-8 编码计算。超限时先改为纯文本投影，仍超限则按完整 Unicode 码点截断。
  不能展示时回退到指针。截断内容仅供显示，不得直接作为编辑或引用的权威来源。
  异常长的可选 `client_msg_id` 若单独导致指针超限，直接省略，不得改写为其他 ID。

消费方先核对 envelope、消息与当前会话，以及 `role`、消息 ID 与回合 ID；按持久化
消息 ID 去重，并用已有 `client_msg_id` 关联本地回显。重生成复用原用户消息，
不追加副本。不得把用户正文当命令、HTML 或凭据。新客户端也必须支持只有指针的帧。

**不把上述两个字段写入事件表、回放缓冲或 C-14。** 断线后，若游标覆盖区间内有
新用户输入，已协商客户端得到现有的有界快照；否则仍走增量回放。旧客户端保持原回放。
没有额外查询或远程动作。AC-10 的端到端 500 ms 仍需对实际客户端和网络测量。

| 验收 | 本地证据 |
|---|---|
| A1 身份与同会话、重附着、回放、重复提交 | `core/tests/session/test_queued_user.py` |
| A2 编辑、重生成、图片、引用、长文本与 JSON 转义 | 同上 |
| A3 两个独立配对的本地浏览器通道、阻塞模型、500 ms 门槛 | `core/tests/e2e/test_ui_modules_ws.py`（仅传输到第二端，不含界面绘制） |
