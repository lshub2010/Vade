# v0.10.0 发版核对单

本页供发版人使用。[发行说明](v0.10.0.md)供安装者阅读。下列步骤仅描述流程，验收结果和提交号以本次 PR 及对应运行记录为准。

**不要通过推送标签来试构建。** 主仓 [release.yml](../../.github/workflows/release.yml) 排除 `v0.10.0` 标签推送，只接受在该标签上手动发起的稳定版发布。成功后会公开正式版。旧的 `beta`、`beta.1` 候选与晋升工具只适用于各自的版本。

## 1. 固定输入

1. 完成 `dev_gingshan` 到 `debug` 的复审，记录最终 Core 提交号。核对九个仓库的同名标签、已有 Release 和自动触发器。遇到已存在的不同提交或附件时停止，保留原记录。
2. 在该提交的全新检出中运行以下命令。将第二行命令的完整 JSON 用作 [ci.yml](../../.github/workflows/ci.yml) 的手动输入 `module_shas`。选择包含该提交的准确分支，核对运行的 `head_sha`，保存成功运行和 `candidate-module-shas` 回执。常规推送和 PR 测试仍使用旧模块做兼容检查。

   ```bash
   python tools/stamp_sdk_version.py --pin v0.10.0
   python tools/stamp_sdk_version.py --module-shas v0.10.0
   ```

3. 对照 [生产复审索引](production-review.zh-CN.md) 记录目标系统、客户端和真实模型的验收结果。若 Core 或任一模块提交改变，重新对齐输入并运行受影响的测试。模块源码的发行版本和 SDK 依赖必须与主仓锁定值一致。

## 2. 在隔离目录试构建

仅在可丢弃的干净副本中操作，使用 Python 3.12、独立虚拟环境、Node.js 22 和 Rust stable。先在 `admin-ui` 运行 `npm ci && npm test && npm run build`，再按工作流构建两种架构的协议库。以下示例在 Core 副本根目录运行，`SO_X64`、`SO_ARM64` 为对应的绝对路径。稳定版直接核对 SDK、Core 和模块源码中的版本号，拒绝旧占位符。

```bash
set -euo pipefail
out="$(mktemp -d)"
helper="$PWD/tools/stamp_sdk_version.py"
tag=v0.10.0
python "$helper" "$tag" "$(python "$helper" --pin "$tag")"
tools/package_core.sh 0.10.0 x86_64 "${SO_X64:?}" "$out/core"
tools/package_core.sh 0.10.0 aarch64 "${SO_ARM64:?}" "$out/core"
mkdir "$out/dist"
cp "$out"/core/*.tar.gz "$out/dist/"
python -m build --outdir "$out/dist" sdk/python
python -m pip install --no-index --force-reinstall "$out"/dist/vade_sdk-*.whl
```

把七个模块按上一步 JSON 的完整提交号分别检出到 `$out/modules/<模块名>`。每个目录须是独立的临时 Git 克隆。接着在同一个 shell 中执行以下步骤，脚本会拒绝提交号不符、有额外文件或元数据不符的输入。

```bash
for m in echo fs shell web model memory mcp-bridge; do
  (
    cd "$out/modules/$m"
    python "$helper" --stage-module "$tag" "$m" --disposable-clone
    python -m build --outdir "$out/dist"
    cp manifest.json "$out/dist/$m-manifest.json"
  )
done
python -m venv "$out/verify"
"$out/verify/bin/python" -m pip install --no-index --only-binary=:all: "$out"/dist/*.whl
"$out/verify/bin/python" -m pip check
(cd "$out/dist" && sha256sum -- * > ../SHA256SUMS)
```

核对 25 件服务端制品，包括两个 Core 归档、八套 wheel 和源码包、七份模块清单。逐模块执行已安装包的 `--check` 并按 JSON 比对清单。分别在目标机验证安装、TLS、双监听隔离、重启与冷备恢复。Linux x86_64 可用归档的虚拟环境运行 `tools/smoke_linux_service.py`，参数为解压安装目录。保留源提交、工具链和校验和，避免把本地摘要用作后续重新构建的制品证明。

## 3. 客户端与正式发布顺序

1. 在客户端仓完成稳定版工作流复审。确认 `vadeVersion=0.10.0`、Android 构建号递增、`contracts/vade` 指向最终 Core、原生协议库齐全，核验正式签名和从已有安装升级的行为。验证 Android、Windows 和 Web 候选，留存提交和摘要。不得混入旧 Beta 或调试签名包。
2. 在正式发布窗口，合并七个模块和客户端的 `release/v0.10.0 → main` PR。主仓按 `dev_gingshan → debug → main` 合并。使用 merge commit 或快进，保留候选提交的历史。任一 main 发生额外变化时，合并更新后重新核对受影响的提交、模块锁和客户端 gitlink。不要强推、变基或压缩候选历史。
3. 经授权后，在九个仓库分别为已核准的精确提交创建 `v0.10.0` 标签。Core 标签必须指向客户端 gitlink 与手动 CI 使用的同一个提交。main 可以多一个合并提交，但必须包含标签提交且文件树完全相同。发布前可在主仓运行 `GH_TOKEN` 已配置的 GitHub CLI 环境中的 `python3 tools/stable_release.py sources "$CORE_SHA" "$CLIENT_SHA"`，逐仓核对树与历史。
4. 先在客户端按其说明晋升已核验的四个客户端文件和清单。主仓选择 `v0.10.0` 标签运行 `release.yml`，提供 `tag=v0.10.0`、手动 CI 的 `ci_run_id` 和已独立复核的 `client_manifest_sha256`。工作流核对 CI 回执、九仓来源、客户端文件名和摘要。发布后复核实际附件与校验和，再决定生产切流。失败时先确认已公开的状态，不覆盖已有制品。
