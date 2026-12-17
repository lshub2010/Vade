---
rfc: RFC-0023
number: RFC-0023
title: 首次模块配对与正式连接分离
status: proposed
date: 2026-12-14
owner: C2/C4/C5a
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/rpc.json@1.14.0
---

# RFC-0023 · 首次模块配对（FR-4.2、FR-4.9 至 4.11）

C-01 的 Rust 绑定在构造 XXpsk3 时就需要 PSK；C-15 的 PSK 又包含 Core
静态公钥的 BLAKE2s 摘要。增加**隔离的首次配对连接**解决这个顺序问题，不改
C-01 帧、握手、KAT 或普通 IK 路径。未明确要求首配时，IK 失败绝不自动降级。

## 身份与授权

1. 通过 C-08 已有的管理员设备认证及写权限闸门，调用
   `POST /admin/api/invites`，传 `{"purpose":"module","module_id":"com.example.hello","ttl":180}`。
   只读管理浏览器不能签发。按 C-03 验证模块名。每个模块一次只保留一张生效邀请；
   以响应 `expires_at`（Unix 秒）为准，旧请求传 600 秒也封顶至 180 秒。
   管理员可以用响应的 `invite_id` 调用原有 DELETE 路由撤销。
2. 只把一次性配对码交给这个模块。建议一次性注入 `VADE_PAIR_CODE`；
   不把码放进持久配置、历史记录、工单、日志或 URL。模块不需要管理员凭据。
   规范化、HKDF 与现有 C-15 一致。新存储使用 Argon2id PHC（64 MiB、3 次、1 路）
   加带服务器密钥的查询索引。旧 scrypt 记录可读。只有派生的首配 PSK 短时存于
   进程内；Core 重启后需要另签模块邀请。普通 IK 的已配对密钥不受影响。
3. 必须是**直接 WSS**，验证 CA、证书有效期和主机名。可显式增加对证书 DER 与
   静态 Noise 密钥分别计算的 SHA-256 校验；已有 Core 公钥或本地 pin 必须一致。
   不接受重定向、代理声明的身份、查询参数、Origin、浏览器 cookie、Authorization
   或子协议。C-15 的验证码与浏览器会话、管理登录和原生 UI 设备身份不能互换。

## 二进制 WSS `/ws/module-pair/v1`

最长 10 秒，每条消息不超过 2048 字节。仅在这条独立连接内，两条 UTF-8 JSON
二进制前言先于 C-01 帧。它们不是 JSON-RPC。第一条只含 `module_id`；Core
只回 `core_public_key`（64 位小写 hex）。未识别邀请的 PSK 随机且不可兑现。
SDK 在发送第三条握手消息前还要验证 msg2 中的 Core 静态密钥与前言一致。

随后完成 C-01 XXpsk3（`module_initiated`），只允许一条加密 C-05 请求：

```json
{"jsonrpc":"2.0","id":1,"method":"module/pair.complete","params":{"module_id":"com.example.hello","instance_id":"main"}}
```

`module_id` 须与前言、邀请相同；`instance_id` 遵循 C-03。公钥取自握手，不从
RPC 参数取值。消费前复核用途、期限、失败次数、当前邀请、已有指纹与保留范围；
只在精确条件 DELETE 成功一行后才原子写入白名单。仅允许该模块/实例，不能覆盖
其他密钥，不能把预先登记的身份转换为新权限，不能重启、启用或解除吊销节点。
成功通过加密帧返回：

```json
{"jsonrpc":"2.0","id":1,"result":{"paired":true,"module_id":"com.example.hello","instance_id":"main","fingerprint":"0123456789abcdef"}}
```

指纹为模块公钥 SHA-256 的前 16 个十六进制字符。拒绝则关闭连接（1008 或拒绝升级），
不对外区分邀请状态；SDK 返回 2，不重试配对码。五次失败销毁邀请。与浏览器和
管理安装共享每 IP 五分钟五次及全局五分钟二十次、锁定十五分钟的预算，成功不扣次数。
失败与失效审计无码、PSK、原始请求或异常内容。若恰在白名单落盘或回执时中断，
码可能已消费；先核对模块公钥及 Core pin，再尝试普通 IK 或为同一密钥重新签发。

SDK 校验完整响应后才写本地 pin，关闭首配连接，重新建立普通 IK 并发
`module/register`。首次配对连接从不进入普通 RPC 分发器或注册表。新身份只允许
已登记的模块方向方法，不能成为 UI、审批人或管理主体。已有手动预登记和仅支持 IK
的 SDK 保持原状。旧 Core 不支持此路径，仍需采用预登记方式。

| 验收 | 本地证据 |
|---|---|
| A1 四种 KAT 输入、原子消费、存储、过期、撤销、同码五次、共享预算、重启 | `core/tests/identity/test_module_bootstrap.py` |
| A2 设备签名管理登录、真实 WSS 与 Rust XXpsk3、重新 IK 注册、重启复用、权限和审计 | `core/tests/e2e/test_ui_modules_ws.py` |
| A3 只允许直接 WSS、拒绝已有 pin 冲突，独立 TLS/Noise 校验 | `sdk/python/tests/test_pairing.py`、`core/tests/e2e/test_ui_modules_ws.py` |
