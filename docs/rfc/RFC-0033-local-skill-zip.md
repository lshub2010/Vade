---
rfc: RFC-0033
number: RFC-0033
title: 原生管理员显式预检本地技能 ZIP
status: proposed
date: 2026-12-15
owner: C5a
stage: 已实现（Core 本地差量候选，未批准、未发布）
implements_contracts:
  - schema/admin-api.yaml@1.6.0
---

# RFC-0033 · 签名设备的本地技能 ZIP

FR-8.63、FR-9.40/41/50–52、AC-45/49/50、D99。C-08 现有 upload 是
Markdown 字符串，不能用它夹带二进制或把本地文件传给第三方。只给同一预检
入口追加一种请求媒体类型。**不增加权限、不开放浏览器写、不接入模块安装**。
本提案排在 RFC-0031（C-08 1.5.0）之后；单独审查分支从 1.4.0 分出，
不含 1.5.0 的实现和登记，不是可独立发布的 1.6.0。集成必须补齐中间增量、
总账和客户端并重跑测试。C-11、C-17 和既有 JSON 来源的请求、响应格式不变。

## 接受范围

- 仅原生用户明确选取的本地 ZIP。原始文件 ≤ 1 MiB，单盘经典 ZIP，存储或
  Deflate，目录 ≤ 8 KiB，≤ 32 项（显式目录也算），每项解压 ≤ 64 KiB，
  中央目录与文件记录顺序一致、紧凑无间隔，若有数据描述符则须带签名，
  实际总量 ≤ 5 MiB。上述条件同时生效，实际最多 2 MiB 文本。
- 根目录恰一份 SKILL.md；可另含 references/ 下的 .md 或 .txt，文件主名
  为 1–64 个 ASCII 字母数字、下划线或连字符，以字母或数字开头。或者只含
  一层同规则目录包装的 SKILL.md。目录项可省略。不接受空目录、混放、二义名、
  大小写冲突、保留名、反斜线、链接、可执行位、脚本、安装器、嵌套归档、
  二进制资源、.sig、系统附带文件、注释、额外字段、ZIP64、加密或分卷。
  不静默丢弃不支持的项。严格 UTF-8 文本，拒绝 NUL 等控制字符；SKILL.md
  仅用 C-11 普通 YAML 键、标量及标量列表，头部 ≤ 8 KiB，不接受别名、
  锚点、显式类型标签、重复字段或嵌套对象。
- 只接受新装，已存在同名活动目录、历史或待审项不得覆盖；更新继续走原有 JSON
  预检和人工审核，不能用 ZIP 绕过审批。不是任意 ZIP 的解包器，不处理资源
  版本回滚、发布者签名或自动信任。没有脚本钩子、依赖解析、远程抓取或执行。

## 协议

所有 ZIP 操作用原 HTTPS 管理面、已登记且仍有效的签名登录设备、唯一
Authorization: Bearer，无 Cookie，不给回环 CLI 或只读浏览器写权。
不重定向、自动重试、静默降级或跨凭据复用预检。断线、结果不明或身份变化时，
先读回状态，不重新投递。正文、凭据、预检令牌不入日志或持久客户端状态。

1. POST /admin/api/skills/install/preview，唯一 Content-Type: application/zip，
   不使用 multipart、Content-Encoding、JSON、Base64 或 URL。请求体只含原始
   ZIP，声明和流式读取均受 1 MiB 限制。只在内存中预检，不按归档路径解压。
   成功响应保留 name、valid、frontmatter、excerpt、missing_tools、conflict、
   conflict_with、files、missing_sections、preview_token；附加 zip_review。
   其中 document 是含 frontmatter 的完整 SKILL.md；sha256 是整包原始字节的小写
   SHA-256；entries 按安装路径排序，列出所有文件的 path、bytes、sha256；
   除 SKILL.md 外每项另含 text（该项完整 UTF-8 原文）。逐项按不受信
   纯文本展示，不解析标记/链接、不自动加载任何内容。按实际 JSON 编码限制响应为 5 MiB。
   etag 是带双引号的 "skill-zip-v1-<64 位小写十六进制随机值>"。
   这是每次预检独立生成的强标签，不得用整包摘要拼接。同一包再次预检也要重新确认。
   同名冲突（conflict_with = pending / active / history）显示但不签发令牌。
   选包端核对整包摘要、名称、所有文件摘要及内容、缺失工具后明确确认。
2. POST /admin/api/skills/install，JSON 仅含 preview_token，同时带唯一
   If-Match: <zip_review.etag>。同一有效 access 会话、60s、一次性；复核缓存的
   原始字节和材料摘要；变更、过期、无预检或错凭据不能安装。锁内再查冲突，
   仅将已验证的文本及审核收据写入独立临时目录，原子提交为 pending。
   pending 不注入、不激活。收据（包和文件清单指纹）与审核代次（随机标签）分别保存在 Core 私有文件
   .zip-review、.zip-review-id，任一缺失或损坏均拒绝批准和驳回，不属于 C-11 meta.json，
   不存原始压缩包、任何凭据或令牌；与其他技能文件一样要求受保护的 Core 数据目录。
3. 另行人工审核。通用 GET /admin/api/skills/{name} 对任何待审 ZIP 始终
   403，即使用 WebView 已有的设备 Bearer；不返回原正文、diff、引用或令牌，
   通用列表仅提供去掉描述和不可用原因的状态记录。批准后沿用原技能只读正文规则，
   不为引用或归档增加外部读取入口。步骤 1 只回显本次请求提交的新字节供人预检，
   从不用于读取仓库中的任何已有 ZIP。
4. 原生审核用 POST /admin/api/skills/{name}/review。应用用现有 pin 和设备
   管理通道，显示 Core 与技能/待审修订，明确要求**再次手工输入当前密码**；
   输错/取消不回退通用 GET。严格 UTF-8 JSON（仅 revision、password，≤4 KiB，
   密码 ≤256 字符/≤1024 字节），不接受 Cookie、内容编码或查询参数。
   使用现有登录/设备事务的密码异步复核与共享限流。所持 access 必须是同一有效
   签名设备会话；在读请求后、密码复核后、回包前及判决前再核其存活与密码代次，
   名称/修订/原收据不能在耗时操作期间替换。原生 Prompt、固定证书请求、响应、
   令牌、全文和批准确认都留在原生界面；不经 WebView、JS、桥接、代理、日志或
   持久客户端状态。明确拒绝 Origin/Referer/Sec-Fetch 请求，它们只作附加限制，
   **不是原生身份凭证**。该设计防仅有 WebView Bearer 的调用者，不声称防两个
   凭据同时失守。未完成客户端接线和独立检查前不得启用发布。D99/C‑17 不变。
5. 成功的原生审核 POST 返回 {name, pending_revision, zip_review}。此时标签
   每次另发，既不等于预检标签也不等于落盘代次，仅最后一次同会话同修订有效。
   POST /admin/api/skills/{name}/approve 或 /reject 仍用 revision（拒绝时加
   reason），本地 ZIP 另需唯一 If-Match: <本次原生审核的 zip_review.etag>。
   只允许原核验设备用同一 access 和密码代次在 60s 内确认一次；其它设备必须
   自己重新验证。过期的标签在复核后也不会复活。批准和驳回均在 loader 锁内
   检查收据、修订和正文，并在移动前消费原租约。断线失联、权限丢失、竞争、
   复用和超时全都拒绝，先读回真实状态，不自动重发。只有批准才进入 active
   和历史；7 天待审期后按原规则清理。密码治理候选 382f5cf/bce 合入时需用
   配对后的 C‑17 重新验证强校验、代次和限流；不要以 mock/ASGI 代替设备验收。

### 待审目录与 FR-9.50（待批准的窄例外）

本地 ZIP 独占目录 skills/pending/.local-zip/<name>/，其下仍是 SKILL.md、
原样 meta.json、资源和内部收据。Markdown、HTTPS、C-13 继续使用原
skills/pending/<name>/，既不迁移其现有数据也不改 C-11 wire/meta 定义。
这是 FR-9.50 **字面物理路径**的拟议例外；在约定更改前，不计该条路径验收为通过。
旧版本忽略这个隐藏子目录；新版按所在目录判定来源，两份收据同时缺失仍是损坏的
待审 ZIP：无正文、不可批准或驳回、不会作为旧提案载入。同名旧提案不并入 ZIP
队列。损坏 ZIP 需由运维离线备份及隔离或按原 TTL 回收后重新上传。不要手改标记、
直接转成旧待审目录，或在不支持此 RFC 的 Core 上手动搬运待审内容。

未发布的早期工程候选曾把 ZIP 写进普通待审目录，未建立可靠区分。仅在隔离的新
数据目录部署此候选。不要对运行过早期候选的目录自动迁移；先由运维离线核对并隔离
这些候选产生的待审内容。若早期候选的两份收据已都丢失，系统无法安全地与普通提案
区分；绝不可将该目录当作新版本兼容性验收。

无效归档、内容或令牌返回 400 INVALID_ARGUMENT；过大请求 413 PAYLOAD_TOO_LARGE；
身份或权限错误沿用认证闸门；冲突或版本不符 409 TOOL_CONFLICT。签名设备是
**管理员登录**的证明，不代表包的来源可信；它绝非发布者签名。

| 验收 | 证据入口（不代表三端已经接线或验收） |
|---|---|
| A1 同源签名设备 ZIP 预检、安装、读回、独立审批与拒绝 | core/tests/admin/test_skill_zip.py |
| A2 边界、文本、清单、摘要、过期、重用和覆盖拒绝 | core/tests/test_skill/test_local_zip.py |
| A3 旧 Markdown、URL 及只读管理行为 | core/tests/admin/test_skills.py、core/tests/test_skill/test_install.py |
