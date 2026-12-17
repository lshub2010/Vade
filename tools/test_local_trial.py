"""Failure boundaries of the opt-in Linux archive launcher (no external downloads)."""
from __future__ import annotations

import datetime as dt
import ipaddress
import os
from pathlib import Path
import ssl
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from deploy import start_local as trial


class TrialTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name)
        self.tls = self.state / "tls"
        self.tls.mkdir(mode=0o700)
        self.wheels = self.state / "wheels"
        self.wheels.mkdir(mode=0o700)
        self.cert = self.tls / "server.crt"
        self.key = self.tls / "server.key"
        self.ca = self.tls / "ca.crt"
        self.issue()

    def issue(self, ip="127.0.0.1"):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test-only")])
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(minutes=1))
                .not_valid_after(now + dt.timedelta(minutes=10))
                .add_extension(x509.SubjectAlternativeName(
                    [x509.IPAddress(ipaddress.ip_address(ip))]), critical=False)
                .sign(key, hashes.SHA256()))
        self.cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.ca.write_bytes(self.cert.read_bytes())
        self.key.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        for f in (self.cert, self.ca, self.key):
            f.chmod(0o600)

    def test_offline_lock_covers_exact_runtime_pins(self):
        pins = {}
        for line in trial.LOCK.read_text().splitlines():
            if line.startswith("#"):
                continue
            self.assertRegex(line, r"^[a-z0-9-]+==[0-9.]+ --hash=sha256:[0-9a-f]{64}$")
            name, version = line.split()[0].split("==")
            self.assertNotIn(name, pins)
            pins[name] = version
        for line in (trial.ROOT / "requirements.txt").read_text().splitlines():
            if line.strip() and not line.startswith("#"):
                name, version = line.split("==")
                self.assertEqual(pins[name.replace("_", "-").lower()], version)
        self.assertEqual(len(pins), 17)

    def test_no_credentials_ambient_config_network_or_unpinned_install(self):
        (self.wheels / "test.whl").touch()
        with patch.dict(os.environ, {"VADE_SETUP_TOKEN": "test", "PIP_INDEX_URL": "test"}), \
                patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            trial.install(self.state, self.state / "packages")
            args, kw = run.call_args
            for opt in ("--no-index", "--no-deps", "--require-hashes", "--only-binary=:all:", "--isolated"):
                self.assertIn(opt, args[0])
            self.assertIn(self.wheels.as_uri(), args[0])
            self.assertNotIn("VADE_SETUP_TOKEN", kw["env"])
            self.assertEqual(kw["env"]["PIP_CONFIG_FILE"], os.devnull)
            self.assertNotIn("PIP_INDEX_URL", kw["env"])
            run.return_value.returncode = 1
            with self.assertRaises(trial.Refused):
                trial.install(self.state, self.state / "packages")

    def test_unreviewed_directory_or_link_rejected_before_pip(self):
        with patch.object(subprocess, "run") as run:
            for name in ("extra.html", "target.whl"):
                path = self.wheels / name
                path.symlink_to(self.cert)
                with self.assertRaises(trial.Refused):
                    trial.install(self.state, self.state / "packages")
                path.unlink()
            run.assert_not_called()

    def test_admin_fingerprint_requires_ready_local_tls_and_terminal(self):
        app = MagicMock()
        app.admin.identity.fp8 = "abcdef0123456789"
        ready = {"admin_url": "https://127.0.0.1:8444"}
        with patch.object(trial.sys, "stdout") as out, patch("builtins.print") as emit:
            out.isatty.return_value = False
            trial.show_admin_fp8(app, ready)
            out.isatty.return_value = True
            trial.show_admin_fp8(app, {})
            trial.show_admin_fp8(app, {"admin_url": "http://127.0.0.1:8444"})
            emit.assert_not_called()
            trial.show_admin_fp8(app, ready)
            emit.assert_called_once()
            self.assertIn("Admin fp8: abcdef0123456789", emit.call_args.args[0])

    def test_wrong_owner_permissions_and_multiple_links_rejected(self):
        trial.private(self.key)
        self.key.chmod(0o640)
        with self.assertRaises(trial.Refused):
            trial.private(self.key)
        self.key.chmod(0o600)
        (self.tls / "other").hardlink_to(self.key)
        with self.assertRaises(trial.Refused):
            trial.private(self.key)
        with patch.object(os, "geteuid", return_value=-1), self.assertRaises(trial.Refused):
            trial.private(self.cert)

    def test_tls_before_data_no_system_ca_or_name_fallback(self):
        def handshake():
            trial.verify_tls(self.state, str(self.cert), str(self.key))

        handshake()
        known = self.ca.read_bytes()
        self.issue("192.0.2.1")
        with self.assertRaises(ssl.SSLCertVerificationError):
            handshake()
        self.issue()
        self.ca.write_bytes(known)
        with self.assertRaises(ssl.SSLCertVerificationError):
            handshake()
        self.assertFalse((self.state / "trial-data").exists())

    def test_redirected_code_request_and_root_rejected(self):
        with patch.object(trial.sys, "version_info", (3, 12)), \
                patch.object(trial.platform, "machine", return_value="x86_64"), \
                patch.object(trial.sys, "platform", "linux"), \
                patch.object(os, "getuid", return_value=1), patch.object(os, "geteuid", return_value=1), \
                patch.object(os, "getgid", return_value=1), patch.object(os, "getegid", return_value=1), \
                patch.object(os, "getgroups", return_value=[]), \
                patch.object(trial.sys, "stdout") as out:
            out.isatty.return_value = False
            with self.assertRaisesRegex(trial.Refused, "terminal"):
                trial.preflight(self.state, True)
            with patch.object(os, "geteuid", return_value=0), self.assertRaisesRegex(trial.Refused, "unprivileged"):
                trial.preflight(self.state, False)

    def test_resume_cannot_initialize_or_replace_a_missing_identity(self):
        data = self.state / "trial-data"
        self.assertFalse(trial.existing_trial(data, resume=False))
        with self.assertRaisesRegex(trial.Refused, "No previous trial"):
            trial.existing_trial(data, resume=True)
        self.assertFalse(data.exists())
        data.mkdir(mode=0o700)
        marker = data / ".local-trial"
        marker.write_bytes(trial.MARKER)
        marker.chmod(0o600)
        for resume in (False, True):
            with self.assertRaisesRegex(trial.Refused, "identity is missing"):
                trial.existing_trial(data, resume=resume)
        key = data / "core.key"
        self.assertFalse(key.exists())
        key.write_bytes(b"0" * 64 + b"\n")
        key.chmod(0o600)
        self.assertTrue(trial.existing_trial(data, resume=True))
        self.assertEqual(set(data.iterdir()), {key, marker})
        key.write_bytes(b"truncated")
        with self.assertRaisesRegex(trial.Refused, "identity file size"):
            trial.existing_trial(data, resume=True)

    def test_resume_rejects_links_and_foreign_overrides(self):
        data = self.state / "trial-data"
        data.mkdir(mode=0o700)
        marker = data / ".local-trial"
        marker.write_bytes(trial.MARKER)
        marker.chmod(0o600)
        key = data / "core.key"
        key.symlink_to(self.key)
        with self.assertRaises(trial.Refused):
            trial.existing_trial(data, resume=True)
        key.unlink()
        key.write_bytes(b"a" * 64)
        key.chmod(0o600)
        overrides = data / "config.overrides.json"
        overrides.symlink_to(self.state / "missing")
        with self.assertRaises(trial.Refused):
            trial.existing_trial(data, resume=True)
        self.assertTrue(overrides.is_symlink())

    def test_both_peers_are_exact_and_healthy_without_following_redirects(self):
        leaf = ssl.PEM_cert_to_DER_cert(self.cert.read_text())
        good = b'{"ok":true,"policy_mode":"default","version":"trial"}'
        def endpoint(cert=leaf, status=200, body=good):
            conn = MagicMock()
            conn.sock.getpeercert.return_value = cert
            response = conn.getresponse.return_value
            response.status = status
            response.read.return_value = body
            return conn

        with patch.object(trial.http.client, "HTTPSConnection") as connect:
            peers = [endpoint(), endpoint()]
            connect.side_effect = peers
            with patch("builtins.print"):
                trial.check(self.state, "trial")
            self.assertEqual([c.args[:2] for c in connect.call_args_list],
                             [("127.0.0.1", 8443), ("127.0.0.1", 8444)])
            for peer in peers:
                peer.close.assert_called_once()
            connect.side_effect = [endpoint(), endpoint()]
            with self.assertRaisesRegex(trial.Refused, "this Core archive"):
                trial.check(self.state, "previous")
            for broken in (endpoint(cert=b"different"), endpoint(status=302),
                           endpoint(body=b'{"ok":true,"policy_mode":"allow_all","version":"trial"}'),
                           endpoint(body=good + b" " * 8193)):
                connect.side_effect = [broken]
                with self.assertRaises(trial.Refused):
                    trial.check(self.state, "trial")
                broken.close.assert_called_once()
            connect.side_effect = [endpoint(), endpoint(body=b'{"ok":true,"version":"other"}')]
            with self.assertRaises(trial.Refused):
                trial.check(self.state, "trial")
