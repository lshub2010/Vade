---
rfc: RFC-0024
number: RFC-0024
title: 经授权的实际工具结果引用
status: proposed
date: 2026-12-14
owner: C3/C3d
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/events.json@2.3.0
---

# RFC-0024 · 经授权的工具结果引用（FR-13.22～24、AC-66）

C-14 已传递 `tool`、`args_digest` 与 `ok`，不能用它们伪造已观察到的工具结果。
本提案只给**已有权限的指定订阅方**一个不透明的结果引用。模型不能签发引用，
Core 不判定内容是否真实，不创建、升格或核验经验，也不改变任何模块的业务逻辑。

## 两端明确选择，缺省不传

- Core 启动环境变量 `VADE_TRANSCRIPT_RESULT_PEER` 只能指定一个精确的
  `module_id#instance_id@<64 位小写十六进制 SHA-256>`。摘要对象为该接收方
  **原始 32 字节 X25519 公钥**，不是 TLS 指纹或短 fp8。不支持通配或列表。
  修改后重启 Core；启动时不读历史结果。普通 `[modules]` 配置不能打开此功能。
- 接收方在 `capabilities.config.properties` 声明
  `"transcript_result_digest_v1":{"type":"boolean"}`，只是接收能力，不通过
  `module/config` 远程开启。旧端不声明，不增加字段。Python SDK 的
  `in_live_event_grant` 与 `live_event_core_fingerprint` 只在当前原始事件回调内有效。
- 生成与投递均需 `[evolve].enabled`、`allow_transcript`、既有 allowlist、
  `role=evolve`、已登记且匹配当前连接和白名单的模块密钥、清单和有效订阅均含
  `session.turn`、`session.closed`。两端任何一方要求隐去会话或回合 ID、工具、
  调用列表、参数摘要、状态或结果引用等相关字段时，不补可推回这些字段的引用。

## 仅在投递时附加

`session.turn.tool_calls[]` 与 `session.closed.turns[].tool_calls[]` 可选
`result_digest`，形式为 `sha256:` 加 64 位小写十六进制。它是**不可自行重算的
HMAC-SHA256 标识**，不是结果明文 SHA-256、公共签名、事实证明或授权令牌。
密钥随进程和授权周期随机生成；输入以 `vade/c14/result/v1` 分域，绑定精确接收方、
会话、回合、调用位置及 ID、工具、源实例及公钥摘要、参数摘要和 Core 观察到的
实际结果规范 JSON 字节。不从提示文本、模型、UI、引用、预览、参数或摘要还原结果。

只接受普通 `tools/call` 的已登记 `role=tool`、低风险、已配对、完整且成功的
响应。失败、拒绝、未执行、未知、缺失、截断、无结果、内建工具、重复同名等情况不附加。
同一回合至多 16 个调用；整个帧按 C-01 紧凑 UTF-8 编码，超过 65,519 字节就退回
未附加的基础事件。**若工具已经成功、后续步骤才失败**，失败回合本来没有
`TurnOutcome`，只在这个授权投影中恢复先前已观察且无歧义的成功调用的
`{tool,args_digest,ok:true,result_digest}`。回合仍为 `failed`，关闭时
`negative=true`。不能把失败步骤本身表述为成功。

缓存最多保留 512 个含观察结果的回合。同一授权期、同一回合的正常投递、关闭、
仍在窗口内的回放给同一引用；不同回合即使结果相同也不能据此关联。新引用从不进入
会话库、UI、原始事件、回放日志或审计。清除会话、关闭授权、重启或缓存淘汰后不补发。
缓存和引用都不是保留原始结果的第二份存储。本提案不赋予新的读取、审批或写入权限。

| 验收 | 本地证据 |
|---|---|
| A1 首次选择、精确身份、双主题、脱敏、撤销、上限与删除 | `core/tests/events/test_result_evidence.py` |
| A2 真实 WSS、受信模块、低风险工具、普通及失败回合、关闭与重放、禁用基线 | `core/tests/e2e/test_result_evidence_ws.py` |
| A3 当前任务/原始载荷、断线或授权代际变化失效 | `sdk/python/tests/test_event_grant.py` |
