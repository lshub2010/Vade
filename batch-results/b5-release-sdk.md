# B5：发布产物装不上（release 从不构建 vade-sdk）

分支 `tmp/b5-release-sdk`，基线 `dev_gingshan@1b50a89`。改动只碰
`.github/workflows/release.yml` 与 `sdk/python/pyproject.toml`，未 push、未改 7 个模块仓。

## 1. 问题证据链

| # | 事实 | 证据 |
|---|---|---|
| 1 | 7 个模块 wheel 全部钉死 `vade-sdk==0.1.*` | 逐个读 `Vade-module-*/pyproject.toml:10`，echo/fs/shell/web/model/memory/mcp-bridge **七个全中** |
| 2 | `vade-sdk` 在 PyPI 上不存在 | `https://pypi.org/pypi/vade-sdk/json` → 404 |
| 3 | release.yml 从不构建、不发布 sdk | `grep -n sdk .github/workflows/release.yml` → 零命中（改动前） |
| 4 | release 的产物矩阵没有 sdk wheel | beta.2 release notes 自述「12 个 job 全绿：core 双架构 + 7 个模块 wheel + 客户端 + publish」，没有 sdk |
| 5 | 后果：模块 wheel 装不上 | 下面 `pip` 原文（不是理论风险，是当前 release 的实际状态） |

复现（干净 venv、只用本地 wheel、不联网）：

```
$ /tmp/v5pip/bin/python -m pip install --no-index --find-links /tmp/m5 echo_module
Processing /tmp/m5/echo_module-1.0.0-py3-none-any.whl
INFO: pip is looking at multiple versions of echo-module to determine which version is compatible with other requirements. This could take a while.
ERROR: Could not find a version that satisfies the requirement vade-sdk==0.1.* (from echo-module) (from versions: none)
ERROR: No matching distribution found for vade-sdk==0.1.*
```

用户下载 `echo_module-1.0.0-py3-none-any.whl` 后就是这条报错。**整个 beta 系列的 7 个模块
wheel（28 个资产里的主体）实际上都不可安装**，而流水线全绿——因为 publish 之前没有任何一步
真去装一次自己发的东西。

旁证：beta.3 notes 的「已知缺口」自己写了「真 core↔memory 端到端未进 CI（**模块仓 CI 不装
SDK**，相关用例 skip）」——同一处缺口，只是当时当成可接受的 skip。

## 2. 版本方案：(a) 的强化版，`0.1.0+bNN`

选 **静态基础版本 `0.1.0` + PEP 440 本地版本段**，在 CI 里从 tag 推导：
`v0.1.0-beta.3` → `0.1.0+b03`。没有引入 hatch-vcs。

### 为什么不用推荐的 hatch-vcs (b)

hatch-vcs 会把 tag `v0.1.0-beta.3` 解析成 `0.1.0b3`——合法 PEP 440，但它是 **pre-release**，
而模块钉的是 `vade-sdk==0.1.*`。两个安装器对「通配符 pin 能不能匹配 pre-release」行为**不一致**，
实测：

| 可用 sdk | `uv`（不带 --pre） | `pip 24.0`（不带 --pre） |
|---|---|---|
| 无（= 改动前的 P0） | ✗ | ✗ |
| `0.1.0` | ✓ | ✓ |
| `0.1.0b3` | ✓ 装上了 | **✗** `No matching distribution found for vade-sdk==0.1.* (from versions: 0.1.0b3)` |
| `0.1.0+b03` | ✓ | ✓ |

```
$ /tmp/v5pip/bin/python -m pip install --no-index --find-links /tmp/m5 --find-links /tmp/sdk-wheels-b echo_module
ERROR: Could not find a version that satisfies the requirement vade-sdk==0.1.* (from echo-module) (from versions: 0.1.0b3)
ERROR: No matching distribution found for vade-sdk==0.1.*

$ ... --pre ...                       # 只有加 --pre 才行
Successfully installed echo_module-1.0.0 vade-sdk-0.1.0b3
```

也就是说选 (b) 等于把 P0 从「谁都装不上」改成「**uv 用户能装、pip 用户装不上**」。我改不了
7 个模块仓的 pin（不在本棒范围），不能让发布产物依赖用户恰好用 uv。所以 (b) 出局。

### 为什么不是纯 (a)（就发 `vade_sdk-0.1.0`）

纯 (a) 能装，但 beta.3/beta.4/beta.5 会产出**同名不同内容**的 wheel，只能靠 `SHA256SUMS`
区分，升级路径也说不清（`0.1.0` 装过了，新 beta 的 `0.1.0` 不会被视为更新）。

`0.1.0+bNN` 同时满足三条，已实测：
- 合法 PEP 440，且**落在 `==0.1.*` 内**（pip 与 uv 都解析成功）；
- 每个 beta 一个不同文件名：`vade_sdk-0.1.0+b03-py3-none-any.whl`，升级路径清楚；
- 不碰 build-system、不需要 `fetch-depth: 0`、不依赖 annotated tag。

**补零到两位**不是洁癖：本地版本段按字符串比较，`0.1.0+b12 < 0.1.0+b3`（实测 `Version("0.1.0+b3") < Version("0.1.0+b12")` 为 `False`）。
补零后 `b03 < b12` 成立。代价：beta 到 100 会失效，实际到不了。

本地版本段不能上传 PyPI——**这里不需要**，产物是 GitHub release 资产。

## 3. 改了什么

### `release.yml`

新增 `sdk` job（排在 `modules` 之前），`modules` 加 `needs: sdk`，`publish` 的 needs 补上 `sdk`：

```
core ─┐
sdk ──┼─→ modules (needs: sdk) ─┐
client┘                          ├─→ publish (needs: core, sdk, modules, client)
                                 ┘
```

`sdk` job 步骤：

1. `checkout ref: ${{ env.RELEASE_TAG }}` + setup-python 3.12 + `pip install -U pip build packaging`
2. **从 tag 推导版本**：`base="${tag%%-*}"`，后缀 `-beta`→`b00`、`-beta.N`→`bNN`（补零），
   然后过 `packaging` 两道闸：`Version(ver)`（非法 PEP 440 直接炸）、
   `SpecifierSet("==0.1.*").contains(ver)`（**版本掉出模块 pin 区间就红**，附「先升级模块仓的 pin」）
3. **改写版本号**：`sed` 同时写 `pyproject.toml` 的 `version` 与 `vade_sdk/__init__.py` 的
   `__version__`，再用 `grep -qx` 断言命中——sed 失配（源码字面量被人改过）就红，不会静默发出
   一个版本号对不上的 wheel
4. `cd sdk/python && python -m build --outdir ../../dist`
5. **安装验证**：`python -m venv /tmp/verify` → `pip install --no-index dist/vade_sdk-<ver>-*.whl`
   → `import vade_sdk` 并断言 `__version__` 等于推导值
6. `upload-artifact name: sdk, path: dist/*, if-no-files-found: error`

`modules` job 新增两步：

- `download-artifact name: sdk` → `sdk-dist`，并在 `pip install -U pip build` 之后
  `pip install --no-index --find-links sdk-dist vade-sdk`（依赖解析不了就构建不了）
- **跨仓验证**（本棒核心）：干净 venv + `--no-index` + 只给本地产物，装 `<module>-module`，
  再按 `dist-info/top_level.txt` 导入顶层包（**不能硬编码 `<name>_module`**：`mcp-bridge-module`
  装出来的顶层包是 `mcp_bridge`），最后 `pip check`

### `sdk/python/pyproject.toml`

4 行注释，说明该字面量由 CI 按 tag 改写、别改这一行格式（sed 靠它定位）。

## 4. 本地验证（真实输出）

### 4.1 改动后的安装链（等价于用户下载 release 后安装）

```
$ uv build --out-dir /tmp/rep/wheels      # sdk，版本按 v0.1.0-beta.3 推导为 0.1.0+b03
Successfully built /tmp/rep/wheels/vade_sdk-0.1.0+b03.tar.gz
Successfully built /tmp/rep/wheels/vade_sdk-0.1.0+b03-py3-none-any.whl

$ uv build --out-dir /tmp/rep/m           # echo 模块（模块仓源码未改）
Successfully built /tmp/rep/m/echo_module-1.0.0.tar.gz
Successfully built /tmp/rep/m/echo_module-1.0.0-py3-none-any.whl

$ uv venv /tmp/rep/v --python 3.12
$ uv pip install --python /tmp/rep/v/bin/python /tmp/rep/wheels/vade_sdk-*.whl
Installed 1 package in 4ms
 + vade-sdk==0.1.0+b03 (from file:///tmp/rep/wheels/vade_sdk-0.1.0+b03-py3-none-any.whl)

$ uv pip install --python /tmp/rep/v/bin/python --no-index --find-links /tmp/rep/m --find-links /tmp/rep/wheels echo_module
Installed 1 package in 4ms
 + echo-module==1.0.0

$ /tmp/rep/v/bin/python -c "import echo_module, vade_sdk; ..."
echo import ok
vade_sdk.__version__ = 0.1.0+b03
```

`0.1.0+b03` 在 `pip 24.0` 下同样通过（`Successfully installed echo_module-1.0.0 vade-sdk-0.1.0+b03`，
`pip check` → `No broken requirements found.`）。

### 4.2 把 workflow 里的 `run:` 块抽出来真跑（模拟 Actions）

不是眼审 YAML：用脚本解析 `release.yml`，按顺序执行 `sdk` job 每个 `run` 块
（`${{ }}` 代入、`GITHUB_OUTPUT` 接文件、`PATH` 指向装了 `build`/`packaging` 的 venv），
再执行 `modules` job 的验证块。`RELEASE_TAG=v0.1.0-beta.3`：

```
[sdk] Install build tooling                                    -> exit 0
[sdk] Derive a PEP 440 version from the release tag
sdk version: 0.1.0+b03                                        -> exit 0
[sdk] Stamp the derived version into the package               -> exit 0
[sdk] Build sdk wheel
Successfully built vade_sdk-0.1.0+b03.tar.gz and vade_sdk-0.1.0+b03-py3-none-any.whl
[sdk] Verify the wheel installs and imports on a bare Python
Successfully installed vade-sdk-0.1.0+b03
sdk import ok 0.1.0+b03                                        -> exit 0
[modules / verify]
Processing ./dist/echo_module-1.0.0-py3-none-any.whl
Processing ./dist/vade_sdk-0.1.0+b03-py3-none-any.whl (from echo-module)
Successfully installed echo-module-1.0.0 vade-sdk-0.1.0+b03
import ok: echo-module 1.0.0 | top-level: ['echo_module']
vade-sdk resolved to 0.1.0+b03
No broken requirements found.                                 -> exit 0
```

7 个模块逐个过同一个验证块：

```
echo         import ok: echo-module 1.0.0 | top-level: ['echo_module']        No broken requirements found.
fs           import ok: fs-module 1.0.0 | top-level: ['fs_module']            No broken requirements found.
shell        import ok: shell-module 1.0.0 | top-level: ['shell_module']      No broken requirements found.
web          import ok: web-module 1.0.0 | top-level: ['web_module']          No broken requirements found.
model        import ok: model-module 1.0.0 | top-level: ['model_module']      No broken requirements found.
memory       import ok: memory-module 1.0.0 | top-level: ['memory_module']    No broken requirements found.
mcp-bridge   import ok: mcp-bridge-module 1.0.0 | top-level: ['mcp_bridge']   No broken requirements found.
```

### 4.3 反向用例（守卫真的会红）

```
# tag 跑到模块 pin 区间外：v0.2.0-beta.2 -> 0.2.0+b02
0.2.0+b02 不在模块依赖的 ==0.1.* 区间内，先升级模块仓的 pin
!!! sdk job failed at: Derive a PEP 440 version from the release tag    -> exit 1

# tag 形如 v0.1.0-beta（无编号）-> 0.1.0+b00，构建 + 安装 + 导入全通
sdk version: 0.1.0+b00
Successfully built vade_sdk-0.1.0+b00.tar.gz and vade_sdk-0.1.0+b00-py3-none-any.whl
sdk import ok 0.1.0+b00

# 源码字面量被人改成 0.1.1（sed 不命中）-> grep 守卫红
exit=1 (非零，符合预期)

# tag 形状没法推导（v0.1.0-beta.3.1）：不猜，直接报人话后失败
无法从 tag 'v0.1.0-beta.3.1' 推导 sdk 版本：beta 编号必须是纯数字
!!! sdk job failed at: Derive a PEP 440 version from the release tag    -> exit 1
```

### 4.4 静态检查

```
$ python3 -c "import yaml; yaml.safe_load(open('.github/workflows/release.yml'))"
yaml OK
$ git show --stat --oneline HEAD
80fa406 fix(release): 发布 vade-sdk wheel 并让模块 wheel 依赖可解析
 .github/workflows/release.yml | 122 +++++++++++++++++++++++++++++++++++++++++-
 sdk/python/pyproject.toml     |   4 ++
 2 files changed, 125 insertions(+), 1 deletion(-)
```

## 5. 没有验证的（明确说明）

1. **GitHub Actions 实跑**：本机没有 runner，`run:` 块是抽出来用 bash 跑的，`actions/*`
   的行为（`upload-artifact`/`download-artifact` 的路径、`setup-python` 的镜像、`GITHUB_OUTPUT`
   语义）只按文档假定，没有真跑过。第一次真 tag 需要人盯一次。
2. **tag 触发**：`on.push.tags` 的 `v0.1.0-beta*` 匹配与 `workflow_dispatch` 的 `inputs.tag`
   两条路径都没实跑。
3. **7 个模块仓的 tag 可达性**：`git clone --branch $RELEASE_TAG https://github.com/lshub2010/vade-module-*.git`
   需要 7 个仓库都有同名 tag；本地用的是工作区里现成的模块源码，没有验证远端 tag 是否存在。
   这是原有依赖（改动前就有），但现在它能挡住整个 release（`modules` 依赖 `sdk` 通过后仍可能
   在 clone 处失败）。
4. **未上传任何地方**：没有 push、没有建 release、没有发 PyPI。
5. **publish job 的 flatten 步骤**：sdk artifact 的文件落点（`dist/sdk/*` → `dist/*`）是按现有
   脚本推的，没跑过真实的 `download-artifact` 产物树。

## 6. 遗留风险与后续

- **发布物仍不含 `vade-sdk` 的依赖闭环**：sdk 声明零硬依赖，`vade_sdk` 的传输路径要
  `websockets`/`cryptography`（optional-dependencies `core`）。模块跑起来仍要用户自己装，
  这不在本棒范围，但值得在 release notes 里写一句。
- **模块 pin 该不该继续钉 `0.1.*`**：现在能装是因为 sdk 版本落在区间内；将来主仓到 `0.2.0`
  时，新加的守卫会在 release 上直接红，逼人同步 7 个模块仓的 pin（这是故意的，好过一个静默
  装不上的 release）。
- **同名不同源的 `dist/` 目录**：`modules` job 里 `dist` 是模块产物、`sdk-dist` 是 sdk 产物，
  别合并；`--find-links` 两处都要给。
- **真正堵口的还是「装一次自己发的东西」这条原则**：本次加的验证只覆盖模块 wheel 与 sdk
  的解析/导入，core tarball 与客户端资产依然没有安装态验证。
