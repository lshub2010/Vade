# RFC-0018 审查台账（5 轮独立只读审查）

- 仓：`lshub2010/Vade`（core）+ `lshub2010/Vade-module-memory`
- 分支：`tmp/rfc0018-fix`（core `7ca6376`）、`tmp/rfc-0018-fix`（module `5073b72`）
- PR：core **#42**、module **#3**
- 审查方式：只读子代理，禁止本地 Gradle/cargo，禁止跑全量 `core/tests`（由父代理跑）

## 轮次结论

| 轮 | 结论 | 阻塞项 | 关闭方式 |
|---|---|---|---|
| R1 | **不通过** | P0：通道在生产是死代码（`module_config_source` 恒 `None`；C-18 无 `[modules]` 段，运维写配置会被 `load_config` 拒） | C-18 升 1.2.0 加 `[modules]`；`module_config()` 读 `config.section("modules")`；顺带修 `_deep_merge` 不认自由表的既有 bug |
| R2 | **不通过** | P1：密钥绕过（`postgres://` DSN、`Bearer`/`Basic`、PEM）；`config.py` 与 `config_push.py` 键名口径不一 | 正则补 16 个模式；新增 `looks_like_secret_value`；`SECRET_KEY_RE` 下沉到 `config.py` 共用 |
| R3 | **不通过** | P1：JDBC DSN 与 query-string 凭据漏放；`max_tokens`/`input_tokens` 被误当密钥 | `_JDBC_RE` 拆子 DSN；`_query_carries_credentials` 解 query；量词键单独豁免 |
| R4 | **不通过** | P1：`token` 族回归漏放（`github_token`/`webhook_token`/裸 `token`）；删 `contract_versions` 门禁仍绿 | 恢复「整词或后缀」+ `_is_token_quantity` 豁免；契约自登记 `x-vade.rfc` 时必须出现在 `contract_versions` 且版本相符 |
| R5 | **可以合入** | 无 P1 | — |

## 父代理复验（每轮都亲自跑，不采信子代理数字）

- `core/tests` **1713 passed**（连续两轮；中途一次 1 failed 是 `test_audit_resilience` 的已知 flake，单跑 3 次全绿、全量重跑绿）
- memory 模块 **202 passed**
- SDK **76 passed**
- `check_contracts` OK / `check_ledger` OK（18 行、51 方法、appends 14+9+4）/ `check_docs` 12-0

## 变异验证（证明测试与门禁承重）

| 变异 | 期望 | 实测 |
|---|---|---|
| 模块判重改回「只看 revision」 | 新测试红 | 红 ✅ |
| `module/config` 的 `kind` 改 `request` | 门禁红 | 红 ✅ |
| `configValue` 加未知关键字 | 门禁红 | 红 ✅ |
| `modules` 去掉 `patternProperties` | 门禁红 | 红 ✅ |
| 删台账 `contract_versions` | 门禁红 | 红 ✅ |
| `impl_state` 改「未实施」 | 门禁红 | 红 ✅ |

## 未关闭的 P2（不阻塞合入）

1. 值侧边缘形态：URL fragment（`#password=`）、多行值（第二行 `Bearer`/PEM）、`?auth=` 这类参数名
2. `check_module_config` 未约束 `params` 无 `id`、`revision` 无 `required` 与 `>=1`
3. 运行期改 `[modules]` 不重推在线模块（下次注册生效，与「热更新」标题有落差）
4. `*_env` 两侧不对称：`core.toml` 接受 `api_key_env`，但 push 按 `secret_key` 拒发（该键永远下发不了，有审计、不泄露）
5. 同时删 `x-vade.rfc` 与 `contract_versions` 仍可绿（单删已红）
6. 无跨仓真 socket 的 A9 端到端用例（静态链路已通，各跳均有用例：core 8、SDK 18、memory 202）
