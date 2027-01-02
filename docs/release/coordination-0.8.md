# v0.8.0-beta 制品交接

这是操作规程，不是验收记录。目标是**首个 GitHub Release 创建前，就核对最终的 32 个文件**。客户端与服务端分别构建；审核方在本地合并原件，后续托管流程只能复现相同字节。九个仓库的发布不是原子操作。

> **公开范围**：公开仓库的标签、提交和 Actions 不是私密暂存区。[有仓库读权限并登录 GitHub 的人可以下载工作流制品](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/download-workflow-artifacts)。下述流程解决的是 Release 的先后依赖，不保证第一次发布前无人能读到构建结果。若候选必须保密，不能向公开仓推送、打标签或运行此流程。

## 1. 核准来源、触发条件和运行

- 先独立检查所有仓库的默认分支和目标提交，确认没有任何旧触发器会自动创建 Release、重编译或覆盖附件，包括标签推送、手动运行和发布事件。手动工作流必须已存在于默认分支，并由受审版本执行。未经核准不要移动、补打或试推标签。
- 在最终 Core 提交手动运行 `ci.yml`。输入 `module_shas` 为 JSON 对象：键恰好是 `echo`、`fs`、`shell`、`web`、`model`、`memory`、`mcp-bridge`，值为各自已审的 40 位小写 Git 提交号。缺项、重复、缩写或任何测试失败均不得继续。默认 CI 的 `v0.2.0-beta.1` 兼容检查不能替代它。
- 客户端 `contracts/vade` 必须指向同一 Core 提交。运行客户端 `release.yml` 的 `candidate`，不选 `publish`。核验四个安装制品、签名、应用内版本、原生库和清单。保留清单原件与其独立 SHA-256。
- 确认各仓标签均已获准并指向上面的精确提交后，在 Core 的 `v0.8.0-beta` 标签手动运行 `release.yml`。输入 `tag=v0.8.0-beta`、上面的 `ci_run_id` 和 `client_manifest_sha256`。该版本不读取客户端 Release：先核准 CI 和七份标签，再打包 Core `0.8.0-beta`、SDK `0.8.0+b00`、模块 `1.0.0+sdk080b00`。仅调整临时副本。产物 `vade-0.8.0-beta-server` 含 25 个文件和一份 `server-sources.json`，不是最终发行包。
- 这三次候选运行均须首次执行成功（`run_attempt=1`）。如需重试，使用新的运行号并重新核对所有受影响的证据，不混合不同尝试。构建开始前和晋升前都须检查标签没有移动，制品没有过期、被替换或来自其他运行。

## 2. 离线汇总和独立复核

在独立、可信的私有工作目录中准备以下输入，使用受审 Core 工具、Python 3.11+ 和 Git。不要公开原始 API 响应、审核记录或私有目录。任何组件都不得含私钥、邀请、口令、用户数据或调试日志。

- `sources/`：仅含 `Vade`、`vade-client` 和上述七个模块的独立克隆；仓库名大小写见 `tools/checkout_ci_module.py`。各自 HEAD 指向受审提交。自行从可信来源克隆，不能使用交接包附带的 Git 配置或仓库。工具只读提交对象，不核准未提交更改。
- `packet/ci/`：Core 手动候选 CI 的 `candidate-module-shas`。
- `packet/client/`：客户端候选构建的 `vade-client-<完整提交号>-<运行号>`。
- `server-packet/`：与上两项绑定的 `vade-0.8.0-beta-server`。

后三个目录均**恰有三个文件**：`run.json`（单次[工作流运行](https://docs.github.com/en/rest/actions/workflow-runs#get-a-workflow-run)响应）、`artifact.json`（[单个制品元数据](https://docs.github.com/en/rest/actions/artifacts#get-an-artifact)响应）和 `artifact.zip`（原始 ZIP，不得重压）。各仓有权限的审核方分别获取；无需扩展跨仓令牌权限。独立确认仓库、工作流路径、候选阶段、精确提交、运行号、尝试次数、制品 ID 和摘要。离线 JSON 不提供 GitHub 身份认证。检查期间输入保持只读、不可变。

```sh
python tools/beta_handoff.py inspect packet sources --server server-packet > handoff.json
sha256sum handoff.json
```

由独立审核方从已认证的原始输入复算，确认 `schema=2`、九仓版本和全部清单后，通过独立渠道确认交接收据摘要。不能用同一份未经核准的交接包自带的摘要批准它本身。只有带 `--server` 的三方核对才能生成待审汇总。省略该项只做旧的两方核对。

```sh
python tools/beta_handoff.py verify packet sources --server server-packet \
  --reviewed-sha256 "$HANDOFF_SHA256" --stage-out review
sha256sum review/checked/SHA256SUMS
```

`review` 必须是输入目录之外尚不存在的新路径。工具仅复制已校验名单内的固定文件名，不执行包内代码。单卷 ZIP/ZIP64 的中央目录上限 256 KiB，实际条目数依次为 1、5、26，每个 ZIP 的文件总大小和解压总量各限 2 GiB，JSON 解压上限 1 MiB。失败即停止，不要沿用残留输出。

带 `--server` 的 `verify --stage-out` 和 `verify --checked` 都会按受审 Core 提交对象逐字节核对两个 Linux 包的静态文件，不读取工作树改动。范围包括 Core、协议 Python 绑定、SDK、schema、部署模板、锁定的依赖清单、双语指南和安装脚本。只允许已知的版本替换、README 改名以及从打包工具的固定文本生成 `install.sh`。初步 `inspect` 或仅比对摘要不代表已做来源核对。

若只有单份 Linux 原件，可先用独立取得的完整提交号和压缩包 SHA-256 做同样的静态比对（保留原文件名）：

```sh
python tools/check_linux_sources.py sources/Vade "$CORE_COMMIT" "$LINUX_ARCHIVE" --sha256 "$LINUX_SHA256"
```

即使版本号一致，也不能把其他候选的启动器放进原包。**二进制协议库和管理页构建产物不属于本项源码证明**，须另验构建来源和运行行为；本项不证明架构运行、安装成功或获准发布。

对 `review/checked` 中的 32 个文件逐一独立复算、核对来源和安装验证，再次比对首轮受审收据：

```sh
python tools/beta_handoff.py verify packet sources --server server-packet \
  --reviewed-sha256 "$HANDOFF_SHA256" --checked review/checked --checksums-sha256 "$SUMS_SHA256"
```

## 3. 正常使用与回退

没有实际运行证据，不得把静态校验、编译或测试夹具当成安装成功。每项记录操作系统、架构、准确提交、被测原件摘要、真实入口、观察结果与回退结果；一次通过不自动覆盖其他平台或较新制品。

- 从干净目录按入门说明以普通服务账户安装、启动、检查服务和可信配对，区分演示模型与可用的已配置模型。证书或目标身份不匹配须停止，不能静默信任、关闭校验或把凭据印入共享日志。核对重复启动不会覆盖已有数据、升级前可备份和离线恢复。
- Linux 两种架构、原生 macOS Core、WSL2 或 Linux 虚拟机路径分别核验适用的安装与回退。Windows 安装包是客户端，不代表原生 Windows Core。模拟或交叉编译须单列。
- 裸进程和真实容器都要运行。逐模块核对工具清单和正常调用，换容器并复用专属持久卷后仍可按原身份重连（AC-1、AC-9）。检查未初始化重启自动轮换且旧值失效、显式固定值例外、已初始化清理残留、第二实例拒绝共用数据目录（AC-41 至 AC-43）。只解析 Compose 不足以验收。
- 客户端安装、连接、登录、交互、无障碍及回退，管理面和数据面隔离，七个模块和新增功能的正常使用、安全审查及完整需求验收另行留证。Web 必须用实际生产包；Android 的设备验证按当前授权范围执行，不能把未执行项记为通过。

## 4. 首次发布与复现

1. 所有核验通过且获准后，才通过客户端独立流程发布**上述同一批**四个原件和清单，保持预发布状态。不能从相同提交重编译作为替代。
2. 手动运行 Core `promote-beta.yml`，用同一标签及下表三个值，先 `publish=false`。该流程从受审 Core 构建取回 26 个文件，再核对已发布的客户端及其标签、gitlink，复现全部 32 个文件，**不重新构建**。下载 `approved-core` 独立复核通过后，才可按授权用相同输入选择 `publish=true`。

   | 输入 | 来源 |
   | --- | --- |
   | `build_run_id` | 已审交接收据 `server_build.run_id` |
   | `server_receipt_sha256` | `server_build.receipt_sha256`，即 `server-sources.json` 原件哈希 |
   | `checksums_sha256` | 独立核验的 `review/checked/SHA256SUMS` 文件哈希 |

   三个 Actions ZIP 的摘要、交接收据摘要、客户端清单摘要、服务端收据摘要和最终校验文件摘要各自对应不同字节，不能混用。
3. 七个基线模块分别在自己的同名标签运行独立 `promote-beta.yml`，校验后复用 Core 已核验的 wheel、sdist 和模块清单及同一 `checksums_sha256`。可选模块在各自仓中独立核验和发布，保持原有可见性。任何一步失败都停下核对远端状态，不自动覆盖、重打标签、重建或转为稳定版。
