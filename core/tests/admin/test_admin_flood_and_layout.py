"""P1-A / P1-B / P1-C: floods, lock-scoped I/O, and a layout that survives.

Three defects, each with an "it looked fine" surface:

* Every unauthenticated rejection wrote an `admin.rejected` row *before*
  authentication, and once the audit queue filled the writer committed sqlite
  on the caller's thread — the event loop. A forged `Origin` header was enough
  to stall health/SSE/login and fill the disk (P1-A).
* `RateLimiter.password_failure` wrote `admin_lockout` inside `_rate_lock`,
  where `check_ip` waits for it: a burst of failures serialised every login,
  bind and step-up behind one disk write (P1-B).
* `_layout` was process memory only, so a restart dropped the canvas and reset
  `rev` to 0 while the UI kept saying 「布局已保存 · rev N」 (P1-C).

The loop test borrows the ticker from `test_admin_loop_and_limits.py`: if the
write moves back onto the event loop, the sampled gap jumps and the assertion
fails. The writer test proves the thread boundary directly with a probe.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from vade.admin.app import REJECTED_AUDIT_LIMIT, RateLimiter, create_admin_app
from vade.audit.writer import AuditWriter

from .conftest import bearer, client_for, login_with_device, make_context, new_device

#: Same budget as `test_admin_loop_and_limits.py`: a free loop reports ~10 ms,
#: a loop doing sqlite commits inline is what this catches.
MAX_GAP_S = 0.20


# --------------------------------------------------------------------- helpers
def _row(*, tokens: int = 1) -> dict:
    return {"kind": "llm.call", "ts": time.time(), "extra": {"purpose": "evolve", "tokens": tokens}}


def _stored_tokens(path: Path) -> list[int]:
    """Every `tokens` value in the audit store, whatever day table holds it."""
    connection = sqlite3.connect(path)
    try:
        names = [
            r[0] for r in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'audit\\_%' ESCAPE '\\'"
            )
        ]
        out: list[int] = []
        for name in names:
            for (raw,) in connection.execute(f'SELECT extra FROM "{name}"'):
                extra = json.loads(raw) if raw else {}
                if "tokens" in extra:
                    out.append(int(extra["tokens"]))
        return out
    finally:
        connection.close()


def _audit_rows(path: Path, *, kind: str) -> list[dict]:
    """Rows of one kind across every day table, oldest first."""
    connection = sqlite3.connect(path)
    try:
        names = [
            r[0] for r in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'audit\\_%' ESCAPE '\\'"
            )
        ]
        out: list[dict] = []
        for name in names:
            for row in connection.execute(
                f'SELECT ts, kind, code, extra FROM "{name}" WHERE kind = ? ORDER BY ts', (kind,)
            ):
                out.append({"ts": row[0], "kind": row[1], "code": row[2],
                            "extra": json.loads(row[3]) if row[3] else {}})
        return sorted(out, key=lambda item: item["ts"])
    finally:
        connection.close()


async def _ticker(*, stop: asyncio.Event, gap: float = 0.005) -> list[float]:
    """Sample the event loop's scheduling gaps until `stop` is set."""
    gaps: list[float] = []
    loop = asyncio.get_running_loop()
    last = loop.time()
    while not stop.is_set():
        await asyncio.sleep(gap)
        now = loop.time()
        gaps.append(now - last)
        last = now
    return gaps


async def _measured(coro, *, timeout: float = 30.0):
    stop = asyncio.Event()
    ticker = asyncio.create_task(_ticker(stop=stop))
    try:
        result = await asyncio.wait_for(coro, timeout=timeout)
    finally:
        stop.set()
        gaps = await ticker
    return result, gaps


def _p95_gap(gaps: list[float]) -> float:
    assert len(gaps) >= 3, f"the loop never ticked during the scenario: {len(gaps)} samples"
    ordered = sorted(gaps)
    return ordered[max(0, int(len(ordered) * 0.95) - 1)]


# ------------------------------------------------------- P1-A unauth flood
def test_a_rejected_flood_is_budgeted_per_ip_and_leaves_the_loop_alone(tmp_path):
    """50 bad-Origin requests from one peer: 5 rows, 45 counted, one WARN."""
    ctx = make_context(tmp_path)
    app = create_admin_app(ctx)
    flood = 50
    statuses: list[int] = []

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture(level=logging.DEBUG)
    logger = logging.getLogger("vade.admin")
    logger.addHandler(handler)

    async def scenario():
        client = client_for(app, ip="203.0.113.7")

        async def attack():
            for _ in range(flood):
                response = await client.get(
                    "/admin/api/nodes", headers={"Origin": "http://evil.example"},
                )
                statuses.append(response.status_code)

        _, gaps = await _measured(attack())
        return gaps

    try:
        gaps = asyncio.run(scenario())
    finally:
        logger.removeHandler(handler)
        ctx.audit.close()

    assert statuses == [403] * flood, statuses[:10]
    rows = _audit_rows(ctx.audit.path, kind="admin.rejected")
    assert len(rows) == REJECTED_AUDIT_LIMIT, (
        f"an unauthenticated caller wrote {len(rows)} audit rows; "
        f"the per-IP budget is {REJECTED_AUDIT_LIMIT}"
    )
    assert ctx.rejected_suppressed == flood - REJECTED_AUDIT_LIMIT, (
        f"suppressed rejections must be counted, got {ctx.rejected_suppressed}"
    )
    assert ctx.rejected_persisted == REJECTED_AUDIT_LIMIT, ctx.rejected_persisted
    assert all(row["code"] == "ORIGIN_MISMATCH" for row in rows), rows
    # The warning must not become the flood: one line per IP per window, or the
    # log file is the next thing an anonymous caller can fill.
    warnings = [r.getMessage() for r in records if "suppressing admin.rejected" in r.getMessage()]
    assert len(warnings) == 1, warnings
    assert _p95_gap(gaps) < MAX_GAP_S, f"the flood stalled the event loop: gaps={gaps}"


def test_a_suppressed_rejection_is_counted_on_health(tmp_path):
    """The budget is invisible unless an operator can read it."""
    ctx = make_context(tmp_path)
    app = create_admin_app(ctx)

    async def scenario():
        client = client_for(app, ip="198.51.100.4")
        for _ in range(REJECTED_AUDIT_LIMIT + 3):
            await client.get("/admin/api/nodes", headers={"Origin": "http://evil.example"})
        return await client_for(app).get("/admin/api/health")

    try:
        health = asyncio.run(scenario())
    finally:
        ctx.audit.close()

    audit = health.json()["audit"]
    assert audit["rejected_persisted"] == REJECTED_AUDIT_LIMIT, audit
    assert audit["rejected_suppressed"] == 3, audit
    assert audit["overflow_dropped"] == 0, audit


# ------------------------------------------- P1-A degraded path, off-thread
def test_a_full_queue_never_writes_on_the_callers_thread(tmp_path):
    """`queue.Full` hands the row to a flusher thread, never to the caller."""
    path = tmp_path / "audit.db"
    writer = AuditWriter(path, batch_ms=10, max_queue=1, overflow_max=100)
    writer._ensure_worker = lambda: None  # type: ignore[method-assign] - stalled flusher
    caller = threading.current_thread().name
    seen: list[tuple[str, int]] = []
    original = writer._write_many

    def probe(rows: list[dict]) -> None:
        seen.append((threading.current_thread().name, len(rows)))
        return original(rows)

    writer._write_many = probe  # type: ignore[method-assign]
    try:
        writer.record(_row(tokens=1))
        for tokens in (2, 3, 4):
            writer.record(_row(tokens=tokens))  # 2 -> Full, 3/4 -> degraded
        assert writer.degraded is True, "a full queue must degrade"

        deadline = time.monotonic() + 5.0
        while not seen and time.monotonic() < deadline:
            time.sleep(0.01)
        assert seen, "the overflow flusher never wrote the handed-off rows"
        assert all(name != caller for name, _ in seen), (
            f"sqlite I/O ran on the caller's thread ({caller}): {seen}"
        )
    finally:
        writer.close()

    assert sorted(_stored_tokens(path)) == [1, 2, 3, 4]


def test_rows_that_do_not_fit_even_the_overflow_are_counted_and_warned(tmp_path):
    """The lost/blocked trade-off: drop with a number, never block the caller."""
    path = tmp_path / "audit.db"
    writer = AuditWriter(path, batch_ms=10, max_queue=1, overflow_max=1)
    writer._ensure_worker = lambda: None  # type: ignore[method-assign]
    writer._ensure_overflow_worker = lambda: None  # type: ignore[method-assign]
    writer._write_many = lambda rows: None  # type: ignore[method-assign] - no disk at all

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture(level=logging.DEBUG)
    logger = logging.getLogger("vade.audit")
    logger.addHandler(handler)
    try:
        writer.record(_row(tokens=1))   # main queue
        writer.record(_row(tokens=2))   # Full -> overflow
        writer.record(_row(tokens=3))   # overflow Full -> dropped, counted
        assert writer.overflow_dropped == 1, writer.overflow_dropped
        assert writer._queue.qsize() == 1 and writer._overflow.qsize() == 1
    finally:
        logger.removeHandler(handler)
        writer.close()

    warnings = [r.getMessage() for r in records if r.levelno >= logging.WARNING]
    assert any("overflow queue full" in message for message in warnings), warnings


# ------------------------------------------------ P1-B no audit under the lock
def test_a_lockout_audit_is_written_outside_the_rate_lock(tmp_path):
    """A second thread must be able to take `_rate_lock` during the audit write.

    That is exactly what `check_ip()` does; before the fix the write ran under
    the lock, so this acquire had to wait for the sqlite commit.
    """
    ctx = make_context(tmp_path)
    limiter = RateLimiter(ctx)
    observed: list[tuple[bool, str]] = []

    def probe(**event):
        procured: list[bool] = []

        def grab() -> None:
            got = ctx._rate_lock.acquire(timeout=0.5)
            if got:
                ctx._rate_lock.release()
            procured.append(got)

        thread = threading.Thread(target=grab, name="lock-probe", daemon=True)
        thread.start()
        thread.join(timeout=1.0)
        observed.append((bool(procured and procured[0]), str(event.get("kind"))))
        return "audit-id"

    ctx.write_audit = probe  # type: ignore[method-assign]
    try:
        for _ in range(20):
            limiter.password_failure("192.0.2.55")
    finally:
        ctx.audit.close()

    assert len(observed) == 1, f"exactly one lockout must be audited, got {observed}"
    free, kind = observed[0]
    assert kind == "admin_lockout", observed
    assert free is True, (
        "another thread could not take `_rate_lock` while `admin_lockout` was "
        "being written — the audit I/O is still inside the lock"
    )
    assert limiter.locked() is True


# ------------------------------------------------------ P1-C layout on disk
def _patch_layout(ctx, *, nodes: list[dict]):
    async def scenario():
        app = create_admin_app(ctx)
        client = client_for(app)
        device, key = new_device(ctx)
        token = (await login_with_device(client, ctx, device, key)).json()["access_token"]
        response = await client.patch(
            "/admin/api/layout", json={"nodes": nodes}, headers=bearer(token),
        )
        assert response.status_code == 200, response.text
        return response.json()

    return asyncio.run(scenario())


def test_layout_and_rev_survive_a_restart(tmp_path):
    """patch -> close -> reopen the same data_dir: layout and rev are still there."""
    node = {"id": "node-1", "x": 12.5, "y": -3, "label": "别名"}
    ctx = make_context(tmp_path)
    first = _patch_layout(ctx, nodes=[node])
    ctx.audit.close()
    assert first["rev"] == 1, first

    restarted = make_context(tmp_path)
    try:
        assert restarted._layout == first, (
            f"the layout was not restored: {restarted._layout} != {first}"
        )
        assert restarted._layout["nodes"][0]["label"] == "别名"
        # rev continues from where it was; a restart must not hand out rev 1
        # again for a different canvas.
        second = _patch_layout(restarted, nodes=[])
        assert second["rev"] == 2, second
    finally:
        restarted.audit.close()

    path = tmp_path / "admin" / "layout.json"
    assert path.is_file()
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk == {"rev": 2, "nodes": []}
    if os.name != "nt":
        assert (path.stat().st_mode & 0o777) == 0o600, oct(path.stat().st_mode)


def test_a_node_label_patch_is_persisted_too(tmp_path):
    """The L1 alias lives in the same document; it must survive as well."""
    from .test_node_contracts import NODE_PATH, _manifest, _registry

    ctx = make_context(tmp_path)
    _registry(ctx, _manifest())
    app = create_admin_app(ctx)

    async def scenario():
        client = client_for(app)
        device, key = new_device(ctx)
        token = (await login_with_device(client, ctx, device, key)).json()["access_token"]
        response = await client.patch(
            NODE_PATH, json={"label": "生产文件系统"}, headers=bearer(token),
        )
        assert response.status_code == 200, response.text
        return response.json()

    try:
        asyncio.run(scenario())
    finally:
        ctx.audit.close()

    path = tmp_path / "admin" / "layout.json"
    assert path.is_file(), "a label change must persist the layout"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["rev"] == 1, stored
    assert stored["nodes"] == [{"id": "com.example.fs#fs-01", "label": "生产文件系统"}], stored

    # And it comes back on the next start, not just in the file.
    restarted = make_context(tmp_path)
    try:
        assert restarted._layout == stored, restarted._layout
    finally:
        restarted.audit.close()


def test_a_corrupt_layout_file_starts_empty_instead_of_failing_startup(tmp_path):
    path = tmp_path / "admin" / "layout.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{ this is not json", encoding="utf-8")

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture(level=logging.DEBUG)
    logger = logging.getLogger("vade.admin")
    logger.addHandler(handler)
    try:
        ctx = make_context(tmp_path)  # must not raise
    finally:
        logger.removeHandler(handler)

    try:
        assert ctx._layout == {"rev": 0, "nodes": []}, ctx._layout
    finally:
        ctx.audit.close()

    warnings = [r.getMessage() for r in records if r.levelno >= logging.WARNING]
    assert any("not valid JSON" in message for message in warnings), warnings


def test_a_layout_whose_nodes_is_not_a_list_starts_empty(tmp_path):
    path = tmp_path / "admin" / "layout.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"rev": 4, "nodes": "nope"}), encoding="utf-8")

    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _Capture(level=logging.DEBUG)
    logger = logging.getLogger("vade.admin")
    logger.addHandler(handler)
    try:
        ctx = make_context(tmp_path)
    finally:
        logger.removeHandler(handler)

    try:
        assert ctx._layout == {"rev": 0, "nodes": []}, ctx._layout
    finally:
        ctx.audit.close()

    warnings = [r.getMessage() for r in records if r.levelno >= logging.WARNING]
    assert any("no `nodes` list" in message for message in warnings), warnings
