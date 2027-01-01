# Vade（偕行）

[English](README.md) | 简体中文

Vade 是一个以模块为主的 Agent 运行时。Core 负责接入鉴权、路由、会话和轮次循环，以及密钥、策略与审计。
模型、工具和记忆可独立运行。[Android、桌面与 Web 客户端](https://github.com/lshub2010/vade-client)
单独建仓。本仓的 `admin-ui/` 是管理前端，不是聊天客户端，也不是工具模块。

> Vade 取自拉丁语 `vade mecum`（与我同行）；「偕行」取自《诗经》「与子偕行」。

> [!WARNING]
> 本页描述开发树，不是发布公告。先备份再测试。使用[发行产物](https://github.com/lshub2010/Vade/releases)
> 前请核对同一标签下的架构、校验和及已知限制。候选包、本地构建或已有工作流都不能证明已正式发布、签名或可用于生产。

## 在本机启动 Core

以下以 Linux x86-64 源码检出为例。准备 Python 3.12、支持 `protocol/core/Cargo.lock` 的稳定版 Rust（1.89 或更高） 和本机链接器。
在要测试的版本根目录执行。原生库不随源码提交，必须与同一版本的 Python 绑定放在一起。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
(cd protocol/core && cargo build --locked --features uniffi-runtime --lib)
cp protocol/core/target/debug/libvade_protocol.so protocol/core/python/
export PYTHONPATH="core:protocol/core/python"
.venv/bin/python -c "import vade, vade_protocol; print(vade.__version__)"
```

若要使用管理前端，另用 Node.js 22 和 npm 执行 `(cd admin-ui && npm ci && npm run build)`。
缺少构建产物时可能只能访问管理 API 和 JSON 发现接口。此步骤不会打包或托管 Web 聊天客户端。

为本机测试**新建** `core.toml`。不要覆盖已有配置，也不要复用真实数据目录。模拟模型不会请求外部模型服务。

```toml
[core]
listen = "127.0.0.1:8443"
admin_host = "127.0.0.1:8444"
data_dir = "./data"

[llm]
provider = "mock"
```

```bash
PYTHONPATH="core:protocol/core/python" .venv/bin/python -m vade --config core.toml --strict
```

- `http://127.0.0.1:8443/healthz` 用来检查数据面监听，不能证明 Agent 已经跑完一轮。
- 在客户端连接页输入地址和启动横幅的 `purpose=browser` 一次性码，**600 秒**有效。若标准输出会被记录或共享，
  启动时使用 `--no-pair-banner`。不要把有效码写进网页 URL、截图或工单。
- 管理面独立监听，默认 `127.0.0.1:8444`。浏览器会话可按 Origin 和 CSRF 规则提交数据面请求，
  不能据此执行受保护的管理写操作或批准高风险操作。详见[配对说明](docs/PAIRING.md)。
- 非回环监听必须配置 TLS。Linux 主机部署、证书和备份见[部署指南](docs/DEPLOYMENT.zh-CN.md)。
  容器要走[单独的归档校验和 TLS 配置](deploy/README.md)，不能照搬主机模板。

## 连接模型

修改现有 `[llm]` 的 `provider = "mock"`，不要重复声明配置段。

| 模式 | 配置 |
|---|---|
| `openai_compatible` | `base_url` 填服务商 API 根地址，`model` 填模型 ID，`api_key_env` 只填保存密钥的**环境变量名**。内置兼容适配器会追加 `/chat/completions`。 |
| `module` | 单独启动模型模块。`model_module` 可固定模块，否则在符合条件的实例中按优先级选择。设 `fallback_to_builtin = false` 禁止回退。 |

## 模块

**一个模块一个独立仓。** 新工具、服务商对接、上游专属逻辑和数据存储都放在相应模块仓，借助 SDK 与同源生成的清单注册。
若缺少通用协议能力，先做 RFC、契约和测试审查，不在 Core 硬编码某个模块。已有的内置兼容适配器（FR-6.2）
和通用 `MemoryPort` 不意味着可以把模块业务实现放回 Core。

| 模块仓 | 能力与边界 |
|---|---|
| [echo](https://github.com/lshub2010/vade-module-echo) | `echo`、`add`、`sleep`、`boom` 和示例模块页 |
| [fs](https://github.com/lshub2010/vade-module-fs) | 受限目录内的 `fs_list`、`fs_stat`、`fs_read`、`fs_search`，以及高风险 `fs_write`、`fs_delete` |
| [shell](https://github.com/lshub2010/vade-module-shell) | `shell_which` 和高风险 `shell_exec`；工作目录与超时限制不等于沙箱 |
| [web](https://github.com/lshub2010/vade-module-web) | `web_fetch`、`web_head` 和默认关闭的 `web_search`（须配置搜索后端） |
| [model](https://github.com/lshub2010/vade-module-model) | OpenAI 兼容的 `chat` 模型通道，不执行工具调用 |
| [memory](https://github.com/lshub2010/Vade-module-memory) | `remember`、`recall`、高风险 `forget`、私有记忆 RPC 和可选演进 |
| [mcp-bridge](https://github.com/lshub2010/Vade-module-mcp-bridge) | 按配置桥接 stdio / HTTP 上游工具；未知风险按高风险处理 |

1. 每个模块使用独立源码、虚拟环境和测试。安装经过校验且符合本模块 `pyproject.toml` 约束的 SDK wheel。
   SDK 源码占位版本不是发行版本。先跑 `--check` 和模块文档中的独立示例。独立调用不经过 Core 审批。
2. 联机需配套的 C-01 绑定、独立持久化身份、Core 白名单登记及核实过的 Core Noise 公钥。
   原始 `v0.2.0-beta.1` SDK 需预先登记；可选模块邀请需 Core 与 SDK 同时支持，见[部署指南 §9](docs/DEPLOYMENT.zh-CN.md)。
3. 记忆演进默认关闭。需本地明确启用、SDK 支持并获授相应事件订阅。依赖模型的路径还要在模块侧单独配置模型。
   技能提案仍需人工审核。桥接进程状态、上游服务健康与已注册工具列表不是同一件事。

[模块索引](modules/README.md)说明目录边界和五道交付门禁。模块进程需要独立监督；一次注册成功不代表已实现重启恢复。

可选的[本机安装](docs/rfc/RFC-0031-local-module-install.md)仅限运维预审、独立锁定摘要的离线模块。已登记设备上的管理员复核后，Core 启动独立进程并验证自动接入。该进程拥有 Core 服务账户权限，**并非安全沙箱**。浏览器仍只读。

## 验证当前检出

```bash
.venv/bin/python docs/check_docs.py
.venv/bin/python tools/check_contracts.py
.venv/bin/python tools/check_ledger.py
PYTHONPATH="core:protocol/core/python" .venv/bin/python -m pytest core/tests -q -rs
PYTHONPATH="core:protocol/core/python:sdk/python" .venv/bin/python -m pytest sdk/python/tests -q -rs
```

还要用同版本的实际模块和客户端进行联调，单列跳过项。Linux x86-64 回环测试不能代表 Linux ARM64、容器、
跨机、Android 真机、Windows 或 macOS 桌面以及 Web 浏览器。Core 的进程保护以 Linux 为主，macOS 有受限的
降级路径。**此版本不支持在原生 Windows 上启动 Core**，这与 Windows 桌面客户端是不同的目标。不要关闭进程保护。
[REQ-001 的 NFR-7](docs/requirements.md) 指定 Core 运行环境为 Linux/macOS。Windows 仍可用于部分开发
和可移植性测试。建议在受支持的 Linux 主机运行 Core；Linux 虚拟机或 WSL2 须另验进程保护、文件权限
和网络。代码里有 macOS 降级路径，不代表已在 macOS 完成验收。

| 资料 | 用途 |
|---|---|
| [原始需求](docs/requirements.md) · [验收清单](docs/agents/60-F1-integration.md) | 按修订和后续裁定核对各条需求。 |
| [契约](schema/) · [RFC 台账](docs/rfc/LEDGER.md) | 对照当前检出的 [RPC](schema/rpc.json)、[事件](schema/events.json) 和[错误码](schema/errors.json)，不要把提案当已部署功能。 |
| [Python SDK](sdk/python/) · [技术设计](docs/design.md) | 实现和接入模块。 |
| [快速开始](docs/QUICKSTART.md) · [English deployment guide](docs/DEPLOYMENT.md) | 本机开发和部署。 |
| [历次发行说明](docs/release/) · [Alpha 验收记录](docs/ALPHA.md) | 历史证据，不是当前检出的验收结论。 |

## 参与开发

日常改动落在 `dev_gingshan`；`debug` 是基线分支，只收阶段合入。审查与合并门槛见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

## 许可

**Apache License 2.0。** 完整条款见 [`LICENSE`](LICENSE)，署名与第三方声明见 [`NOTICE`](NOTICE)。修改后再分发时，保留许可与声明文件、在改过的文件里显著标注改动，并且不要暗示原作者为你背书。
