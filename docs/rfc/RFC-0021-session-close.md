---
rfc: RFC-0021
number: RFC-0021
title: 显式结束会话并保留会话历史
status: proposed
date: 2026-12-14
owner: C2/C3
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/rpc.json@1.12.0
  - schema/events.json@2.1.0
---

# RFC-0021 · 显式结束会话

会话调度（C3）与既有 C-14 订阅都需要明确的结束边。RFC-0010 的归档可撤销，不代表
会话结束。分离、断网、刷新与恢复归档都不结束会话。客户端应明确确认「结束后仍能
查看，但不能继续发送」；不要把旧端的归档动作重定向到这里。

## C-05 第 17 块

`ui_to_core` 请求 `session/close`，参数 `{"session_id":"..."}`，返回
`{"ok":true,"state":"closed"}`。调用者必须是同一条连接上已成功附着该会话的可写
认证 UI（设备密钥或已登录的浏览器），不能借用另一端或已丢弃的 sink；模块无权关闭。
有 Origin 的 cookie 连接还须提供传输层 `params.csrf` 或已在此连接通过验证。
不会生成新设备、授予权限或修改归档元数据。

| 状况 | 结果 |
|---|---|
| 等待审批/输入、运行、排队或正在提交 | `INVALID_ARGUMENT`、`data.reason="turn_active"`；不取消任务，不自动重试 |
| 缺少合法会话 ID | `INVALID_ARGUMENT` |
| 身份、连接或附着不符 / 只读 / CSRF 失败 | `PERMISSION_DENIED` / `READ_ONLY_SESSION` / `ORIGIN_MISMATCH` |
| 会话已不存在（通过权限校验后） | `NOT_FOUND` |
| 同一会话已结束 | 仍成功，不再发结束事件 |

## C-06 第 10 块、C-14 原订阅

在 `session.updated` 登记原实现已随 `Session.to_wire()` 输出的可选会话
`state: open|closed` 和 `created_at`；不改变任何必填字段或回合枚举。这是**会话**
元数据，不是回合状态变化，修正 RFC-0010 §6.1 关于不携带 state 的文案。活动端只对
该会话更新，未附着的端通过 `session/list` 或重新附着的
`snapshot.session.state` / `session.attached.state` 核对。历史、搜索、元数据、
归档与删除仍可用；提交、重生成、编辑重发及模型修改不得复活已结束会话。

原 C-14 的 `session.turn` 在回合终态落库后即可调度，不必等下一次提问。
显式结束或删除前，以及正常关机时对活跃会话结束运行期，先按原授权与脱敏规则排队
最后一轮，再交付 `session.closed`。已关闭后删除不重复交付。关机不将仍打开的持久
会话改成已结束。队列有界，进程崩溃、无订阅者、网络故障与慢消费者不承诺必达。
关闭进化开关即失效原授权与回放，重新打开需要重新订阅。

| 验收 | 本地证据 |
|---|---|
| A1 权限、幂等、在途提交、归档、持久化 | `core/tests/session/test_session_close.py` |
| A2 真实本地服务 + UI + 模块，首轮、显式结束、正常停机 | `core/tests/e2e/test_session_close_ws.py` |
| A3 队列顺序与撤权 | `core/tests/events/test_deliver.py`；三端交互另验 |
