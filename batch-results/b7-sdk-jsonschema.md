# b7 — SDK manifest 契约测试假绿（74 passed / 2 skipped）

- 分支：`tmp/b7-sdk-jsonschema`，基线 `dev_gingshan@1b50a89`
- 改动文件：`requirements-dev.txt`、`.github/workflows/ci.yml`（**未动** `requirements.txt`，未改任何测试文件）
- 提交：`d2e2d85 fix(ci): 声明 jsonschema 开发依赖，禁止 SDK 契约测试静默 skip`

## 1. 假绿证据（本地复现，不是推断）

`jsonschema` 在改前**不在**任何 requirements 里：

```
$ grep -n jsonschema requirements.txt requirements-dev.txt ; echo rc=$?
rc=1
```

本机 `.venv` 恰好装过 4.26.0（`jsonschema-4.26.0.dist-info`，`Version: 4.26.0`），所以本地全绿；干净 runner 上两条最关键的契约测试静默跳过，而 **pytest 退出码仍是 0**：

```
$ PYTHONPATH=/tmp/blockjs2:core:sdk/python:protocol/core/python \
    /root/HermesWorkspace/Vade/.venv/bin/python -m pytest sdk/python/tests -q -rs
EXIT=0
SKIPPED [1] sdk/python/tests/test_manifest.py:73: could not import 'jsonschema': No module named 'jsonschema'
SKIPPED [1] sdk/python/tests/test_manifest.py:186: could not import 'jsonschema': No module named 'jsonschema'
74 passed, 2 skipped in 1.29s
```

`/tmp/blockjs2/jsonschema.py` 的内容是 `raise ModuleNotFoundError(..., name="jsonschema")`——与「包未安装」在 `pytest.importorskip` 眼里等价（pytest 8.2+ 起 `importorskip` 只对 `ModuleNotFoundError` 跳过，其它 `ImportError` 会变成 failed，因此用普通 `raise ImportError` 造 skip 是错误的复现方式，实测得到的是 `2 failed`）。

被跳过的两条正是 C-03 唯一的自动化交叉校验（两个都是 `jsonschema` 独立裁判）：

- `test_manifest.py:73` → `test_manifest_passes_the_frozen_json_schema`
- `test_manifest.py:186` → `test_ui_pages_pass_the_frozen_json_schema`

（同文件另两条 `importorskip("vade")` 的用例不受影响：`vade` 由 `PYTHONPATH=core` 提供，所以 CI 的 skip 数恰好是 2。）

`core/vade/_jsonschema.py` 是自研 2020-12 子集验证器（core 必须能在裸 Python 3.12 启动），所以 `jsonschema` **只能进 dev 依赖**：SDK 侧用它当与自研实现无关的独立裁判。

## 2. 修法

### 2.1 `requirements-dev.txt`

```
# SDK 契约测试用第三方验证器做独立交叉校验（core 运行时用自研 _jsonschema.py，不依赖它）
jsonschema==4.26.0
```

`requirements.txt` 未动（运行时零新增依赖，裸 Python 可启动性不变）。

### 2.2 `ci.yml` 的 `pytest (SDK)`：把 skip 变成失败

只补依赖不够——下次谁删掉依赖又会静默回 74/2。做法是**单次运行 + 解析 JUnit XML**（不重复跑测试，也不是抓 stdout 文本，后者会被 `-q`/颜色/`-p` 插件改变格式）：

```yaml
        run: |
          set -o pipefail
          python -m pytest sdk/python/tests -q -rs --junitxml=/tmp/sdk-junit.xml | tee /tmp/sdk-pytest.log

          if grep -q '<skipped' /tmp/sdk-junit.xml; then
            echo "::error::SDK 测试出现 skip，契约交叉校验可能未执行（缺 jsonschema 或 protocol/v1/kat.json）"
            grep '^SKIPPED' /tmp/sdk-pytest.log || true
            exit 1
          fi

          for name in test_manifest_passes_the_frozen_json_schema \
                      test_manifest_passes_core_validate_manifest; do
            if ! grep -q "name=\"$name\"" /tmp/sdk-junit.xml; then
              echo "::error::契约测试 $name 没有执行（被 deselect 或改名），C-03 失去守门人"
              exit 1
            fi
          done
```

两点设计取舍：

- **为什么解析 JUnit 而不是 conftest 钩子**：本棒只允许改依赖声明与 CI；加 `pytest_terminal_summary` 要改 `sdk/python/tests/conftest.py`，超出范围。JUnit XML 是 pytest 内建插件产出，比 grep `-rs` 文本稳（`<skipped>` 是结构化字段，不随 `-q`/`-v`/无终端变化）。
- **为什么还要断言两条用例名**：`<skipped` 只覆盖「跳过了」，不覆盖「被人用 `-k`/`--deselect`/改名弄没了」。第二条门禁让「守门人消失」也红。
- **为什么 `set -o pipefail`**：`| tee` 会把 pytest 的非零退出码吞掉，pipefail 把它传上来（实测见验证 D）。
- 门禁是**全量 0 skip**，不只盯 `jsonschema`：`sdk/python/tests/test_pairing.py:24` 在 `protocol/v1/kat.json` 缺失时同样会 `pytest.skip`（2 条 PSK 向量用例），那是同一类假绿，现在一并被拦住。

### 2.3 `modules-contract`：同类风险，同样加门

该 job 存在的意义就是让模块仓里靠 `pytest.importorskip("vade_sdk")` 保护的适配器契约测试真的跑起来。7 仓全部有这种模块级守卫：

```
vade-module-echo/tests/test_server.py:19        importorskip("vade_sdk", ...)
vade-module-fs/tests/test_server.py:38          importorskip("vade_sdk", ...)
vade-module-shell/tests/test_server.py:38       importorskip("vade_sdk", ...)
vade-module-web/tests/test_server.py:38         importorskip("vade_sdk", ...)
vade-module-model/tests/test_server.py:40       importorskip("vade_sdk", ...)
Vade-module-memory/tests/test_evolve_cli.py:19  importorskip("vade_sdk")
Vade-module-mcp-bridge/tests/test_cli.py:15     importorskip("vade_sdk", ...)
```

SDK 一旦 import 不了（例如新增未声明的依赖），这些文件**整份**跳过、pytest 仍返回 0，job 绿着而契约一条没验。所以 `pytest (module)` 用同一套 JUnit 0-skip 门禁（按 matrix 逐仓生效，错误信息带仓名）。

## 3. 验证（全部真跑）

### 验证 A — 正常 0 skip（任务书原命令）

```
$ cp /root/HermesWorkspace/Vade/protocol/core/python/libvade_protocol.so protocol/core/python/
$ PYTHONPATH=core:sdk/python:protocol/core/python /root/HermesWorkspace/Vade/.venv/bin/python -m pytest sdk/python/tests -q -rs
EXIT=0
76 passed in 1.72s
```

`-rs` 无任何 `SKIPPED` 行 → **76 passed, 0 skipped**。

### 验证 B — 门禁在缺依赖时真的红

直接跑**从 ci.yml 抽出来的 run 块**（不是手抄件），用 `yaml.safe_load` 取 `jobs.core.steps[name="pytest (SDK)"].run` 落盘后执行：

```
$ PYTHONPATH=/tmp/blockjs2:core:sdk/python:protocol/core/python bash /tmp/sdk_gate_from_yaml.sh
EXIT=1
SKIPPED [1] sdk/python/tests/test_manifest.py:73: could not import 'jsonschema': No module named 'jsonschema'
SKIPPED [1] sdk/python/tests/test_manifest.py:186: could not import 'jsonschema': No module named 'jsonschema'
74 passed, 2 skipped in 1.32s
::error::SDK 测试出现 skip，契约交叉校验可能未执行（缺 jsonschema 或 protocol/v1/kat.json）
```

同一条 run 块在正常环境：

```
$ PYTHONPATH=core:sdk/python:protocol/core/python bash /tmp/sdk_gate_from_yaml.sh
EXIT=0
76 passed in 3.49s
GATE OK: 0 skipped，两条 C-03 契约测试均已执行
```

对照（证明这不是「本来就红」）：**裸 pytest** 在同样缺依赖下 `EXIT=0`、`74 passed, 2 skipped`。修的正是这个差值。

### 验证 C — YAML 语法

```
$ /root/HermesWorkspace/Vade/.venv/bin/python -c "import yaml;yaml.safe_load(open('.github/workflows/ci.yml'));print('YAML OK')"
YAML OK
```

### 验证 D — pytest 自身失败不被 `tee` 吞掉

把 run 块里的路径改成不存在的目录（pytest 退出 4）：

```
$ bash /tmp/sdk_gate_missing.sh
no tests ran in 0.01s
EXIT=1
```

### 验证 E — `-k` 裁掉一条契约测试会被拦

```
$ bash /tmp/sdk_gate_deselect.sh   # -k "not test_manifest_passes_the_frozen_json_schema"
75 passed, 1 deselected in 1.82s
::error::契约测试 test_manifest_passes_the_frozen_json_schema 没有执行（被 deselect 或改名），C-03 失去守门人
EXIT=1
```

### 验证 F — modules-contract 7 仓（tag `v0.1.0-beta.3`，与 job 同样的 PYTHONPATH / VADE_CORE_PATH / 依赖集）

用 ci.yml 里抽出的 run 块逐仓跑：

| 仓 | 结果 | 门禁 exit |
|---|---|---|
| vade-module-echo | 19 passed | 0 |
| vade-module-fs | 70 passed | 0 |
| vade-module-shell | 80 passed | 0 |
| vade-module-web | 126 passed | 0 |
| vade-module-model | 94 passed | 0 |
| Vade-module-memory | 198 passed | 0 |
| Vade-module-mcp-bridge | 98 passed | 0 |

**合计 685 passed / 0 skipped**，7/7 exit 0。
（父代理此前记录的是 689 条；差异来自仓版本——我用的是 CI 钉的 tag `v0.1.0-beta.3`，父代理那轮跑的是本地工作区/更新快照。两轮都是 0 skip，与本棒结论无关。）

反向验证（memory 仓，遮掉 `vade_sdk`）：

```
$ PYTHONPATH=/tmp/blockvade:$WT/sdk/python ... python -m pytest tests -q -rs     # 裸 pytest
179 passed, 2 skipped ; RAW_PYTEST_EXIT=0        ← 又是假绿

$ PYTHONPATH=/tmp/blockvade:$WT/sdk/python ... bash /tmp/module_gate.sh          # 带门禁
SKIPPED [1] tests/test_embed_server.py:158: could not import 'vade_sdk': No module named 'vade_sdk'
SKIPPED [1] tests/test_evolve_cli.py:19: could not import 'vade_sdk': No module named 'vade_sdk'
::error::MODULE 出现 skip：契约测试可能因缺依赖被静默跳过
GATE_EXIT=1
```

## 4. 未验证项（照实写）

- **GitHub Actions 实跑未验证**：本棒不 push，没有 run id。上面所有 CI 行为都是把 ci.yml 的 `run:` 块原样抽出、在本地用同一解释器/同一 PYTHONPATH 执行得到的；`${{ matrix.module.repo }}` 在本地替换成了占位符。首次真跑需父代理确认两个 job 的日志里 `skipped=0` 且门禁步骤无 `::error::` 输出。
- **Windows job**：`requirements-dev.txt` 新增 `jsonschema` 会被 `windows` job 的 `pip install -r requirements-dev.txt` 一并安装（该 job 只跑 `core/tests`、不跑 SDK 测试，无 skip 风险）；Windows 上的安装可行性未在本机验证（Linux 机器），但 `jsonschema` 及其 `rpds-py` 均为纯 Python/预编译 wheel 的常规依赖。
- **`modules-contract` 的依赖仍是临时安装**（`pip install -U pip pytest pytest-asyncio jsonschema`，未钉版本）：本棒只加门禁不改该 install 行，版本漂移风险仍在（`jsonschema` 未来大版本若改变校验行为，两处都会抖）。建议后续把它改成读 `requirements-dev.txt` 或钉版本。

## 5. 影响面

- `core` job：`pip install -r requirements-dev.txt` 多装 `jsonschema==4.26.0`；`pytest (SDK)` 多写一份 JUnit XML 到 `/tmp`，正常路径行为不变（76 passed 仍是 76 passed）。
- `t3-e2e` / `windows` job：同样从 `requirements-dev.txt` 拿到 `jsonschema`，无副作用。
- `modules-contract` job：`pytest (module)` 多写 JUnit XML；0 skip 时行为不变。

## 6. 返工（第一轮复验后）

### 问题 1：脚本没有显式退出码，全靠 GHA 的 `bash -e`

原脚本只有 `set -o pipefail` + `pytest | tee`。pipefail 让**管道**返回 pytest 的码，但脚本自身最后一条命令是 `grep`/`for`，退出码由它们决定——不带 `-e` 时 pytest 全红脚本仍返回 0。

修法（两个 job 相同，紧跟管道读取，因为任何后续命令都会重置 `PIPESTATUS`）：

```bash
set -o pipefail
python -m pytest ... | tee /tmp/...-pytest.log
rc=${PIPESTATUS[0]}
echo "pytest exit=$rc"
if [ "$rc" -ne 0 ]; then exit "$rc"; fi
```

对照实测（同一注入失败、同一份 junit，**故意不带 `-e`**）：

```
$ bash -c "$(cat /tmp/sdk-run-old.sh)"; echo EXIT=$?    # 修复前
1 failed, 75 passed in 1.46s
OLD SCRIPT EXIT=0          ← 失败被吞

$ bash -c "$(cat /tmp/sdk-run.sh)"; echo EXIT=$?        # 修复后
pytest exit=1
SCRIPT EXIT=1              ← 正确传播
```

modules-contract 同款验证（用等价的最小 `tests/` 目录，避免真 clone 模块仓）：

```
全绿：  pytest exit=0 / SCRIPT EXIT=0
一个失败：pytest exit=1 / SCRIPT EXIT=1
```

### 问题 2：`test_pairing` 的 skip 门禁会不会误红

结论：**不会误红，门禁保留**。三条证据：

```
$ git ls-files -s protocol/v1/kat.json
100644 3a9c95b14d5e9055eac2fac6db9870de4447d5ca 0	protocol/v1/kat.json
$ git log --oneline -1 -- protocol/v1/kat.json
3518627 feat(c1): Rust 协议核心与 C-01/C-02/C-15 契约冻结
```

即 kat.json 是随首个协议提交入库的普通文件（15263 字节），不是构建产物，干净 checkout 里必然存在。`test_pairing.py` 的 `REPO = Path(__file__).resolve().parents[3]` 正好落在仓根，路径不依赖 cwd。

当前 CI 的 SDK 步骤实跑 `-rs` 输出里 SKIPPED 行数为 0（`76 passed`），两条 test_pairing 确实会执行。因此「出现 skip 即为缺依赖/缺夹具」的推断成立，门禁不误红。

### 三条验证的真实输出

A. 正常路径 —— `76 passed`，`SCRIPT EXIT=0`（含 skip 门禁与两条契约测试存在性检查，全部放行）：

```
76 passed, 1 warning in 1.39s
pytest exit=0
FINAL A SCRIPT EXIT=0
```

B. 失败路径（不带 `-e`）—— 见上，`SCRIPT EXIT=1`。

C. skip 分支 —— 从脚本抽出 `grep '<skipped'` 往后的门禁段，分别喂「含 `<skipped` 的 junit」与「真实 0-skip junit」：

```
GATE(skip)  EXIT=1
::error::SDK 测试出现 skip，契约交叉校验可能未执行（缺 jsonschema 或 protocol/v1/kat.json）
SKIPPED [1] sdk/python/tests/test_pairing.py:24: protocol/v1/kat.json is not present
GATE(clean) EXIT=0
```

D. `git ls-files protocol/v1/kat.json` 输出见上（100644, 3a9c95b…）。

### 本轮改动

- `.github/workflows/ci.yml`：`pytest (SDK)` 与 `pytest (module)` 各加 4 行显式退出码传播；SDK 顶部注释补上「kat.json 已入库，skip 无合法触发条件」。
- 未改 `requirements-dev.txt`（第一轮已正确），未改任何测试文件。
- PyYAML 解析通过（`jobs: ['core','t3-e2e','admin-ui','modules-contract','windows']`）；actionlint 本机未装。
