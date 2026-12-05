# b6-docs-truth 批次结果（文档校准：LEDGER 契约计数 / ALPHA 待办现状）

分支 `tmp/b6-docs-truth`，基线 `dev_gingshan@1b50a89`。**只改 `docs/` 下的 .md**，不 push。

## 结论

- `tools/check_ledger.py` → `ledger: OK (18 RFC rows; rpc 1.9.0 51 methods in 3 directions, events 2.0.0 34 entries, 34 error codes, appends 14+9+4)`。
- `docs/check_docs.py` → `合计 12 项，失败 0 项`。
- `git diff --stat` 只有 `docs/ALPHA.md`、`docs/rfc/LEDGER.md`。
- **有一处与工单给的数不同**：服务端全量不是 1763，而是 **1772 passed**（同提交 `--collect-only` 在两个仓都是 1772）。文档写的是实测值，1763 的差异记在文末。

## 一、LEDGER §1（文档说 X / 实际 Y / 改成 Z）

| 位置 | 文档原话 | 实际（我自己读 `schema/*.json` 算的） | 改成 |
|---|---|---|---|
| §1 C-05 顶部 version | **1.8.0** | `rpc.json.version = 1.9.0` | **1.9.0** |
| §1 C-05 方法数 | ui_to_core 37 / core_to_module **7** / module_to_core 6，合计 **50** | 37 / **8** / 6 = **51**（`module/config` 是第 14 块，core_to_module 因此 7→8） | core_to_module **8**，合计 **51** |
| §1 f15 行 | 「顶部现 **1.8.0** 是 0.0.3 `model/discover` 的 append」 | 顶部 1.9.0 = 第 13 块（model/discover 1.8.0）+ 第 14 块（module/config 1.9.0） | 「顶部现 **1.9.0** 由第 13、14 块叠加，与 f15 无关」 |
| §1 model/discover 行 | 「（C-05 **1.8.0**）」 | 块级 1.8.0，顶部已 1.9.0 | 「C-05 **块级** 1.8.0，顶部现 1.9.0」 |
| §1 服务端测试 | 首值 **1557 passed**（2026-11-22） | 本机 1772 passed（2026-12-04） | 首值改为 **1772**，1557/1203/… 全部保留为历史 |
| §2 表注 | 「全部 **16** 份 RFC」 | 18 份（`check_ledger` 18 RFC rows） | **18** |
| §2 表注 | 「C-05 现 **1.7.0**」 | 1.9.0 | **1.9.0** |
| §2 RFC-0018 行 | 列错位：append 版本列写的是 schema 路径，测试数列写「未实施」 | 该 RFC 已实施：C-05 1.9.0（第 14 块）+ C-18 1.2.0；测试数 core 1669+/模块 202/SDK 76 | 补 append 版本格；「未实施」删除；其余三格归位（`check_ledger` 只读 cells[0]/[2]/[-1]，不受影响） |
| §4-2 | 「三方向合计 **50**」 | 51 | **51**，并补「`module/config` 在第 14 块」 |
| §4-3 | 「**13** 是 rpc.json 的块数；三文件合计 **25** 块」 | rpc 14 块、events 9、manifest 4 = **27** | **14** / **27** |
| §4-4 | 「顶部 1.3.0→**1.8.0** 共存」 | 1.9.0 | 1.3.0→**1.9.0** |
| §4-7 | 「现状：rpc.json **13** 块、manifest **3** 块」 | rpc 14、events 9、manifest 4 | **14** / **4** |
| 页首 | 重跑命令只有 Windows 路径 | Linux 直接 `python tools/check_ledger.py` 即可（纯 stdlib） | 追加 Linux 形式；快照基线补 2026-12-04 复算记录 |

未动的：`§3` 机器事实块（本来就与 schema 一致：1.9.0 / 51 / 34 / 34 / 14+9+4）、`§2` 另外 17 行、`§4` 各条历史叙述（只改数字与出处）。

## 二、ALPHA §九 逐条核实

| 条目 | 文档原话 | 核实结果 | 处理 |
|---|---|---|---|
| T1 连接状态指示 | 「已接 `ConnectionStateHost`…四组 desktopTest」 | **本仓不可核实**：无 `Vade-client` 仓；且 §三 A1-3 / §八 D3 仍写「顶栏不绑 `RealSessionState`、会话中段无指示」——**文档自相矛盾** | 现状改为「本仓不可核实 + 与 A1-3/D3 矛盾」，指出需在有客户端仓的机器收口；D3 加备注 |
| T2 重启恢复 e2e | 「后端 `test_shutdown_restart.py` 3 项通过」 | 文件真实存在但路径是 `core/tests/**integration**/test_shutdown_restart.py`；3 条 ✓，**本人复跑 3 passed**。客户端 `RealCoreRestartSnapshotE2ETest` + 「CI 已通过」不可核实 | 订正路径、写实测；客户端半边标不可核实；「仍缺录屏」保留 |
| T3 真模型工具 e2e | 「`t3_model_tools_e2e.py`（**manual-only**）」 | 文件在；**但已不是 manual-only**：`ci.yml` 有独立 `t3-e2e` job 直接跑它。「29 项断言 PASS」本轮未复跑（需模块检出 + Rust 绑定） | 改为「pytest 不收 / CI `t3-e2e` 跑」；29 项标为「此前记录，本轮未复跑」 |
| T4 双 attach 收口 | 「已验收…（29 passed 批次）」 | 两条判据在 `core/tests/session/test_attach_reentry.py` 真实存在；**本人复跑该文件 5 passed**。「29 passed 批次」查无出处。§八 D10 仍列为未收口（客户端侧） | 改为「core 机制已验收（5 passed）；客户端接线本仓不可核实」；D10 加备注 |
| T5 wasm 配对 | 「已实现（待 CI/真机）」 | core 测试文件在，**本人复跑 6 passed**；客户端 `BrowserTokenPairingTest` / 真 wasm 不可核实 | 改「core 已实现并复跑；客户端/真机待复核」 |
| T6 取消排队出网 | 「已验收（core + 客户端真 core e2e）… CI 45926114875」 | core 两条判据在 `core/tests/session/test_queue.py` 真实存在；CI run 与客户端 e2e **本仓无法复核** | 拆成「core 已验收 / 客户端不可核实」，run 判据原文保留作历史 |
| T7（新）admin-ui 拓扑 resync | — | `topology-stream.test.ts` 6 + `topology-wiring.test.ts` 4 = **10**；**本人 `npm test` → 10 passed / 0 fail** | 新增，写实测 |
| T8（新）G5 抓包真驱动 `tools/call` | — | `test_g5_wire_capture.py` 3 条，主用例经 `app.router.call` 真发 `tools/call`，两层阳性对照 + 明文阴性对照；**本人复跑 3 passed** | 新增，写实测 |
| T9（新）admin 洪水限流 + 布局落库 | — | `test_admin_flood_and_layout.py` 9 条；**本人复跑 9 passed** | 新增，写实测 |
| T10（新）CI 覆盖缺口 | — | `ci.yml`：`modules-contract` job（7 仓矩阵、`MODULE_REF` tag、注释记 689 条）、core job 增 `pytest sdk/python/tests`（76 条）、`t3-e2e`、`admin-ui` **均存在**；**绿不绿无 Actions 访问，未核实** | 新增，只写「job 存在」，不写「CI 绿」 |

### 证据不存在 / 不能当证据的

1. `core/tests/test_shutdown_restart.py`（ALPHA T2 原路径）—— 不存在，实际在 `core/tests/integration/`。
2. 客户端侧全部声称（`ConnectionStateHost`、`RealCoreRestartSnapshotE2ETest`、`BrowserTokenPairingTest`、`RealCoreE2ETest.realCoreQueueCancel…`、`ToolCardProjectionTest`）—— 本工作区无 `Vade-client` 仓，**一律标不可核实，未改成已完成**。
3. T4 的「29 passed 批次」—— grep 无出处。
4. CI run `45926114875`、`t3-e2e`/`modules-contract` 的实际绿色 —— 无网络/Actions 访问，未核实。

### 没动（及原因）

- §三 A1–A6 的 `[x]` 与客户端证据路径：客户端仓不在盘，按「③亲自复跑过」口径不能改判，保留原文。
- §八 D1/D2/D4/D6/D7/D9 等历史缺陷条目：只加 D3/D8/D10 的交叉备注，条目本身不删不改判。
- §七 N7 改了（见下），因为原文「`ui/blob.token` RPC 不存在 / RFC-0016 已 proposed / 实施未排」被代码直接推翻。
- ALPHA §一/§五 的「35/35」客户端口径：只把「rpc 现为 1.7.0 / 49 方法」改成 1.9.0 / 51，35/35 保留并标注为 2026-11-15 客户端口径。

## 三、其它已校准的过期断言

| 位置 | 文档说 | 实际 | 改成 |
|---|---|---|---|
| §七 N7 | 附件上传「`ui/blob.token` RPC 不存在；RFC-0016 已 proposed，实施未排」 | RFC-0016 已实施：C-05 1.7.0（第 12 块），`core/vade/blob/rpc.py` 的 `BlobTokenRPC`，真 socket e2e `test_blob_token_ws.py` | 「core 侧已落地，客户端接线本仓不可核实」 |
| §八 D8 标题 | 「T5 已修，待 CI/真机复核」 | core 已复跑 6 passed | 「core 已修并复跑，客户端/真机待复核」 |
| §三 A6-1 | 「2026-11-22 基线 1557」 | 1772（2026-12-04） | 当前基线 1772；引用的旧 ledger 输出标注为 2026-11-15 快照 |
| §二 估时段 | 「现为服务端 1557 passed…客户端 1442 tests」 | 1772；客户端 1442 与 A6-2 的 1467 自相矛盾 | 改为 1772，并把 1442/1467 的冲突就地标注 |
| §三 A6-2 | 「当前基线 1442」但同条证据写 tests=1467 | 差 25，客户端仓不在盘无法裁定 | 保留两个原数 + 标注，不擅自选一个 |
| §九 表尾 | — | T1↔D3、T4↔D10 两处自述相反 | 新增「§九 与 §八 的交叉核对」段，保留编号 |
| 文末校准依据 | 只有 2026-11-15 / 2026-11-22 | — | **追加** 2026-12-04 段（不覆盖旧行） |

## 四、验证（真实输出）

```
$ PYTHONPATH=core:protocol/core/python .venv/bin/python -m pytest core/tests -q
1772 passed, 10 warnings in 510.26s (0:08:30)

$ .venv/bin/python tools/check_ledger.py
ledger: OK (18 RFC rows; rpc 1.9.0 51 methods in 3 directions, events 2.0.0 34 entries,
34 error codes, appends 14+9+4; impl paths verified, statuses verified, acceptance tables recounted)

$ .venv/bin/python tools/check_contracts.py
contracts: OK (C-03/C-04/C-05/C-06/C-18 frozen, 34 error codes, config metadata complete, …)

$ .venv/bin/python docs/check_docs.py
合计 12 项，失败 0 项。

$ pytest core/tests/e2e/test_g5_wire_capture.py core/tests/admin/test_admin_flood_and_layout.py \
    core/tests/session/test_attach_reentry.py core/tests/transport/test_ui_session_browser_token.py \
    core/tests/integration/test_shutdown_restart.py -q
26 passed, 1 warning in 21.43s

$ cd admin-ui && npm test
ℹ tests 10   ℹ pass 10   ℹ fail 0
```

前提：本 worktree 的 `protocol/core/python/libvade_protocol.so` 是 gitignored 的，缺它连收集都过不了（`OSError: cannot open shared object file`）。本轮从 `/root/HermesWorkspace/Vade/protocol/core/python/` 复制同源预编译产物，未跑 `cargo build`。

## 五、数字不一致（未擅自抹平）

1. **1763 vs 1772**：工单说父代理本轮跑出 1763。本机在同一提交 `1b50a89` 上：全量 **1772 passed**，`--collect-only` 在 `b6-docs-truth` 与主仓**都是 1772 tests collected**。差 9 未复现，文档写 1772 并注明 1763 的来源，交由父代理判断。
2. **客户端 1442 vs 1467**：ALPHA A6-2 同一条内两个数，客户端仓不在盘，无法裁定，保留双数 + 标注。
