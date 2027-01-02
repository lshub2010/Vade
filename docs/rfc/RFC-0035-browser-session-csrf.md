---
rfc: RFC-0035
number: RFC-0035
title: 跨标签页退出浏览器管理会话
status: proposed
date: 2026-12-30
owner: C5a
stage: 已实现（候选，未批准、未发布）
implements_contracts:
  - schema/admin-api.yaml@1.8.0
---

# RFC-0035 · 跨标签页退出浏览器管理会话

同一个浏览器会在标签页间共享 HttpOnly 登录 Cookie，各页的 sessionStorage 则相互独立。
在 C-08 追加 `GET /admin/api/session/csrf`，只允许已登录的浏览器同源请求。
复用 Host、Origin、会话检查，另要求 `Sec-Fetch-Site: same-origin`，拒绝 Authorization 头及设备会话。
仅返回当前会话的 CSRF 值，禁止缓存。请求不续期，不修改 Cookie，不签发访问令牌。

点击退出时，浏览器先取当前值，再通过 `X-CSRF-Token` 提交已有退出请求。
在 C-08 的 `POST /admin/api/logout` 操作中，Cookie 与该请求头共同构成浏览器鉴权条件。
缺失或错误的令牌返回 `403 ORIGIN_MISMATCH`，不会吊销会话。设备继续直接使用 Bearer
退出，无需这个头，因此该头未设为所有调用方必填。原有只读限制和写请求校验均保留。
仅在退出回执确认成功或服务端返回 401 时切换到登录页。网络故障、403、旧服务不支持接口
或无有效回执时，保留当前界面并提示重试。应将内置页面和 Core 一起升级。

| 验收 | 证据入口 |
|---|---|
| A1 只允许同源浏览器恢复值，缺失或错误的 CSRF 仍不能退出 | core/tests/admin/test_admin_hardening.py |
| A2 无本地值、旧值、失败重试、会话过期 | admin-ui/test/browser-session.test.ts |
| A3 双标签页共享 Cookie，退出失败可见，成功后原页也无法读取 | core/tests/e2e/test_blob_browser_owner_https.py |
