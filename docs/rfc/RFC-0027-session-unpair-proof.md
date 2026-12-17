---
rfc: RFC-0027
number: RFC-0027
title: 浏览器解绑可选原会话校验
status: proposed
date: 2026-12-14
owner: C2
stage: 已实现（本地候选，未批准、未发布）
implements_contracts:
  - schema/ui-api.yaml@1.1.0
---

# RFC-0027 · 浏览器解绑可选原会话校验

同源多标签共用 Cookie。用户在另一标签重新配对后，旧标签不应误解绑新会话。
新版页面只在内存保存初次配对的 CSRF 值，并通过已有预检白名单允许的
`x-vade-csrf` 随 `DELETE /ui/session` 发送。不要在解绑时重新读取新标签覆盖的
Cookie 值当作旧会话证明，也不要在失败后去掉此头自动重试。

原有来源检查和 `__Host-ac_ui` 会话 Cookie 仍然必须通过。没有有效会话返回
401。只在附加此头时再要求唯一、非空、长度不超过 128 字节、摘要与服务端的
原会话行匹配。否则 403 ORIGIN_MISMATCH，不删除会话、不断开其它连接、不清
Cookie。匹配时依旧 204，只撤销当前会话。旧客户端未发送此头时仍走原有逻辑。
这个校验不产生新凭据，也不能单独认证；不同步到管理面。

| 验收 | 本地证据 |
|---|---|
| A1 两次正常配对、交错使用两个标签的内存校验值、旧端兼容 | `core/tests/transport/test_ui_unpair.py` |
| A2 不向日志写入校验值或会话 Cookie；多头、空值、失效及跨域拒绝 | `core/tests/transport/test_ui_unpair.py` |
