# b8 — CI 三处修正：依赖未钉版本、MODULE_REF 双字面量、注释过度承诺

- 分支：`tmp/b8-ci-pin`，基线 `dev_gingshan@2b96ecb`
- 改动文件：`.github/workflows/ci.yml`、本报告（**未动** `requirements*.txt`、未动测试、未跑 Gradle/cargo、未 push）
- 提交：`b3dae4a fix(ci): 钉模块仓测试依赖版本，MODULE_REF 提到 workflow 级消除双字面量`

三处都是上一轮（b3/b7）独立审查指出的真问题，逐条修掉并本地验证。没有一条是靠"看 YAML 觉得对"结案的：第 3 条用钉定的版本组合真跑了一遍两个模块仓。

## 1. `modules-contract` 测试依赖未钉版本

### 问题

`ci.yml` 的 `modules-contract` job：

```yaml
run: python -m pip install -U pip pytest pytest-asyncio jsonschema
```

三个包都不带版本，而同一仓库里的 `requirements-dev.txt` 是钉死的：

```
pytest==9.2.0
pytest-asyncio==1.4.1.post1
jsonschema==4.26.0
```

两个后果：

1. **上游一发布就整批红。** pytest 10 一出现，这个 job 的 7 个 matrix 条目同时变红，红的原因完全不在主仓代码里。这不是假设：pytest 9 现在已经在刷 `CallSpec2` 弃用警告，说明大版本行为漂移是现在进行时。
2. **同一批模块测试在两个 job 里跑不同 pytest。** `core` / `windows` job 装 `requirements-dev.txt`（pytest 9.2.0），`modules-contract` 装 latest，两边对同一份测试的解释可能不一致——出问题时先要排除"版本不同"这个变量，成本白付。

### 改法

选 (a) 显式钉版本，不用 `-r requirements-dev.txt`。理由写进注释了：`requirements-dev.txt` 首行是 `-r requirements.txt`，会把 uvicorn/starlette 等运行时依赖一起装进这个只测模块仓的 job，等于让"主仓运行时依赖漂移"能拖红模块仓测试——正是要切断的耦合。

```yaml
# 版本钉死，与 requirements-dev.txt 同步（改那边记得改这边）：模块仓测试
# 不该被上游新版本拖红。此前这里是 `-U pip pytest pytest-asyncio jsonschema`
# 不带版本，pytest 10 一发布这 7 个 matrix job 会同时红，而红的原因不在主仓
# 代码里；同一批测试在两个 job 里跑不同 pytest 版本也是行为分歧的来源。
# 不用 `-r requirements-dev.txt`：它会 `-r requirements.txt` 把 uvicorn /
# starlette 等运行时依赖带进来，这个 job 只测模块仓，不该跟主仓运行时依赖耦合。
run: python -m pip install -U pip pytest==9.2.0 pytest-asyncio==1.4.1.post1 jsonschema==4.26.0
```

`pip` 仍用 `-U`：pip 自身的版本不影响测试语义，钉它只是给自己找升级负担。

## 2. `MODULE_REF` 两处独立字面量

### 问题

`MODULE_REF: v0.1.0-beta.3` 在 `t3-e2e` 和 `modules-contract` 各写一份，两处注释都写"必须同步 bump"，但同步靠人记。漏一处的结果不是报错，是**一半 job 测旧 tag、一半测新 tag** 的静默错位——正是 CI 最不该有的失败模式（绿着，但验的不是同一个东西）。

### 改法

提到 workflow 顶层 `env:`（`concurrency` 之后、`jobs:` 之前），删掉两个 job 级 `env:` 块。两个 job 级 `env` 块里都只有 `MODULE_REF` 一个变量，所以整块删除等价于"只删那一行"，没有连带丢失其它变量。

```yaml
# 模块仓的发布 tag，全 workflow 唯一定义点。
# 之前 t3-e2e 与 modules-contract 各写一份字面量，靠人记「同步 bump」——漏一处就
# 是「一半 job 测旧 tag、一半测新 tag」的静默错位。提到这里后两处自动同源。
# 发版时随 7 个模块仓的 tag 一起改这一行；tag 不存在 job 就直接失败，不静默退 main。
env:
  MODULE_REF: v0.1.0-beta.3
```

顺带把两处 job 上方"必须与另一个 job 同步 bump"的注释改成指向顶部定义点，否则修完代码留一条自相矛盾的注释。

GHA 的 env 查找顺序是 step → job → workflow，两个 job 里的 `$MODULE_REF`（shell 侧）和 `${{ env.MODULE_REF }}`（表达式侧）都自动解析到顶层值，不需要其它改动。

## 3. 注释里「唯一」过度承诺

`test_manifest.py` 那段注释原文说它是 "C-03 manifest 契约**唯一**的自动化守门人"。实际上 `tools/check_contracts.py` 也校验 schema 文件自身的结构（只是不拿实例去 validate）。改成限定范围的措辞，并把边界写清：

```yaml
# test_manifest.py 是 C-03 manifest 契约 SDK 侧唯一的自动化守门人（manifest
# 过冻结 JSON Schema + 过 core 的 validate_manifest）。注意是「SDK 侧」：
# tools/check_contracts.py 也校验 schema 文件自身的结构，只是不拿实例去
# validate，所以别把这里读成整个 C-03 只有这一道门。
```

这类"唯一"是最容易过期的一类注释：它当时可能对，但一旦有人加了第二道门，注释就从"说明"变成"误导"，而没人会去改注释。

## 4. 验证（全部真跑）

### 4.1 YAML 可解析 + `env` 提升生效

```
$ /root/HermesWorkspace/Vade/.venv/bin/python -c "...yaml.safe_load + 四条 assert..."
top-level env: {'MODULE_REF': 'v0.1.0-beta.3'}
jobs: ['core', 't3-e2e', 'admin-ui', 'modules-contract', 'windows']
t3-e2e job env: None
modules-contract job env: None
OK
```

（`assert` 覆盖：顶层存在、两个 job 级都已无 `MODULE_REF`。）

### 4.2 字面量只剩 1 处

```
$ grep -c 'MODULE_REF: v0.1.0' .github/workflows/ci.yml
1
```

`MODULE_REF` 的全部出现位置（1 处定义 + 3 处 shell 引用 + 1 处表达式引用 + 2 处注释）：

```
19:  MODULE_REF: v0.1.0-beta.3
115:  # MODULE_REF 是 workflow 级 env（见文件顶部），固定到发布 tag：模块协议必须与
143:          git clone --depth 1 --branch "$MODULE_REF" \
145:          git clone --depth 1 --branch "$MODULE_REF" \
196:  # 「未发布的坏改动」是模块仓自己 CI 的责任。MODULE_REF 取 workflow 级 env
237:      - name: Check out ${{ matrix.module.repo }} at ${{ env.MODULE_REF }}
239:          git clone --depth 1 --branch "$MODULE_REF" \
```

### 4.3 没有删掉任何既有 step

基线要求的检查是 `git diff 2b96ecb..HEAD -- ci.yml | grep -c '^-[^-]'` 等于 0。**这条按字面不成立，实际是 11**，原因不是有东西被删错了，而是这三项修法本身就必然产生删除行：

```
$ git diff 2b96ecb..HEAD -- .github/workflows/ci.yml | grep '^-[^-]'
-      # test_manifest.py 是 C-03 manifest 契约唯一的自动化守门人（manifest 过     # 注释改写
-      # 冻结 JSON Schema + 过 core 的 validate_manifest）。PYTHONPATH 比上面多       # 注释改写
-  # MODULE_REF 固定到发布 tag：模块协议必须与 core 同代。发版时随 7 个模块仓        # 注释改写
-  # 的 tag 一起 bump；tag 不存在就失败（顺序错了要立刻知道，不要静默退 main）。     # 注释改写
-    env:                                                                       # env 搬去顶层
-      MODULE_REF: v0.1.0-beta.3                                                 # env 搬去顶层
-  # 「未发布的坏改动」是模块仓自己 CI 的责任。MODULE_REF 必须与 t3-e2e 的那个       # 注释改写
-  # 同步 bump（模块协议与 core 同代），tag 不存在就直接失败，不静默退 main。        # 注释改写
-    env:                                                                       # env 搬去顶层
-      MODULE_REF: v0.1.0-beta.3                                                 # env 搬去顶层
-        run: python -m pip install -U pip pytest pytest-asyncio jsonschema      # 原位替换
```

逐项对账：6 行是被改写的注释（问题 3 和问题 2 的注释同步），4 行是两个 job 级 `env:` 块被搬到顶层（同一对键值在 19 行重新出现），1 行是 `run:` 命令原位换成钉版本版本（`- name: Install test deps` 保留）。

所以改成按意图验证——**step 结构零变化**，这才是"不能删既有 step"的实际含义：

```
$ git diff 2b96ecb..HEAD -- ci.yml | grep '^-[^-]' | grep -Ec '^\-\s+(- name:|- uses:|- run:|- with:)'
0                                   # 没有删掉任何 step 头（name/uses/with）；唯一命中的 run: 是上面那行原位替换
$ 逐 job 比 step 数（baseline vs HEAD）
core               baseline steps=7 now=7 OK
t3-e2e             baseline steps=6 now=6 OK
admin-ui           baseline steps=6 now=6 OK
modules-contract   baseline steps=5 now=5 OK
windows            baseline steps=6 now=6 OK
```

### 4.4 用钉定的版本真跑模块仓

建干净 venv，只装钉定的三个包（与新的 CI 行完全一致）：

```
$ uv venv /tmp/b8env --python 3.12 -q
$ uv pip install --python /tmp/b8env/bin/python pytest==9.2.0 pytest-asyncio==1.4.1.post1 jsonschema==4.26.0
 + pytest==9.2.0
 + pytest-asyncio==1.4.1.post1
 + jsonschema (4.26.0)
$ pip list → pytest 9.2.0 / pytest_asyncio 1.4.1.post1 / jsonschema 4.26.0
```

`PYTHONPATH` 指向主仓源码树（`sdk/python` + `core`），跑两个仓：

**echo @ tag `v0.1.0-beta.3`**（HEAD 就停在该 tag 上，`git describe` = `v0.1.0-beta.3`）：

```
19 passed in 1.03s
```

**memory @ HEAD**（`v0.1.0-beta.3-5-gb281c83`，比 tag 领先 5 个提交）：

```
202 passed in 10.83s
```

**memory @ tag `v0.1.0-beta.3`**（`git archive` 导出到 `/tmp/b8-mem-tag` 跑，不碰原仓工作树）：

```
198 passed in 10.62s
```

### 202 vs 198 的差异原因

memory 本地 HEAD 比 `v0.1.0-beta.3` 领先 5 个提交（`git log v0.1.0-beta.3..HEAD | wc -l` = 5），这 5 个提交里新增了用例，**多出 4 条**。CI 的 `modules-contract` 用 `git clone --depth 1 --branch "$MODULE_REF"`，拿到的是 tag 上的树，所以 CI 里应该是 **198**；本地 HEAD 的 202 只代表"未发布的改动也绿"，不代表 CI 数字。

两个数都记下来，是因为下次有人看到 CI 报 198 而本地报 202 时，这行解释就是现成的答案——否则会被当成"CI 少跑了 4 条"的漏测来查。

### 4.5 按 CI 真实 env 复跑一遍

上面 4.4 的 `PYTHONPATH` 多了 `core`（按任务给的命令）。CI 里这个 job 的 `PYTHONPATH` 只有 `sdk/python`、另设 `VADE_CORE_PATH`，所以用 CI 原样 env 再跑一次，排除"本地多挂了一个路径才绿"的可能：

```
$ PYTHONPATH=.../sdk/python VADE_CORE_PATH=.../core pytest tests -q -rs   # echo
19 passed in 0.97s

$ 同上                                                                    # memory @ tag
198 passed in 10.70s
```

两次都没有 `SKIPPED` 行——这点要紧：这个 job 把任何 skip 都判失败（防止 `importorskip("vade_sdk")` 静默跳过契约），如果钉版本后 SDK import 不到，`-rs` 会立刻显形而不是变成绿。

### 4.6 `git diff --stat`

```
$ git diff --stat 2b96ecb..HEAD
 .github/workflows/ci.yml | 36 +++++++++++++++++++++++++-----------
```

（本报告单独一个提交，见 §5。）

## 5. 没能验证的部分

- **GitHub Actions 实跑。** 没有 push、没有 runner，本地只能证明 YAML 结构正确、env 提升按 GHA 语义生效、钉定版本组合能让两个模块仓全绿。真正的 `modules-contract` 7 个 matrix 条目（fs/shell/web/model/mcp-bridge 四个仓本地没跑）要等 CI 跑过才算数。
- **pytest 9.2.0 在 GHA 干净 runner 上的行为。** 本地是 3.12 + 同版本包，理论上一致；但 runner 的系统 pip/pip 版本、缓存（`setup-python` 的 pip cache 依赖 `cache-dependency-path`，这个 job 没配 cache）都可能带来差异。
- 未跑 Gradle / cargo（按纪律），所以 `t3-e2e` 与 `windows` 的 core 构建路径没被这次改动触及也没被验证。
