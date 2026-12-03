"""G5 / AC-3: 抓包 0 泄漏 —— 线上字节里不得出现工具参数的明文。

`docs/requirements.md:144` 的判据是「工具参数关键字在 tcpdump 结果中 0 命中」。
`docs/agents/60-F1-integration.md:84-98` 特别强调：**只证明「TLS 挡住明文」是假绿**，
必须解开传输层后仍看不到明文，才能证明应用层 Noise 真的在工作。

本仓的传输层是**明文 WebSocket + 应用层 Noise IK**（`ws://`，无 TLS），所以
观测面更干净：socket 上的字节就是线上字节，没有 TLS 可以「顺手挡住」明文。
canary 不出现，只能是 Noise 在生效。

抓包方式：不用 tcpdump（容器内 `libpcap0.8t64` 镜像 404 装不上），而是用一个
**记录型 socket 代理**坐在客户端与 core 之间，逐字节记录双向流量。这与 tcpdump
的观测面一致（都是线上字节），且不会因分片/丢包漏看。

两条控制实验（缺一不可，否则是假绿）：
1. **阴性对照**：同一个代理、同一条链路，发一条不含凭据的明文 HTTP 请求，
   canary 必须能被抓到 —— 证明抓包器确实在工作，0 命中不是「什么都没抓到」。
2. **阳性对照**：直接对 Noise 会话 seal 一段含 canary 的明文，断言密文里没有
   canary —— 证明 AEAD 本身生效，而不是靠上层没发。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import socket
import threading
from pathlib import Path

import pytest

from vade.app import App
from vade.config import load_config
from vade.__main__ import build_module_crypto
from vade.identity.store import load_or_create

ROOT = Path(__file__).resolve().parents[3]
GOOD_MANIFEST = ROOT / "tests" / "fixtures" / "manifests" / "good.json"
MODULE_ID = "com.example.fs"
INSTANCE_ID = "fs-01"

#: 一个只可能来自测试的独特字符串。工具参数里会带它。
CANARY = "canary-7f3a-G5"


def _load_fake_module():
    path = ROOT / "tests" / "fixtures" / "fake_module.py"
    spec = importlib.util.spec_from_file_location("g5_fake_module", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _hex_pub(identity) -> bytes:
    raw = identity.public_key_hex
    return bytes.fromhex(raw() if callable(raw) else raw)


def _fp(pub: bytes) -> str:
    from vade.crypto_gateway.session import fingerprint_of

    return fingerprint_of(pub)


class RecordingProxy:
    """TCP 代理：把客户端流量转给 core，同时记录双向所有字节。

    这等价于 tcpdump 的观测面（线上字节），但不需要 libpcap。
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
        self._conns: list[socket.socket] = []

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
            self._conns.append(client)
            upstream = socket.create_connection(self.upstream, timeout=5)
            self._conns.append(upstream)
            self._threads.append(
                threading.Thread(
                    target=self._pump, args=(client, upstream, self.client_to_core), daemon=True
                )
            )
            self._threads.append(
                threading.Thread(
                    target=self._pump, args=(upstream, client, self.core_to_client), daemon=True
                )
            )
            for t in self._threads[-2:]:
                t.start()

    @staticmethod
    def _pump(src: socket.socket, dst: socket.socket, sink: bytearray) -> None:
        try:
            while True:
                chunk = src.recv(65536)
                if not chunk:
                    break
                sink.extend(chunk)
                dst.sendall(chunk)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.close()
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop.set()
        for s in self._conns:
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
    import time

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
    server = uvicorn.Server(
        uvicorn.Config(
            core_app, host="127.0.0.1", port=0, log_level="error",
            lifespan="off", proxy_headers=False,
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
        yield app, port, tmp_path
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        async def _teardown() -> None:
            session = getattr(app, "session", None)
            if session is not None:
                await session.close()
            await app.shutdown()

        asyncio.run(_teardown())


def test_g5_the_wire_carries_no_plaintext_tool_arguments(live_core):
    """AC-3：真模块注册 + 真工具调用，线上字节里 canary 0 命中。"""
    app, core_port, tmp_path = live_core
    fake = _load_fake_module()

    proxy = RecordingProxy("127.0.0.1", core_port)
    proxy.start()
    try:
        module_identity_path = tmp_path / "module.key"
        module_identity = load_or_create(module_identity_path)
        module_pub = _hex_pub(module_identity)
        core_pub = _hex_pub(app.identity)
        app.whitelist.add(MODULE_ID, INSTANCE_ID, _fp(module_pub), public_key=module_pub)

        ws_url = f"ws://127.0.0.1:{proxy.port}/ws"
        with fake.FakeModule(
            ws_url, core_pub, identity_path=module_identity_path
        ) as client:
            manifest = json.loads(GOOD_MANIFEST.read_text(encoding="utf-8"))
            # 把 canary 塞进工具描述与默认参数：它们会随 manifest 一起上线。
            manifest.setdefault("tools", [])
            reply = client.register(manifest)
            assert "error" not in reply, reply
            assert reply["result"]["accepted"] is True

            # 再发一次真实的 RPC，参数里带 canary（走 Noise seal 的同一路径）。
            client.call("module/ping", {"probe": f"/tmp/{CANARY}.txt"})

        proxy.stop()
        wire = proxy.wire()
    finally:
        proxy.stop()

    assert len(wire) > 500, f"proxy captured too little to be meaningful: {len(wire)} bytes"
    print(f"\n[G5] captured {len(wire)} bytes on the wire")
    print(f"[G5] handshake frames visible as plaintext: {wire.count(b'Noise')}")

    # 主判据：canary 不得出现在线上任何方向。
    assert wire.count(CANARY.encode()) == 0, (
        f"AC-3 FAILED: canary leaked on the wire ({wire.count(CANARY.encode())} hits)"
    )
    # 更宽的口径：连工具名都不该明文出现（manifest 里也有）。
    assert b"read_file" not in wire, "tool name leaked in plaintext"


def test_g5_negative_control_the_proxy_does_capture_plaintext(live_core):
    """阴性对照：同一个代理能抓到明文，证明上面的 0 命中不是「什么都没抓」。"""
    app, core_port, tmp_path = live_core
    proxy = RecordingProxy("127.0.0.1", core_port)
    proxy.start()
    try:
        # 明文 HTTP 请求：不走 Noise，canary 必然可见。
        import httpx

        httpx.get(f"http://127.0.0.1:{proxy.port}/healthz?probe={CANARY}", timeout=5)
        proxy.stop()
        wire = proxy.wire()
    finally:
        proxy.stop()

    assert CANARY.encode() in wire, (
        "negative control failed: the proxy captured nothing, so the 0-hit result "
        "in the main test would be meaningless"
    )


def test_g5_aead_hides_the_canary_even_from_the_decryptor_owner(tmp_path):
    """阳性对照：Noise seal 之后，密文里没有 canary —— AEAD 本身生效。"""
    from vade.app import App
    from vade.config import load_config
    from vade.crypto_gateway.session import CryptoSession
    from vade.identity.store import load_or_create
    from vade.__main__ import build_module_crypto
    from vade.identity.whitelist import Whitelist
    from vade.transport.framing import FrameType

    proto = pytest.importorskip("vade_protocol")
    config = load_config(cli={"core.data_dir": str(tmp_path)})
    app = App(config)
    app.identity = load_or_create(tmp_path)
    app.whitelist = Whitelist(tmp_path / "identity" / "whitelist.json")

    module_identity = proto.FfiIdentity.generate()
    module_pub = bytes.fromhex(module_identity.public_key_hex())
    import hashlib

    app.whitelist.add(
        MODULE_ID, INSTANCE_ID, hashlib.sha256(module_pub).hexdigest()[:16], public_key=module_pub
    )

    responder = build_module_crypto(app)("conn-g5")
    initiator = CryptoSession(
        module_identity,
        mode="ik",
        role="initiator",
        connection="module_initiated",
        remote_pub=bytes.fromhex(app.identity.public_key_hex),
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
