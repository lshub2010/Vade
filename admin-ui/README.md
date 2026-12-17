# admin-ui

Vade 管理面前端。React + TypeScript + Vite，**不引 UI 框架**，只用原生 CSS 变量。
当前交付的是 **Core 同源托管的只读浏览器管理页**（`https://<host>:8444/login`）。
App 内置页仅有会话隔离与协议测试，**原生宿主尚未交付**。切勿用远程页面注入凭据来替代宿主。
参见 [D99 接线边界和验收](WEBVIEW-CONTRACT.md)。

## 命令

```bash
npm ci
npm run dev        # http://127.0.0.1:5173，/admin/api 代理到 https://127.0.0.1:8444
npm run build      # tsc --noEmit && vite build；产物在 dist/，提交进仓库
npm run typecheck
```

CI 会跑 `npm ci && npm run build`，然后校验 `git diff --exit-code -- admin-ui/dist`：
**改了源码就必须提交重新构建的 dist**，否则流水线红。

## 页面与权限

| 路由 | 状态 | 说明 |
|---|---|---|
| `/login` | 已实现 | 表单形态随运行形态变化；固定显示 core 身份指纹 `fp8` |
| `/nodes` | 已实现 | 模块/实例/状态/地址/版本/RTT/最后心跳/工具数；停用·启用·吊销·断开 |
| `/setup` | 已注册 | 首次配置，仍受服务端状态与认证限制 |
| `/audit` | 已注册 | 审计记录 |
| `/settings` | 已注册 | 登录与设备、默认模型、策略与只读配置 |
| `/skills`、`/memory`、`/topology` | 已注册 | 技能、记忆、拓扑；可用操作取决于服务端与会话权限 |

### Core 本机模块

登录后在「节点 → Core 本机模块 → 查看清单」可核对主机预置包的来源、版本、清单
SHA-256 与上次连接状态。展开时才读取 `GET /admin/api/local-modules`；安装过程中
每 2.5 秒复查，最多约 2 分钟，可手动刷新。只有 Core 返回 `ready` 时显示已认证连接。

此面板**始终只读**。安装不是技能审批、进程控制台或远程上传。已绑定的管理员需在
Android 或桌面原生管理页选择「安装模块与查看状态」，核对 Core 地址和包信息，
输入管理员密码并明确确认。密码和安装提交不经过网页或桥。旧 Core 不支持此清单时，
不影响原有邀请配对。参见 [设备页边界](WEBVIEW-CONTRACT.md)。

### 全局默认模型（FR-8.46）

`GET /admin/api/config` 中的 `llm.default_model` 由这台管理面自己的运行时提供。
`value` 是保存的全局设置，不是某个会话的实际路由。`values` 只列当前可用的完整
模型 ID，以及表示“按优先级自动选择”的空字符串。已选但离线的模型保留原值，
不可重新选择，是否回退由内核决定。

这是现有配置接口上的增量实现，不新增数据面写 RPC，也不修改冻结的 C-08。
旧内核未提供该项、`writable` 不为真、没有强 `etag`、浏览器只读或来源为
`env` / `cli` 时，不渲染写控件。经设备认证的管理员确认后，客户端使用
`PUT /admin/api/config`，正文为 `{"key":"llm.default_model","value":"…"}`，
`If-Match` 须原样携带**该行**的带引号 `etag`，原有设备认证和 CSRF 检查照常生效。
模型下线或 ID 无效返回 400，旧版本或缺少前置条件返回 409，权限不足返回 403。
保存后重新读取配置，不重放未确认或冲突的写入。选择仅影响未显式指定模型的
会话的下一轮，不重建会话，也不改写历史。

## 路由

用 hash 路由（`#/nodes`）。原因：同一份 `dist` 既要被 core 托管在 `/admin/`，也要被 App 以
自定义 scheme 打开，路径路由在 `app://` 下不可靠；hash 路由不要求服务端 rewrite。
入口 `src/app/router.ts`，只有几十行，没有引路由库。

## 运行形态（`webview` / `browser`）的判定

启动时一次性确定页面形态，不允许 URL、后续页面变量或登录响应切换凭据类别。

- 无 App 标记的系统浏览器只用同源 Cookie。只在 `sessionStorage` 记录双提交 CSRF，
  允许登录、首次配置和退出；管理操作只读，Core 独立校验权限。
- 设备协议夹具只接受显式 `mode: 'webview'` 的单次会话投影；无有效授权、退出、
  401 都不会改用 Cookie。页面不调用原生登录或刷新方法，不输入密码、不批准技能、
  不核对指纹。只读状态、配置和画布的协议测试不证明真实 WebView 可用。
- `file:`、`app:` 及非 HTTPS 设备来源不向管理面发请求；浏览器本机回环开发模式除外。

## 安全约束（改动时别破坏）

- 页面内**没有** `dangerouslySetInnerHTML`；所有节点数据按文本插值。
- 401 统一回登录页；登录失败文案统一「密码或设备不正确」，不区分密码错 / 设备未登记 / 签名错。
- 确认弹窗必须写影响面（几个工具、哪些工具、几个会话），不是「确定吗」。
- 破坏性操作（停用、吊销）在确认框里就是危险色。
- 窄屏（<768px）可用：操作按钮在卡片底部，不靠 hover；没有 `hidden md:block`。

## 部分接口

| 方法 | 路径 | 用途 |
|---|---|---|
| POST | `/admin/api/login/challenge` | 取 challenge（浏览器登录的前置） |
| POST | `/admin/api/login` | 密码登录；browser 形态只 Set-Cookie |
| POST | `/admin/api/logout` | 退出 |
| GET | `/admin/api/health` | 探活；若 core 在此下发 `fp8` 就用它 |
| GET | `/admin/api/nodes` | 节点列表（白名单字段） |
| PATCH | `/admin/api/nodes/{id}` | 停用 / 启用（body `{enabled}`） |
| POST | `/admin/api/nodes/{id}/disconnect` | 断开 |
| POST | `/admin/api/nodes/{id}/revoke` | 吊销（破坏性） |

契约：`schema/admin-api.yaml`（C-08）。节点 id 含 `#`，请求前必须 `encodeURIComponent`。

## 已知缺口（不在本批范围，已记录在 `batch-results/u1-adminui.md`）

1. **管理面身份核对只覆盖本机直连**：Core 在受信 HTTPS 回环浏览器导航的 `/` 和
   `/login` 页面通过 `vade-fp8` meta 提供管理面 Ed25519 公钥指纹。远程页面和缺少
   可信来源信息的请求不注入，未解锁的远程首次设置不返回票或指纹。健康检查不增加身份字段。
   请对照可信启动终端的 `Admin fp8`，或在服务端指定该实例实际使用的已有数据目录运行
   `python -m vade admin print-fingerprint --data-dir …`。不要使用数据面的 `--print-fingerprint`
   或 TLS 证书指纹。只比较同一网页上的两个值不构成独立核验；缺失或不匹配时不要输入密码。
2. **节点视图没有 `enabled` 字段**：`PATCH {enabled}` 能改，但 `GET /admin/api/nodes` 不返回
   当前启用状态。本页用「本次会话内已操作」的本地标记显示「已停用」，刷新后回到 core 的
   视图（在线/离线）。要准确显示，需要把 `enabled` 加进 §7.5 白名单。
