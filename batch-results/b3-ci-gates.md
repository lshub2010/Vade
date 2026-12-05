# b3-ci-gates 批次结果（三处「假绿」进流水线）

分支 `tmp/b3-ci-gates`。只改 `.github/workflows/ci.yml` 与 `admin-ui/package.json`，
未 push，未动任何既有 job 的结构（只加步骤 / 加 job）。

## 改动

| 文件 | 内容 |
|---|---|
| `.github/workflows/ci.yml` | ① core job 新增 `pytest (SDK)` 步骤（`PYTHONPATH=core:sdk/python:protocol/core/python`，紧接 core pytest 之后、契约门禁之前）；② admin-ui job 在 Install 之后、Build 之前新增 `npm test`，并给 `node-version: "22"` 加了「为什么保持 22」的注释；③ 新增 `modules-contract` job（matrix 7 仓，跑 release tag）。 |
| `admin-ui/package.json` | 新增 `"test": "node --experimental-strip-types --test test/"`。 |

## 改动 1：SDK 76 条测试进 core job

`test_manifest.py` 是 C-03 manifest 契约的唯一自动化守门人（manifest 过冻结 JSON
Schema + 过 core 的 `validate_manifest`），此前不在任何 workflow 里。core job 的
job 级 `PYTHONPATH` 只有 `core:protocol/core/python`，SDK 测试 import 的是源码树里
的 `vade_sdk`，所以在**步骤级**再拼一段 `sdk/python`（不改 job 级 env，避免影响
contract gates 的 import 面）。

本地实测（worktree，复制了 gitignore 的 `protocol/core/python/libvade_protocol.so`）：

```
$ PYTHONPATH=core:sdk/python:protocol/core/python \
    /root/HermesWorkspace/Vade/.venv/bin/python -m pytest sdk/python/tests -q
76 passed in 3.56s
```

## 改动 2：admin-ui 前端测试进流水线

**选了 (b)：保持 `node-version: "22"`，在 test script 里显式开 type stripping。**

理由（两条，第二条是决定性的）：

1. Node 22 的 `.ts` 支持不是没有，是要显式打开。Node 22 文档的 test runner 章节写明：
   默认只匹配 `**/*.test.{cjs,mjs,js}` 等 JS 模式，**除非**传了
   `--experimental-strip-types`，否则不匹配 `**/*.test.{cts,mts,ts}` 与
   `**/test/**/*.{cts,mts,ts}`。所以 flag 是「让 22 看见 .ts」的开关，而不是绕路。
   22.18+ 默认已开，但 CI 拿到的 22.x 小版本不该靠运气。
2. **换 node 大版本会动 `dist`。** admin-ui job 的最后一步是
   `git diff --exit-code -- admin-ui/dist`：dist 是 Node 22 产出的、逐字节提交在
   仓里。把 node 提到 24 等于换了一个构建工具链，产物一旦有一字节差异，红的是
   「dist 与源码不一致」这条与测试无关的门，排查成本远高于一个 flag。

测试代码本身对 22.x 的 strip-types 限制是安全的：`test/*.ts` 只有类型注解、
`import type` 和**带 `.ts` 扩展名**的相对 import（`../src/canvas/state/topologyStream.ts`），
没有 enum / namespace / 参数属性，也没有省略扩展名的 import —— 这三样才是
strip-types 的坑。

步骤位置在 Build 之前：测试挂了就没必要再花时间产 dist，也不该走到 dist 比对
那一步去误报。

本地实测（Node **26.12.1**，测试文件取 `b1-adminui-resync` 的 `test/`，因为本分支
还没有它们 —— 见下方「注意 1」）：

```
$ npm test                        # 用本批改后的 package.json
ℹ tests 10   ℹ pass 10   ℹ fail 0   ℹ skipped 0
```

`--experimental-strip-types` 在 Node 26 上仍是可接受的 flag（不报 unknown option），
所以这条 script 在 22 / 26 上都能跑，本机开发不需要另写一份命令。

## 改动 3：modules-contract job —— 选方案 B（release tag），不选 A / C

```
$ python -c "import yaml;d=yaml.safe_load(open('.github/workflows/ci.yml'));print(list(d['jobs']))"
['core', 't3-e2e', 'admin-ui', 'modules-contract', 'windows']
```

设计：7 仓 matrix，`MODULE_REF: v0.1.0-beta.3`（与 t3-e2e 同一个 ref，发版时一起
bump）；**不装** `sdk/python`，直接 `PYTHONPATH=${{ github.workspace }}/sdk/python`，
测的就是主仓此刻的 SDK 源码；`fail-fast: false`，让 7 个仓各自报红/绿，不被第一个
失败遮住后面。

**为什么是 B，不是 A：** 主仓 CI 依赖 7 个外部仓的 HEAD，等于把主仓的红绿交给别人
的推送节奏——任何一个模块仓一个 typo 就能让主仓全红，且红的原因不在主仓的 diff 里。
CI 稳定性的基本要求是「红了就是我改坏了」。**为什么不是 C（只在 dispatch 跑）：**
它等于承认这条契约永远不自动检查，C-03 的集成面又回到「没人跑」。tag 是不可变
对象，B 在稳定性上和 C 一样安全，但每次 PR 都会自动验一遍「主仓当前的 SDK 还能
不能驱动已发布的模块」——这正是 core 改 manifest / SDK 契约时最先会炸的地方。

配套的一个必要动作：`VADE_CORE_PATH: ${{ github.workspace }}/core`。model 仓的
`tests/test_builtin_parity.py`（与 core 内置 OpenAI 适配器对等）默认取
`MODULE_ROOT.parent/"Vade"/"core"`，CI 的 clone 布局里没有这个路径，不指就会静默
skip。实测这条 env 是承重的：

```
# 不带 VADE_CORE_PATH（clone 在 scratch 下，../Vade/core 不存在）
91 passed, 1 skipped in 3.28s
# 带 VADE_CORE_PATH
94 passed in 4.70s
```

本地把 job 的每一条命令按 CI 的形状跑了一遍（`git clone --depth 1 --branch
v0.1.0-beta.3 <仓>` → `PYTHONPATH=<worktree>/sdk/python VADE_CORE_PATH=<worktree>/core
python -m pytest tests -q`，一仓一个新 clone）：

| 模块仓 | 结果 |
|---|---|
| vade-module-echo | 19 passed |
| vade-module-fs | 70 passed |
| vade-module-shell | 80 passed |
| vade-module-web | 126 passed |
| vade-module-model | 94 passed |
| Vade-module-memory | 198 passed |
| Vade-module-mcp-bridge | 98 passed |
| 合计 | **685 passed, 0 skipped, 0 failed** |

（689 这个分母是各仓 HEAD 的用例数：memory 的 tag 比 HEAD 少 4 条，故 tag 上是 685。
顺手确认了这套 job 不需要 `cargo build` 产 `.so`：SDK 只有在 transport 路径上懒
import `vade_protocol`，7 个仓的测试都不走那条路，省掉每个 matrix 格 3-5 分钟的
cargo。）

## 注意（重要，交接）

1. **前端测试文件不在本分支。** 它们和 `src/canvas/state/topologyStream.ts` 一起
   在 `b1-adminui-resync`（`f39a1a3`），本分支 `admin-ui/test/` 不存在。所以：
   - 本分支单独跑 `npm test` → `Could not find 'test/'`，admin-ui job 会红。
     **这是合并顺序要求，不是配置错误**：admin-ui job 要绿，`b1-adminui-resync`
     必须先合（或与本批同一个 PR 合）。
   - 两个分支都改 `admin-ui/package.json` 的 `scripts`，`git merge` 会在 `test`
     那一行冲突。**取本分支的版本**（带 `--experimental-strip-types`），它是 b1
     版本（`node --test test/`，在 Node 22 上跑不了 .ts）的严格超集。
2. **模块仓自己 CI 的 125 条 skip 没在本批消灭，只在本批被绕过。** 模块仓 CI
   （例：`Vade-module-fs/.github/workflows/ci.yml`）只 `pip install -U pip pytest`，
   不装 SDK，于是 `pytest.importorskip("vade_sdk")` 保护的那些用例（memory 的
   evolve / embed 等）长期 skip。本批的 `modules-contract` 在主仓侧把它们真跑起来
   了，但**模块仓自己的 CI 仍然 skip**——需要另开一批，在各模块仓的 CI 里装
   `vade-sdk`（或 `-e` 依赖 core 的 SDK），把这 125 条变真跑。这是留给下一批的
   明确交接项。
3. `MODULE_REF` 现在在两处（t3-e2e 与 modules-contract）各写一份。没有提到
   workflow 级 `env`，是为了不动既有 job 的结构；发版 bump 时必须两处一起改，
   yml 里已写注释。
4. tag 不存在时 `git clone --branch` 会直接失败（不会静默退 main），与 t3-e2e 的
   既有口径一致。

## 未验证项（本机无法验，以 CI 首跑为准）

- **Node 22 上的真实行为**：本机只有 Node 26，`--experimental-strip-types --test test/`
  在 26 上是绿的；Node 22 上是否同样绿（含 22.x 的 strip-types 对这两个测试文件的
  支持）**未在 Node 22 上验证**。
- **7 个模块仓的远端是否都有 `v0.1.0-beta.3`**：本地 clone 的 7 个仓都有该 tag，
  但远端可达性、tag 是否被移过、GitHub Actions 的拉取权限（私有仓需要 token /
  deploy key）**未验证**。若这些仓是私有的，`git clone https://...` 需要配
  `secrets`，当前写法按 `t3-e2e` 已有的匿名 clone 口径来，未额外加凭据。
- **GitHub Actions 的实际运行**：YAML 语法本地已验（`yaml.safe_load` 通过），
  但 workflow 的真实执行、`setup-node` 解析到的 22.x 小版本、matrix 并行耗时
  **未验证**。
- 本批**没有跑** Gradle / cargo / 完整 core 测试套件；core job 的其它步骤行为未变。
