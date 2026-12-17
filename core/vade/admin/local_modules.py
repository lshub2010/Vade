"""Host-authorized same-machine installations only (RFC-0031).

All job ownership transitions happen on the two listeners' shared event loop.
The persistent receipt is *not* authorization: it only names a previous
installation. Fresh boot also requires the exact operator catalogue, receipt,
Core identity, SDK key and live, enabled, module-only enrollment to agree.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import stat
import sys
import tempfile
import time
from typing import Any

from ..errors import VadeError
from ..identity.pairing import ModuleConfirmation, Purpose
from .auth import run_argon2
from .local_bundle import catalogue, read_object, stage
from .local_profiles import PublicLaunch, load_profiles


@dataclass
class Job:
    task: asyncio.Task | None = None
    process: asyncio.subprocess.Process | None = None
    public: str = ""
    started: bool = False
    epoch: int = 0
    expected: str = ""
    connection_id: str = ""
    lease: int | None = None
    draining: Any = None
    deadline: float = 0.0
    generation: str = ""
    launch_socket: socket.socket | None = None
    published: bool = False


def _private(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("unsafe managed state directory")


def _fp(public: str) -> str:
    return hashlib.sha256(bytes.fromhex(public)).hexdigest()[:16]


def _commit(path: Path, data: dict) -> None:
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(json.dumps(data, sort_keys=True).encode())
            output.flush()
            os.fsync(output.fileno())
        os.replace(temp, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(temp).unlink(missing_ok=True)


class LocalModules:
    ready_timeout = 30.0

    def __init__(self, ctx: Any, catalogue_path: Path, digest: str, url: str, certificate: bytes) -> None:
        self.ctx = ctx
        self.items = catalogue(catalogue_path, digest)
        self.directory = catalogue_path.parent
        self._profile_pin = os.environ.get("VADE_LOCAL_MODULE_PUBLIC_PROFILES_SHA256", "")
        self.profiles = load_profiles(self.directory, self.items, self._profile_pin)
        self.root = ctx.config.data_dir.absolute() / "local-modules"
        self.url, self.certificate = url, certificate
        self.core_key = ctx._app.identity.public_key_hex
        self.jobs: dict[str, Job] = {}
        self.failures: set[str] = set()
        self.revisions = {name: secrets.token_hex(16) for name in self.items}
        self.closing = False
        self._slot = asyncio.Semaphore(1)

    @classmethod
    def start(cls, ctx: Any, host: str, port: int, tls_cert: str | None) -> None:
        path = os.environ.get("VADE_LOCAL_MODULE_CATALOG")
        if not path:
            return
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives.serialization import Encoding

            if (sys.platform not in {"linux", "darwin"} or not tls_cert
                    or host not in {"127.0.0.1", "0.0.0.0", "::", "::1"}):
                raise ValueError("local TLS listener required")
            loopback = "[::1]" if host in {"::", "::1"} else "127.0.0.1"
            leaf = x509.load_pem_x509_certificate(Path(tls_cert).read_bytes())
            san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            if loopback.strip("[]") not in {str(ip) for ip in san.get_values_for_type(x509.IPAddress)}:
                raise ValueError("TLS certificate does not cover local address")
            cert = leaf.public_bytes(Encoding.DER)
            manager = cls(ctx, Path(path), os.environ.get("VADE_LOCAL_MODULE_CATALOG_SHA256", ""),
                          f"wss://{loopback}:{port}", cert)
        except Exception:
            # Never make an optional, malformed offer fatal to an existing Core.
            ctx.write_audit(kind="local_module.catalog", status="denied", code="INVALID_ARGUMENT",
                            actor="system")
            return
        ctx.local_modules = manager
        for name, item in manager.items.items():
            try:
                if manager.state(name) == "offline" and manager._receipt(item)["ready"]:
                    manager._begin(name, None)
            except (TypeError, ValueError, OSError):
                manager._audit(item, "system", "failed")

    def _allowed_host(self) -> bool:
        return (os.name == "posix" and os.getuid() == os.geteuid() != 0
                and os.getgid() == os.getegid() != 0 and 0 not in os.getgroups()
                and self.ctx.audit is not None and not self.closing
                and not self.ctx._app.stopping and self.ctx.setup.initialized())

    def _receipt(self, item: dict) -> dict | None:
        home = self.root / item["module_id"]
        if not os.path.lexists(self.root):
            return None
        _private(self.root)
        if not os.path.lexists(home):
            return None
        _private(home)
        data = read_object(home / "receipt.json", 2048)
        if (set(data) != {"sha256", "core", "public", "ready"}
                or data["sha256"] != item["sha256"] or data["core"] != self.core_key
                or not isinstance(data["public"], str) or not re.fullmatch("[a-f0-9]{64}", data["public"])
                or type(data["ready"]) is not bool):
            raise ValueError("invalid managed receipt")
        key = (home / "module.key").lstat()
        if (not stat.S_ISREG(key.st_mode) or key.st_uid != os.geteuid()
                or key.st_mode & 0o077 or key.st_nlink != 1):
            raise ValueError("unsafe module key")
        return data

    def _authorized(self, item: dict, public: str) -> bool:
        name, instance = item["module_id"], item["instance_id"]
        return (not self.ctx.registry.is_revoked(_fp(public)) and any(
            e.module_id == name and e.instance_id == instance and e.public_key == public
            and e.module_only and not e.module_disabled and e.fingerprint == _fp(public)
            for e in self.ctx.whitelist.entries()))

    def _vacant(self, name: str) -> bool:
        return (not any(r.module_id == name for r in self.ctx.registry.administrative_snapshot())
                and not any(e.module_id == name for e in self.ctx.whitelist.entries()))

    def _resumable(self, item: dict, public: str) -> bool:
        node = self.ctx.registry.get(item["module_id"], item["instance_id"])
        return bool(self._authorized(item, public) and node and node.enabled
                    and not node.connection_id and node.fingerprint == _fp(public))

    def _ready(self, item: dict, job: Job) -> bool:
        node = self.ctx.registry.get(item["module_id"], item["instance_id"])
        return bool(job.process and job.process.returncode is None and job.public
                    and self._authorized(item, job.public) and node and node.enabled
                    and node.fingerprint == _fp(job.public) and node.connection_id
                    and node.connection_id == job.connection_id
                    and node.health.value == "online" and node.kind == "module"
                    and node.auth_mode == "module_key" and node.manifest
                    and node.manifest.version == item["version"])

    def state(self, name: str) -> str:
        item = self.items[name]
        if not self._allowed_host():
            return "blocked"
        job = self.jobs.get(name)
        if job:
            if not job.started:
                return "installing"
            if not self._authorized(item, job.public):
                return "blocked"
            return "ready" if self._ready(item, job) else "offline"
        try:
            receipt = self._receipt(item)
        except (TypeError, ValueError, OSError):
            return "blocked"
        if receipt:
            # No automatic recovery of an interrupted first profile handoff.
            if "launch" in item and not receipt["ready"]:
                return "blocked"
            if self._resumable(item, receipt["public"]):
                return "offline"
            return "blocked"
        if not self._vacant(name):
            return "blocked"
        return "failed" if name in self.failures else "available"

    def preview(self, name: str, session: Any = None) -> dict:
        item = self.items[name]
        state = self.state(name)
        row = {key: item[key] for key in ("module_id", "instance_id", "version", "source", "sha256")}
        row["state"] = state
        if session is not None and state in {"available", "failed", "offline"} and name not in self.jobs:
            epoch = self.ctx.registry.approval_epoch(name)
            encoded = json.dumps([row, self.revisions[name], epoch, session.token], sort_keys=True).encode()
            tag = hmac.new(self.ctx._node_tag_key, encoded, hashlib.sha256).hexdigest()[:32]
            row["etag"] = f'"local-v1-{tag}"'
        return row

    def submit(self, session: Any, body: dict, tags: list[str]) -> None:
        name = body["module_id"]
        row = self.preview(name, session) if name in self.items else {}
        if (not row.get("etag") or tags != [row["etag"]] or body["sha256"] != row["sha256"]
                or body["instance_id"] != row["instance_id"]):
            raise VadeError("TOOL_CONFLICT", "review the current local module before installing")
        # No await between precondition, reservation and ABA invalidation.
        self._begin(name, session)

    def _begin(self, name: str, session: Any) -> None:
        item = self.items[name]
        actor = session.device_id if session else "system"
        try:
            receipt = self._receipt(item)
        except (OSError, TypeError, ValueError):
            if session:
                raise VadeError("TOOL_CONFLICT", "local module identity changed") from None
            return
        if not self._audit(item, actor, "accepted"):
            if session:
                raise VadeError("UNAVAILABLE", "installation audit unavailable")
            return
        self.revisions[name] = secrets.token_hex(32)
        self.jobs[name] = job = Job(epoch=self.ctx.registry.approval_epoch(name),
                                     expected=receipt["public"] if receipt else "",
                                     generation=self.revisions[name])
        job.task = asyncio.create_task(self._run(item, session, job))

    def _audit(self, item: dict, actor: str, event: str) -> str | None:
        return self.ctx.write_audit(
            kind="local_module." + event, actor=actor, status="error" if event == "failed" else "ok",
            module_id=item["module_id"], instance_id=item["instance_id"],
            extra={"bundle_sha256": item["sha256"], "version": item["version"]},
        )

    def _check(self, session: Any) -> None:
        if (not self._allowed_host() or (session is not None and (
                self.ctx.sessions.resolve(session.token) is not session
                or not self.ctx.devices.is_active(session.device_id)))):
            raise ValueError("authorization expired")

    def accepts(self, manifest: Any, fingerprint: str, connection_id: str, *, update: bool = False) -> bool:
        # Unmanaged nodes retain their normal registration and update policy.
        job = self.jobs.get(manifest.module_id)
        if not job or not job.public or _fp(job.public) != fingerprint:
            return True
        item = self.items[manifest.module_id]
        if "launch" in item and not job.published:
            return False
        node = self.ctx.registry.get(manifest.module_id, manifest.instance_id)
        if (not node or manifest.instance_id != item["instance_id"] or manifest.role == "ui"
                or manifest.version != item["version"] or not self._authorized(item, job.public)):
            return False
        if update:
            return (job.connection_id == node.connection_id == connection_id
                    and node.manifest is not None and manifest.role == node.manifest.role)
        return not node.connection_id or node.connection_id == connection_id

    def registered(self, manifest: Any, fingerprint: str, connection_id: str) -> None:
        job = self.jobs.get(manifest.module_id)
        if job and job.public and _fp(job.public) == fingerprint:
            job.connection_id = connection_id

    async def _spawn(self, item: dict, runtime: Path, home: Path, fresh: bool, job: Job) -> str:
        env = {
            "HOME": str(home), "VADE_DATA_DIR": str(home),
            "MODULE_KEY_PATH": str(home / "module.key"), "VADE_INSTANCE_ID": item["instance_id"],
            "VADE_CORE_URL": self.url, "CORE_PUBLIC_KEY": self.core_key,
            "CORE_TLS_FINGERPRINT": hashlib.sha256(self.certificate).hexdigest(),
            "CORE_TLS_CA_FILE": str(runtime / "ca.pem"),
        }
        read_end, job.lease = os.pipe()
        receiver = None
        try:
            descriptors = (read_end,)
            if "launch" in item:
                # A separate datagram channel: bounded atomic send, no path
                # lookup, shared stream framing, inheritance by other jobs or
                # added launcher arguments. Only child-side handle numbers
                # go in the existing internal descriptor-map argument.
                job.launch_socket, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
                job.launch_socket.setblocking(False)
                descriptors += (receiver.fileno(),)
            job.process = proc = await asyncio.create_subprocess_exec(
                str(runtime / "env/bin/python"), "-I", "-B", "-S",
                str(Path(__file__).resolve().with_name("local_child.py")), str(runtime / "packages"),
                item["module_id"], item["entrypoint"], "pair" if fresh else "resume", ",".join(map(str, descriptors)),
                cwd=home, env=env, start_new_session=True, close_fds=True, pass_fds=descriptors, umask=0o077,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
        finally:
            if receiver is not None:
                receiver.close()
            os.close(read_end)
        line = await asyncio.wait_for(proc.stdout.readline(), 10)
        if not re.fullmatch(b"[a-f0-9]{64}\n", line):
            raise ValueError("missing module key")
        return line[:-1].decode("ascii")

    def _publish(self, item: dict, session: Any, job: Job, profile: PublicLaunch,
                 witness: ModuleConfirmation | None, challenge: bytes) -> None:
        """Serialize the one-use transfer with admin and registry actions on the Core loop.

        Called after actual pair completion (or receipt-based recovery), before IK
        registration can change the approval epoch. No await, retries or fallback.
        """
        channel, job.launch_socket = job.launch_socket, None
        if channel is None:
            raise ValueError("public launch not pending")
        with channel:
            name = item["module_id"]
            profile.verify(item)
            receipt = self._receipt(item)
            if (self.jobs.get(name) is not job or self.revisions.get(name) != job.generation
                    or self.items.get(name) is not item or self.profiles.get(name) != profile
                    or not re.fullmatch(b"[a-f0-9]{64}\n", challenge)
                    or job.published or job.started or job.connection_id or job.lease is None
                    or not job.process or job.process.returncode is not None
                    or self.ctx._app.identity.public_key_hex != self.core_key
                    or not receipt or receipt["public"] != job.public
                    or not self._resumable(item, job.public)):
                raise ValueError("inactive public launch")
            if job.expected:
                if not receipt["ready"] or job.public != job.expected or witness is not None:
                    raise ValueError("invalid recovery")
            elif (not session or receipt["ready"] or not witness
                  or witness.public != bytes.fromhex(job.public)):
                raise ValueError("unconfirmed public launch")
            # The isolated bootstrap issued this random challenge, not the
            # module. Reconfirm both identities in the receiving process too.
            packet = (bytes.fromhex(challenge.decode().strip()) + bytes.fromhex(job.generation)
                      + bytes.fromhex(self.core_key) + bytes.fromhex(job.public)
                      + bytes.fromhex(profile.item_hash) + bytes.fromhex(profile.package_hash)
                      + bytes.fromhex(profile.schema_hash) + bytes.fromhex(profile.content_hash)
                      + profile.payload)
            self._check(session)
            if (job.epoch != self.ctx.registry.approval_epoch(name)
                    or channel.send(packet) != len(packet)):
                raise ValueError("public launch interrupted")
            job.published = True

    async def _launch(self, item: dict, session: Any, runtime: Path, home: Path, job: Job) -> None:
        name = item["module_id"]
        self._check(session)
        profile = self.profiles.get(name)
        if "launch" in item:
            current = await asyncio.to_thread(load_profiles, self.directory, self.items, self._profile_pin)
            if not profile or current.get(name) != profile:
                raise ValueError("public launch inputs changed")
        await asyncio.to_thread(stage, self.directory, item, runtime, self.certificate,
                                extra_bytes=profile.charged_bytes if profile else 0)
        self._check(session)
        receipt = self._receipt(item)
        fresh = receipt is None
        if ((receipt["public"] if receipt else "") != job.expected
                or job.epoch != self.ctx.registry.approval_epoch(name)):
            raise ValueError("installation target changed")
        if fresh:
            if session is None or not self._vacant(name):
                raise ValueError("module already owned")
            home.mkdir(mode=0o700)
        elif not self._resumable(item, receipt["public"]):
            raise ValueError("enrollment changed")
        ref = witness = None
        try:
            job.public = await self._spawn(item, runtime, home, fresh, job)
            self._check(session)
            if fresh:
                if not self._vacant(name):
                    raise ValueError("module already owned")
                code = await run_argon2(self.ctx.pairing.create, Purpose.MODULE, module_id=name,
                                        instance_id=item["instance_id"], expected_fp=_fp(job.public), ttl=30)
                ref = self.ctx.pairing.revocation_ref(code)
                self._check(session)
                if profile:
                    if job.epoch != self.ctx.registry.approval_epoch(name):
                        raise ValueError("public launch policy changed")
                    witness = self.ctx.pairing.watch_module(name, item["instance_id"], ref)
                receipt = {"sha256": item["sha256"], "core": self.core_key, "public": job.public, "ready": False}
                _commit(home / "receipt.json", receipt)
            else:
                if (job.public != job.expected or not self._resumable(item, job.public)
                        or job.epoch != self.ctx.registry.approval_epoch(name)):
                    raise ValueError("module key changed")
                code = ""
            job.process.stdin.write(code.encode("utf-8") + b"\n")
            del code
            await job.process.stdin.drain()
            if profile:
                challenge = await asyncio.wait_for(job.process.stdout.readline(), 16)
                self._publish(item, session, job, profile, witness, challenge)
            deadline = asyncio.get_running_loop().time() + self.ready_timeout
            while not self._ready(item, job):
                if (not self._allowed_host() or job.process.returncode is not None
                        or asyncio.get_running_loop().time() >= deadline):
                    raise ValueError("registration did not complete")
                await asyncio.sleep(0.1)
            _commit(home / "receipt.json", {**receipt, "ready": True})
            job.started = True
        finally:
            if ref is not None:
                self.ctx.pairing.revoke_by_ref(ref)
            if fresh and not job.started:
                await self._stop(job)
                # Preserve an enrolled key for investigation (or format-1
                # explicit IK retry). Never reissue on this path.
                if (not job.public or (not self.ctx.registry.is_revoked(_fp(job.public))
                                       and not self.ctx.whitelist.allows(_fp(job.public)))):
                    await asyncio.to_thread(shutil.rmtree, home)

    def on_drain(self, connection: Any, fingerprint: str) -> None:
        """Follow exactly the socket for which C-05 stopped admissions."""
        node = getattr(connection, "registered_node", None)
        job = self.jobs.get(node[0]) if node else None
        if (job and job.public and _fp(job.public) == fingerprint
                and node[1] == self.items[node[0]]["instance_id"]):
            job.draining = connection
            job.deadline = time.monotonic() + 30.0

    def _retain(self, item: dict, job: Job) -> bool:
        if job.draining is None:
            return self._authorized(item, job.public)
        # A disable drops the registry connection id *before* the original
        # replies are delivered. Wait for transport completion (FR-2.6),
        # never for an arbitrary sleep, and never if this key was revoked.
        fp = _fp(job.public)
        return bool(time.monotonic() < job.deadline and not self.ctx.registry.is_revoked(fp)
                    and self.ctx.whitelist.allows(fp)
                    and self.ctx._app._connections().get(job.draining.connection_id) is job.draining)

    async def _stop(self, job: Job) -> None:
        # Only transfer EOF to this exact supervisor. Never target a PID
        # inferred from a receipt, a reused numeric PGID or another process.
        if job.launch_socket is not None:
            job.launch_socket.close()
            job.launch_socket = None
        if job.lease is not None:
            os.close(job.lease)
            job.lease = None
        if job.process:
            if job.process.stdin:
                job.process.stdin.close()
            await job.process.wait()

    async def _run(self, item: dict, session: Any, job: Job) -> None:
        actor = session.device_id if session else "system"
        name = item["module_id"]
        runtime = None
        try:
            async with self._slot:
                self._check(session)
                self.root.mkdir(mode=0o700, exist_ok=True)
                _private(self.root)
                runtime = Path(tempfile.mkdtemp(prefix=".runtime-", dir=self.root))
                await self._launch(item, session, runtime, self.root / name, job)
                self.failures.discard(name)
                self._audit(item, actor, "ready")
                del session
            while (not self.closing and job.process.returncode is None
                   and self._retain(item, job)):
                await asyncio.sleep(0.1)
            self._audit(item, actor, "stopped")
        except Exception:
            self.failures.add(name)
            # Do not log untrusted wheel names, exception text, subprocess
            # output, request bodies, invitations, or private host paths.
            self._audit(item, actor, "failed")
        finally:
            try:
                await self._stop(job)
                if runtime:
                    await asyncio.to_thread(shutil.rmtree, runtime, ignore_errors=True)
            finally:
                self.jobs.pop(name, None)

    async def close(self) -> None:
        self.closing = True
        # Drain the worker holding an invitation before closing pairing.sqlite.
        # Do not cancel a to_thread(create) and strand a usable ticket.
        await asyncio.gather(*(j.task for j in list(self.jobs.values())), return_exceptions=True)
