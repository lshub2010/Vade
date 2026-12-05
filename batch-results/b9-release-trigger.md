# b9-release-trigger 批次结果（release 永远触发不了）

分支 `tmp/b9-release-trigger`，基线 `dev_gingshan@91e8e89`。只改
`.github/workflows/release.yml`（+ 本报告），未 push，未跑 Gradle/cargo，未动版本号与 docs。

## 结论

`0.2.0` 发版会静默不触发，因为 `release.yml` 的 `push.tags` 白名单只列了
`v0.1.0-beta` / `v0.1.0-beta.*`。打 `v0.2.0` 时 GitHub 认为这个 workflow 不适用，
**整个 Release 流水线一条 job 都不会起，也不会报错**。现已改成不含版本字面量的
通用模式。

其余三处（`RELEASE_TAG`、`tag_name`、release 标题）本来就是动态的，只有
`body_path` 有一个「文件名跟不跟 tag 走」的隐患，一并处理。

## 硬编码点清单（改前 / 改后）

| # | 位置 | 改前 | 改后 | 说明 |
|---|---|---|---|---|
| 1 | `on.push.tags`（原 13-14 行） | `"v0.1.0-beta"`、`"v0.1.0-beta.*"` | `"v*.*.*"`、`"v*.*.*-*"` | 唯一真正阻断 0.2.0 的地方 |
| 2 | `workflow_dispatch.inputs.tag.description`（原 18 行） | `existing tag, e.g. v0.1.0-beta.1` | `existing tag, e.g. v0.2.0 or v0.2.0-beta.1` | 仅示例文案；原来只举预发布例子，现在正式版也能触发，示例补上正式版形状 |
| 3 | `publish.body_path`（原 299 行） | `docs/release/${{ env.RELEASE_TAG }}.md` | `${{ steps.notes.outputs.body_path }}` | 路径本来已经跟 tag 走，但历史文件名不统一（见下），加了带 `v` / 去 `v` 的回退解析 |

**确认无需改动**（原样保留，已是动态）：

- `env.RELEASE_TAG: ${{ inputs.tag || github.ref_name }}`（30 行）
- `concurrency.group`（26 行）
- `softprops/action-gh-release` 的 `tag_name: ${{ env.RELEASE_TAG }}`（原 296 行）
  ——**没有**写死版本
- release 标题 `name: Vade ${{ env.RELEASE_TAG }}`（原 297 行）——**没有**写死版本
- `prerelease: true` 保留：这条流水线目前只服务 beta；正式版要改这一位，属另一件事，
  本批不动（见「未做」）

## 改动 1：tag 匹配改通用规则

```yaml
on:
  push:
    tags:
      - "v*.*.*"          # 正式版：v0.2.0、v1.0.0
      - "v*.*.*-*"        # 预发布：v0.2.0-beta.1、v0.2.0-rc.1
```

两条都要：`v*.*.*` 覆盖正式版，`v*.*.*-*` 覆盖带 `-suffix` 的预发布；少一条就有一类
tag 静默不触发。GitHub 的 filter pattern 里 `*` 不跨 `/`（`**` 才跨），但可以跨 `.`，
所以 `v*.*.*` 匹配 `v0.2.0`、`v*.*.*-*` 匹配 `v0.2.0-beta.1`。

没有用 `v*`：那会把 `v1`、`vault` 这类 tag 一起卷进来跑 45 分钟的 core 构建。

## 改动 2：body_path 的文件名回退

`docs/release/` 实际是**混合命名**（`ls` 实测）：

```
0.1.0-beta.md          ← 无 v 前缀（README 里引用的就是这个）
0.1.0-beta-notes.md
v0.1.0-beta.md         ← 有 v 前缀
v0.1.0-beta.1.md
v0.1.0-beta.2.md
v0.1.0-beta.3.md
```

原来的 `body_path: docs/release/${{ env.RELEASE_TAG }}.md` 对 `v0.1.0-beta.3` 是能命中的
（`v0.1.0-beta.3.md` 存在），但对只有旧命名文件的 tag 就会在 `publish` 阶段炸；
对 `v0.2.0` 则要求**先建** `docs/release/v0.2.0.md`，否则文件不存在。

新增 `publish` 第一步 `Resolve release notes`（`id: notes`）：先试
`docs/release/<tag>.md`，再回退 `docs/release/<tag 去掉 v>.md`，两者都没有就红并打印
该建哪个文件。不删任何历史文件，也不改 docs。

```bash
primary="docs/release/${RELEASE_TAG}.md"
legacy="docs/release/${RELEASE_TAG#v}.md"
```

后续约定（写进了 workflow 注释）：**新版本发版前必须有 `docs/release/v<tag>.md`**，
例如 `0.2.0` 需要 `docs/release/v0.2.0.md`。回退分支只是为了让老 tag 重跑能过，
不是新版本的常规路径。

## 验证（本地实测）

### 1. YAML 可解析 + tags/jobs 结构

```
$ /root/HermesWorkspace/Vade/.venv/bin/python .b9_check.py
tags: ['v*.*.*', 'v*.*.*-*']
jobs: ['core', 'sdk', 'modules', 'client', 'publish']
notes step: Resolve release notes
body_path  -> ${{ steps.notes.outputs.body_path }}
tag_name   -> ${{ env.RELEASE_TAG }}
rel name   -> Vade ${{ env.RELEASE_TAG }}
OK
```

（`yaml.safe_load` 把顶层 `on:` 解析成 `True`，脚本用 `d[True]` 取的。）

### 2. tag 形状检查（fnmatch，仅近似）

```
  v0.2.0             True
  v0.2.0-beta.1      True
  v0.1.0-beta.3      True
  v1.0.0             True
  v0.1.0-beta        True
  v0.2.0-rc.1        True
  v1                 False
  vault              False
  0.2.0              False
```

**这只验证字符串形状。** GitHub Actions 的 tag filter 语义与 Python `fnmatch` 不完全
相同（GH 用 minimatch 风格，`*` 不跨 `/`），真实匹配行为以 GitHub 文档为准。

### 3. notes 解析脚本的四个分支（真跑 shell）

把 workflow 里的 `run` 原样抽出来，在临时目录造 `docs/release/` 副本执行：

```
PASS tag=v0.2.0         rc=0 body_path=docs/release/v0.2.0.md          # 主路径
PASS tag=v0.1.0-beta.3  rc=0 body_path=docs/release/v0.1.0-beta.3.md
PASS tag=v0.3.0-beta    rc=0 body_path=docs/release/0.3.0-beta.md      # 回退到无 v 前缀
PASS tag=v0.4.0         rc=1 (无输出)                                   # 缺文件时红，报错指向该建的文件
ALL PASS
```

### 4. `steps.<id>.outputs.<name>` 引用完整性

扫描所有 job：引用的 step id 都存在、且对应步骤确实写了 `<name>=` 到 `$GITHUB_OUTPUT`。

```
step-ref check: OK
```

### 5. 改动范围

```
$ git diff --stat
 .github/workflows/release.yml | 34 ++++++++++++++++++++++++++++++----
 1 file changed, 30 insertions(+), 4 deletions(-)
```

## 未验证 / 未做

- **未在 GitHub Actions 上实跑。** 本批不 push，无法验证 tag push 是否真的触发整条流水线，
  也无法验证 `softprops/action-gh-release` 消费 `steps.notes.outputs.body_path` 的实际行为。
- **未打真实 tag 验证触发。** 需要在远端打一个 `v0.2.0-beta.1` 或 `v0.2.0` 才能证明；
  风险点集中在 GH filter pattern 语义（第 2 项仅形状近似）。
- **`actionlint` 未跑。** 尝试从 GitHub Releases 下载 v1.7.7 二进制，网络连续超时/断流
  （`curl (28)` / `(56)`），本机也没有预装；YAML 只做了 PyYAML 解析 + 结构断言。
- **`prerelease: true` 仍写死。** 发正式版 `v0.2.0` 时 release 会被标成 pre-release，
  这不属于「tag 触发」问题，按纪律未改；发正式版前需要单独决定（改成
  `${{ contains(env.RELEASE_TAG, '-') }}` 之类）。**这是 0.2.0 发版前必须处理的另一处。**
- **`docs/release/v0.2.0.md` 尚未创建。** 按新逻辑，`0.2.0` 发版会在 `Resolve release notes`
  这一步红并提示缺文件——这是有意的，不是回归。写 notes 属 docs 改动，本批不做。

## 涉及文件

- `.github/workflows/release.yml`（唯一代码改动）
- `batch-results/b9-release-trigger.md`（本报告）
