---
rfc: RFC-0017
number: RFC-0017
title: 让记忆自进化的模型连接可见：C-16 `memory/admin_stats` 追加 `evolve` 只读块（并说明为什么这条路进不了 C-18）
status: proposed
date: 2026-11-28
owner: M4b（C-16 契约与 `Vade-module-memory`）；落地跨 C5a（`/admin/api/memory/stats` 转发与页面展示）
proposer: M4b 真实模型接入棒（`tmp/m4b-llm`）；接入后发现配置对管理面完全不可见
rpc_version: "C-16 1.0.0 → 1.1.0（`StatsResult` 追加一个可选块）；C-05 1.8.0 不动、C-06 2.0.0 不动、C-04 34 码不动、C-03 不动、C-18 **不动**"
appends_rpc: 13 → 13（不变：本提案不新增方法，也不改 `x-vade.appends` 块）
appends_events: 8 → 8（不变：本提案无事件）
affects: C-16 `schema/memory-admin.json` —— `$defs.StatsResult.properties` 追加可选 `evolve` 对象；`x-vade.version` 1.0.0 → **1.1.0**；`x-vade.rpcs["memory/admin_stats"].note` 补一句「含只读的 evolve 连接状态」。落地要动 `Vade-module-memory` 的 `rpc.py`（stats 组装）与 `core/vade/admin/memory.py` 的 `_stats()` 透传；可选动 `admin-ui/src/pages/MemoryPage.tsx` 展示。**不动** C-18（`schema/config.schema.json` 一个字节都不改）、**不动** C-05/C-06/C-04/C-03
related: RFC-0005（模型能力与用量：同一条「让用户看见模型状态」的诉求，但那里是 capabilities，不是连接配置）；`docs/agents/46-M4b-evolve.md` §八（配置表，`model = "cheap"` 注释「走 M4a 的 LLM 配置」）；`docs/agents/43-M4-memory.md`（C-16 的 owner 文档）；`docs/design.md` §7.9.1 规则 4（密钥类只接受环境变量名）；C-18 `[evolve]` 段与 C-16 `StatsResult`
type: C-16 追加（1 个可选响应字段块）；不新增方法、不新增通道、不改 C-18、无破坏性变更
stage: 已实现（C-16 1.1.0 + memory 模块 `admin_stats`；本轮落地）
---

# RFC-0017 · 让记忆自进化的模型连接可见

## 1. 摘要

M4b 的四个模型触发器（`turn_review` / `session_close` / `consolidate` / `skill_evolve`）现在真的能调模型了（本批接入），但**连接信息在管理面上完全不可见**：

- core 的 `[evolve]` 段里没有上游地址（C-18 一共 14 个键，逐一核实过，没有任何连接字段）；
- 模块自己从环境变量读（`MEMORY_EVOLVE_LLM_BASE_URL` 等 4 个，见 `Vade-module-memory/src/memory_module/settings.py:85-91`）；
- 于是管理员打开 `/admin` 的记忆页，只能看到条目计数，**看不出「自进化到底连没连模型、连的是哪个」**。配错时症状是每个触发器静默降级为纯规则（`evolve_degraded`），而页面一片正常。

最常见的误解是「把它加进 C-18 就行」。**这条路在本架构里走不通**，原因不是契约没改，而是**没有传输通道**（§2.3、§3）。本提案给出可落地的那条路：**让模块通过 C-16 的既有只读方法报告它自己的有效配置**。

| # | 决定 | 理由 |
|---|---|---|
| 1 | **不加进 C-18**，改在 C-16 `memory/admin_stats` 的响应里追加只读 `evolve` 块 | core 从不向模块下发配置（§2.3），C-18 的新键在 core 里没有消费者——加了就是「页面上看得见、改了不生效」的死键，比不加更糟（§3） |
| 2 | 复用 `memory/admin_stats`，**不新增方法** | 该方法的语义已经是「配置页要的只读计数」（schema 原文 `note`），追加一块不改变调用方；新增方法要同时动模块、core adapter、admin 路由、前端四处，收益不匹配 |
| 3 | 追加块**可选**（不进 `required`） | `StatsResult` 没有 `additionalProperties: false`，旧消费者忽略未知字段；把它设成必填会让**未升级的模块**直接违约 |
| 4 | **绝不返回密钥本身**，只返回环境变量名 + `key_present` 布尔 | design.md §7.9.1 规则 4 的口径：密钥类只接受环境变量名。返回 `sk-…` 等于给管理面开一个凭据外带口（同一个理由让 audit 不导出） |
| 5 | `base_url` 返回**原值**而不是隐藏 | 它本身不是秘密，且排障必须看到它（`/v1` 写漏是最高频的配置错误）。真要脱敏，脱的是密钥不是地址 |
| 6 | 该块标记 `"read_only": true` | 明确它是**观察**通道，不是配置通道；避免读者以为 PUT 这个页面能改连接（§8 说明为什么改不了） |
| 7 | 版本 1.0.0 → **1.1.0**，`x-vade.appends` **不新增块** | C-16 的 append 机制在 `x-vade.rpcs`/`$defs` 就地演进，不是每个字段一块（与 C-05 的块式 append 不同）；`tools/check_ledger.py` 的 `appends_rpc` 口径按块数算，本次不变 |
| 8 | 未来要「热改」需另立 RFC 加 `module/config` 通道 | 那是协议层新增（`core_to_module` 目前 6 个方法，无配置通道），影响 SDK 与全部模块，不该塞进本提案 |

## 2. 动机与静态证据

### 2.1 管理面上确实什么都没有

| 检查 | 命令（在 `dev_gingshan` 实跑） | 结果 |
|---|---|---|
| C-18 的 `[evolve]` 有没有连接字段 | `python -c "import json;s=json.load(open('schema/config.schema.json'));print(sorted(s['properties']['evolve']['properties']))"` | 14 个键：`allow_transcript` `allowlist` `daily_budget_skills` `daily_token_budget` `enabled` `failure_learning` `flush_min_turns` `lesson_confidence_floor` `model` `nudge_interval` `redact` `session_budget_skills` `session_char_limit` `summary_token_ratio` —— **没有任何 `base_url` / `api_key_env`** |
| 记忆页拿到的是什么 | `grep -n "MemoryStats" admin-ui/src/pages/MemoryPage.tsx`；`curl /admin/api/memory/stats` 的实现 `core/vade/admin/memory.py:256` | 只有 `global_count` / `global_limit` / `staging_count` / `archived_count` / `oldest_at` 五项计数 |
| 模块真实配置从哪来 | `grep -n "MEMORY_EVOLVE" -r Vade-module-memory/src/` | `settings.py` 的 `from_env()`：`MEMORY_EVOLVE_LLM_BASE_URL` / `_API_KEY_ENV` / `_TIMEOUT_S` / `_MODEL` |
| 配错时用户能看到什么 | 本批接入的 `build_evolve_llm()`（`Vade-module-memory/src/memory_module/server.py`） | 启动打一行 warning；运行期只写 `evolve_degraded` 日志。**管理面无任何提示** |

### 2.2 `evolve.model` 是成本标签，不是模型 id（这条必须写进契约文档）

`[evolve].model` 默认 `"cheap"`，`docs/agents/46-M4b-evolve.md:252` 的注释是「走 M4a 的 LLM 配置，不复用 core 的 llm-adapter」。全仓只有一处消费：

```
Vade-module-memory/src/memory_module/evolve/skillgen.py:402
    payload["derived_from"]["model"] = self.model[:128]
```

即**只写进 SKILL.md 的溯源字段**，从不进 HTTP 请求。真实请求的 model 来自 `MEMORY_EVOLVE_LLM_MODEL`；未配则回落到这个标签（本批已加启动警告）。

这不只是文档问题：**管理员看到 `model: cheap` 会以为模型就叫 cheap**。所以本提案的响应块里必须**分别**给出两个字段：`label`（C-18 的 `evolve.model`）与 `model_id`（真实发上游的那个），并在契约里写清二者不是一回事。

### 2.3 core 根本没有向模块下发配置的通道（决定性证据）

`core_to_module` 与 `module_to_core` 的全部方法：

```
$ python -c "import json;d=json.load(open('schema/rpc.json'))['directions'];print({k:list(v.keys()) for k,v in d.items()})"

core_to_module: tools/call, tools/cancel, prompts/get, events/deliver, module/drain, state/get, page/get
module_to_core: module/register, module/capabilities.update, module/heartbeat,
                module/event, events/subscribe, skill/proposal
```

**两个方向合计 13 个方法（core→module 7 + module→core 6），没有任何一个携带配置**。模块注册时的载荷是单向的（`sdk/python/vade_sdk/transport.py:651`：

```python
result = await client.request("module/register", app.manifest(), timeout=15.0)
```

——模块把自己的 manifest 发给 core，core 只回一个 result）。core 也不知道模块进程在哪台机器、怎么启动（design.md §7.4：承担拉起就等于要 SSH/K8s 凭据）。

### 2.4 core 自己也不读 `[evolve]`（除了两处事件闸）

`core/vade/admin/app.py:1850-1852` 的注释是逐字证据：

> `#: Keys whose `hot` label is backed by code that changes the running process.`
> `#: A key missing here reports `mode: "restart"` no matter what the schema says —`
> `#: the schema describes C-18 ownership, not whether this build re-reads the`
> `#: value. `evolve.*` has no consumer in this core yet (M4b is not built), so`
> `#: claiming it applied would be exactly the fake-hot bug.`

全仓 grep `evolve.` 在 core 侧的生产消费只有两处：`core/vade/events/__init__.py:104` 的 `allow_transcript`、`core/vade/events/subscribe.py:249` 的 `role != "evolve"` 白名单闸。**其余全是 admin 页面的展示与写入校验。**

## 3. 被否方案：加进 C-18

如果只在 C-18 的 `[evolve]` 里加 `base_url` / `api_key_env` / `timeout_s`，会发生什么：

| 环节 | 实际结果 |
|---|---|
| core 校验 | 通过（schema 认了这三个键，未知键拒绝的问题不存在了） |
| admin 页面 | 显示得出来（`/admin/api/config` 会列出它们），甚至可以 PUT 改 |
| **模块读到吗** | **读不到**。模块只认自己的环境变量（§2.3），core 没有通道把它送过去 |
| 用户的实际体验 | 在页面上把 `base_url` 填对、保存成功、页面显示「已生效」，**自进化仍然连不上模型**，且没有任何报错指向配置 |

这正是 design.md §7.9.1 反对的「页面显示已改、进程还在用旧值」的假象，而且更严重——它把**不可达**伪装成**已生效**。所以本提案明确不做这件事，并把「C-18 不放连接配置」的理由写进 §6，避免下一棒再走一遍。

> 顺带纠正一处口径：C-18 的 `[evolve].model` 之所以在表里，是因为 core 需要一个**声明值**给管理面展示与预算口径用，不是因为它被下发。它和连接配置不同类，不能拿它当「加键就能生效」的先例。

## 4. 方案：C-16 `StatsResult` 追加 `evolve` 块

### 4.1 契约形状（追加到 `schema/memory-admin.json` 的 `$defs.StatsResult.properties`）

```json
"evolve": {
  "type": ["object", "null"],
  "description": "Read-only view of the module's OWN evolve model connection. Null when evolve is disabled. Never contains a secret: api_key_env is the NAME of an environment variable, key_present says whether it is set in the module's process. read_only is always true — this block is observation, not a config channel (RFC-0017 §3).",
  "additionalProperties": false,
  "required": ["enabled", "read_only", "configured", "label", "model_id", "base_url", "api_key_env", "key_present"],
  "properties": {
    "enabled":      {"type": "boolean"},
    "read_only":    {"type": "boolean", "const": true},
    "configured":   {"type": "boolean", "description": "base_url is set AND a client was built. False means the four model triggers run pure rules."},
    "label":        {"type": ["string", "null"], "description": "C-18 [evolve].model — a cost label, NOT a provider model id."},
    "model_id":     {"type": ["string", "null"], "description": "The id actually sent upstream (MEMORY_EVOLVE_LLM_MODEL, else the label)."},
    "base_url":     {"type": ["string", "null"], "description": "The configured endpoint, verbatim (may omit /v1 — that is a real, common misconfiguration and hiding it defeats the point)."},
    "api_key_env":  {"type": "string", "description": "Environment variable NAME. Never the key."},
    "key_present":  {"type": "boolean", "description": "Whether that variable is non-empty in the module's environment. Presence only — never a length, prefix or hash."}
  }
}
```

`x-vade.rpcs["memory/admin_stats"].note` 追加：

> `Also carries a read-only `evolve` block (RFC-0017): the module's own model connection state, so the config page can show why the four model triggers are or are not running. It is observation only — there is no config-push channel in v1 (§3).`

`x-vade.version`: `1.0.0` → `1.1.0`；`x-vade.rfc`: `"RFC-0017"`。

最后这个字段是给门禁用的证据指针，方向与 `x-vade.appends` 的 `doc:` 一致：**契约文件自己登记是哪个 RFC 改的**。台账的 `check_ledger` 只认这个，不再从 RFC 的散文里猜关系（RFC 写「不动 config.schema.json」也点名了它，散文匹配分不清「触碰」与「不动」）。

### 4.2 为什么这些字段、不多不少

| 字段 | 解决的问题 |
|---|---|
| `enabled` | `MEMORY_EVOLVE_ENABLED=0` 时页面能明确说「关着」，而不是「没数据」 |
| `configured` | 最关键的判据：`false` ⇒ 四个触发器跑纯规则。管理员一看就知道「自进化没在工作」 |
| `label` vs `model_id` | 防止把 `cheap` 当模型名（§2.2）。两者不同时页面应给出提示 |
| `base_url` | `/v1` 漏写是最高频错误；不显示就无法自查 |
| `api_key_env` + `key_present` | 密钥**是否存在**是可诊断的，密钥本身不是 |
| `read_only` | 显式声明「这不是配置通道」，避免下一棒在这里加 PUT |

**不返回**：密钥值、密钥长度/前缀/哈希（长度也是信息）、上游返回的错误正文（可能含账户信息）、`MEMORY_EVOLVE_LLM_TIMEOUT_S`（对排障无价值，多了就是噪音）。

### 4.3 实现落点（供后续棒参考，本提案不实现）

1. `Vade-module-memory/src/memory_module/rpc.py`：`memory/admin_stats` 的组装处附加 `evolve` 块；`enabled=false` 时给 `null`。
2. `core/vade/admin/memory.py` 的 `_stats()`：**必须改**——它原本只挑五个计数、丢弃其余键，`evolve` 会被静默丢掉（含 `null`，会把「已关闭」误显示成「模块太旧」）。改为白名单透传。
3. `admin-ui/src/pages/MemoryPage.tsx`：在计数卡片旁加一行状态（`configured ? "已连接 <model_id>" : "未连接上游 —— 四个触发器按纯规则运行"`）。
4. `core/vade/loop/ports.py:93` 的 `MemoryPort.admin_stats` 类型注释补一句。

## 5. 兼容性

| 消费方 | 影响 |
|---|---|
| 未升级的模块 | 不返回 `evolve` ⇒ 契约里该块**可选**，core 与页面按「未知」处理（显示「模块版本不支持该信息」而不是「未连接」） |
| 已升级的模块 + 未升级的 core | 旧 core 的 `_stats()` 只挑五个计数，会丢弃 `evolve`；页面显示「未上报」，不会崩也不会误报「未连接」 |
| 已升级的模块 + 已升级的 core | 正常展示 |
| `tools/check_contracts.py` | 需为 C-16 加一条「`evolve` 块存在且 `read_only` 为 const true、`api_key_env` 无 `key`/`secret` 字样以外的值域」的断言；版本钉改为 1.1.0（C-16 顶部版本只有当前值，不留 1.0.0 分支） |
| `tools/check_ledger.py` | **需改**：C-16 走就地版本、不占 C-05 append 块。新增 `contract_versions` 就地证据，要求契约文件自身声明 `x-vade.rfc: RFC-0017` 且版本与台账一致；`appends_rpc` 仍 13 |

## 6. 为什么「连接配置不进 C-18」要写成契约级结论

因为这是一个**会被反复提出的需求**（本批就提过一次，任务书里直接写了「往 `EvolveSettings` 加 `base_url`/`api_key_env`」）。如果不把理由固定在文档里，下一棒会重新走一遍，甚至真的加进去——那时页面会显示一个永远不生效的输入框。

结论三句话，写进 `docs/agents/46-M4b-evolve.md` §八与 `docs/design.md` §7.9.1 旁边：

1. C-18 描述的是 **core 自己的配置**；core 不下发配置给模块（`core_to_module` 无此通道）。
2. 模块的连接信息属于**模块私有运行时配置**，走模块自己的环境变量——与 embedder 的 `MEMORY_EMBEDDING_BASE_URL` 完全同构（`settings.py:150` 就是这个先例）。
3. 想让它在管理面可见，走 C-16 的只读块（本提案）；想让它可以热改，必须先有 `module/config` 通道（§8）。

## 7. 验收

| # | 场景 | 期望 |
|---|---|---|
| A1 | `MEMORY_EVOLVE_ENABLED=0` | `stats.evolve == null`；页面不显示连接状态 |
| A2 | `enabled=1` 且未配 `BASE_URL` | `configured=false`、`base_url=null`、`label="cheap"`、`model_id="cheap"`；页面提示「未连接上游」 |
| A3 | `enabled=1` 且配好 BASE_URL + MODEL | `configured=true`、`model_id` 为真实 id、`base_url` 原值（含 `/v1`，若漏写就原样显示漏写的样子） |
| A4 | `API_KEY_ENV` 指向的变量为空 | `key_present=false`，其余照常；**不得**因密钥缺失而让 `memory/admin_stats` 报错 |
| A5 | 响应里不含密钥 | 把 `MEMORY_EVOLVE_LLM_API_KEY_ENV` 指向的值设为 `sk-test-<随机>`，断言该串不出现在 `memory/admin_stats` 的整个响应 JSON 里 |
| A6 | 未升级的模块 | 响应无 `evolve` 键；core 与前端不崩，显示「模块不支持」 |
| A7 | 契约形状 | `read_only` 恒为 `true`；`evolve` 不在 `StatsResult.required` 里（旧模块仍合规） |
| A8 | C-18 未被改动 | `git diff` 里 `schema/config.schema.json` 为空 |

## 8. 未来（不在本提案内）：`module/config` 通道

要让「换模型不重启」成立，需要一条 core→module 的配置通道。最小形状：

- `core_to_module` 追加 `module/config`（**通知**，不是 request/response）：`{config: {...}, revision: <int>}`，模块按 revision 幂等应用。
- 因为要新增方法，**C-05 需升版**（1.8.0 → 1.9.0，追加第 14 块），并同步 `x-vade.appends`；`tools/check_ledger.py` 的 `appends_rpc` 会从 13 变 14。
- `module/register` 的 result 里需要回传「本模块接受哪些配置键」，否则 core 不知道能给谁发什么。
- SDK 需要 `ModuleApp.on_config()` 钩子；7 个模块逐个接入才算完整。
- 安全上，通道里的值来自 `core.toml`/`overrides.json`，密钥仍只传**环境变量名**（design.md §7.9.1 规则 4），core 不持有密钥。

**这是一次真正的协议扩展，收益是「热改连接」，成本是横跨 9 个仓。本提案判断它不该和「让用户看见」绑在一起交付** —— 可见性今天就能给，热改要单独论证。

## 9. 不做的事

- 不新增 `memory/admin_config` 方法（复用 `admin_stats`，见决定 2）。
- 不在 C-18 加任何键（§3）。
- 不做「页面编辑上游配置」（那是 §8 的通道，不是本提案）。
- 不返回密钥、密钥长度或哈希。
- 不改 `evolve.model` 的既有语义（它仍是成本标签；本提案只是让你能看见它**不是**模型 id）。
