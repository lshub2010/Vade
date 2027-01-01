# Vade Core · Linux 运行包

[English](README.md) · **简体中文**

这份压缩包用于运行 Core，不是源码检出。已附带配套的原生协议库，运行时无需
Rust 或 Node.js。交互客户端和业务模块需要另行安装。

## 先在本机试用（Linux x86-64）

核验压缩包后，可用以下方式代替手动安装。条件：glibc ≥ 2.34、Python 3.12
及 pip、专用普通账号、可信的单用户主机。仅监听本机；首次设置允许回环访问，
所以不要在共享主机、端口转发或公开代理后试用。

第一次准备：在压缩包目录外选一个新的私有目录。以下下载只在准备阶段访问
PyPI，可在同平台可信联网主机完成，再转入离线主机。不要从别人发来的链接执行脚本。

```bash
S="$HOME/vade-trial"
umask 077
mkdir -m 700 "$S" && mkdir -m 700 "$S/tls" "$S/wheels"
PIP_CONFIG_FILE=/dev/null python3.12 -I -m pip --isolated download --disable-pip-version-check \
  --index-url https://pypi.org/simple \
  --only-binary=:all: --no-deps --require-hashes -r deploy/local-cp312-x64.txt -d "$S/wheels"
```

请由运维在 `$S/tls` 放置 PEM 格式的 `ca.crt`（可信根）、`server.crt`（服务端证书链，
包含 IP SAN 127.0.0.1）与 `server.key`（匹配的无口令私钥）。每个文件仅归该账号，
权限 0600，不用软链接。**每次启动只执行一条命令：**

```bash
python3.12 -ISB deploy/start_local.py "$HOME/vade-trial"
```

看到两路监听就绪后，在第二个终端执行同一命令并追加 `--check`。它验证 CA、IP、
两路证书、版本一致、数据面默认审批策略和健康状态，不等于已配对。核对终端显示的
TLS 公钥指纹；浏览器还必须独立信任证书并验证地址。首次设置打开
`https://127.0.0.1:8444/#/setup`，不要打开 JSON 接口 `/admin/setup`。不要跳过证书警告。
设置或登录前，将页面上的 16 位管理面指纹与**启动终端**就绪后显示的 `Admin fp8`
逐字核对。这不是 TLS 或数据面指纹。重定向输出不显示此值；缺失或不一致时不要输入密码。
同机客户端用 `https://127.0.0.1:8443`；确需浏览器用途的一次性码时，在不录屏、
不重定向的私有终端重启并追加 `--browser-code`。这不是管理员、原生设备或模块凭据。

Ctrl+C 停止。每次启动按哈希离线安装临时依赖，正常退出时移除；身份、会话和配置保留在
`$S/trial-data`。初始化完成前每次重启会换设置令牌。不要删除或覆盖数据来重新配对。
启动器忽略继承的服务变量，固定模拟模型，不安装系统服务、不写系统信任库。手机不能连接
服务器的回环地址。局域网、真实模型与正式部署按下方手动流程另配，勿直接对外转发试用端口。

### 更新已有的本机试用环境

保留已核验的旧包和对应的 wheel。核验新包并另解压到独立目录，不覆盖旧包。先停止
Core，将停机状态（含 TLS 文件和设置）私下加密备份。若依赖锁有变，另备对应的
wheel，停机时整目录切换。进入**新包**目录，逐条执行，任何一步失败都先停下：

```bash
python3.12 -ISB deploy/start_local.py "$HOME/vade-trial" --resume --preflight
python3.12 -ISB deploy/start_local.py "$HOME/vade-trial" --resume
# 另开终端，在同一个新包目录执行：
python3.12 -ISB deploy/start_local.py "$HOME/vade-trial" --check
```

预检核对离线依赖、原生协议库、TLS 和配置，不监听端口、不打开数据库。首次试用可单独
运行 `--preflight`。`--resume` 要求已有试用标记和私有 Core 密钥文件，不证明密钥完整，
也不能识别选错的另一个有效实例。请核对可信指纹、两路健康状态和客户端实际历史。
版本号检查无法区分同版本不同构建。

如需回退，先停止 Core。仅在发行说明确认**当前**数据和配置向后兼容时，才用旧包及
对应 wheel 打开当前状态，并按旧包支持的方式复核。否则保持停机，由运维协助恢复。
不要恢复已失效的授权、覆盖自定义设置、删除身份文件或跳过 TLS 验证。

## 手动安装与正式部署

Linux x86-64 和 CPython 3.12 支持 `./install.sh --offline /srv/vade-wheels`。预检、服务启动、流量检查和恢复步骤见[部署指南 §10](docs/DEPLOYMENT.zh-CN.md#10-systemd)。

1. **先核验。** 确认压缩包对应目标版本和处理器架构。在运行任何代码前，用可信的
   发行校验清单核对 SHA-256。命令见[部署指南 §3](docs/DEPLOYMENT.zh-CN.md)。
2. **用服务账号安装。** `./install.sh` 会在此目录创建 Python 虚拟环境，从 pip
   配置的软件源安装依赖。它不会启用服务、生成凭据或修改系统配置。建议使用 Python 3.12。
3. **选择模型和网络配置。** [主机示例](deploy/core.toml.example) 指向外部模型。
   本地测试请先将 `[llm]` 下的 `provider` 改为 `"mock"`。密钥和持久数据放在安装目录外。
   管理面和数据面分开监听。容器的 TLS 与离线 wheel 要求不同，见[容器说明](deploy/README.md)。
4. **启动和核验。** 按[部署指南](docs/DEPLOYMENT.zh-CN.md)配置并检查服务，再按
   [配对指南](docs/PAIRING.md)连接客户端。不要将配对码或管理员凭据写入共享日志。

需要开发工具或源码说明时，请查阅与此包对应的 [Core 源码](https://github.com/lshub2010/Vade)
版本，不要直接套用其他分支。

[许可证](LICENSE) · [声明](NOTICE)
