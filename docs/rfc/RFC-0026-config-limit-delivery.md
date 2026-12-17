---
rfc: RFC-0026
number: RFC-0026
title: 策略限额编辑与无回执投递
status: proposed
date: 2026-12-14
owner: C3b/C5a/C5b
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/admin-api.yaml@1.2.0
---

# RFC-0026 · 配置限额编辑与无回执投递（FR-9.66–67）

本提案在现有 C-08 设备签名登录及 C-18 配置之上补全 §7.9。不增加协议读取权，
不修改文件加载器对旧有配置的兼容范围，不把模块内部业务决策放入 Core。

| 配置键 | 编辑范围 | 归属 |
|---|---:|---|
| memory.recall_k_max | 1–20 | 独立召回快照 |
| memory.recall_token_limit | 200–2000 | 独立召回快照；线上名 recall_unit_limit |
| evolve.flush_min_turns | 2–20 | 会话快照 |
| evolve.session_char_limit | 600–20000 | 会话快照 |
| evolve.daily_token_budget | 0–1000000 | 预算快照；线上名 daily_llm_budget |
| evolve.daily_budget_skills | 0–20 | 预算快照 |
| evolve.session_budget_skills | 0–3 | 预算快照 |
| skills.l0_token_budget | 1000–8000 | 本地两种目录下一轮按激活、命中数、名称裁剪 |

`GET /admin/api/config` 对上表键报告 `writable`、`min`、`max`、`etag`（引号内
`limit-v1-` 加 32 位小写十六进制）。`PUT` 必须原样发送此行最新的唯一
`If-Match`；旧的 `evolve.daily_token_budget` 与已有开关 `evolve.enabled` 和
`evolve.nudge_interval`（5–50）使用同形态的行级标签；三项均保留未传版本头时
的兼容写入。即便旧调用方恢复了前值，版本也不会回退。一旦传入，
同样强制核对。严格整数、范围、环境或 CLI 覆盖及只读浏览器的限制独立生效。
值为 0 的日 token 预算取消 Core 上限，改变为 0 时要求 `confirm:true`，
不会取消模块自己已有的上限。其它两项原有二次确认条件不变。写入仍落
`config.overrides.json` 并记录 `config.changed`，不回写部署配置。

## 只有明确选择的实例收到配置

每个 selector 都是单一 `module_id#instance_id@sha256(raw X25519 pub)`，摘要为 64 位
小写十六进制。不能使用通配、短指纹、角色声明或 `modules.*` 代替。值均从当前
Core 配置读取；线上数字别名不改变 RFC-0018 对凭据字段的过滤。

- `VADE_MEMORY_RECALL_PEER`：配对实例明确声明两个整数字段及上述上下界；注册时和
  热修改时发送，不要求开启进化或转录。新 SDK 的
  `in_authenticated_config(app,revision,values)` 只确认该原始回调属于当前已登记的
  Noise 连接，不代表同意任何操作、数据授权或远端已使用配置。
- `VADE_MEMORY_POLICY_PEER`：会话两项快照还要求活动的 evolve 角色、allowlist、
  transcript 同意以及两个主题订阅；在下个已授权事件前重发。声明其余三项时，
  还需 `VADE_MEMORY_BUDGET_POLICY=1`，五项整包发送，不降级拆包。
- 管理端热修改在所属连接的事件循环重验授权、投递。只对跨模块的七个键返回
  `delivery`。值 `sent_unconfirmed` 伴随 `applied:true,needs_restart:false`，仅说明
  已提交给连接。RFC-0018 的通知没有回执。值 `not_sent` 伴随
  `applied:false,needs_restart:true`，表示已保存但没有完成投递；请核对连接、实例、
  选择开关和授权，绝非重启 Core 就能生效的保证。受限消费者只在运行时收紧；
  放宽要核对本地配置并由部署方重启模块。
- 本地目录修改不返回 `delivery`。已进行的回合不改写，已有技能和历史消息不删除。

| 验收 | 本地证据 |
|---|---|
| A1 权限、版本、竞争写入、上下界、成本二次确认及重载 | `core/tests/admin/test_limit_editor.py` |
| A2 设备签名管理、另一事件循环、IK/WSS、精确七键、延迟与拒发 | `core/tests/e2e/test_admin_limits_ws.py` |
| A3 独立召回及会话快照、无授权拒绝、兼容旧声明 | `core/tests/events/test_recall_policy.py`、`core/tests/events/test_session_budget_policy.py` |
| A4 SDK 原始回调、连接、更替和生命周期 | `sdk/python/tests/test_authenticated_config.py` |
| A5 管理页来源、整数限额和二次确认 | `admin-ui/test/limits-policy.test.ts` |
