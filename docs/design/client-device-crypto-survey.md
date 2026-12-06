# 客户端设备密钥选型（B7 前置调研）

> 目的：给客户端选一条能做 `/admin/bind` 设备绑定的加密路线。
> 结论：**方案 A（`cryptography-kotlin`）**，但有一个必须先验的编译风险。
> 日期：2026-12-06　状态：调研完成，未开工。

## 1. 协议要什么（从 core 读出来的，不是猜的）

`core/vade/admin/bind.py` + `auth.py` 的硬约束：

| 环节 | 算法 | 参数 | 证据 |
|---|---|---|---|
| 密钥交换 | X25519 | 32 字节 raw 公私钥 | `bind.py:126` `X25519PrivateKey.generate()` |
| 派生 | HKDF-SHA256 | salt=`b"vade-bind-v1"`，info=`b"aes-256-gcm"`，出 32B | `bind.py:110-114` |
| 封装 | AES-256-GCM | nonce 12B，tag 16B 附在密文尾 | `bind.py:70,181` |
| AAD | `"vade-bind-v1" ‖ fp8 ‖ SHA256(ticket) ‖ challenge ‖ kex_pub` | 六段拼接 | `bind.py:98-105` |
| 设备签名 | P-256 (ES256) **或** ed25519 | 直接签 `challenge` 原始字节（不预 hash） | `bind.py:215` |
| 公钥编码 | P-256 = **65 字节未压缩点**（`0x04` 开头）；ed25519 = 32 字节 raw | 服务端硬校验 | `bind.py:355-361` |
| 签名编码 | 接受 64B raw `r‖s` **或** DER | `auth.py:686-689` | |
| **low-S** | **`s > n/2` 一律拒绝** | `auth.py:692-695` | |

**最后一条是整个选型里最关键的约束**，见 §4。

## 2. 三个方案

### 方案 A：`cryptography-kotlin`（dev.whyoleg.cryptography）★ 推荐

KMP 库，把 JCA / WebCrypto / CryptoKit / OpenSSL3 包成统一 API。

| 维度 | 事实 | 来源 |
|---|---|---|
| Wasm 支持 | **`wasmJs` → WebCrypto provider**（官方 provider 矩阵明确列出） | 官方 providers 页 |
| X25519 | XDH 操作，JDK ✅ / WebCrypto ✅ | 官方 operations 表 |
| ECDSA P-256 | JDK ✅ / WebCrypto ✅，`SignatureFormat.RAW` 直接给 `r‖s` | API 文档 + DeepWiki |
| AES-GCM | JDK ✅ / WebCrypto ✅ | 同上 |
| HKDF | 全 provider ✅ | 同上 |
| ed25519 | JDK 需 15+（项目是 JDK 21 ✅）/ WebCrypto ✅ | 脚注 4、5 |
| 许可 | Apache-2.0 | POM |
| 活跃度 | 943 提交，2022 至今，0.6.0 在 Maven Central | GitHub / Maven |
| **版本风险** | **0.6.0 依赖 `kotlin-stdlib:2.3.20`，项目是 Kotlin 2.4.20** | POM |
| **成熟度** | **仍是 0.x**，API 可能破坏性变更 | |

**优点**：一份代码跑三端，不用写 `expect/actual`，`SignatureFormat.RAW` 正好对上 core 的 64 字节格式。
**风险**：Kotlin 2.3.20 → 2.4.20 的 metadata 兼容性必须实测；0.x 版本升级可能改 API。

### 方案 B：三端 `expect/actual` 调原生

| 维度 | 事实 |
|---|---|
| Android | JCA（`KeyAgreement.getInstance("X25519")`、`Signature.getInstance("SHA256withECDSAinP1363Format")`） |
| Desktop | JCA（JDK 21 全支持，含 `SHA256withECDSAinP1363Format`） |
| Wasm | WebCrypto（`crypto.subtle.deriveBits` / `sign` / `encrypt`），**全异步** |
| 依赖 | 零第三方 |
| 代码量 | 3 份实现 + 1 个 `expect` 接口 |

**优点**：无第三方依赖，符合项目「不凭空引入新技术」红线；平台实现成熟。
**缺点**：
- `expect fun` 必须全部写成 `suspend`（WebCrypto 异步传染）
- **三份实现行为必须一致**——尤其 low-S 归一化，三端都得写一遍
- Android 的 `SHA256withECDSAinP1363Format` 在 API < 33 上**不存在**（需手动 DER→raw 转换）

### 方案 C：libsodium / Rust 绑定

| 维度 | 事实 |
|---|---|
| Wasm | 需要 emscripten 构建链 |
| Android | 需要 NDK |
| 维护 | 多一层 native 构建 |

**否决理由**：Wasm + Android 都要额外工具链，与「本机不能编译、全靠 CI」的现状冲突。

## 3. 三方案对比

| | A `cryptography-kotlin` | B `expect/actual` | C libsodium |
|---|---|---|---|
| 第三方依赖 | 1 个库（Apache-2.0） | **0** | native 库 |
| 三端代码 | **1 份** | 3 份 | 1 份 + 构建链 |
| Wasm 可行 | ✅ 官方支持 | ✅ 但全异步 | ⚠️ 需 emscripten |
| low-S 归一化 | 仍要自己写 | 仍要自己写（×3） | 库可能自带 |
| CI 可验证 | ✅ | ✅ | ❌ 本机建不了 |
| Kotlin 2.4.20 风险 | ⚠️ **待验** | 无 | 无 |
| 0.x API 变动风险 | ⚠️ | 无 | 低 |

## 4. 无论选哪个方案都必须自己做的事

**WebCrypto 的 ECDSA 签名不做 low-S 归一化。** 实测（ecdsa.com 在 Node/Chromium/Firefox/WebKit 四个引擎上跑）：

- `sign()` 输出 `high-S` 或 `low-S` 是**随机的**（64 次签名里两种都出现）
- `verify()` 对 high-S **一律接受**

而 core **明确拒绝** `s > n/2`（`auth.py:692`），理由是「可延展孪生签名会让 challenge 不再一次性」。

**后果**：不归一化的话，绑定会**约一半概率随机失败**，且难以复现。

归一化只需 4 行：

```kotlin
val n = BigInteger("FFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551", 16)
val s = BigInteger(1, sig.copyOfRange(32, 64))
val lowS = if (s > n.shiftRight(1)) n.subtract(s) else s
// 写回 sig[32..64]
```

这条必须**三端都走同一个函数**（若选方案 B），或走同一个 commonMain 工具（方案 A）。测试要有一条「喂 high-S 断言被拒」+「归一化后成功」的双向用例。

## 5. 推荐与理由

**选方案 A**，理由：

1. **Wasm 是决定性的**。方案 B 的 Wasm 侧 WebCrypto 全异步，会把 `expect fun` 全部污染成 `suspend`，而 `cryptography-kotlin` 已经处理好了这个（它的 WebCrypto provider 内部就是 suspend 桥接）。
2. **一份实现 = 一份 low-S 逻辑**。方案 B 要写三遍，三遍就可能漂移。
3. `SignatureFormat.RAW` 直接对上 core 的 64 字节格式，不用自己转 DER。
4. Apache-2.0，无 copyleft 顾虑。

**但有一个必须先验的前置条件**：`kotlin-stdlib:2.3.20` 编出来的库，在 Kotlin **2.4.20** 项目里能不能用。

## 6. 开工前必须先做的一件事（探针）

不要直接写绑定代码。先做一个**最小可编译探针**：

```
1. 在 composeApp/build.gradle.kts 加两行依赖：
   implementation("dev.whyoleg.cryptography:cryptography-core:0.6.0")
   implementation("dev.whyoleg.cryptography:cryptography-provider-optimal:0.6.0")
2. 写一个只用 SHA256 的 3 行函数（commonMain）
3. 推到分支跑 CI
```

- **CI 绿** → 兼容，按方案 A 开工
- **CI 红在 metadata / 版本** → 退回方案 B

这个探针只需一次 CI（约 6 分钟），比写完 2000 行再发现编不过便宜得多。

## 7. 若探针失败（方案 B 的落地要点）

| 端 | 关键 API | 坑 |
|---|---|---|
| Desktop (JVM) | `KeyAgreement.getInstance("X25519")`、`Signature.getInstance("SHA256withECDSAinP1363Format")` | JDK 21 全支持 |
| Android | 同上，但 **P1363 格式 API 33+ 才有** | 低版本要 DER→raw 手动转 |
| Wasm | `crypto.subtle.deriveBits({name:"X25519"}, ...)` | 全异步；且**只在 secure context 可用**（`https` 或 `localhost`） |

Wasm 那条尤其要注意：`crypto.subtle` 在明文 `http://` 页面是 `undefined`。客户端 Wasm 版必须跑在 https 或 localhost 上，否则整条绑定链直接不可用。

## 8. 实测结果（探针已跑完，2026-12-06）

探针分支 `tmp/b7-crypto-probe`，PR #14，CI run 47613383206。

### 结论：**方案 A 可行，采用**

| 验证项 | 结果 |
|---|---|
| Kotlin 2.4.20 能否消费 0.6.0（POM 声明 stdlib 2.3.20） | ✅ **能**（依赖解析成功，metadata 可读） |
| `CryptographyProvider.Default` 在 desktop target 能否找到 provider | ✅ **能**（空输入的 `e3b0c442...` 标准值断言通过） |
| SHA-256 真执行（不只是编译） | ✅ 两条 FIPS 向量 + 确定性断言全过 |
| 测试增量 | 2001 → **2004**（+3），`files` 227 → 228 |

### 探针发现的关键事实：**所有操作都是 suspend**

第一次 CI 红在：

```
e: CryptoProbe.kt:22:59 Suspend function 'suspend fun hash(data: ByteArray): ByteArray'
   can only be called from a coroutine or another suspend function.
```

这不是兼容性失败，是 **API 形状**：WebCrypto 的 `crypto.subtle` 全异步，库为了三端一个 API，把操作统一成了 `suspend`。

**对接口设计的影响是决定性的**：`AdminBindCrypto` 的每个方法（X25519 协商 / HKDF / AES-GCM / ECDSA 签名）都必须是 `suspend`。

这条也回答了方案 B 的一个疑虑——`expect/actual` 那条路的 Wasm 侧本来就要 `await`，所以 **suspend 传染不是选方案 A 的代价，而是这个功能的固有形状**。

### 更新后的依赖坐标

```kotlin
// composeApp/build.gradle.kts · commonMain
implementation("dev.whyoleg.cryptography:cryptography-core:0.6.0")
implementation("dev.whyoleg.cryptography:cryptography-provider-optimal:0.6.0")
```

官方要求 Kotlin 2.3.0+，项目 2.4.20 满足。

## 9. 调研的局限（诚实说明）

- ~~没有实际编译验证~~ → **已补**，见 §8。
- **没有读 `cryptography-kotlin` 的源码**：WebCrypto provider 的具体行为（X25519 的 `deriveBits` 输出长度、AES-GCM 的 nonce 处理、ECDSA `SignatureFormat.RAW` 的实际字节序）来自官方文档与 DeepWiki，未逐行核对。写 `AdminBindCrypto` 时要逐条用 core 的 KAT 验证。
- **ed25519 路线未深究**：core 同时支持 p256 与 ed25519。选 ed25519 可以**完全避开 low-S 问题**（EdDSA 无延展性），但需要确认库的 EdDSA 在三个 provider 上都能出 raw 32 字节签名。**这条值得在写实现时一并试**——如果 ed25519 可行，§4 的 low-S 归一化整块都可以删掉。
- **Wasm 的 secure context 约束未验证**：`crypto.subtle` 只在 `https` 或 `localhost` 可用。客户端 Wasm 版必须跑在这两者之上，否则绑定链直接不可用。这一条要在 Wasm 侧真跑一次才能确认。
