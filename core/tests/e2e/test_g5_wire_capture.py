"""G5 / AC-3: 抓包 0 泄漏 —— 解开 WebSocket 掩码后，载荷里不得出现工具参数明文。

`docs/requirements.md:144` 的判据是「工具参数关键字在 tcpdump 结果中 0 命中」。
`docs/agents/60-F1-integration.md:84-98` 强调：**只证明传输层挡住明文是假绿**，
必须解开传输层后仍看不到明文，才能证明应用层 Noise 真的在工作。

## 为什么必须解 WS 掩码（本文件的核心，第一版曾在这里假绿）

第一版直接 grep 原始 TCP 字节，**恒真**：RFC 6455 §5.3 规定客户端→服务端帧必须
XOR 掩码，明文永远不会以原始形式出现在 TCP 流里——**即使完全没有加密**。
实测：客户端发 `{"probe":"/tmp/canary-...txt"}`，服务端确实收到了（`received=1`），
但原始 TCP 里 canary 命中 0。所以「原始字节 0 命中」证明不了任何事。

正确做法是 60-F1「用 keylog 解开 TLS 再抓」的类比：先解开传输层封装（这里是 WS
掩码，不是 TLS），再在解出的载荷上 grep。`unmask_client_frames` 做这件事。

## 三条用例（缺一不可）

1. **主用例**：真 core + 真模块 + 真 `tools/call` 往返（`app.router.call` 在
   core 的事件循环上发出，模块侧真回答并收到含 canary 的参数），记录双向
   字节，解掩码后 canary 0 命中。只发 `module/heartbeat` 是不够的——那证明
   不了承载工具参数的那条路径。
2. **阴性对照**：同一个解码器、同一条 WS 链路，发一条**未加密**的 WS 消息，
   解掩码后 canary **必须命中** —— 证明解码器确实能看见载荷。
3. **阳性对照**：Noise seal 后密文不含 canary，且能解回原文 —— AEAD 本身生效。
   主用例内部另有一层阳性对照：模块 handler 真的收到了 `tools/call` 的参数，
   证明帧确实上了线并被对端解开。

## 抓包方式

容器内 `libpcap0.8t64` 镜像 404 装不上 tcpdump，改用记录型 TCP 代理
（`RecordingProxy`）坐在客户端与 core 之间逐字节记录。观测面与 tcpdump 一致
（都是线上字节），且不会因分片漏看。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import struct
import threading
import time
from pathlib import Path

import pytest

from vade.app import App
from vade.config import load_config
from vade.__main__ import build_module_crypto

ROOT = Path(__file__).resolve().parents[3]
GOOD_MANIFEST = ROOT / "tests" / "fixtures" / "manifests" / "good.json"
MODULE_ID = "com.example.fs"
INSTANCE_ID = "fs-01"

#: 一个只可能来自测试的独特字符串。工具参数里会带它。
CANARY = "canary-7f3a-G5"
#: 假模块对 `tools/call` 的回答内容。它也必须只以密文形式上线。
RESULT_TEXT = "g5-result-only-in-the-clear-on-the-module-side"


def _load_fake_module():
    path = ROOT / "tests" / "fixtures" / "fake_module.py"
    spec = importlib.util.spec_from_file_location("g5_fake_module", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _load_identity(path: Path):
    from vade.identity.store import load_or_create

    return load_or_create(path)


def _hex_pub(identity) -> bytes:
    raw = identity.public_key_hex
    return bytes.fromhex(raw() if callable(raw) else raw)


def _fp(pub: bytes) -> str:
    from vade.crypto_gateway.session import fingerprint_of

    return fingerprint_of(pub)


# --------------------------------------------------------------------------- WS
def _parse_frames_at(body: bytes, start: int) -> bytes:
    """从 ``start`` 起按 RFC 6455 逐帧解析，返回所有数据帧载荷的拼接。

    遇到不合法的帧头就**放弃这次尝试**（返回空），由调用方换下一个起点重试——
    这样 HTTP 升级段里的任意字节不会被误当成帧。
    """
    out = bytearray()
    i = start
    n = len(body)
    frames = 0
    while i + 2 <= n:
        b0, b1 = body[i], body[i + 1]
        opcode = b0 & 0x0F
        if b0 & 0x70:  # RSV 位非零：不是合法帧头，这次尝试作废
            return b""
        if opcode not in (0x0, 0x1, 0x2, 0x8, 0x9, 0xA):
            return b""
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        i += 2
        if length == 126:
            if i + 2 > n:
                break
            length = struct.unpack(">H", body[i : i + 2])[0]
            i += 2
        elif length == 127:
            if i + 8 > n:
                break
            length = struct.unpack(">Q", body[i : i + 8])[0]
            i += 8
        mask = b""
        if masked:
            if i + 4 > n:
                break
            mask = body[i : i + 4]
            i += 4
        if i + length > n:
            # 帧被 recv 边界截断：保留已解出的部分（分片是常态，不是错误）。
            break
        payload = bytearray(body[i : i + length])
        i += length
        if masked and mask:
            for k in range(len(payload)):
                payload[k] ^= mask[k % 4]
        if opcode in (0x0, 0x1, 0x2):
            out.extend(payload)
            frames += 1
        elif opcode == 0x8:
            break  # close：后面不会再有数据帧
        # ping(0x9)/pong(0xA)：跳过，继续读后面的数据帧
    return bytes(out)


def unmask_client_frames(stream: bytes) -> bytes:
    """从 TCP 流里提取**客户端→服务端** WS 帧载荷，按 RFC 6455 §5.3 解掩码。

    HTTP 升级段的长度不可预知（请求头可能被拆包，也可能与首帧同处一个
    ``recv``），所以不靠固定偏移定位，而是**暴力对齐**：对每个候选起点尝试
    解析帧，取能解出最多字节的那个。

    这条自证很重要——如果解码器悄悄解出空串，主用例的「0 命中」就成了假绿。
    调用方应断言解出的字节数足够大，并检查首字节确实是 vade 帧头。
    """
    best = b""
    for start in range(len(stream)):
        decoded = _parse_frames_at(stream, start)
        if len(decoded) > len(best):
            best = decoded
    return best


class RecordingProxy:
    """TCP 代理：把客户端流量转给 core，同时记录双向所有字节。

    等价于 tcpdump 的观测面（线上字节），但不需要 libpcap。
    """

    def __init__(self, upstream_host: str, upstream_port: int) -> None:
        self.upstream = (upstream_host, upstream_port)
        self.client_to_core = bytearray()
        self.core_to_client = bytearray()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._lock = threading.Lock()
        self._conns: list[socket.socket] = []
        self._closed = False

    def start(self) -> None:
        thread = threading.Thread(target=self._accept_loop, daemon=True)
        thread.start()
        self._threads.append(thread)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except (socket.timeout, OSError):
                continue
            upstream = socket.create_connection(self.upstream, timeout=5)
            with self._lock:
                self._conns.extend((client, upstream))
            for src, dst, sink in (
                (client, upstream, self.client_to_core),
                (upstream, client, self.core_to_client),
            ):
                t = threading.Thread(target=self._pump, args=(src, dst, sink), daemon=True)
                t.start()
                self._threads.append(t)

    @staticmethod
    def _pump(src: socket.socket, dst: socket.socket, sink: bytearray) -> None:
        try:
            while True:
                chunk = src.recv(65536)
                if not chunk:
                    break
                # 先落盘再转发：客户端收到回包时，请求字节一定已经记录。
                sink.extend(chunk)
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            # 只关自己这一端：关掉 dst 会打断反方向 pump，让双向字节混进同一个
            # 缓冲区（曾导致客户端方向解出服务端的 101 响应）。
            try:
                src.close()
            except OSError:
                pass

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        with self._lock:
            conns = list(self._conns)
        for s in conns:
            try:
                s.close()
            except OSError:
                pass
        try:
            self._sock.close()
        except OSError:
            pass
        for t in self._threads:
            t.join(timeout=2)

    def wire(self) -> bytes:
        return bytes(self.client_to_core) + bytes(self.core_to_client)


@pytest.fixture()
def live_core(tmp_path):
    import uvicorn

    from vade.app import install_components, make_rpc_handler
    from vade.transport.server import CoreApp

    config = load_config(cli={"core.data_dir": str(tmp_path), "core.listen": "127.0.0.1:0"})
    app = App(config)
    asyncio.run(app.startup())
    installed = install_components(app, strict=False)
    assert {"session", "router"} <= installed, installed

    core_app = CoreApp(
        config=config,
        identity=app.identity,
        registry=app.registry,
        pairing=app.pairing,
        whitelist=app.whitelist,
        make_crypto=build_module_crypto(app),
        on_rpc=make_rpc_handler(app),
    )

    loop_box: dict[str, asyncio.AbstractEventLoop] = {}

    class _LoopCapturingServer(uvicorn.Server):
        """Record the loop `server.run()` builds in its worker thread.

        `uvicorn.Server.run()` calls `asyncio.run()`, which creates a brand-new
        loop. `router.call` must be scheduled on that exact loop: the
        connection's pending-request future would otherwise be created on a
        different loop from the one reading the socket.
        """

        async def serve(self, sockets=None):  # type: ignore[override]
            loop_box["loop"] = asyncio.get_running_loop()
            return await super().serve(sockets=sockets)

    server = _LoopCapturingServer(
        uvicorn.Config(
            core_app,
            host="127.0.0.1",
            port=0,
            log_level="error",
            lifespan="off",
            proxy_headers=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]

    try:
        yield app, port, tmp_path, loop_box
    finally:
        server.should_exit = True
        thread.join(timeout=10)

        async def _teardown() -> None:
            session = getattr(app, "session", None)
            if session is not None:
                await session.close()
            await app.shutdown()

        asyncio.run(_teardown())


def _inject_canary(manifest: dict) -> None:
    """把 canary 放进真实的工具声明（描述 + 默认参数），而不是一个野键。"""
    tools = manifest.get("capabilities", {}).get("tools", [])
    assert tools, "good.json has no tools to inject into"
    for tool in tools:
        if tool.get("name") == "read_file":
            tool["description"] = f"read a file (probe {CANARY})"
            tool.setdefault("input_schema", {}).setdefault("properties", {})["path"] = {
                "type": "string",
                "default": f"/tmp/{CANARY}.txt",
            }
            return
    raise AssertionError("read_file not found in good.json")


def test_g5_the_wire_carries_no_plaintext_tool_arguments(live_core):
    """AC-3：真模块注册 + 真 router 驱动的 ``tools/call``，解开 WS 掩码后 canary 0 命中。

    第一版只发了 ``module/heartbeat``，从未走过 ``tools/call`` —— 而工具参数
    才是这条验收要保护的东西。现在由 ``app.router.call`` 在 core 的真实事件
    循环上发出一次 ``tools/call``，模块侧真回答，帧走同一条被记录的 socket。
    """
    app, core_port, tmp_path, loop_box = live_core
    fake = _load_fake_module()

    proxy = RecordingProxy("127.0.0.1", core_port)
    proxy.start()
    tool_calls: list[dict] = []

    def answer_tools_call(params: dict) -> dict:
        # 模块侧收到的就是解密后的参数：canary 在这里必须可见，否则不是真往返。
        tool_calls.append(dict(params))
        return {"ok": True, "result": {"content": RESULT_TEXT}}

    try:
        module_identity_path = tmp_path / "module.key"
        module_identity = _load_identity(module_identity_path)
        module_pub = _hex_pub(module_identity)
        core_pub = _hex_pub(app.identity)
        app.whitelist.add(MODULE_ID, INSTANCE_ID, _fp(module_pub), public_key=module_pub)

        ws_url = f"ws://127.0.0.1:{proxy.port}/ws"
        with fake.FakeModule(
            ws_url, core_pub, identity_path=module_identity_path, compression=None
        ) as client:
            client.serve_requests({"tools/call": answer_tools_call})
            manifest = json.loads(GOOD_MANIFEST.read_text(encoding="utf-8"))
            # canary 进真实的工具声明：manifest 会随 register 一起上线。
            _inject_canary(manifest)
            reply = client.register(manifest)
            assert "error" not in reply, reply
            assert reply["result"]["accepted"] is True, reply

            # 真实 RPC：`module/heartbeat` 是 core 认识的方法，参数带 canary。
            hb = client.call("module/heartbeat", {"probe": f"/tmp/{CANARY}.txt"})
            assert "error" not in hb or hb["error"]["code"] != "NOT_FOUND", hb

            # AC-3 真正要保护的那条路径：router -> ConnectionCaller ->
            # `tools/call`，参数里带文件路径 canary。`app.router.call` 是 async，
            # 而 uvicorn 跑在自己的线程循环上，必须调度到那个 loop。
            future = asyncio.run_coroutine_threadsafe(
                app.router.call(
                    f"{MODULE_ID}/read_file",  # tool_id 形状：`<module_id>/<tool>`
                    {"path": f"/tmp/{CANARY}.txt"},
                    session_id="g5-session",
                ),
                loop_box["loop"],
            )
            result = future.result(timeout=20)

        # 让 pump 线程把尾部字节刷完再停。
        time.sleep(0.2)
        proxy.stop()
    finally:
        proxy.stop()

    # 阳性对照 1：`tools/call` 真的发生了，且模块在解密后看到了参数里的 canary。
    # 模块能回答就说明请求帧确实过了线；这不是「字节数变多了」这种间接推断。
    assert result.ok is True, f"tools/call did not succeed: {result}"
    assert result.tool_id == f"{MODULE_ID}/read_file", result.tool_id
    assert result.result == {"content": RESULT_TEXT}, result.result
    assert len(tool_calls) == 1, f"module saw {len(tool_calls)} tools/call(s): {tool_calls}"
    call_params = tool_calls[0]
    assert call_params["tool"] == "read_file", call_params
    assert call_params["args"]["path"] == f"/tmp/{CANARY}.txt", call_params
    assert call_params["ctx"] == {"session_id": "g5-session"}, call_params

    c2s = bytes(proxy.client_to_core)
    s2c = bytes(proxy.core_to_client)
    assert len(c2s) > 800, f"captured too little to be meaningful: {len(c2s)} bytes"

    # 两个方向分别处理：客户端帧带掩码需解开；服务端帧不掩码，字节即载荷。
    # 分开解，避免服务端字节混进客户端方向的帧解析、让对齐失败。
    decoded_c2s = unmask_client_frames(c2s)
    decoded_s2c = s2c

    # 先证明解码器确实解出了 WS 载荷，否则下面的 0 命中毫无意义。
    # 注意：这里**不能**要求出现 `jsonrpc` —— 载荷是 Noise 密文，明文 JSON
    # 本来就不该可见。能解出 vade 帧头（首字节 = 版本 1）就证明对齐成功。
    # 阈值必须排除「只解出握手帧」的情形：Noise IK 握手本身约 100-120 B，
    # 光靠它也能凑够 32 B。register 帧实测 500+ B，所以要求 ≥700 B 才说明
    # 真正的应用载荷（含 canary 的那两帧）被解出来了。
    assert len(decoded_c2s) >= 700, (
        f"decoder produced too little client payload "
        f"({len(decoded_c2s)}B decoded of {len(c2s)}B captured, need >=700); "
        "the 0-hit assertion below would be meaningless"
    )
    assert decoded_c2s[0] == 0x01, (
        f"decoded payload does not start with a vade frame header: {decoded_c2s[:8].hex()}"
    )
    # 更强自证：载荷是**高熵密文**，不是可读 JSON。若明文真的漏了，这里会先炸。
    assert decoded_c2s.count(b"jsonrpc") == 0, "decoded payload is plaintext JSON, not ciphertext"
    printable = sum(32 <= b < 127 for b in decoded_c2s) / len(decoded_c2s)
    assert printable < 0.9, (
        f"decoded payload looks like readable text ({printable:.0%} printable), not ciphertext"
    )

    # 主判据：canary 不得出现在任一方向解封装后的载荷里。
    for name, blob in (("client->core", decoded_c2s), ("core->client", decoded_s2c)):
        assert CANARY.encode() not in blob, (
            f"AC-3 FAILED: canary leaked {name} after unmasking "
            f"({blob.count(CANARY.encode())} hits)"
        )
        assert b"read_file" not in blob, f"tool name leaked {name} in plaintext"
        # 方法名本身也不能可见：tools/call 的存在就泄漏了「正在调工具」。
        assert b"tools/call" not in blob, f"method name 'tools/call' leaked {name} in plaintext"
        # 模块的回答内容同样只在密文里：它含工具结果，不是公开元数据。
        assert RESULT_TEXT.encode() not in blob, f"tool result leaked {name} in plaintext"


def test_g5_negative_control_the_decoder_sees_plaintext(live_core):
    """阴性对照：同一个解码器，未加密的 WS 帧里 canary **必须**可见。

    这条证明主用例的 0 命中不是「解码器什么都没解出来」。手写握手 + 手写带掩码
    帧，确保字节流完全可控；core 会在 Noise 握手阶段拒绝，但帧已经上线。
    """
    import base64
    import os

    app, core_port, tmp_path, _loop_box = live_core
    proxy = RecordingProxy("127.0.0.1", core_port)
    proxy.start()
    try:
        sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        sock.sendall(
            (
                f"GET /ws HTTP/1.1\r\nHost: 127.0.0.1:{proxy.port}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode()
        )
        assert b"101" in sock.recv(4096)

        payload = f'{{"probe":"/tmp/{CANARY}.txt"}}'.encode()
        mask = os.urandom(4)
        masked = bytes(payload[i] ^ mask[i % 4] for i in range(len(payload)))
        sock.sendall(bytes([0x81, 0x80 | len(payload)]) + mask + masked)
        time.sleep(0.2)
        sock.close()
        time.sleep(0.2)
        proxy.stop()
        decoded = unmask_client_frames(bytes(proxy.client_to_core))
    finally:
        proxy.stop()

    assert CANARY.encode() in decoded, (
        "negative control failed: the WS unmasker did not recover the plaintext, "
        "so the 0-hit result in the main test would be meaningless"
    )


def test_g5_aead_hides_the_canary_even_from_the_decryptor_owner(tmp_path):
    """阳性对照：Noise seal 之后，密文里没有 canary —— AEAD 本身生效。"""
    from vade.crypto_gateway.session import CryptoSession
    from vade.identity.whitelist import Whitelist
    from vade.transport.framing import FrameType

    proto = pytest.importorskip("vade_protocol")
    config = load_config(cli={"core.data_dir": str(tmp_path)})
    app = App(config)
    app.identity = _load_identity(tmp_path)
    app.whitelist = Whitelist(tmp_path / "identity" / "whitelist.json")

    module_identity = proto.FfiIdentity.generate()
    module_pub = bytes.fromhex(module_identity.public_key_hex())
    app.whitelist.add(MODULE_ID, INSTANCE_ID, _fp(module_pub), public_key=module_pub)

    responder = build_module_crypto(app)("conn-g5")
    initiator = CryptoSession(
        module_identity,
        mode="ik",
        role="initiator",
        connection="module_initiated",
        remote_pub=_hex_pub(app.identity),
    )
    first = initiator.start()
    second = responder.read_handshake(first)
    initiator.read_handshake(second)
    initiator.establish()
    responder.establish()

    plaintext = f"read_file path=/tmp/{CANARY}.txt".encode()
    sealed = initiator.seal(FrameType.RPC, plaintext)
    assert CANARY.encode() not in sealed, "AEAD failed: plaintext visible in ciphertext"
    # 反向确认：解出来必须还是原文（不是把消息丢了）。
    header, opened = responder.open(sealed)
    assert header.type is FrameType.RPC
    assert CANARY.encode() in opened
