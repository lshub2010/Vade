# 快速开始：本机跑 Core，客户端连数据面

以下适用于同版本 Linux x86-64 源码检出和一次性测试目录，不是生产部署或所有平台的验收记录。
已下载并核验对应架构 Linux 压缩包的用户，改走[部署指南 §3](DEPLOYMENT.zh-CN.md)，不必重新编译原生库。

## 1. 准备本机环境

从要测试的仓库根目录执行。使用 Python 3.12、支持锁文件的稳定版 Rust（1.89 或更高）、本机链接器。
如果需要管理界面，另备 Node.js 22 和 npm。不要从其他版本或架构复制绑定。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
(cd protocol/core && cargo build --locked --features uniffi-runtime --lib)
cp protocol/core/target/debug/libvade_protocol.so protocol/core/python/
export PYTHONPATH="core:protocol/core/python"
.venv/bin/python -c "import vade, vade_protocol; print(vade.__version__)"
```

`core` 提供 `vade` 包，`protocol/core/python` 提供 `vade_protocol.py` 及其配套原生库。
每次换终端都要设置 `PYTHONPATH`。`(cd admin-ui && npm ci && npm run build)` 只构建管理前端。

## 2. 启动双监听

在新测试目录中准备 `core.toml`，不要覆盖真实配置。`data_dir` 相对进程工作目录，不是相对配置文件。
确认文件存在，避免掉回默认配置。演示使用模拟模型，不向外发请求。

```toml
[core]
listen = "127.0.0.1:8443"
admin_host = "127.0.0.1:8444"
data_dir = "./data"

[llm]
provider = "mock"
```

回到仓库根目录，将 `TEST_DIR` 指向该**新测试目录的绝对路径**，使测试数据也写到该目录：

```bash
: "${TEST_DIR:?set the absolute path of a new test directory}"
test -f "$TEST_DIR/core.toml" && \
  VADE_CORE__DATA_DIR="$TEST_DIR/data" PYTHONPATH="core:protocol/core/python" \
  .venv/bin/python -m vade --config "$TEST_DIR/core.toml" --strict
```

在另一个终端检查 `curl -fsS http://127.0.0.1:8443/healthz` 和
`curl -fsS http://127.0.0.1:8444/admin/api/health`。前者只能说明数据面可达，
后者只能说明管理面可达；访问数据面的管理 URL 返回 404 是预期隔离。

## 3. 配对与基本验证

- 启动横幅默认显示 `purpose=browser` 的一次性码。使用全新的[客户端](https://github.com/lshub2010/vade-client)
  连接页输入地址和码。不要用安装时的管理员令牌，不要把码贴到 URL、截图或公开日志。
- 同一台计算机上可显式使用 `http://127.0.0.1:8443` 测试桌面客户端。手机上的回环地址不是电脑；
  跨机访问需准备受信 HTTPS 地址。Web 还需要同源静态站点与代理，不是直接打开 Core 的 `/`。
- 新建会话，发一条不含敏感信息的测试消息，再重新打开会话核对历史。成功只覆盖这条路径，
  不代表外部模型、实际模块、受保护审批、附件、跨设备同步或所有系统都通过。

## 4. 下一步

- [配对、凭据和故障排查](PAIRING.md)
- [模型及模块部署](DEPLOYMENT.zh-CN.md) · 模块开发边界见同版本源码中的 `modules/README.md`
- [主机部署与 TLS](DEPLOYMENT.zh-CN.md) · [容器使用独立模板](../deploy/README.md)
- Windows 桌面客户端与 Windows 原生 Core 是两个目标。请在受支持的 Linux 主机运行 Core；
  容器不能省略 TLS 配置，macOS 的进程保护也不同于 Linux。
