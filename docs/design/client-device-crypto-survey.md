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
- **ed25519 已定论**：见 §10，Android 不可行，改回 P-256。
- **Wasm 的 secure context 约束未验证**：`crypto.subtle` 只在 `https` 或 `localhost` 可用。客户端 Wasm 版必须跑在这两者之上，否则绑定链直接不可用。这一条要在 Wasm 侧真跑一次才能确认。

## 10. ed25519 路线否决（2026-12-06 追加调研）

用户选了 ed25519（理由是 EdDSA 无延展性，可整块删掉 §4 的 low-S 逻辑）。调研后发现**这条路在 Android 上不成立**，必须改回 P-256。

### 证据链

**1. `cryptography-kotlin` 官方算法表脚注**（Digital Signatures 页）：

> EdDSA · JDK ✅**³** · WebCrypto ✅⁴ · Apple ❌ · CryptoKit ✅⁵ · OpenSSL3 ✅
>
> ³ **Requires JDK 15+; use BouncyCastle on older JDK or Android**

注意「**or Android**」——即使在 JDK 21 上，**Android 仍被单独点名为需要 BouncyCastle**。

**2. Conscrypt 官方 CAPABILITIES.md**（`android.googlesource.com/platform/external/conscrypt`）：

`KeyPairGenerator` 支持列表只有 `EC` 和 `RSA`，**没有 EdDSA / Ed25519**。
`Signature` 有 EdDSA，但生成不了密钥。

**3. Google IssueTracker #399856239**（2025-03，最终 **Won't Fix (Infeasible)**）：

> **Ed25519 signatures are not yet supported by Conscrypt in the Android platform**, so I am unsure how the test quoted in comment #1 has ever passed.

**4. Android 官方 API 文档**：`Signature.Ed25519` = **API 33+**；但 `KeyPairGenerator.Ed25519` **只由 `AndroidKeyStore` 提供**，而 Keystore 只产出它自己保管的密钥（不可导出 raw bytes）。

**5. 真实项目实测**（API 35）：

> Android has no ordinary Ed25519 provider. `KeyPairGenerator.Ed25519` and `KeyFactory.Ed25519` come from `AndroidKeyStore` and from nowhere else — and Keystore only makes keys it keeps.
> **It compiled, passed 81 tests on a laptop, and threw "Not initialized" on the first launch on a phone.**

### 为什么这直接否决了 ed25519

core 要求客户端**交出 raw 32 字节 ed25519 公钥**（`bind.py:360`：

```python
if name == "ed25519" and len(raw) != 32:
    raise VadeError("BIND_KEY_UNSUPPORTED", "ed25519 public key must be 32 raw bytes")
```

而 AndroidKeyStore 的密钥**不可导出**——拿不到那 32 字节。走 BC 可以导出，但要额外引 `bcprov-jdk18on:1.83`（约 8 MB），并且：

- `cryptography-provider-optimal` 在 Android 走 JDK provider，**不会自动带 BC**
- 要用 BC 得给 Android 源集单独配 provider（`CryptographyProvider.JDK(BouncyCastleProvider())`），**破坏「三端一份代码」**

### 最危险的地方：CI 抓不到

客户端 CI 的 `android` job **只编译不运行**。上面那个真实项目的原话是「笔记本上 81 个测试全绿，真机首次启动抛 Not initialized」——这正是本仓 CI 的结构性盲区。

### 结论

| 方案 | Android 可行性 | 额外依赖 | 判定 |
|---|---|---|---|
| ed25519（原生 provider） | ❌ 密钥生成不可用 | — | **否决** |
| ed25519 + BouncyCastle | ✅（需 BC 导出 raw） | +8MB，Android 单独配 provider | 可行但代价大 |
| **P-256（ECDSA）** | ✅ JCA 原生支持（API 11+） | 0 | **采用** |

**回到 P-256**，并按 §4 做 low-S 归一化。low-S 那 4 行代码的成本，远低于为 Android 单独引 BouncyCastle 并维护两套 provider 配置。

### 这次调研的价值

如果直接按 ed25519 写实现：桌面 CI 会全绿，Android 编译也会绿，**只有在真机上第一次绑定时才会失败**，而且错误是 `Not initialized` 这种完全指不出方向的信息。

这正是「先做调研再做实现」的意义——一条 web 搜索省掉了一次真机调试轮回。

## 11. BouncyCastle 运行时可行性（2026-12-06 实证）

用户选「引入 BouncyCastle（+8MB），让 minSdk 24 全版本可用」。以下是**实际下载 jar 检查**的结果，不是推测。

### 11.1 provider 是怎么被找到的

`cryptography-provider-jdk-bc-jvm:0.6.0`（3714 字节）里确实有：

```
META-INF/services/dev.whyoleg.cryptography.providers.jdk.DefaultJdkSecurityProvider
  → dev.whyoleg.cryptography.providers.jdk.bc.BcDefaultJdkSecurityProvider
```

**这是 ServiceLoader 机制**：`provider-jdk` 用 `ServiceLoader.load(DefaultJdkSecurityProvider::class.java)` 发现实现。只要这个文件在 classpath 上，JCA provider 就被换成 BC。

**代价**：这也意味着它会被 **R8/minify 裁掉**（常规事故）。当前 `composeApp/build.gradle.kts` 没有 `buildTypes` 配置、AGP 默认不 minify，所以**现在没风险**；将来开 `isMinifyEnabled = true` 时必须加 keep 规则：

```proguard
-keep class dev.whyoleg.cryptography.providers.jdk.bc.** { *; }
-keep class dev.whyoleg.cryptography.providers.jdk.DefaultJdkSecurityProvider
-keepnames class * implements dev.whyoleg.cryptography.providers.jdk.DefaultJdkSecurityProvider
```

### 11.2 BC 里真的有 X25519 吗

`bcprov-jdk18on:1.83`（8.2MB）实测含：

| 需要的 | class | 结论 |
|---|---|---|
| X25519 密钥对生成 | `KeyPairGeneratorSpi$X25519`、`$XDH` | ✅ |
| X25519 密钥协商 | `KeyAgreementSpi$X25519` | ✅ |
| X25519 公私钥 | `BC11XDHPrivateKey`、`BC11XDHPublicKey` | ✅ |
| P-256 (EC) | 984 个 `ec/` 下的 class | ✅ |
| Ed25519（顺带） | `KeyPairGeneratorSpi$Ed25519` | ✅ |

**注意最后一行**：BC **确实**有 Ed25519，这也反向印证了 §10 的结论——Android 上要 Ed25519 就得走 BC，原生没有。

### 11.3 仍然未验证的部分（诚实边界）

上面证明的是「jar 里有这些 class」。**没有**证明的是：

1. **APK 打包后 `META-INF/services` 是否还在** —— AGP 一般会保留，但没实测
2. **minSdk 24 的 Android 上这些 class 能否真跑起来** —— BC 的 X25519 实现有 `META-INF/versions/11` 和 `15` 两套（multi-release jar），低版本 Android 走哪套、是否兼容，没测
3. **`android` CI job 零测试**（`ci.yml:115` 只有 `assembleDebug`，且有 `continue-on-error: true` 在 `ci.yml:93`）—— 所以「CI 全绿」**不覆盖 Android 运行时**

这三条只能靠真机。**在真机验证之前，不能声称 Android 绑定可用。**

### 11.4 桌面为什么不加 BC（审查 P1-1/P1-2 纠正过一次）

**原结论写错了**，这里保留纠错过程，因为它是「文档撒谎会让人写重复代码」的典型案例。

#### 错在哪

初版说：「`provider-jdk` 的 `defaultProvider` 有 `size > 1` 检查，如果 classpath 上有两个 `DefaultJdkSecurityProvider`（一个 JDK 自带、一个 BC），会直接 error。所以 BC 只能加在 androidMain。」

**两条都错**：

1. 实测 `cryptography-provider-jdk-jvm-0.6.0.jar` 的 `META-INF/services/` 下**只有** `CryptographyProviderContainer`，**没有** `DefaultJdkSecurityProvider`：

   ```
   $ unzip -l cryptography-provider-jdk-jvm-0.6.0.jar | grep services
     178  META-INF/services/dev.whyoleg.cryptography.CryptographyProviderContainer
   ```

   加桌面也只有一个 SecurityProvider，不会触发 `size > 1`。那个检查针对的是两个 *SecurityProvider* 实现并存（例如 JDK 自带 + BC provider 包），不是 bcprov 这个纯算法库。

2. 「`devicePublicKey` 要桌面支持就得自己写 `G·d`」——**库已经写好了**。`javap -c` 反编译：

   ```
   BouncyCastleBridge.deriveEcPublicKey(ECPrivateKey, String):
     ECNamedCurveTable.getParameterSpec(curve).getG()
     ECPrivateKey.getS()
     ECPoint.multiply(BigInteger)      ← 就是 G·d
     ECPoint.normalize()
   static {}:
     Class.forName("org.bouncycastle.jce.ECNamedCurveTable") → isAvailable
   ```

   `isAvailable` 的唯一条件就是 bcprov 在 classpath 上。

#### 现在的真实结论

**桌面不加 bcprov，唯一理由是包体**：8.2MB，而桌面用 JDK 自带的 XDH（JDK 11+）就够。`devicePublicKey` 在桌面因此不可用，但那是**缺一个依赖**，不是库做不到 —— 将来真需要时加一行 `implementation("org.bouncycastle:bcprov-jdk18on:1.83")` 即可。

#### 这个错误值多少

如果照着初版文档做，下一个人会：
1. 以为「加桌面会炸」，从而不敢加
2. 真的需要 `devicePublicKey` 时，去手写一遍 P-256 点乘（`G·d`），而库里已经有且经过了测试

一条 `javap` 就能避免。**文档里写「库做不到」之前，先去反编译看它到底怎么写的。**

---

## 12. `hello_sig` 验签：EdDSA 可用性与一次假阴性（2026-12-07）

### 12.1 为什么必须验

`fp8 = SHA-256(core_pub)[:16]` 只绑定 **core 的身份**，**不覆盖信封公钥**。绑定流程里：

```
① POST /admin/bind/info  → { core_pub, fp8, kex_pub, challenge, hello_sig, ... }
② 客户端用 kex_pub 做 X25519，封 password 进 AES-GCM 信封
③ POST /admin/bind       → { ticket, eph_pub, nonce, ct }
```

能终止 TLS 的攻击者可以：

1. 转发真 core 的 `core_pub` / `fp8`（指纹自证与二维码 `fp` pin **都通过**）；
2. 只把 `kex_pub` 换成自己的 X25519 公钥；
3. 客户端把密码用攻击者的密钥加密 → 攻击者解出明文；
4. 攻击者再用真 `kex_pub` 重封同一份明文转发 → core 验签通过（签名是对 challenge 的，明文未变）→ 发放 token。

**这条链已被 MockEngine 探针实测跑通**（`core_pub`/`fp8` 全真、`expectedFp8` 为真值、仅换 `kex_pub`、`hello_sig` 填 64×`0x02`，返回 `Success` 且用攻击者私钥解出明文）。

`hello_sig` 就是补这个洞的：它签的是 `kex_pub` 与 `challenge`。

### 12.2 消息格式（`identity.py:50-56`，一个字节都不能漂）

```
"vade-bind-hello-v1" ‖ "\n" ‖ kex_pub_b64 ‖ "\n" ‖ challenge_b64 ‖ "\n"
                    ‖ SHA256(ticket).hexdigest() ‖ "\n" ‖ admin_host
```

三处易错：

| 项 | 正确做法 | 常见错法 |
|---|---|---|
| `kex_pub` / `challenge` | 用响应里的 **base64 原文** | 用解码后的字节再编回去（编码不一定等价） |
| `ticket` | 用 **hexdigest** | 用 raw digest（那是 AAD 用的，两者不同） |
| `admin_host` | 与 core 配置**逐字**一致 | 客户端做了小写归一化 |

### 12.3 EdDSA 可用性（纠正一次假阴性）

**初判「客户端库没有 EdDSA」是错的。** 当时用

```bash
unzip -l /root/.m2/repository/dev/whyoleg/cryptography/cryptography-core-jvm/0.6.0/...jar | grep -c eddsa
```

那个 `.m2` 路径**并不存在**（真实 jar 在 scratch 缓存里），`grep` 对空输入返回 `0`，就被当成了「不支持」。基于这个错误结论，还差点给出「自研 150 行曲线运算」的方案。

实测（`cryptography-core-jvm-0.6.0.jar` / `cryptography-provider-jdk-jvm-0.6.0.jar`）：

- `cryptography-core-jvm`：**16 个** EdDSA 类（`EdDSA`、`EdDSA$Curve`、`EdDSA$PublicKey$Format$RAW` …）
- `cryptography-provider-jdk-jvm`：**8 个**（`JdkEdDsa` 等）

官方支持矩阵（whyoleg 文档 + 0.6.0 changelog）：

| Provider | EdDSA | 备注 |
|---|---|---|
| JDK | ✅ | 需 JDK 15+（本机 21） |
| WebCrypto | ✅ | 仅 Ed25519 |
| Apple / CryptoKit | ✅ | 仅 Ed25519 |
| OpenSSL3 | ✅ | |
| Android | 需 BouncyCastle | **项目已装**（B7 为 X25519 引入） |

**结论：零新增依赖。** Android 上 Ed25519 与 X25519 共用同一个 bcprov。

### 12.4 跨语言交叉验证

不自己跟自己对 —— 用 core 同款 Python `cryptography` 签，Kotlin 验：

```
core 真签名     -> true
篡改 kex_pub    -> false
篡改 challenge  -> false
篡改 admin_host -> false
```

（Kotlin 侧 `sig` 64B、`core_pub` 32B raw，与 core 契约一致。）

### 12.5 教训

**「库不支持 X」这句话，必须附上 `unzip -l <真实存在的 jar>` 的输出。** 空输入的 `grep -c` 返回 `0`，与「真的没有」在 shell 里长得一模一样。同类错误在 §11 已经犯过一次（那次是 `javap` 救回来的），这是第二次 —— 判断依赖能力时，先 `ls` 确认文件存在，再查内容。
