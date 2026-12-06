# 远端管理面接入（手机连 /admin）

> 决策：**允许**手机（非 loopback）连接管理面。
> 状态：core 侧基础设施已具备并补齐配置；客户端侧待做。
> 关联：AC-51~54、AMEND-17、D99、FR-8.68。

## 1. 为什么需要这个决策

0.2.0-beta.1 里客户端有了技能页 / 记忆页 / 提案徽标，但**手机永远拿不到管理面数据**：

- 管理面默认 `127.0.0.1:8444`（`core/vade/admin/app.py:231`），手机连不到回环地址；
- 数据面协议**刻意不暴露**管理面地址：`schema/rpc.json:1300` 明写
  `/admin* is deliberately 404 here`；
- 管理面凭据（`Bearer` / `__Host-ac_admin`）与数据面 cookie（`__Host-ac_ui`）
  是两套独立 SessionStore，拿 UI cookie 当 Bearer 必然 401。

所以「手机能不能用技能页」本质上是「手机能不能连管理面」。

## 2. core 侧现状（已核实）

### 2.1 已经是对的

| 机制 | 位置 | 行为 |
|---|---|---|
| TLS 强制 | `admin/server.py:70 require_tls` | 非 loopback 且无 `[tls].cert`/`[tls].key` ⇒ **绑 socket 之前**就拒绝启动 |
| 端口隔离 | `admin/server.py:89 assert_isolated` | 管理面不得与数据面共用 8443；非 loopback 也不得用 80/443 |
| 写权限 | `admin/app.py:978 guard` | `session.mode == "browser"` 且非 GET/HEAD ⇒ 403 `READ_ONLY_SESSION` |
| CSRF | `admin/app.py:992` | browser 会话的写请求必须带 `x-csrf-token`（双提交） |
| 设备绑定 | `admin/bind.py:175-311` | X25519 换密钥 → HKDF → AES-256-GCM 封包（P-256/ed25519 公钥 + challenge 签名 + 密码 + 时间戳） |

**关键点**：写权限由**会话模式**决定，不是由来源 IP 决定。
browser 会话无论来自本机还是远端都只读；device 会话（Bearer）才可写。
这条界线本来就是对的，本轮补了测试把它钉死。

### 2.2 本轮修掉的问题

**问题 A：两个策略配置键从未被读取。**

`AdminConfig` 声明了 `allow_remote_readonly` 和 `remote_writes_require_device`
（`app.py:239-240`），但：

- `from_app` 从不读它们 ⇒ `allow_remote_readonly` 恒为 dataclass 默认值 `True`；
- `remote_writes_require_device` **全仓零读取点**（只有声明）。

配置项存在但不生效，比没有配置项更危险——它让人以为防线在那儿。

修：`from_app` 现在读两个键（`app.py:258-266`），默认值与 dataclass 一致，
所以**不写配置的行为逐字节不变**。

**问题 B：`schema/config.schema.json` 根本没有 `admin` 段。**

顶层 `additionalProperties: false`，所以用户写

```yaml
admin:
  allow_remote_readonly: false
```

会被 schema 直接拒绝：`Additional properties are not allowed ('admin' was unexpected)`。

这意味着 `from_app` 里所有 `admin.*` 的读取此前都是**死代码**——
`access_ttl_s`、`refresh_ttl_s`、`allowed_hosts`、`allow_remote_readonly` 全写不进去。

修：新增 `admin` 段，只放实际会被读取的 5 个键，各带 `default` 与 `x-vade.apply`：

| 键 | 类型 | 默认 | 作用 |
|---|---|---|---|
| `allowed_hosts` | array | `[]` | Host 头允许表；空 = 跟随 `core.admin_host` + 回环 |
| `access_ttl_s` | int ≥60 | `900` | access token 有效期 |
| `refresh_ttl_s` | int ≥60 | `2592000` | refresh token 有效期（30 天） |
| `allow_remote_readonly` | bool | `true` | 是否允许远端密码登录（只读 browser 会话） |
| `remote_writes_require_device` | bool | `true` | 保留项，见 §5 |

## 3. 让手机连上需要做什么

### 3.1 core 侧（配置即可，无需改代码）

```yaml
core:
  admin_host: "0.0.0.0:8444"      # 或具体内网 IP
tls:
  cert: /path/to/cert.pem          # 必须；否则 require_tls 拒绝启动
  key: /path/to/key.pem
admin:
  allowed_hosts:
    - "192.168.1.10:8444"          # 手机实际访问用的 host:port，必须写
```

`allowed_hosts` 漏写 ⇒ 每个请求 403 `ORIGIN_MISMATCH`（`app.py:948-953`）。
这是最容易踩的坑。

### 3.2 客户端侧（待做）

| 事项 | 前置 | 说明 |
|---|---|---|
| 管理面地址输入 + 持久化 | 无 | 现在 `AdminClient(baseUrl=...)` 由调用方必填，客户端**没有任何发现机制** |
| 设备密钥对（P-256/ed25519） | 选 KMP 加密库 | 仓内**零** X25519/HKDF/AES-GCM/P256 代码 |
| `/admin/bind` 全套 | 上一行 | 扫二维码取 ticket → `bind/info` → 封包 → `POST /admin/bind` |
| token 存取与刷新 | 设备密钥 | refresh 需设备签名（`app.py:1307`） |
| 接线 | token 就绪 | `tokenProvider → AdminClient → HttpAdminApi → AppShell → ProfileScreen` |

**现状**：`AppShell` 没有任何 token provider 可传，所以 `ProfileScreen.adminApi`
保持 `null`，两个入口进去是诚实的未授权态（`AdminClient.kt:121-122` 对空 token
零请求）。

## 4. 安全边界（必须守住）

1. **非 loopback 必须 TLS**——`require_tls` 已在 socket 创建前拦住，不能绕过。
   `/admin` 携带密码、Bearer、setup token，明文 HTTP 等于把凭据广播到局域网。
2. **browser 会话恒只读**——与来源无关。远端手机浏览器打开 `/admin` 只能看。
3. **写必须设备绑定**——Bearer 来自 `/admin/bind` 的 P-256/ed25519 签名流程。
4. **`allowed_hosts` 是硬闸门**——写错就是全站 403，不会静默降级。

## 5. `remote_writes_require_device` 的现状（诚实说明）

这个键的**语义**是「远端写必须设备绑定」。但实测：

- 写权限只由 `session.mode` 决定（`app.py:978`），与远端/本地无关；
- 该键全仓零读取点，置 `false` **不会**让 browser 会话变可写。

也就是说，它描述的约束**已经由会话模式天然满足**，这个开关没有独立分支。

保留它（而不是删掉）的理由：删配置键属于破坏性变更；而它的默认值 `true`
与真实行为一致，不会误导。schema 里的 `description` 已如实写明「保留项，
置 false 不会让 browser 变可写」。

如果将来要支持「远端 browser 可写」这种形态，才需要给它加真实分支——
那是一个安全决策，不在本决策范围内。

## 6. 验收

| 项 | 方式 |
|---|---|
| 两个策略键真被读 | `core/tests/admin/test_remote_plane_policy.py::TestPolicyConfigIsActuallyRead`（变异验证：改回硬编码 ⇒ 精确红） |
| 写权限按会话模式 | 同文件 `TestWriteAuthorityIsBySessionMode`（远端 browser 403 / 本机 browser 也 403 / 远端 device 可写） |
| 远端只读开关 | 同文件 `TestRemoteReadonlySwitch`（远端 401 / 本机 200） |
| schema 接受 `admin` 段 | `tools/check_contracts.py` 的 config metadata 检查 |
