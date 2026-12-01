---
rfc: RFC-0018
number: RFC-0018
title: 模块配置热更新通道：`module/config` 通知 + `capabilities.config` 声明 + SDK `on_config` 钩子
status: proposed
date: 2026-11-30
owner: C2（`core_to_module` 方法）；落地跨 C4（SDK 钩子）与各模块仓
proposer: 编排（承接 RFC-0017 §8 的遗留问题）
rpc_version: "C-05 1.8.0 → 1.9.0（`core_to_module` 追加 `module/config`）；C-03 manifest `capabilities.config` 追加可选键；C-06 / C-04 / C-16 不动；C-18 1.1.0 → **1.2.0**（§3.3 的 `[modules]` 动态段，与通道同批落地）"
appends_rpc: 13 → 14（新增第 14 块，`adds=["module/config"]`）
appends_events: 9 → 9（不变：本提案无事件）
affects: C-05 `schema/rpc.json`（`directions.core_to_module` 追加 `module/config`；`x-vade.version` 1.8.0 → **1.9.0**；`x-vade.appends` 追加第 14 块）；C-03 `schema/manifest.schema.json`（`capabilities.config` 可选对象，**不升版**：C-03 的 `capabilities.additionalProperties` 本来就是 `true`，新键只是被文档化）；`sdk/python/vade_sdk/{app.py,transport.py}`（`on_config` 注册表 + 分发）；C-18 `schema/config.schema.json`（**1.1.0 → 1.2.0**：§3.3 的 `[modules]` 动态段，`patternProperties` 按 C-03 module_id 命名、每个值叶子带 `x-vade`）与 `core/vade/config.py`（`_deep_merge` 认 `patternProperties`/`additionalProperties` 自由表）、`core/vade/app.py`（`module_config()` 读 `config.section("modules")`）；**不动** C-06、C-04、C-16
related: RFC-0017（`memory/admin_stats` 的只读 `evolve` 块——那是"看见"，本提案是"改"）；`docs/design.md` §7.9.1 规则 4（密钥类只接受环境变量名）；`docs/design.md` §7.4（core 不承担拉起模块）
type: C-05 追加（1 个通知方法）；C-03 文档化一个既有可选键；无破坏性变更
stage: 已实现（C-05 1.9.0 + C-18 1.2.0 + SDK `on_config` + `Vade-module-memory`；本轮落地）
implements_contracts:
  - schema/rpc.json@1.9.0
  - schema/config.schema.json@1.2.0
---

# RFC-0018 · 模块配置热更新通道

## 1. 摘要

RFC-0017 让管理员**看见**了模块自己的模型连接状态，但改不了：模块的连接信息只在它自己的环境变量里，改一次要改 systemd unit / 容器 env 再重启进程。本提案补上"改"的那一半。

核心判断：**配置的下发方向必须由模块声明，而不是 core 猜测**。core 不知道某个模块接受哪些键、接受什么值域，贸然推送只会得到"页面能改、模块忽略"的死键——那正是 RFC-0017 §3 否决 C-18 加键的理由。

| # | 决定 | 理由 |
|---|---|---|
| 1 | 新增 `core_to_module` **通知**方法 `module/config`，不是 request/response | 配置应用是幂等的；模块不需要回包，回包只会让 core 在模块慢时卡住注册后的首轮。失败由模块自己打日志 + 下次 `module/capabilities.update` 反映 |
| 2 | 模块在 manifest 的 `capabilities.config` 里**声明接受哪些键**（含值域） | core 只能推模块声明过的键；未声明的键一律不发。这把"死键"从设计上排除 |
| 3 | `revision` 单调递增，模块按 revision **幂等**应用 | 重连后 core 重发同一 revision 不得重复生效（否则每重连一次就重置一次运行期状态） |
| 4 | 值域用 JSON Schema 子集（`type`/`enum`/`minimum`/`maximum`/`maxLength`） | 复用已有 `core/vade/_jsonschema.py`，不引入依赖 |
| 5 | **密钥仍然只传环境变量名** | design §7.9.1 规则 4。`module/config` 里出现 `api_key` 字面量必须在 core 侧拒绝，不是靠模块自觉 |
| 6 | C-18 仍然**不加**模块连接配置 | 理由同 RFC-0017 §3：C-18 是 core 自己的配置。本提案的配置源是**模块的** `[modules.<module_id>]` 段（见 §4） |
| 7 | 不改 C-04 错误码 | 通知没有错误回包；core 侧校验失败只记审计 + 跳过该键 |

## 2. 为什么不用 `tools/call`

模块可以自己暴露一个 `set_config` 工具，core 调它就行。否决理由：

- 工具会出现在**模型可见的工具表**里（`loop/tools.py` 的 snapshot）。让模型能改自己的连接配置是越权面。
- 工具调用有 risk 等级、审批、超时、熔断一整套语义，对"启动后下发一次配置"是过度设计。
- 工具调用是 request/response，模块必须回包；配置应用是 fire-and-forget。

## 3. 契约形状

### 3.1 `module/config`（C-05 1.9.0，第 14 块 append）

方向 `core_to_module`，**通知**（无 `id`，无 result）。

```json
{
  "jsonrpc": "2.0",
  "method": "module/config",
  "params": {
    "revision": 7,
    "values": {"evolve_llm_base_url": "https://up.example/v1", "evolve_llm_model": "vendor-small"}
  }
}
```

| 字段 | 类型 | 约束 |
|---|---|---|
| `revision` | integer | ≥1，单次 core 生命周期内单调递增（重启后从 1 重来）；模块按 **(revision, values)** 判重——两者都等于上次已应用的才忽略。core 的计数器只在内存，重启后从 1 重来，所以「revision 更低但值不同」必须照常应用，否则重启后的配置永远下不去 |
| `values` | object | 键必须在模块 `capabilities.config.properties` 里；`additionalProperties: false` 由 core 在发送前过滤 |

`values` 两侧都不承载凭据：**键名**命中密钥模式（`api_key`/`token`/`password`/`authorization`/`bearer`/`access_key`/`session_key`/`signing_key`/`cookie`/`dsn`/`connection_string` 等）记 `secret_key`；**值**命中以下任一形态记 `secret_value`：任何 `scheme://` 且带凭据段的 URL（`https://user:pw@host/v1`，同样包括 `postgres://u:p@db:5432/vade`、`redis://:pw@cache`、`mongodb+srv://u:p@cluster/db`、`amqp://u:p@rabbit/`、`s3://key:secret@bucket/k`——scheme 不限 http/https）、认证头值（`Bearer …`/`Basic …`/`Digest …`/`Negotiate …`，Base64 密文同样命中）、PEM 私钥（`-----BEGIN …`），或以常见密钥前缀（`sk-`/`sk_`/`ghp_`/`xoxb-`/`AKIA`）开头。两种都只记审计、绝不发送——否则这个 payload 就不能被记录。

### 3.2 `capabilities.config`（C-03，可选）

```json
{
  "capabilities": {
    "tools": [...],
    "config": {
      "properties": {
        "evolve_llm_base_url": {"type": "string", "maxLength": 512},
        "evolve_llm_model": {"type": "string", "maxLength": 128}
      }
    }
  }
}
```

- 不声明 `config` = 该模块不接受任何下发配置（默认，全部现有模块的行为不变）。
- 声明了但 core 没有对应配置 = 不发（模块继续用自己的环境变量）。
- 值域只允许 `type`（`string`/`integer`/`number`/`boolean`）、`enum`、`minimum`、`maximum`、`maxLength`；出现别的关键字由 `check_contracts` 拒绝。

### 3.3 core 侧的配置源

`core.toml` 新增段（**这是 C-18 的扩展，已随本批登记为 1.2.0**）：

```toml
[modules."com.example.memory"]
evolve_llm_base_url = "https://up.example/v1"
evolve_llm_model = "vendor-small"
```

> **注意**：本节需要 C-18 升版（新增 `[modules]` 动态段）。`config.schema.json` 的根是 `additionalProperties: false`，动态模块段要用 `patternProperties` 表达。本节与通道同批落地（C-18 1.2.0）；原本计划的「先通道、后配置源」被并成一批，因为只交通道会让整条链路在生产上是死代码。
>
> **已落地（C-18 1.2.0，与通道同批）**：`schema/config.schema.json` 新增根级 `modules`（`patternProperties` 键 = C-03 的 module_id `^[a-z][a-z0-9]*(\.[a-z][a-z0-9_-]*)+$`，值叶子只允许 `string|integer|number|boolean` 且带 `x-vade{apply: hot, owner: C2}`）；`App.module_config()` 改为从 `config.section("modules")` 按**整键**取表（module_id 带点，点分路径会把它拆成四段而永远取不到），`module_config_source` 保留为测试/嵌入方覆盖点。同时修掉 `load_config` 的一个既有缺口：`_deep_merge` 原先只认 `properties`，任何 `patternProperties`/`additionalProperties` 自由表（含本仓早已文档化的 `[policy.tool_risk]`）写进去都报 `UNKNOWN_CONFIG_KEY`——通道即使有 schema 也装不进值。

## 4. 兼容性

| 消费方 | 影响 |
|---|---|
| 未升级的模块（无 `capabilities.config`） | core 不发任何 `module/config`；行为与今天完全一致 |
| 未升级的模块 + 收到 `module/config`（旧 core 不会发） | 只会发生在手工调试；SDK 未注册 `on_config` 时落 `config.ignored` 日志并返回 `{applied: false, reason: "no_handler"}`，不崩（通知无回包通道，`module/config` 本身没有 reply） |
| 已升级模块 + 未升级 core | 模块照旧读环境变量；`capabilities.config` 被旧 core 忽略（C-03 本来就 `additionalProperties: true`） |
| 已升级模块 + 已升级 core | 正常下发 |

## 5. 实现落点

1. `schema/rpc.json`：`directions.core_to_module` 追加 `module/config`；`x-vade.version` → `1.9.0`；`x-vade.appends` 追加第 14 块（`adds: ["module/config"]`、`doc: docs/rfc/RFC-0018-module-config.md`）。
2. `schema/manifest.schema.json`：`capabilities.properties.config` 可选对象 + `$defs.configSchema` 的值域子集。
3. `core/vade/registry/manifest.py`：解析 `capabilities.config` 到 `Manifest.config_schema`。
4. `core/vade/app.py`：模块注册成功后，若有 `config_schema` 且 core 有对应配置，按 `revision` 发 `module/config`。
5. `sdk/python/vade_sdk/app.py`：`on_config()` 注册表；`transport.py` 分发 `module/config` 到已注册 handler，未注册回 `NOT_FOUND`。
6. `tools/check_contracts.py`：C-05 版本钉追加 `1.9.0`；`capabilities.config` 值域关键字白名单；`module/config` 必须是通知（`x-vade.rpc_kind`）。
7. `Vade-module-memory`：`manifest()` 声明 `config`；`on_config` 应用 `evolve_llm_*`。

## 6. 验收

| # | 场景 | 期望 |
|---|---|---|
| A1 | 模块未声明 `capabilities.config` | core 不发 `module/config`（真 WS 断言零帧） |
| A2 | 模块声明两个键，core 配了一个 | 只发配置的那个键 |
| A3 | core 配置了模块未声明的键 | 该键被过滤，审计记 `module.config_rejected`，原因 `not_declared` |
| A4 | 值违反模块声明值域（如 `maxLength` 超限） | 被过滤 + 审计，不发 |
| A5 | 同一 `revision` 重连后重发 | 模块只应用一次（第二次忽略） |
| A6 | 值里出现 `api_key`/`token` 字面量键名 | core 拒绝发送并审计 `module.config_rejected`，原因 `secret_key` |
| A7 | SDK 未注册 `on_config` | 收到通知不崩，日志 `config.ignored` |
| A8 | C-18 只按 §3.3 追加 `[modules]` 段（1.1.0 → 1.2.0），其余段逐字未改 | `git diff` 里 `schema/config.schema.json` 只含 `modules`、`x-vade.appends` 与 `x-vade.rfc` 三处；根 `additionalProperties` 仍为 `false` |
| A9 | memory 模块收到 `evolve_llm_base_url` | `memory/admin_stats` 的 `evolve.base_url` 立即反映新值（无需重启） |
| A10 | 值本身是凭据：任何 `scheme://` 带凭据段的 URL（`postgres://vade:pw@db:5432/vade`、`redis://:pw@cache`）、认证头值（`Bearer eyJ…`、`Basic <base64>`）、PEM 私钥（`-----BEGIN RSA PRIVATE KEY-----`），或以 `sk-`/`ghp_`/`AKIA` 开头 | 键名无辜（`database_url`/`auth`/`endpoint`）也拒绝发送，原因 `secret_value`；不带凭据的 `postgres://db:5432/vade`、`https://host/v1` 正常下发 |

## 7. 不做的事

- 不做配置的**删除/回退**语义（只发当前值；要"清空"就配空串）。
- 不做 core → 模块的密钥下发（永远只发环境变量名）。值侧同样不承载凭据：任何 `scheme://` 带凭据段的 URL（`https://user:pw@host/v1`、`postgres://u:p@db:5432/vade` 等）、认证头值（`Bearer …`/`Basic …`）、PEM 私钥（`-----BEGIN …`）或以常见密钥前缀（`sk-`/`ghp_`/`AKIA` 等）开头的值一律拒绝（原因 `secret_value`），因为审计的前提是这条通道上的每个值都可以被记录。
- 不做模块 → core 的配置**上报**（RFC-0017 的 `evolve` 块已经是只读上报，不复用为配置通道）。
- ~~不做 `[modules]` 段的 C-18 落地（§3.3，单独一批）~~ —— 已在同一批落地（C-18 1.2.0）。
