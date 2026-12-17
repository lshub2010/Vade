# 模块索引

**一个模块一个独立仓 `vade-module-<name>`。主仓 `modules/` 仅放本索引。**
历史 [AMEND-06 A15](../docs/requirements.md) 的 `modules/<name>/` 表示模块独占的开发边界；
迁仓后路径以[编排规则](../docs/agents/00-orchestration.md)、[目录所有权](../docs/agents/01-contracts.md)
和[设计 §15](../docs/design.md) 为准。不要在主仓复制源码或嵌套模块仓。
[多端客户端](https://github.com/lshub2010/vade-client) 同样独立；`admin-ui/` 是 Core 自带管理前端，不是业务模块。

| 模块仓 | 能力与边界 |
|---|---|
| [echo](https://github.com/lshub2010/vade-module-echo) | `echo`、`add`、`sleep`、`boom` 和示例模块页 |
| [fs](https://github.com/lshub2010/vade-module-fs) | 受限目录内的 `fs_list`、`fs_stat`、`fs_read`、`fs_search`，以及高风险 `fs_write`、`fs_delete` |
| [shell](https://github.com/lshub2010/vade-module-shell) | `shell_which` 和高风险 `shell_exec`；工作目录与超时限制不等于沙箱 |
| [web](https://github.com/lshub2010/vade-module-web) | `web_fetch`、`web_head` 和默认关闭的 `web_search`（须配置搜索后端） |
| [model](https://github.com/lshub2010/vade-module-model) | OpenAI 兼容的 `chat` 模型通道，不执行工具调用 |
| [memory](https://github.com/lshub2010/Vade-module-memory) | `remember`、`recall`、高风险 `forget`、私有记忆 RPC 和可选演进 |
| [mcp-bridge](https://github.com/lshub2010/Vade-module-mcp-bridge) | 按配置桥接 stdio / HTTP 上游工具；未知风险按高风险处理 |

## 新模块的边界

- 按 P1、FR-5.1–5.3、FR-5.7–5.9，独立进程、目录、依赖、测试和 CI。不共享 Core 的虚拟环境，
  不导入其他模块的私有代码，不直接调用其他模块的工具。跨模块协作交给 Core 编排。
- 工具逻辑与 SDK 适配分离。提交同一声明生成的 `manifest.json`、CLI、Dockerfile、测试和说明，
  写清权限、输出上限、超时、凭据与持久化边界；声明式页面遵守 C-19 和 AMEND-23。
- Core 只增加可复用的协议、路由、策略或生命周期支持，不硬编码模块 ID、名称或路径。
  现有内置模型兼容适配器见 FR-6.2；记忆存储及演进归 Memory（D41）。涉及契约的变更
  走 RFC 和契约检查，各仓单独提交 PR 并独立审查，见[贡献指南](../CONTRIBUTING.md)。

## 独立探活不等于工具可用（FR-5.5）

在**模块自己的环境**运行 `python -m echo_module --help`（其他模块替换入口）。
若 SDK 列出 `--health`，可单独运行：

```bash
python -m echo_module --health --health-port 0
```

这个进程只绑定 `127.0.0.1`，端口 `0` 让操作系统选择可用端口；在另一个本机终端访问它打印的
`/healthz` 地址。正常时 GET 返回 HTTP 200 和 `{"ok":true}`，HEAD 无正文；
清单检查失败或排空时返回 503。结束检查后停止该探活进程。

这是**单独的本机模式**，不与 `--core` 或 `--standalone` 同时使用，不注册、不执行工具，也不能说明
另一个进程或 MCP 上游可达。原始 `v0.2.0-beta.1` 的 SDK wheel 不提供该选项；请核对实际安装包的
`--help`，不要只依据版本字符串推断能力。旧版本可用 `--check` 检查清单，但不是 HTTP 探活。

## 交付前逐项验证

1. **独立运行**：断开 Core，检查各工具在 `--standalone` 下的结果。独立模式无 Core 审批，不输入不受信任务。
2. **独立测试**：独立环境跑正常、非法、越权和边界用例；缺 SDK 而跳过的用例不能记为通过。
3. **独立部署**：在独立仓构建、启动镜像，并与裸进程比对清单和调用结果（AC-9）。
   实例身份挂持久卷，不在镜像中放私钥或 Core 配置。
4. **独立失败**：核对断连、在途调用、重连注册及其他节点可用性；优雅退出不等于进程监督。
5. **独立观测**：核对实例、调用、错误和健康信息，确保没有泄露凭据或正文。静态清单检查不能代替真实上游探测。
