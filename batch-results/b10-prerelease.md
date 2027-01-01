# b10-prerelease 批次结果（正式版被标成 Pre-release）

分支 `tmp/b10-prerelease`，基线 `dev_gingshan@bf36a4a`。只改
`.github/workflows/release.yml`（+ 本报告），未 push，未跑 Gradle/cargo，未动版本号、docs、ci.yml。

## 结论

`publish` job 的 `softprops/action-gh-release` 写死 `prerelease: true`，发正式版
（`v0.2.0`）时 Release 页面也会挂「Pre-release」徽章，不进仓库首页的 Latest release。
现已改为由 tag 形状决定：含 `-` 判预发布，不含判正式版。`v0.2.0` 现在会以正式版发布。

顺带确认：b9 加的 `Resolve release notes` 在 `docs/release/v0.2.0.md` 缺失时是
**硬失败（exit 1）**，不是静默发空 body——不构成 P1，行为符合预期。

## 改动明细

| # | 位置 | 改前 | 改后 |
|---|---|---|---|
| 1 | `publish` 步骤，插在 `Flatten and checksum` 之后（新 320-333 行） | — | 新增 `Decide prerelease flag`（`id: pre`），按 tag 形状输出 `prerelease=true/false` 到 `$GITHUB_OUTPUT` |
| 2 | `action-gh-release.with.prerelease`（原 324 行） | 字面量 `true` | `${{ steps.pre.outputs.prerelease }}` |

新步骤全文：

```yaml
      - name: Decide prerelease flag
        id: pre
        run: |
          tag="${RELEASE_TAG}"
          if [[ "$tag" == *-* ]]; then
            pre=true
          else
            pre=false
          fi
          echo "tag=$tag prerelease=$pre"
          echo "prerelease=$pre" >> "$GITHUB_OUTPUT"
```

`RELEASE_TAG` 用 job 级 `env`（`${{ inputs.tag || github.ref_name }}`，37 行），
所以 `push` 触发和 `workflow_dispatch` 手动指定 tag 两条路径都覆盖到，没有新增
输入、没有新增 job 依赖。

顺序保证：本步骤在 `action-gh-release` 之前，`steps.pre.outputs.prerelease` 在同一
job 内可用；`action-gh-release` 的 input 全为字符串，`"true"`/`"false"` 会被 action
内部转布尔。**没有**写成 `${{ ... == 'true' }}`——那会把表达式结果（仍为字符串
`true`/`false`，但多绕一层且更易被误读）当 input 传下去，属于无谓风险。

## 验证（真跑输出）

### 1. YAML 可解析 + job/步骤结构

```
$ /root/HermesWorkspace/Vade/.venv/bin/python -c "import yaml; ..."
jobs: ['core', 'sdk', 'modules', 'client', 'publish']
job count: 5
- None | id= None | uses= actions/checkout@v4
- None | id= None | uses= actions/download-artifact@v4
- Resolve release notes | id= notes | uses= None
- Flatten and checksum | id= None | uses= None
- Decide prerelease flag | id= pre | uses= None
- None | id= None | uses= softprops/action-gh-release@v2

prerelease input: '${{ steps.pre.outputs.prerelease }}'
make_latest present: False
```

5 个 job 齐全；`prerelease` 已是表达式，不再含字面量 `true`。

### 2. 三个 tag 形状的真跑（与步骤内逻辑同一段 `test`）

```
$ for t in v0.2.0 v0.2.0-beta.1 v0.2.0-rc.1; do if [[ "$t" == *-* ]]; then echo "$t -> true"; else echo "$t -> false"; fi; done
v0.2.0 -> false
v0.2.0-beta.1 -> true
v0.2.0-rc.1 -> true
```

符合规则：只有正式版 `v0.2.0` 落到 `false`。

### 3. `v0.2.0` 缺 release 笔记时的行为（b9 遗留，确认非 P1）

`docs/release/` 里目前只有 `0.0.x`、`0.1.0-beta`、`v0.1.0-beta.*`，**没有**
`v0.2.0.md`，也没有旧的 `0.2.0.md`。把 b9 的解析段原样抽出来跑：

```
$ RELEASE_TAG=v0.2.0 bash -ec '<b9 notes step>'
缺 release 笔记：需要 docs/release/v0.2.0.md（或旧命名 docs/release/0.2.0.md）。发版前先建 docs/release/v0.2.0.md
exit=1
```

结论：是**红**（`publish` 在下载/打包之后、建 Release 之前就失败，不会发出空 body 的
Release），不是静默降级。按约定判 **非 P1**，本棒不改（文件在发布准备阶段创建）。
提醒：真正发 `v0.2.0` 之前必须先建 `docs/release/v0.2.0.md`，否则 `publish` 必红。

## 关于 `make_latest`：不加（有意）

`action-gh-release@v2` 默认 `make_latest: legacy`，语义即 GitHub REST 的「latest =
最近一个非 draft、非 prerelease 的 release」。也就是说：prerelease 天然不会被设为
latest，正式版发布后自然成为 latest —— 正是我们要的行为。

因此**没有**加 `make_latest: ${{ steps.pre.outputs.prerelease == 'true' && 'false' || 'true' }}`：

- 功能上零收益：legacy 已覆盖两种情形；
- 风险非零：多一个 `&&`/`||` 表达式就多一处可能在真实 GitHub Actions 里表现
  与预期不同的写法，且显式值会覆盖 legacy 语义，将来若改成 draft 流程反而要再改。

结论：保留默认，`make_latest` 不出现在 `with:` 里（验证输出已确认 `make_latest present: False`）。

## 未验证项

- **GitHub Actions 实跑**：本地只做了 YAML 解析 + 逻辑抽跑，没有触发真实
  workflow（无 push、无 tag、无 network）。真实 run 里需确认 `$GITHUB_OUTPUT`
  写入、`steps.pre.outputs.prerelease` 的值被 action 正确转布尔、以及 Release 页面
  「Pre-release」徽章是否消失。
- **GitHub 侧 Latest release 归属**：`legacy` 语义由 GitHub 决定，需在真发一次
  正式版后看仓库首页。

## 变更清单

- `.github/workflows/release.yml`：+18 / -1（新增 `Decide prerelease flag` 步骤，
  `prerelease` 改为表达式）
- `batch-results/b10-prerelease.md`：本报告

提交：`6733eb7 fix(release): prerelease 标记改由 tag 形状决定，正式版不再被标预发布`（报告单独一次提交）。
