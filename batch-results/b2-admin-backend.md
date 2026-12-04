# b2-admin-backend 批次结果

三个 P1，全部有能红的用例、真实前后数字。测试文件：`core/tests/admin/test_admin_flood_and_layout.py`（新增 9 条）。

## 改了什么

| 文件 | 内容 |
|---|---|
| `core/vade/admin/app.py` | ① `AdminContext.write_rejected()`：未认证的 `admin.rejected` 按 **peer IP** 限流（`REJECTED_AUDIT_LIMIT=5` / `REJECTED_AUDIT_WINDOW_S=60`），超出只 `rejected_suppressed += 1`；IP 取 `_client(request)`（socket 对端，不信任 `X-Forwarded-For`）。`guard()`/`preauth_gate()` 的 Host / Origin / Sec-Fetch-Site / Content-Type / missing-Origin 五处改调它。② `RateLimiter.password_failure()`：`_rate_lock` 内只算状态与 `_locked_until`，锁外用局部变量 `locked_now` 决定是否写 `admin_lockout`。③ 布局落库：`layout_path` / `_load_layout()` / `set_layout()` / `_persist_layout()`；`__post_init__` 加载；`patch_layout`、节点 `label` 变更、`layout_auto` 三处写盘。④ `_audit_health` 增加 `overflow_dropped` / `overflow_written` / `rejected_suppressed` / `rejected_persisted`。 |
| `core/vade/audit/writer.py` | `record()` 在 `queue.Full`（以及已 degraded 且主队列仍 > 半满）时不再 `_write_many`，改为 `_hand_off()` 投递到**独立有界溢出队列**（默认 `overflow_max=1000`），由 `vade-audit-overflow` 线程消费；溢出队列再满则 `overflow_dropped += 1` + WARN（第 1 条与每 1000 条），绝不回调用者线程。`flush()`/`close()` 追加 `_drain_overflow()`（显式同步点可以在调用线程写）。 |
| `core/tests/admin/test_admin_flood_and_layout.py`（新） | 9 条：洪水限流 + 事件循环 ticker、suppressed 上 health、degraded 不在调用者线程写、溢出丢弃计数与 WARN、锁外审计、布局重启存活 + 0600、节点 label 落库、坏 JSON 启动、`nodes` 非列表启动。 |
| `batch-results/b2-admin-backend.md`（新） | 本报告。 |

## 每条缺陷：改前 → 改后（真实输出）

反向验证方法：把修复逐条退回旧行为（关掉预算 / `_hand_off` 改回 `_write_many` / 审计写回锁内 / `set_layout` 不落盘 / 去掉 `_load_layout`），跑同一批用例。**7 failed, 2 passed**；那 2 条是「坏 JSON」用例，单独去掉 `_load_layout()` 后 **2 failed**（`AssertionError: []`，无 WARN）。恢复源码后 9 条全绿。

### P1-A-1 未认证审计洪水

`test_a_rejected_flood_is_budgeted_per_ip_and_leaves_the_loop_alone`（同一 IP 打 50 次错 Origin）：

- 改前（关预算）：`AssertionError: an unauthenticated caller wrote 50 audit rows; the per-IP budget is 5`（`assert 50 == 5`）
- 改后：`[flood] requests=50 statuses={403} elapsed=0.251s persisted=5 suppressed=45 limit=5`；50 个请求全部 403，落盘审计行 5 条，`rejected_suppressed=45`，抑制 WARN **恰好 1 条**，ticker 采样 p95 间隔 < 0.2s（`MAX_GAP_S`）
- `test_a_suppressed_rejection_is_counted_on_health`：改前 `assert 8 == 5`；改后 health 报 `rejected_persisted=5 / rejected_suppressed=3`

限流只加在**未认证**的三个 gate 上。`READ_ONLY_SESSION` / CSRF 两处仍走普通 `write_audit`：它们必须有会话才能触发，不构成匿名洪水，也不该和「打错 Origin 的运维」共用预算。

### P1-A-2 降级路径不在事件循环上写 sqlite

`test_a_full_queue_never_writes_on_the_callers_thread`：

- 改前：`AssertionError: sqlite I/O ran on the caller's thread (MainThread): [('MainThread', 1), ('MainThread', 1), ('MainThread', 1)]`
- 改后：`[writer] caller=MainThread writer_threads=['vade-audit-overflow'] record_blocked=1.8ms degraded=True dropped=0 written=8` —— 9 次 `record()`（1 进主队列，8 条 hand-off）在调用线程累计 1.8 ms，全部 sqlite 写在 `vade-audit-overflow` 线程；`close()` 后 9 条全部落盘。

`test_rows_that_do_not_fit_even_the_overflow_are_counted_and_warned`：改前 `assert 0 == 1`（旧路径不存在丢弃计数）；改后 `overflow_dropped == 1` + WARN `audit overflow queue full (>1); dropped 1 rows so far`。

既有 `core/tests/admin/test_audit_resilience.py` **9 条语义未变**（单独跑 9 passed）：`test_degraded_mode_ends_when_the_queue_drains` 仍断言 `[1,2,3]` 全部落盘——队列满时由溢出队列接住，不是丢；只有**两个**队列都满才丢。

### P1-B 锁内审计 I/O

`test_a_lockout_audit_is_written_outside_the_rate_lock`（在审计探针里从另一个线程 `acquire(timeout=0.5)` 同一把 `_rate_lock`，这正是 `check_ip()` 要做的事）：

- 改前：`AssertionError: another thread could not take _rate_lock while admin_lockout was being written — the audit I/O is still inside the lock`（`assert False is True`）
- 改后：`[lock] audits=[(True, 'admin_lockout')] rate_lock_free_during_write=True locked=True`

### P1-C 布局落库

`test_layout_and_rev_survive_a_restart`（patch → close → 同 `data_dir` 重开 → 再 patch）：

- 改前：`AssertionError: the layout was not restored: {'rev': 0, 'nodes': []} != {'rev': 1, 'nodes': [{... 'label': '别名' ...}]}`（`{'rev': 0} != {'rev': 1}`）
- 改后：`[layout] first_rev=1 on_restart=1 nodes=1 label='别名' next_rev=2 file=layout.json mode=0o600 bytes=29`

`test_a_node_label_patch_is_persisted_too`：改前 `a label change must persist the layout` / `is_file() == False`；改后 `layout.json == {"rev": 1, "nodes": [{"id": "com.example.fs#fs-01", "label": "生产文件系统"}]}`，重开后 `ctx._layout` 与之相等（节点位置变更走 `patch_layout`，label 走 `PATCH /admin/api/nodes/{id}`，三条写路径都落盘）。

`test_a_corrupt_layout_file_starts_empty_instead_of_failing_startup` / `test_a_layout_whose_nodes_is_not_a_list_starts_empty`：改前（无 loader）`AssertionError: []`（没有任何 WARN）；改后启动不抛、`_layout == {"rev": 0, "nodes": []}`、分别 WARN `not valid JSON` 与 ``no `nodes` list``。写盘沿 `devices.py` 先例：`os.open(..., 0o600 | O_BINARY)` + tmp + `os.replace`，Linux 断言 mode `0o600`（`os.name != "nt"` 守卫）。

## 设计取舍

1. **P1-A 的「不丢」vs「不阻塞」：选不阻塞，丢失要可数。** 审计队列满本身就说明系统在过载；此时把 `_write_many` 塞回事件循环，代价是 health/SSE/login 一起停摆，远大于丢一行审计。所以：主队列满 → 有界溢出队列（1000）→ 再满则丢，`overflow_dropped` 计数 + WARN + `/admin/api/health` 可见。真正「不丢」的语义只保证到溢出队列容量为止，这是有意的、写进文档的边界。
2. **两道闸分开**：应用层每 IP 5 条/分钟（挡住匿名洪水，成本是一次内存比较）；writer 的溢出队列是第二道（挡住任何 kind 的瞬时尖峰）。只做第二道不够——每请求仍会产生 ULID 与队列操作；只做第一道不够——已认证的合法洪峰（如批量 node 更新）也可能打满队列。
3. **WARN 必须只打一次**：第一版实测 50 次洪水打了 45 条 WARN，日志本身成了新的填盘向量。改为每个 IP 每个窗口一条（`_rejected_warned`），并用断言钉死（`len(warnings) == 1`）。
4. **`write_rejected` 用 socket 对端 IP**：`X-Forwarded-For` 可伪造，不能当预算键；也不引入新的反代假设。
5. **布局持久化是同步 fsync**：与 `overrides.json` / `devices.json` / `sessions.json` 同形，文件很小（实测 29 字节），且只发生在已认证的管理写。若将来布局支持上万节点，应挪到 `asyncio.to_thread`。
6. **`flush()`/`close()` 仍可在调用线程写**：它们是显式同步点，「flush 返回即已落盘」是对调用方的承诺；`record()` 才是必须无 I/O 的路径。

## 验证

- `pytest core/tests/admin -q` → **190 passed in 188.76s**（仓库根，Argon2 慢属正常）
- `pytest core/tests/admin core/tests/audit -q` → **220 passed in 210.14s**
- 新文件单跑 → **9 passed**
- 反向验证：逐条退回旧行为 → **7 failed, 2 passed**；再单独禁用 `_load_layout()` → 那 2 条 **failed**。恢复后全绿。
- 未跑全量 `core/tests`（按要求），未跑 Gradle / cargo。

## 未做 / 残留

- **布局落盘失败仍返回 200**：`_persist_layout()` 失败只 `log.error`，内存布局照常生效——UI 会继续显示「已保存」，只是重启后丢。要彻底消除这句谎话，需要让 `PATCH /admin/api/layout` 在失败时回 5xx 或带 `persisted: false` 字段；这会改契约，本轮没动。
- **限流预算是进程内的**：多进程/多实例部署时每个进程各有一份 5 条预算。本仓 core 是单进程，暂不构成问题；若以后横向扩，需要挪到共享存储。
- **`rejected_window` 只按容量 512 剪枝**：极端多源 IP 下会周期性重建字典；未做 LRU。
- 没改 `docs/agents/31-C5a-governance-admin.md`：它第 86–87 行本来就要求布局落库，这次是代码追上契约，不是契约变更。
