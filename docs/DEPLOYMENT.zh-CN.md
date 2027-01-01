# core 生产环境部署

[English](DEPLOYMENT.md) | **简体中文**

本指南面向 Linux 上的 Core 主机进程，不代表已上线或所有架构都已验收。示例中的版本、指纹和端点
是占位值；按目标检出核对 `schema/config.schema.json`、`python -m vade --help`、发行说明及校验和。
容器须另读[归档校验、TLS 与存储要求](../deploy/README.md)，不要拿明文回环配置直接绑定容器网桥。

| 项 | 值 |
|---|---|
| 发布包 | `vade-core-<version>-linux-{x86_64,aarch64}.tar.gz` |
| Python | 3.11+（CI 与本文实测均为 3.12） |
| Rust | stable —— **仅**在需要自行重编 `libvade_protocol.so` 时；发布包已带 |
| init | systemd（样例见 `deploy/systemd/`） |
| 监听 1 | 数据面 `127.0.0.1:8443` —— `/healthz`、`/readyz`、`/ui/session`、`/ws`、`/ui/blob*` |
| 监听 2 | 管理面 `127.0.0.1:8444` —— `/admin/*`、`/login` |
| 状态 | 每进程一个 `data_dir`，由 `data/core.lock` 独占 |

先说两条决定后面所有配置的规则：

1. **两个面是两个监听、两套信任模型。** 数据面从不提供 `/admin`（故意回 `404`
   而不是 `403`）。管理面默认只听回环，且其 `Host` 白名单由
   `[core].admin_host` 生成 —— 想用反代指向它之前，先读 §11.3。
2. **浏览器会话是 `Secure` cookie。** `POST /ui/session` 恒定下发
   `__Host-ac_ui=…; Secure`。明文 HTTP 下真实浏览器会直接丢弃，所以生产环境
   必须在某处有 TLS（反代或 core 自身），除非你只在 `http://127.0.0.1` 上用。


---

## 1. 部署对象

| 进程 | 默认端口 | 协议 | 提供 |
|---|---|---|---|
| core 数据面 | 8443 | HTTP + WebSocket | `/healthz`、`/readyz`、`POST/DELETE /ui/session`、`/ws`、`/ui/blob*` |
| core 管理面 | 8444 | HTTP（回环）或 HTTPS | `/admin/setup`、`/admin/bind`、`/admin/api/*`、`/login` |
| 模块 | 只出站 | `ws://` / `wss://` 连 8443 | 连上来、声明 manifest、处理 RPC |
| 客户端 | 只出站 | `wss://…/ws` | 配对一次后 attach |

**一个进程、两个监听、一个事件循环**。`SIGTERM` 会同时停掉两个（实测日志
`Application shutdown complete`，退出码 0）。同一个 `data_dir` 只允许一个
core，第二个会以 `another core is already running with data dir … (held:
…/core.lock)` 拒绝启动。

首次部署请先配置持久化目录和模型路由，按 §10 用服务身份运行生产预检。

---

## 2. 系统要求

| 资源 | 最低 | 说明 |
|---|---|---|
| 系统 | Linux x86_64 / aarch64，glibc | 发布包里的 `.so` 与架构绑定 |
| Python | 3.11+ | 无条件 `import tomllib`，3.10 及以下连配置都读不了 |
| 内存 | 1 GiB | Argon2id 每次 64 MiB；SQLite 页缓存；WS 缓冲 |
| 磁盘 | 程序 + venv 约 250 MiB，另加数据 | blob 默认配额 **每设备** 2 GiB |
| 端口 | 回环 8443/8444，或反代只开 443 | 8444 绝不对外 |
| 时间 | NTP 同步 | 配对码有时限，未初始化的默认令牌重启会轮换 |

精简镜像上补齐 wheel 所需的系统包：

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip curl ca-certificates tar
```

`cryptography`、`argon2-cffi`、`uvicorn`、`starlette`、`httpx` 都有 manylinux
wheel，正常安装不需要编译器。只有重编协议绑定时才需要 Rust stable（1.89 或更高）：

```bash
cd protocol/core
cargo build --locked --release --features uniffi-runtime --lib
cp target/release/libvade_protocol.so python/
```

---

## 3. 从匹配版本的 Linux 发布包安装

### 3.1 下载与校验

```bash
set -eu
: "${VADE_VERSION:?set the exact published version without the leading v}"
ARCH=x86_64                     # 或 aarch64
BASE="https://github.com/lshub2010/Vade/releases/download/v${VADE_VERSION}"

curl -fLO "${BASE}/vade-core-${VADE_VERSION}-linux-${ARCH}.tar.gz"
curl -fLO "${BASE}/SHA256SUMS"

# 只验证本次下载的目标归档，不能用同目录下的其他文件代替。
archive="vade-core-${VADE_VERSION}-linux-${ARCH}.tar.gz"
awk -v name="$archive" '$2 == name || $2 == "./" name' SHA256SUMS | sha256sum -c -
```

不要跳过校验：包里是 core 进程内加载的原生库。

### 3.2 解包并装好 Python 环境

```bash
sudo install -d -m 0755 /opt/vade/releases
sudo tar -C /opt/vade/releases -xzf "vade-core-${VADE_VERSION}-linux-${ARCH}.tar.gz"

sudo useradd --system --home /var/lib/vade --shell /usr/sbin/nologin vade
sudo chown -R vade:vade "/opt/vade/releases/vade-core-${VADE_VERSION}-linux-${ARCH}"

# install.sh 以当前用户建 .venv/ 并 pip install -r requirements.txt
sudo -u vade "/opt/vade/releases/vade-core-${VADE_VERSION}-linux-${ARCH}/install.sh"

sudo ln -sfn "/opt/vade/releases/vade-core-${VADE_VERSION}-linux-${ARCH}" /opt/vade/current
```

`install.sh` 从 pip 配置的软件源安装依赖，结束时打印帮助命令，不会启动 Core：

```text
Python environment installed; Core has not started.
  PYTHONPATH="core:protocol/core/python" .venv/bin/python -m vade --help
Review README.md or README.zh-CN.md before choosing a model and starting Core.
```

### 3.3 目录内容

```text
/opt/vade/current/
├── .venv/                     # install.sh 创建
├── core/vade/                 # `vade` 包
├── protocol/core/python/      # vade_protocol.py + libvade_protocol.so
├── schema/                    # config.schema.json、manifest、UI/API 契约
├── sdk/python/                # 模块侧 SDK
├── admin-ui/dist/             # 预构建管理页，挂载在 /login 与 /assets（见 §7.4）
├── deploy/                    # 本文附带的样例
├── docs/                      # DEPLOYMENT(+zh-CN)、PAIRING、QUICKSTART
├── requirements.txt
└── install.sh
```

`PYTHONPATH` 两处缺一不可：

| 路径 | 提供 | 缺了会怎样 |
|---|---|---|
| `core` | `vade` 包 | `No module named vade` |
| `protocol/core/python` | `vade_protocol` 与 `.so` | `protocol core python binding is not importable` |

unit 文件里用**绝对路径**，这样 `WorkingDirectory` 写错也不会炸在 import 上。

---

## 4. 账号、目录与权限

| 路径 | 属主 | 权限 | 内容 |
|---|---|---|---|
| `/opt/vade/current` | `vade:vade` | 0755（符号链接） | 代码，运行期只读 |
| `/etc/vade` | `root:vade` | 0750 | `core.toml`、`vade.env`、`tls/` |
| `/etc/vade/core.toml` | `root:vade` | 0640 | 配置（不允许出现密钥，加载时强制） |
| `/etc/vade/vade.env` | `root:vade` | 0640 | `VADE_LLM_API_KEY=…` 等 |
| `/etc/vade/tls/server.key` | `root:vade` | 0640 | 仅 core 自身终止 TLS 时需要 |
| `/var/lib/vade` | `vade:vade` | 0700 | `data_dir` 的父目录 |
| `/var/lib/vade/data` | `vade:vade` | 0700 | core 首次启动时创建 |

```bash
sudo install -d -m 0750 -o root -g vade /etc/vade
sudo install -d -m 0700 -o vade -g vade /var/lib/vade
sudo install -d -m 0750 -o root -g vade /etc/vade/tls
```

core 会把 `data_dir` 建成 `0700`，并把自己写的密钥文件设成 `0600`
（`core.key`、`setup.token`、`admin/admin.json`、`identity/whitelist.json`、
`ui_sessions.json`）。但它**不会** chmod 所有产物：SQLite 文件
（`pairing.sqlite3`、`sessions.db`、`blob.sqlite3`、`audit/audit.db`）与
`blobs/` 继承进程 umask。unit 里设 `UMask=0077`（样例已设），它们才会是
`0600`/`0700`。

全程用专用用户跑。不要用 root：它不绑特权端口，而管理面把回环视为已授权。

---

## 5. `core.toml`

### 5.1 最小生产配置

`/etc/vade/core.toml`（0640）：

```toml
[core]
listen     = "127.0.0.1:8443"
admin_host = "127.0.0.1:8444"
data_dir   = "/var/lib/vade/data"
log_level  = "info"

# TLS：由前置的 Caddy/Nginx 终止时，这两个键都别写。
# 只写其中一个会拒绝启动（见 §6.3）。
# [tls]
# cert = "/etc/vade/tls/server.crt"
# key  = "/etc/vade/tls/server.key"

[llm]
provider    = "openai_compatible"            # 默认值，可省略
base_url    = "https://api.deepseek.com/v1"  # 必须写到 /v1，core 只拼 /chat/completions
model       = "deepseek-chat"
api_key_env = "VADE_LLM_API_KEY"             # 环境变量“名字”，不是密钥本身
```

### 5.2 键位说明

| 键 | 默认 | 生效方式 | 含义 |
|---|---|---|---|
| `core.listen` | `127.0.0.1:8443` | 重启 | 数据面绑定。模式 `^[^:]+:[0-9]{1,5}$`，**不支持 IPv6 字面量** |
| `core.admin_host` | `127.0.0.1:8444` | 重启 | 管理面绑定，**同时**是它接受的 `Host`/`Origin`（§11.3） |
| `core.data_dir` | `./data` | 重启 | 状态目录，相对**进程工作目录**解析，不是相对本文件 |
| `core.log_level` | `info` | 热 | `debug`/`info`/`warning`/`error`，stdout 输出 JSON 行 |
| `tls.cert` / `tls.key` | 未设 | 重启 | PEM 路径。要么都写、要么都不写；写了就必须存在 |
| `tls.spki_pin` | 未设 | 重启 | schema 接受，本版**未消费** |
| `tls.san` | `[]` | 重启 | schema 接受，本版**未消费**（不生成证书，见 §6.4） |
| `server.ui_origins` | `[]` | 重启 | UI 会话 CORS 及浏览器附件请求的精确来源名单；附件请求的 `Origin` 不在名单中则返回 403；加载时拒绝 `*` |
| `server.listen_hosts` | `["127.0.0.1","localhost"]` | 重启 | 只用于校验 `ui_origins` 的 host；host 不在表里则启动失败 |
| `audit.retention_days` | `30` | 重启 | 超过天数的日表会被删除；`< 1` 拒绝启动 |
| `audit.path` | `data/audit.sqlite3` | 重启 | 字面默认值表示“用 `<data_dir>/audit/audit.db`” |
| `attach.max_bytes` | `104857600`（100 MiB） | 重启 | 单次上传上限，反代 body 限制要大于它 |
| `attach.quota_bytes` | `2147483648`（2 GiB） | 热 | 每设备 blob 配额 |
| `llm.provider` | `openai_compatible` | 重启 | `openai_compatible` / `module` / `mock` |
| `llm.base_url` | `""` | 重启 | 端点根，**含** `/v1` |
| `llm.model` | `""` | 热 | 默认模型名 |
| `llm.api_key_env` | `""` | 重启 | 密钥环境变量名。留空时，模型发现与对话请求均不带密钥 |
| `llm.default_model` | `""` | 热 | 会话未选模型时的全局 `<provider>/<model>` |
| `llm.model_module` | `""` | 重启 | `provider="module"` 时限定单个模块 |
| `llm.fallback_to_builtin` | `true` | 重启 | 模块离线时回落内置适配器 |
| `llm.capabilities` | `{}` | 重启 | `display_name`、`supports_tools`、`context_window` 等 |

根对象是 `additionalProperties: false`：**拼错一个键就启动失败**，报
`UNKNOWN_CONFIG_KEY: <点分键名>`，不会静默回落到默认值。带取值范围的完整
清单见 `schema/config.schema.json`。

### 5.3 密钥

`core.toml` 里不允许出现凭据，加载时有两道检查：

* 键名为 `api_key`、`secret`、`password`、`token` 等的字符串值被拒；
* 任何以 `sk-`、`sk_`、`ghp_`、`xoxb-`、`AKIA` 开头的字符串被拒。

值放环境变量，配置里只写**变量名**：

```bash
# /etc/vade/vade.env  （root:vade 0640）
VADE_LLM_API_KEY=<真实密钥>
```

### 5.4 环境变量覆盖

任何键都可用 `VADE_<SECTION>__<KEY>`（双下划线、大写）覆盖。值会按 schema
类型转换，数组用 JSON：

```bash
VADE_CORE__LOG_LEVEL=debug
VADE_TLS__CERT=/etc/vade/tls/server.crt
VADE_SERVER__UI_ORIGINS='["https://vade.example.com"]'
```

优先级：**CLI > 环境变量 > `<data_dir>/config.overrides.json` > `core.toml` >
默认值**。管理页只写 `config.overrides.json`，永不回写你的 `core.toml`。

**更改默认模型：** 在已获写权限的管理面打开「设置 → 默认模型与运行策略」，
选中当前内核提供的完整模型 ID 并确认。没有为会话单独选择模型时，下一轮使用
新默认；选择「按模型优先级自动选择」会把 `llm.default_model` 设为空字符串。
浏览器、环境变量或 CLI 覆盖时仅可查看。遇到冲突请刷新并核对，不要直接重试。

### 5.5 启动前确认路径

* 显式传入的 `--config` 必须存在，服务账户必须能读取和解析它。预检或启动失败时，
  对照 `systemctl show -p ExecStart vade-core` 检查绝对路径与文件权限。
* `--production` 和 `--check-config` 都要求指定配置文件。生产模式还要求
  `core.data_dir` 为绝对路径，避免启动目录变化导致服务打开另一份数据。
* 若实际端口与配置不同，请检查 `--bind`、`--admin-bind` 和环境变量覆盖。

---

## 6. TLS

### 6.1 三种可用模型

| 模型 | 配置 | 适用 |
|---|---|---|
| 反代终止 TLS | core 只听 `127.0.0.1`，不配 `[tls]` | 推荐：证书、续期、HSTS 都交给 Caddy/Nginx |
| core 终止 TLS | `[tls].cert` + `[tls].key`，两个面共用 | 没有反代，或管理面绑到内网地址 |
| 只用回环 | 不配 `[tls]`、不上反代 | 仅用于本机开发；浏览器 Cookie 验收请使用受信 HTTPS |

两个面共用同一份证书，没有“按面分别配 TLS”的开关。

### 6.2 反代终止（推荐）

```toml
[core]
listen     = "127.0.0.1:8443"
admin_host = "127.0.0.1:8444"
```

完全不要写 `[tls]`。Caddy/Nginx 听 443、转发到 8443，并保留 `Host`
（两份样例都保留）。见 §10。

### 6.3 core 终止

```toml
[tls]
cert = "/etc/vade/tls/server.crt"
key  = "/etc/vade/tls/server.key"
```

* **升级前检查**：只要数据面或管理面绑定非回环地址，就必须同时提供两个路径。
  通配地址、局域网地址、域名均适用，反代或开发模式不豁免。若由同机反代
  终止 TLS，请将两面都绑到 `127.0.0.1`，并同时省略两个键。数据面将
  `localhost` 固定为 `127.0.0.1`，不交给 DNS 解析。
* 只提供一项或填空字符串，即使在回环上也拒绝启动。创建数据目录或启动监听前，
  Core 校验 PEM 证书链能否加载、叶证书有效期和服务端用途、未加密私钥是否匹配。
  客户端仍须校验信任链或固定指纹、核对主机名。失败后应修正配置，不提供明文绕过。
* 开了 TLS 后数据面是 `https`/`wss`，启动横幅里的管理面也会打成 `https://…`。
* 管理面绑非回环地址**必须**有证书：
  `refusing to start the admin plane on non-loopback host … without TLS`。

指纹：

```bash
# SPKI pin，SHA-256(SubjectPublicKeyInfo)[:16]，客户端存成 `tls=`
python -m vade --print-tls-fingerprint          # 用配置里的 [tls].cert
python -m vade admin print-tls-fingerprint --cert /etc/vade/tls/server.crt
```

管理面直连且使用自签叶证书时，解锁后的原生管理邀请会带上该证书的
`tls=`，不是 Noise 密钥或颁发机构的指纹。请通过可信途径用上面的命令核对，
另行核对 Core 身份指纹 `fp` 和管理地址、端口。管理地址必须在证书 SAN
范围内且设备可达，不要自行把邀请中的通配地址或仅服务器可达的回环地址
改写成其他主机。CA 签发的证书仍需系统信任。此邀请不改变浏览器或数据面的信任。

**进程保护**：Linux 版在加载私钥前对当前进程设置 `PR_SET_DUMPABLE=0` 并回读确认。
若沙箱禁止该操作，Core 会拒绝启动。普通调试器附加也可能受限。macOS 版将当前
进程的 `RLIMIT_CORE` 软限制设为 0 并回读，明确提示该替代措施不涵盖系统崩溃报告。
其余平台返回 `UNSUPPORTED`。以上都不改主机全局配置，也不代表已验证内存清零、
交换区保护或应用层脱敏。

### 6.4 不会自动生成自签证书

`schema/config.schema.json` 写着 “null = auto-generated self-signed”，
`vade.identity.tls.ensure_certificates()` 也确实实现了生成逻辑 —— 但
**`python -m vade` 从不调用它**。`[tls]` 留空时，仅在两个面都绑定回环地址时允许明文 HTTP。请把证书当成你自己的事：

```bash
# 内部 CA 或公网 CA 都行；core 只读 PEM 文件
sudo openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
  -keyout /etc/vade/tls/server.key -out /etc/vade/tls/server.crt \
  -days 825 -nodes -subj "/CN=vade.internal" \
  -addext "subjectAltName=DNS:vade.internal,IP:192.0.2.10"
sudo chown root:vade /etc/vade/tls/server.{crt,key}
sudo chmod 0640 /etc/vade/tls/server.key
```

`ensure_certificates()` 只在测试里被调用，没有对应 CLI。这是已知缺口，
不是可用路径。

---

## 7. 首次初始化

初始化之前管理面没有密码。状态都在 `<data_dir>`：

| 文件 | 初始化前 | 初始化后 |
|---|---|---|
| `setup.token` | 存在，`acs_` + 43 字符，0600 | 删除 |
| `admin/admin.json` | 不存在 | 存在，0600 —— **它的存在就是唯一的“已初始化”标志** |
| `admin/core_identity.key` | 可能不存在 | 存在（管理面身份） |

**未初始化**的 core 每次启动都会换一个新 token，横幅只打掩码：

```text
setup_token=acs_9f3c… setup_path=/var/lib/vade/data/setup.token
vade: first-run admin setup — open http://127.0.0.1:8444/#/setup in the bundled UI. JSON API: http://127.0.0.1:8444/admin/setup. A loopback request is already authorised; a remote browser needs the full token from the file above (`python -m vade admin print-setup-token`). The token rotates on every restart until setup completes.
```

运维上要记住：

* 初始化完成前，**每次重启都换 token**；
* `VADE_SETUP_TOKEN` 可以钉住它（原样写入文件）—— 但它会出现在
  `/proc/<pid>/environ` 和 `docker inspect` 里，文件方式是更好的选择；
* 已初始化时，启动阶段会删掉残留的 `setup.token`；
* 初始化成功时**先**写 `admin.json`，**再**删 token（顺序反了会变成
  “token 没了、密码没写”）。

### 7.1 无头初始化（服务器推荐）

先停 core —— `core.lock` 被持有时 CLI 拒绝写 `data_dir`：

```bash
sudo systemctl stop vade-core

# 至少 12 字符、不在弱口令表、不同字符超过 3 个
sudo -v
read -r -s -p 'New admin password: ' VADE_INIT_PASSWORD
printf '\n'
printf '%s\n' "$VADE_INIT_PASSWORD" \
  | sudo -u vade env PYTHONPATH=/opt/vade/current/core:/opt/vade/current/protocol/core/python \
      /opt/vade/current/.venv/bin/python -m vade admin init \
      --password-stdin --data-dir /var/lib/vade/data
unset VADE_INIT_PASSWORD

sudo systemctl start vade-core
```

实测输出 `initialised`，`admin/admin.json` 为 0600，`setup.token` 被删除。
加 `--pubkey-file device.pub` 可同时登记第一把设备公钥。

### 7.2 JSON API（回环）

core 在跑且未初始化时，回环请求不需要 token：

```bash
curl -s http://127.0.0.1:8444/admin/setup
# {"setup_required":true,"requires_token":false,
#  "bind_url":"vade://bind?h=127.0.0.1:8444&fp=<fp8>&t=<ticket>&v=1",
#  "fp8":"<fp8>","expires_at":1795441520}

python3 -c 'import getpass, json; print(json.dumps({"password": getpass.getpass()}))' | \
  curl -fsS -X POST http://127.0.0.1:8444/admin/setup \
  -H 'content-type: application/json' \
  --data-binary @-
# 200，空响应体；写 admin.json、删 setup.token
```

口令策略（`vade.admin.auth.validate_password`）：12–256 字符、不在常见弱口令
表、不同字符多于 3 个。哈希为 Argon2id `m=64 MiB, t=3, p=1`。

### 7.3 远程初始化（用 token）

非回环 `GET /admin/setup` 只回
`{"setup_required":true,"requires_token":true}` —— 没有 `bind_url`、没有
`fp8`、没有 `acs_` 字符串。要走下去：

```bash
# 1) 在服务器上取完整 token（明文只在文件里）
sudo -u vade env PYTHONPATH=… /opt/vade/current/.venv/bin/python -m vade \
  admin print-setup-token --data-dir /var/lib/vade/data

# 2) 换成短时 unlock cookie（下发 __Host-ac_setup）
curl -s -X POST http://<管理面地址>:8444/admin/setup/unlock \
  -H 'content-type: application/json' \
  -d '{"setup_token":"acs_…"}'

# 3) 带上这个 cookie，按 §7.2 发 POST /admin/setup
```

解锁失败与配对码共用账本：同一 IP 5 分钟错 5 次 → `ADMIN_LOCKED`。但注意
§11.3：管理面绑非回环必须配 TLS，而在本版把 `/admin` 放到公网域名反代后面
是不支持的。

### 7.4 发布包里的管理页

发布包里带着预构建的 `admin-ui/dist`（目标机不需要 Node.js）。`python -m vade`
用 `Path(__file__).parents[2] / "admin-ui" / "dist"` 定位它 —— 即
`/opt/vade/current/admin-ui/dist` —— 并传给
`create_admin_app(..., static_dist=…)`，所以 `GET /login` 与 `GET /` 会返回
构建好的 `index.html`。

| 请求 | 本版行为 |
|---|---|
| `GET /login`、`GET /` | `200 text/html`（SPA 外壳） |
| `GET /admin` | `404 {"code":"NOT_FOUND"}` —— 没有 `/admin` 路由，入口是 `/login` |
| `GET /admin/setup`（未初始化） | JSON 状态（`setup_required`、`bind_url`、`fp8`），不是 HTML |
| `GET /admin/setup`（已初始化） | `302` → `/login` |
| `GET /assets/index-*.js` | `200`（已挂载的 SPA bundle） |

`admin-ui/dist/index.html` 存在时，`create_admin_app` 会通过
`vade.admin.static.mount_static` 挂载 `/assets`，所以发布包在 `/login` 提供可用
的 SPA。首次配置在浏览器打开管理面根路径加 `#/setup`，如 `https://127.0.0.1:8444/#/setup`。
向导使用的接口 `GET /admin/setup` 返回 JSON，不是网页。界面不可达时用本机 CLI
（§7.5）恢复。

若所选代码或包不含 `admin-ui/dist`，此时
`static_dist` 为 `None`，`/login` 退回 JSON discovery
（`{"login":"POST /admin/api/login","setup_required":…}`）。裁剪掉该目录的
安装也是同样表现。

### 7.5 恢复类命令

| 目的 | 命令（务必带 `--data-dir`） |
|---|---|
| 打印身份 fp8 | `python -m vade admin print-fingerprint --data-dir …` |
| 打印 setup token（仅初始化前） | `python -m vade admin print-setup-token --data-dir …` |
| 轮换 setup token（需停 core） | `python -m vade admin rotate-setup-token --data-dir …` |
| 改密码（TTY，需停 core） | `python -m vade admin reset-password --data-dir …` |
| 回到 setup 模式（清空 `data/admin`） | `python -m vade admin reset --data-dir …`（输入 `RESET`） |
| 加设备公钥（救援） | `python -m vade admin trust-key --pubkey-file … --label …` |
| 吊销设备 | `python -m vade admin revoke-device --id …` |

`admin --data-dir` 默认是 `./data`，**不是** `[core].data_dir`（CLI 调
`load_config()` 时没带你的 `--config`）。永远显式传。

---

## 8. 客户端配对

### 8.1 获取一次性浏览器码

生产模式和随附的 systemd 服务都关闭启动配对码。由已授权的管理员设备向
`POST /admin/api/invites` 提交 `{"purpose":"browser","ttl":180}`，私下把一次性码
交给用户。过期或已兑换时重新签发，服务可以持续运行。浏览器只读会话不能签发。

仅在本机交互试用时，未指定 `--production` 和 `--no-pair-banner` 的 Core 会在
两个监听器就绪后向标准输出写入 `pair_code=… purpose=browser expires_in=600s`。
限制终端和历史日志访问，避免复制到工单。详见[配对指南](PAIRING.md)。

### 8.2 兑换

在客户端连接界面输入一次性码。`POST /ui/session` 成功后，Core 会设置 `__Host-ac_ui`
与 `__Host-ac_csrf`。不要把真实码放进 URL、命令历史、共享日志或调试抓包。浏览器在同源
HTTPS 上保存并发送 Cookie，WebSocket 使用 `/ws`。会话服务端保存摘要，当前有效期 30 天；
一次性码已使用或过期就要换新码，不要反复重试。

### 8.3 客户端配置

- **桌面**：使用连接页。远程地址须用受信 HTTPS；本机纯 HTTP 测试请显式填写
  `http://127.0.0.1:8443`。此处的「本机」指客户端所在设备。
- **Android**：在应用内输入地址与码。启动器不会根据外部传入的 Intent 参数切换服务器。
- **Web**：将单独构建的 Web 站点与数据面的 `/ui/*`、`/ws` 放在同一个可信
  Origin（协议、主机、端口全相同），保留原始 Host、Origin 与 WebSocket 升级。
  即使 `server.ui_origins = []` 时能配对，同一个反代后的浏览器上传附件时，
  只要请求的 `Origin` 不在名单内，仍会收到 403 `ORIGIN_MISMATCH`。
  要启用 Web 附件，请将 `server.ui_origins` 设为实际使用的可信 HTTPS 来源
  （如 `["https://vade.example.com:9443"]`；默认 443 端口应省略，不写路径和末尾斜杠），
  在 `server.listen_hosts` 中列入主机名（如 `vade.example.com`，不写端口），再重启 Core。
  这不能替代同源路由，也不会配置独立的管理前端。

设备预授权、模块身份和管理绑定是不同路径。详见[配对说明](PAIRING.md)。

### 8.4 吊销会话

```bash
curl -s -i -X DELETE https://vade.example.com/ui/session \
  -H 'Cookie: __Host-ac_ui=<token>; __Host-ac_csrf=<csrf>'
```

`204` 表示行已删、对应的 `/ws` 已关闭。要让**所有**浏览器下线：停 core，
删除 `<data_dir>/ui_sessions.json` —— 那张表就是全部浏览器会话。

---

## 9. 模块

模块是独立进程：**出站**连数据面，用自己的 X25519 密钥做 Noise IK，然后
`module/register` 交 manifest。core 里没有任何具体模块名。

### 9.1 安装

每个模块独立建仓、独立服务和虚拟环境。以下以 echo 为例。准备恰好一个匹配的官方 SDK wheel 和
一个模块 wheel（文件名以实际构建为准），并核对来源和散列。联机需要 SDK 的 `core` 额外依赖和
同版本 Linux C-01 绑定。本例将 wheel 放在当前目录；安装依赖时还需要有可信的软件源。
不要直接复用 Core 的虚拟环境，不要把工作目录或密钥共享给其他模块。

```bash
sudo install -d -m 0755 /srv/vade-modules/echo
sudo python3 -m venv /srv/vade-modules/echo/venv
sudo /srv/vade-modules/echo/venv/bin/python -m pip install \
  ./vade_sdk-*.whl ./echo_module-*.whl 'vade-sdk[core]'
sudo /srv/vade-modules/echo/venv/bin/python -m pip check
sudo -u vade /srv/vade-modules/echo/venv/bin/python -m echo_module --check
```

### 9.2 生成模块密钥并读出公钥

SDK 读 `MODULE_KEY_PATH`（默认 `data/module.key`）：64 个 hex 字符（32 字节），
0600，且**永不覆盖**已有文件。换密钥就是换指纹，core 会拒绝，所以务必备份。

```bash
sudo install -d -m 0700 -o vade -g vade /srv/vade-modules/echo/data
sudo -u vade /srv/vade-modules/echo/venv/bin/python - <<'EOF'
from vade_sdk.transport import fingerprint_of, load_or_create_key
_, public_key = load_or_create_key("/srv/vade-modules/echo/data/module.key")
print("public_key:", public_key.hex())
print("fp8:", fingerprint_of(public_key))
EOF
```

### 9.3 登记模块身份

**已有部署。** 原始 `v0.2.0-beta.1` SDK 不支持 `--pair-code` 首次接入。使用旧 SDK、
对端未支持新协议，或已有预置密钥时，按本节后面的手工白名单流程核对。邀请码不授权替换已登记身份。

**可选首次接入（RFC-0023 候选）。** 需要 Core 和 SDK 两端都已实现。只用于新增的**业务模块**，
不是客户端设备注册、浏览器配对或管理员绑定。

1. 由有写权限的管理员通过 `POST /admin/api/invites` 创建一次性邀请，例如
   `{"purpose":"module","module_id":"com.example.echo","ttl":180}`。模块 ID 必须与清单一致；
   每个 ID 同一时间最多有一份有效邀请，期限最长 180 秒。过期或 Core 重启后请重新签发。
   不在日志、URL 或截图中保留配对码。
2. 模块连接**受信的直连 WSS 数据端口**，例如 `wss://core.example.com:8443/ws`。保留 CA 验证与主机名校验；
   私有 CA 使用 `CORE_TLS_CA_FILE` 指向可信 PEM。证书与 Noise 额外固定值分开配置（§9.4）。
   反代在外部终止 TLS、再向 Core 转明文 WS 的路径不支持此首次接入。
3. 为本实例设置独立持久化的 `MODULE_KEY_PATH` 和私有 `VADE_DATA_DIR`。**仅首次启动**通过受保护
   的进程环境传入 `VADE_PAIR_CODE`。SDK 也可识别 `--pair-code`，不要把真码暴露在进程参数或命令历史里。
   仍传普通 `--core` 地址，SDK 自动使用隔离的 `/ws/module-pair/v1` 完成首配，再建立新的 IK 连接注册。
4. 从启动配置移除配对码，保留模块私钥和 `VADE_DATA_DIR/core_pin.json`。已有 pin 或 `CORE_PUBLIC_KEY`
   不匹配时不得覆盖。单独确认注册成功；中途断开时先核对登记与 pin 状态，不要盲目重发。
   模块身份不授予 UI、审批或管理权限。

**手工白名单路径。** `vade admin trust-key` 登记的是管理设备，不是模块。
更改白名单前先核对公钥，保留所有其他登记项。

模块要钉的 core 公钥：

```bash
sudo -u vade test -f /var/lib/vade/data/core.key && \
sudo -u vade env PYTHONPATH=/opt/vade/current/core:/opt/vade/current/protocol/core/python \
  /opt/vade/current/.venv/bin/python -c \
  "from vade.identity import load_or_create; print(load_or_create('/var/lib/vade/data').public_key_hex)"
```

**停 core 后**编辑 `<data_dir>/identity/whitelist.json`（启动时读一次，写入是
原子替换）：

```json
{
  "version": 1,
  "entries": [
    {
      "module_id": "com.example.echo",
      "instance_id": "main",
      "fingerprint": "09c6d95ef0df9891",
      "public_key": "b53744df66b49d57…",
      "added_at": 1795441520
    }
  ]
}
```

`fingerprint` 必须等于 `hashlib.sha256(bytes.fromhex(public_key)).hexdigest()[:16]`，否则加载时
整条被丢弃（fail closed），`candidate_keys()` 永远认证不了它。模块侧
`instance_id` 默认 `main`（`--instance-id` / `VADE_INSTANCE_ID`）。改完重启
core。

### 9.4 启动

```bash
sudo -u vade env \
  PYTHONPATH=/opt/vade/current/protocol/core/python \
  MODULE_KEY_PATH=/srv/vade-modules/echo/data/module.key \
  VADE_DATA_DIR=/srv/vade-modules/echo/data \
  CORE_PUBLIC_KEY="${CORE_PUBLIC_KEY:?set verified Core Noise public key}" \
  /srv/vade-modules/echo/venv/bin/python -m echo_module \
  --core ws://127.0.0.1:8443
```

* `--core` 也读 `VADE_CORE_URL`；只有 core 在回环上是明文时才用 `ws://`，
  否则 `wss://vade.example.com`。
* 使用与该检出匹配的 SDK，`wss://` 验证系统信任链和主机名。私有 CA 可用
  `CORE_TLS_CA_FILE` 指向受信 PEM。额外的 `CORE_TLS_FINGERPRINT` 固定证书 DER，
  `CORE_NOISE_FINGERPRINT` 固定 Noise 静态公钥；建议使用完整的 SHA-256 十六进制值。
  两者都不是 `--print-tls-fingerprint` 的 SPKI 前缀，也不能替代 `CORE_PUBLIC_KEY`。
  老版本变量语义可能不同，先检查所装 SDK；不要关闭证书验证。

* 模块日志先打 `module identity loaded`（带指纹），再打 `registered`。断线
  自动重连（0.5 s → 30 s，带抖动，永不放弃）。

### 9.5 查看与吊销

注册表按白名单键一行一条（`GET /admin/api/nodes`，需鉴权）。吊销会删白名单
记录并断开在线的连接；之后模块会一直卡在握手失败，直到重新配对。

---

## 10. systemd

### 用服务配置预检并接流量

只在包含下列选项的版本中执行。先核对包的校验和，按 §3–5 准备独立服务账号、配置、密钥和持久目录。停止写入并备份同一时点的配置、数据及模块状态。使用新目录安装，保留上一版本。

首次打开旧会话库时，Core 自动添加可空的 `messages.tool_calls` 列。新消息会保存工具调用 ID、函数名和原始参数，方便后续对话与重启后配对。参数可能含敏感内容，请限制数据库和备份的访问权限。旧记录缺少调用信息时，Core 在模型请求中略去无法配对的工具记录，保留界面历史，不重放工具。

Linux x86-64、glibc 2.34+、CPython 3.12 可在同平台联网机上用已核验归档中的锁文件准备依赖。将整个 wheel 目录带到目标机。离线模式只从绝对路径取包，校验所有哈希，并拒绝复用旧虚拟环境。

```bash
python3.12 -m pip download --require-hashes --only-binary=:all: \
  -r deploy/local-cp312-x64.txt -d /tmp/vade-wheels
# 在目标机的新归档目录中，确认 python3 指向 CPython 3.12
./install.sh --offline /srv/vade-wheels
```

在与服务相同的用户和环境下运行以下命令。systemd 样例已通过 `ExecStartPre` 加载服务环境后自动执行。交互式 shell 不会自动读取 `EnvironmentFile`。

```bash
export PYTHONPATH="$PWD/core:$PWD/protocol/core/python"
.venv/bin/python -m vade --config /etc/vade/core.toml --production --check-config
```

预检成功退出码为 0。它读取生效配置、校验监听地址、进程保护和已配置的证书与私钥，不绑定端口、不建库、不轮换令牌。端口占用、远程管理员的设备登记及真实模型可用性仍需启动后验证。显式指定的配置缺失或无法解析时，启动直接失败。

- 管理面使用 `localhost` 时可能同时监听 `127.0.0.1` 与 `::1`。若数据面也在其中一个地址或相应通配地址上监听，请给管理面指定不同端口。预检发现重叠时返回 2。
- `--production` 开启严格组件检查，要求绝对数据目录、关闭 `dev.allow_all`，禁用模拟模型和启动配对码，拒绝打印初始化令牌。
- 使用内置模型或允许回退时，配置 HTTPS 地址、模型名及所需的密钥环境变量。地址不能含账号、查询或片段。环境变量名为空表示无凭据上游。纯模块模式设 `provider = "module"`、`fallback_to_builtin = false`，模型可在 Core 启动后注册。
- 需要浏览器码时，由已授权的管理员设备通过 `POST /admin/api/invites` 显式请求 `{"purpose":"browser","ttl":180}`，通过私密渠道交付。浏览器只读会话无此权限。

按 §10 启动后先查存活和就绪。下面适用于回环 HTTP，Core 直接终止 TLS 时使用匹配证书 SAN 的 HTTPS 地址和可信 CA。

```bash
curl --fail --silent --show-error http://127.0.0.1:8443/healthz
curl --fail --silent --show-error http://127.0.0.1:8443/readyz
```

`/readyz` 在监听器全部启动且接受请求时返回 200，未就绪或停止接流量时返回 503，停服后连接会关闭。它不调用外部模型。用配套客户端完成配对、发送普通消息、确认高风险操作被拒时未执行，再切换生产流量。任一步失败就停止新进程，按备份章节恢复上一版本及同一时点的状态，重新验收后再开放入口。


把 [`deploy/systemd/vade-core.service`](../deploy/systemd/vade-core.service)
拷到 `/etc/systemd/system/vade-core.service`，然后：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now vade-core
sudo systemctl status vade-core
sudo journalctl -u vade-core -f
```

unit 的假设：

* `User=vade`、`Group=vade`、`WorkingDirectory=/opt/vade/current`；
* `EnvironmentFile=-/etc/vade/vade.env`（可缺，故有 `-`）；
* `PYTHONPATH` 用绝对路径指向 `core` 与 `protocol/core/python`；
* `ExecStart=… -m vade --config /etc/vade/core.toml --production --strict --no-pair-banner`；
* `UMask=0077`、`StateDirectory=vade`（0700）、`ProtectSystem=strict`、
  `ProtectHome=true`、`PrivateTmp=true`、`NoNewPrivileges=true`；
* `Restart=on-failure`、`RestartSec=3`、`TimeoutStopSec=30`。

`--strict` 让 `session`/`policy`/`audit` 组件缺失时直接启动失败，而不是打一行
“dev mode only”。发布包三个都在，所以它只是保险。`SIGTERM` 有处理：两个
监听都会停，进程退出码 0。

`StateDirectory=vade` 会建 `/var/lib/vade`（0700），并在
`ProtectSystem=strict` 下保持可写；里面的 `data_dir` 仍由 core 创建。

---

## 11. 反向代理

只发布**数据面**。管理面留在回环，见 §11.3。

### 11.1 Caddy

```caddyfile
vade.example.com {
	encode zstd gzip
	reverse_proxy 127.0.0.1:8443 {
		# Caddy 默认保留原始 Host，core 的同源 WebSocket 校验依赖它。
		flush_interval -1
	}
	# 上传：attach.max_bytes 默认 100 MiB。Caddy 默认不限 body，按需打开。
	# request_body {
	# 	max_size 110MB
	# }
}
```

完整样例：[`deploy/Caddyfile`](../deploy/Caddyfile)。Caddy 自动处理
WebSocket 升级，也自动续证书。

### 11.2 Nginx

```nginx
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 443 ssl;
    http2 on;
    server_name vade.example.com;

    ssl_certificate     /etc/letsencrypt/live/vade.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/vade.example.com/privkey.pem;

    client_max_body_size 110m;      # >= attach.max_bytes（100 MiB）

    location / {
        proxy_pass http://127.0.0.1:8443;
        proxy_http_version 1.1;
        proxy_set_header Host $host;              # 保留公网 Host
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;
        proxy_read_timeout 3600s;                 # /ws 长连接
        proxy_send_timeout 3600s;
        proxy_buffering off;                      # 事件不要攒批
    }
}
```

完整样例：[`deploy/nginx.conf`](../deploy/nginx.conf)（可直接放进
`/etc/nginx/conf.d/`；里面含 `map`，它必须位于 `http{}` 内）。

### 11.3 为什么管理面不能反代

`AdminConfig.allowed_hosts` 由 `[core].admin_host` 加 `127.0.0.1:8444`、
`localhost:8444` 组成；schema 里**没有 `[admin]` 段**，`admin.allowed_hosts`
也设不了。任何 `/admin` 请求，只要 `Host` 不在这个集合里就是
`403 ORIGIN_MISMATCH`；`Origin` 不是 `http(s)://<admin_host>` 同样被拒。建议保留默认回环绑定，并从同一主机访问，详见 §7。

若要从受信内网设备直接访问，须选择该主机的专用管理地址，为该地址配置可验证的 TLS 证书和
密钥，并配置防火墙及适当的初始化凭据或已绑定设备。URL、Host 与 Origin 必须匹配，不要公开管理端口。

当前源码的 `--admin-allow-cidr` 可重复指定，也接受逗号分隔的规范网络；只限制管理面的
**直接连接来源**。不得把转发头当作真实客户端身份。代理后的最终用户限制须在代理层实施。
较老版本可能只解析参数而不执行；务必先核实已安装版本。它不能替代 TLS、鉴权或防火墙。

### 11.4 反代带来的副作用

* **配对码限流会变成全局的。** `uvicorn` 以 `proxy_headers=False` 运行，
  `CoreApp` 也没有传 `trust_forwarded_for`，所以所有经反代的客户端都是
  `127.0.0.1`。5 次错码会把**所有人**锁 5 分钟。本版没有配置开关。
* `client_max_body_size` 必须 ≥ `attach.max_bytes`，否则大上传在反代层就变成
  一个 HTML 错误，而不是 core 的 JSON `413`。
* `X-Forwarded-For` 不被信任，别把审计预期建在它上面。

---

## 12. 健康检查

以下命令只适用于明文回环主机。配置 Core TLS 时改用 HTTPS 并核验证书，容器见[独立探活说明](../deploy/README.md)。

| 检查 | 命令 | 期望 |
|---|---|---|
| 数据面 | `curl -fsS http://127.0.0.1:8443/healthz` | `{"ok": true, "version": "<build-version>", "policy_mode": "default"}` |
| 管理面 | `curl -fsS http://127.0.0.1:8444/admin/api/health` | `{"ok":true,"version":"1.0.0","e2e_enabled":false,"audit":{…}}` |
| 端口 | `ss -ltnp \| grep -E '8443\|8444'` | 配置地址上的两个监听 |
| 进程 | `systemctl is-active vade-core` | `active` |

`/healthz` 不需要鉴权，也刻意不返回配置、指纹或模块清单。`version` 取自
`vade.__version__`（例如 `<build-version>`），请与所验构建核对。

`policy_mode` 只有在 `[dev].allow_all = true` 时才是 `allow_all`；生产必须
保持默认的 `false`。

监控应把非 200 或缺少 `ok: true` 判为失败。存活检查用 `/healthz`，流量切换前用
`/readyz`。停止接流量时可能返回 503，关闭监听器后连接会失败。当前没有 metrics 端点。

### 12.1 一条命令检查本机双端口

在解压目录中执行与监听方式对应的一条。HTTPS 要求证书覆盖 `127.0.0.1`。

```bash
.venv/bin/python -I deploy/check_service.py --ca-file /etc/vade/tls/ca.crt --json
.venv/bin/python -I deploy/check_service.py --http-loopback
```

默认数据端口为 8443，管理端口为 8444，可用 `--data-port`、`--admin-port` 指定。
容器中在 Core 容器内执行，保持管理端口不对外映射。检查使用固定回环地址，
不读取管理员密码、不使用代理、不跟随重定向，也不发模型请求。
退出码 0 表示两路存活、数据面就绪、版本相同、数据面管理健康路由返回 404、
默认审批策略启用且审计报告已安装、未降级。退出码 1 表示至少一项失败，2 表示
参数或信任文件有误。此检查无法证明两端属于同一个实例，仍需核对可信身份指纹。
`audit_incidents_since_start` 为 true 时请查审计日志，为 null 时指标不完整。
历史异常不触发重启。JSON 仅含检查名、布尔值与空值，不输出路径、响应原文或令牌。

### 12.2 生产容器

Linux x86-64 环境可按[生产 Compose 操作步骤](../deploy/README.md#production-compose-on-linux-x86-64)
准备审定归档、配套锁文件、离线依赖和外部 TLS 配置。试用配置中的 `mock` 会被生产预检拒绝。
如使用独立模型模块，在外部 `core.toml` 的 `[llm]` 设 `provider = "module"`、`fallback_to_builtin = false`，
省略 `model_module` 或留空时自动选择已注册的模型模块，指定 ID 时只选该模块。
完成模块授权与注册。新部署使用独立的项目名，已有服务升级必须确认复用原项目和数据卷。
以下示例约定项目名为 `vade-production`。执行前确认 8443 未被试用实例占用，升级前先备份。

请使用支持可选、原样读取 `env_file` 的 Compose。内置模型或回退路径需要凭据时，
在 `[llm]` 中设 `api_key_env = "VADE_LLM_API_KEY"`，由密钥管理工具将这一项写入仓库外的
`$VADE_RUNTIME_DIR/core-model.env`，权限设为 0600。按 `变量名=值` 写一行，名称与配置一致，
不加引号或 `export`。只在宿主机导出变量无效。纯模块或免凭据模式无需此文件。
不要将密钥放入共享变量文件、构建参数或模块环境。仅用 `config --quiet` 验证，
完整渲染配置或查看容器环境可能暴露密钥。轮换后先预检，再重建 Core 容器。

```sh
production() {
  docker compose -p vade-production -f deploy/docker-compose.yml \
    -f deploy/docker-compose.production.yml "$@"
}
production config --quiet &&
production build vade-core &&
production run --rm --no-deps vade-core --config /etc/vade/core.toml --production --check-config &&
production up -d --no-build --pull never --wait --wait-timeout 90 vade-core &&
production exec -T vade-core .venv/bin/python -I deploy/check_service.py --ca-file /etc/vade/tls/ca.crt --json
```

构建会核对归档和依赖摘要。管理口仍仅在容器回环上监听。任一步失败都应停止切流，
按恢复流程核对状态。就绪检查不调用模型，切流前还要完成实际对话。
给已有生产栈增配模块时，按[增配模块示例](../deploy/README.md#optional-seven-module-overlay-08-coordinated-pair)
同时加载基础、生产和模块配置，保持原项目名、归档摘要和运行目录。检查 Core 健康后，
只构建所选模块并用 `up -d --no-deps` 启动，避免另起或替换 Core。

### 12.3 管理页日常检查

- **节点**显示互斥状态分组，支持按工具名搜索。打开实例控制或确认框时暂停列表自动刷新。
  事件流不可用时每 30 秒核对一次，页面在后台时停止订阅。手动刷新与筛选可单独操作。
  只读浏览器可导出采样时间、六项计数和在线工具登记数，不包含机器地址、标签或工具名。
- **设置 → 配对邀请**仅对已通过设备认证的会话开放。浏览器码用于聊天，签发后仅展示一次，
  最长 180 秒。离开页面或切到后台会隐藏明文，隐藏不撤销。回到清单可按编号撤销未兑换的码。
  仅列出升级后从管理面签发的有效邀请。重启后浏览器码可继续管理，模块码需重新签发。
  升级前需撤销的旧码先在原进程处理。撤销不会关闭已经建立的会话。
- **设置 → 其他配置**可按配置名和来源查找只读项，检查本机审计的失败、丢失、待恢复及重试计数。
  远端只报告存活时，不能据此推断审计写入正常。

---

## 13. 备份与恢复

**停机后制作同一时间点的备份。** 先停止接收新写入，等待在途任务结束。
停止 Core（使用示例服务时执行 `sudo systemctl stop vade-core`）和所有独立模块，
确认写入进程均已退出。升级时不要在备份与切换之间重启服务。

用受控的加密备份工具一起保存旧二进制及配套依赖、服务定义、配置、TLS 与密钥材料、
Core 和每个模块的**完整状态**。除了 `/etc/vade`、`/var/lib/vade`，还要核对实际配置
的外部卷，包括审计、技能、附件及模块目录。排除 Core 临时的 `setup.token`。
保留属主、权限、SQLite 配套文件和对应的附件原件。另记版本、架构、校验过的
归档摘要、公钥指纹和备份时间。限制备份访问权限，先在隔离环境中验证可恢复性。
不要把状态或密钥作为问题反馈附件。

`data_dir` 里是什么（全都是状态）：

| 路径 | 内容 | 丢失后果 |
|---|---|---|
| `core.key` | core X25519 身份种子（0600） | `fp8` 改变，所有模块 pin 失效 |
| `pairing.sqlite3` / `pairing.pepper` | 哈希后的配对码 + pepper | 只是未用的码失效 |
| `identity/whitelist.json` | 受信模块公钥 | 所有模块需重新配对 |
| `admin/admin.json` | Argon2id 口令哈希 | 只能 `admin reset` |
| `admin/core_identity.key` | 管理面绑定身份 | 绑定票据失效 |
| `admin/devices.json` | 设备公钥 | 所有设备被吊销 |
| `admin/sessions.json` | 管理面 refresh 会话 | 管理员被登出 |
| `ui_sessions.json` | 浏览器会话（只存 `sha256(token)`） | 浏览器被登出 |
| `sessions.db`、`blob.sqlite3`、`blobs/` | 会话、附件元数据与字节 | 丢历史与附件 |
| `audit/audit.db` | 审计日表 | 丢审计轨迹 |
| `skills/` | 已安装技能 | 丢技能 |
| `setup.token` | 仅初始化前存在 | **不要恢复**：启动会轮换 |

### 从干净目录恢复

1. 停掉所有写入进程。单独保留失败现场，**不要原地覆盖解压**。在隔离环境的空目录
   恢复同一个已验证的备份点。阻断外部流量、外部凭据使用和自动拉起模块；启动前核对
   挂载点、属主、权限、TLS 信任和全部生效的数据路径。不要复用旧初始化令牌。
2. 旧快照可能早于某次撤销。**重连客户端和模块前**，依据当前可信记录，核对已撤销设备、
   模块授权、会话、配对码和已轮换的凭据；必要时用受支持的方式使旧授权失效并重新配对。
   如果无法确认当前授权，或无法隔离启动，就维持停机。
3. 在隔离环境中验证数据完整性和身份，再单独启动配套的 Core。按 §14 检查后再接入
   已核准的模块与客户端。直接复制运行中的 WAL 数据库，或逐个文件备份，不能证明
   各数据库与附件之间的状态一致。

---

## 14. 升级与回滚

**不要让旧 Core 直接打开新版已使用过的数据。** 从 `v0.2.0-beta.1` 升级到
`v0.8.0-beta` 时，首次启动就可能改变存储。使用模拟模型的本地试用程序不是生产迁移工具。

1. 按 §3.1 对照可信发布校验和核实版本与架构。按 §3.2 在旧目录旁准备新目录和配套依赖，
   沿用现有服务账户，暂不切换 `current`。核对 `core.toml` 和 `config.overrides.json`
   的兼容性。未知配置键可能阻止启动，不能靠清空设置解决。
2. 暂停写入并核实停机备份（§13）。先用可弃用的副本演练，不在唯一副本上试错。
   切换期间保持隔离，改用已审核的新版本，先启动 Core。
3. 在实际配置的地址验证 TLS 信任和目标身份。核对数据面 `/healthz` 的版本和审批模式，
   再确认管理面 `/admin/api/health` 健康。Linux x86_64 旧包 `0.2.0-beta.1` 的
   **管理面**可能返回 `1.0.0`，这不是它的发行版本。不要跳过证书校验。
4. 核对设置、已知会话和既有附件。数据面配对和管理授权分开验证。逐一接回匹配版本的
   模块与客户端，验证实际业务后才恢复正常写入。

**回退会丢失备份后的变化。** 先再次停写并确认影响。按 §13 同时恢复旧软件、配置、
Core 状态及全部模块数据。在隔离环境重核授权与身份，重新执行健康和业务检查。
只切换发布目录的符号链接并不能回退数据。

---

## 15. 故障排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `No module named vade` | `PYTHONPATH` 少了 `core` | 两个路径都用绝对路径导出 |
| `protocol core python binding is not importable` | 少了 `protocol/core/python`、架构不符或 `.so` 缺失 | 装对应 `ARCH` 的发布包 |
| 配置预检失败 | 配置文件缺失、无权读取或配置无效 | 核对 §5.5，用服务账户复跑 §10 的预检 |
| `UNKNOWN_CONFIG_KEY: llm.xxx` | 键名拼错或多写 | 只保留 schema 里的键 |
| `refusing to start the admin plane on non-loopback host` | 远程 `admin_host` 没配 TLS | 配 `[tls].cert`+`key`，或绑回环 |
| `refusing to start the data plane` | 非回环 `core.listen` 未配 TLS | 配齐证书和私钥，或让同机反代连接回环地址 |
| `invalid TLS configuration` | PEM 文件无法加载、证书过期或私钥不匹配 | 检查路径、权限、证书日期和配套未加密私钥 |
| `cannot verify process core-dump protection` | 进程保护不可用 | 检查系统支持和服务沙箱配置，不提供不安全绕过 |
| `another core is already running with data dir` | `core.lock` 被占 | 停掉另一个进程；不要删正在持有的锁 |
| 管理面 `403 ORIGIN_MISMATCH` | `Host`/`Origin` ≠ `core.admin_host` | 用隧道；不要按域名反代 `/admin` |
| 8443 上访问 `/admin` 得到 `404` | 设计如此 | 用 8444 |
| 配对后浏览器立刻掉会话 | 明文 HTTP 下的 `Secure` cookie | 上 HTTPS，或用 `http://127.0.0.1` |
| `POST /ui/session` → `400 pair_code is required` | body 不是合法 UTF-8 JSON（常是中文码被 shell 转码） | 把 body 写成 UTF-8 文件，用 `--data-binary @body.json` |
| 兑换返回 `CODE_INVALID` | 配对码过期、用途不符或已使用 | 由授权设备按 §8.1 重新签发浏览器码 |
| `CODE_EXPIRED` | 超过 600 秒 | 重启拿新码 |
| 初始化 `ADMIN_LOCKED` | 该 IP 5 分钟内错 5 次 | 等 5 分钟 |
| 反代后所有人配对都被锁 | 客户端都是 `127.0.0.1`（§11.4） | 等待；不要连续试码 |
| 模块 `core public key unknown` | 没设 `CORE_PUBLIC_KEY`，也没有 `core_pin.json` | 用 §9.3 的 64 位 hex |
| 模块 `core only accepts IK responders today` | SDK 或 Core 版本较旧 | 去掉配对码；按 §9.3 手工登记 |
| 模块握手被 1011 关闭 | 白名单池为空/读不出来 | 查 `identity/whitelist.json` 与 fingerprint |
| 模块 `PERMISSION_DENIED` TLS 指纹不符 | 混淆证书与密钥指纹 | 核对证书 DER、Noise 公钥和 CA；禁止跳过证书校验 |
| 上传被 HTML `413` 挡住 | 反代 `client_max_body_size` 太小 | 调到大于 `attach.max_bytes` |
| `admin print-setup-token` 说 already initialised | `admin/admin.json` 已存在 | 正常，token 已不再使用 |
| `admin …` 说 core appears to be running | CLI 拒绝写运行中的 `data_dir` | 先停服务 |

---

## 16. 安全清单

上线前逐条确认：

- [ ] 专用 `vade` 用户，无 shell、无 root、无 sudo。
- [ ] `/var/lib/vade` 0700、`data_dir` 0700，`core.key` / `setup.token` /
      `whitelist.json` / `admin.json` 0600，unit 里 `UMask=0077`。
- [ ] `/etc/vade/core.toml` 0640 `root:vade`，没有密钥字面量（加载器会拦，
      但仍要自查）。
- [ ] LLM 密钥只在 `/etc/vade/vade.env`（按 §4 限制访问）或编排器 secret 里；
      `api_key_env` 只写变量名。
- [ ] 两个面都绑回环，公网只开 443。
- [ ] TLS 在反代终止且用正式证书，HTTP 跳 HTTPS。
- [ ] 管理面**不**由反代发布；保留回环绑定，或在受限内网使用 Core TLS 和防火墙。
- [ ] `[dev].allow_all = false`，unit 带 `--production`，且预检成功。
- [ ] 初始化已完成（`admin/admin.json` 存在、`setup.token` 已删），口令 ≥12
      字符且只以 Argon2id 存储。
- [ ] 管理设备可以按需签发配对码，服务启动日志不含明文凭据，日志访问受限。
- [ ] `audit.retention_days`（默认 30）符合合规要求，`audit/audit.db`
      所在卷空间充足。
- [ ] 备份加密、异地，且演练过恢复。
- [ ] 发布包按 `SHA256SUMS` 校验。
- [ ] 防火墙：8443/8444 对不可信网络关闭；模块密钥逐个白名单。
- [ ] 已知“删除 `ui_sessions.json` = 所有浏览器下线”。
- [ ] 监控 `/healthz`、`/readyz` 与 `/admin/api/health`；对反复重启告警
      （`Restart=on-failure` 会把崩溃循环藏起来）。

---

## 附录 A —— `data_dir` 结构

```text
data/
├── core.key                  0600  core X25519 种子
├── core.lock                 0600  单实例锁（运行期持有）
├── pairing.sqlite3           0600  哈希后的配对码
├── pairing.pepper            0600  配对码查询密钥
├── sessions.db               0600  会话（SQLite，WAL）
├── blob.sqlite3              0600  附件元数据
├── blobs/                    0700  附件字节（含 tmp/、orphan/）
├── audit/
│   ├── audit.db              0600  审计日表
│   └── audit.deadletter.jsonl      写失败的审计行
├── identity/
│   └── whitelist.json        0600  受信模块公钥
├── admin/
│   ├── admin.json            0600  口令哈希、创建时间
│   ├── core_identity.key     0600  管理面身份
│   ├── devices.json          0600  设备公钥
│   └── sessions.json         0600  管理面 refresh 会话
├── ui_sessions.json          0600  浏览器会话（只存 sha256(token)）
├── setup.token               0600  仅初始化前，成功后删除
├── skills/                        已安装技能
└── config.overrides.json          管理页写入，启动时读取
```

## 附录 B —— 本文实测过的命令

环境：Linux x86_64、Python 3.12.3、`dev_gingshan`。

| 检查 | 结果 |
|---|---|
| `python -m vade --help` / `admin --help` | 列出可用参数与管理子命令 |
| 最小 `core.toml` 启动 | `vade: listeners up — data ws://127.0.0.1:18443 admin http://127.0.0.1:18444` |
| 交互式启动横幅（未启用生产模式） | `pair_code=… purpose=browser expires_in=600s` + `setup_token=acs_…` |
| `GET /healthz` | `{"ok": true, "version": "<build-version>", "policy_mode": "default"}` |
| `GET /admin/api/health` | `200`，带审计计数 |
| `GET /login`、`GET /` | `200 text/html`（`admin-ui/dist/index.html`） |
| `GET /assets/index-*.js` | `200` —— 已挂载 SPA bundle（§7.4） |
| `GET /admin` | `404` JSON —— 入口是 `/login`，不是 `/admin` |
| `GET /admin/setup`（回环） | `setup_required:true`、`requires_token:false`、`bind_url`、`fp8` |
| `POST /admin/setup` | `200`，`admin/admin.json` 0600，`setup.token` 删除 |
| `admin init --password-stdin` | `initialised`，文件同上 |
| `admin print-setup-token` / `print-fingerprint` | `acs_…` / `982d2236708d425b` |
| `POST /ui/session` | `200`，两个 `Set-Cookie`，`{"device_id":"ui-…"}` |
| 二次兑换 | `400 CODE_INVALID` |
| `--strict`、`--no-pair-banner`、`--bind`、`--admin-bind` | 均生效；`--no-pair-banner` 无横幅 |
| `SIGTERM` | `Application shutdown complete`，退出码 0 |
| 端口检查 | 数据面与管理面都在配置的回环端口上 |

本环境未执行：systemd unit（此处没有 systemd PID 1）、Caddy/Nginx reload、
aarch64 发布包。unit 与反代文件只在有对应二进制时做了语法检查。
