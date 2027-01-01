"""Run from the source root with: python -m unittest tools.test_deploy_templates.

No Docker, external services, existing installations, or real keys are used.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import http.server
import ipaddress
import posixpath
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import tomllib
import unittest
from pathlib import Path

import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from deploy import container_health, container_verify

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
TEMPLATES = {
    ".dockerignore", "Caddyfile", "Dockerfile", "README.md", "container.toml.example",
    "container_health.py", "container_verify.py", "check_service.py", "start_local.py", "local-cp312-x64.txt", "core.toml.example", "docker-compose.yml",
    "docker-compose.production.yml", "docker-compose.modules.yml", "modules.env.example", "env.example", "nginx.conf", "systemd/vade-core.service",
}


class DeploymentTests(unittest.TestCase):
    def test_local_digest_required_before_unpack(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "archive"
            path.write_bytes(b"fixture")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertTrue(container_verify.verified(path, digest.upper()))
            for bad in ("", "not-a-digest", "a" * 64, digest + "\n", digest[:16]):
                self.assertFalse(container_verify.verified(path, bad))
            path.write_bytes(b"changed")
            self.assertFalse(container_verify.verified(path, digest))
        docker = (DEPLOY / "Dockerfile").read_text()
        self.assertLess(docker.index("RUN python /tmp/container_verify.py"), docker.index("&& tar "))
        self.assertNotIn("curl ", docker)
        self.assertIn("--no-index", docker)

    def test_compose_uses_tls_and_no_admin_publish(self):
        config = tomllib.loads((DEPLOY / "container.toml.example").read_text())
        service = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text())["services"]["vade-core"]
        self.assertEqual(service["ports"], ["127.0.0.1:8443:8443"])
        self.assertEqual(service["build"]["context"], ".")
        self.assertEqual(config["core"]["listen"], "0.0.0.0:8443")
        self.assertEqual(config["core"]["admin_host"], "127.0.0.1:8444")
        self.assertEqual(config["llm"]["provider"], "mock")
        self.assertEqual(config["tls"], {"cert": "/etc/vade/tls/server.crt", "key": "/etc/vade/tls/server.key"})
        self.assertNotIn("healthcheck", service)  # inherit the HTTPS check
        binds = [v for v in service["volumes"] if isinstance(v, dict)]
        self.assertEqual({v["target"] for v in binds}, {"/etc/vade/core.toml", "/etc/vade/tls"})
        for volume in binds:
            self.assertTrue(volume["read_only"])
            self.assertFalse(volume["bind"]["create_host_path"])

    def test_production_overlay_reuses_hash_locked_installer_and_enforces_startup_checks(self):
        production = yaml.safe_load((DEPLOY / "docker-compose.production.yml").read_text())
        core = production["services"]["vade-core"]
        self.assertEqual(core["build"], {"network": "none", "args": {"VADE_WHEEL_POLICY": "locked"}})
        self.assertEqual(core["command"], ["--config", "/etc/vade/core.toml", "--production", "--no-pair-banner"])
        self.assertIn("VADE_ARCHIVE_SHA256", core["image"])
        self.assertEqual(core["pull_policy"], "never")
        self.assertEqual(core["cap_drop"], ["ALL"])
        self.assertEqual(core["security_opt"], ["no-new-privileges:true"])
        self.assertTrue({"ports", "volumes", "privileged", "user", "environment"}.isdisjoint(core))
        self.assertEqual(core["env_file"], [{
            "path": "${VADE_RUNTIME_DIR:?set an absolute runtime directory outside this repository}/core-model.env",
            "required": False, "format": "raw",
        }])
        self.assertNotIn("core-model.env", (DEPLOY / "docker-compose.modules.yml").read_text())
        self.assertNotIn("core-model.env", (DEPLOY / "docker-compose.yml").read_text())
        docker = (DEPLOY / "Dockerfile").read_text()
        self.assertIn("locked) ./install.sh --offline /wheels", docker)
        self.assertIn("unknown wheel policy", docker)

    def test_production_module_example_reuses_project_without_starting_core(self):
        import shlex

        readme = (DEPLOY / "README.md").read_text(encoding="utf-8")
        commands = {}
        for name in ("production", "production_modules"):
            body = readme.split(name + "() {", 1)[1].split('"$@"', 1)[0]
            argv = shlex.split(body.replace("\\\n", " "))
            self.assertEqual(argv[:4], ["docker", "compose", "-p", "vade-production"])
            commands[name] = [argv[i + 1] for i, arg in enumerate(argv) if arg == "-f"]
        self.assertEqual(commands["production"],
                         ["deploy/docker-compose.yml", "deploy/docker-compose.production.yml"])
        self.assertEqual(commands["production_modules"],
                         commands["production"] + ["deploy/docker-compose.modules.yml"])
        example = readme.split("production_modules() {", 1)[1].split("```", 1)[0]
        self.assertIn("production_modules exec -T vade-core", example)
        self.assertEqual([line.strip() for line in example.splitlines() if " up " in line],
                         ["production_modules up -d --no-deps --no-build --pull never vade-echo &&"])
        self.assertIn("production_modules build vade-echo", example)

    @unittest.skipUnless(sys.platform == "linux", "production Compose targets Linux")
    def test_production_module_example_stops_at_first_failure(self):
        readme = (DEPLOY / "README.md").read_text(encoding="utf-8")
        snippet, = [block for block in re.findall(r"```sh\n(.*?)```", readme, re.S)
                    if "production_modules() {" in block]
        # Run the published snippet without relying on caller-side 'set -e'.
        # A shell function records Compose subcommands. No Docker daemon or CLI.
        stub = """
        docker() {
          for arg do
            case "$arg" in
              config|exec|build|up|ps)
                echo "$arg"
                if [ "$arg" = "$FAIL" ]; then return 17; fi
                return 0 ;;
            esac
          done
          return 18
        }
        """
        steps = ["config", "exec", "build", "up", "ps"]
        with tempfile.TemporaryDirectory() as tmp:
            for failed in [*steps, ""]:
                with self.subTest(failed=failed):
                    run = subprocess.run(
                        ["/bin/sh", "-c", stub + snippet], cwd=tmp, text=True,
                        env={"PATH": tmp, "VADE_ENV_FILE": "modules.env", "FAIL": failed},
                        capture_output=True, timeout=5,
                    )
                    expected = steps[:steps.index(failed) + 1] if failed else steps
                    self.assertEqual(run.stdout.splitlines(), expected, run.stderr)
                    self.assertEqual(run.returncode, 17 if failed else 0, run.stderr)

    @unittest.skipUnless(sys.platform == "linux", "the tarball packager targets Linux")
    def test_archive_contains_only_public_deployment_templates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in TEMPLATES:
                dest = root / "deploy" / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(DEPLOY / name, dest)
            for private in ("core.toml", "vade.env", "tls/server.key", "dist/container/vade-core.tar.gz"):
                dest = root / "deploy" / private
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(b"private-fixture-marker")
            for name in ("core", "schema", "sdk/python", "protocol/core/python"):
                (root / name).mkdir(parents=True)
            for name in ("LICENSE", "NOTICE", "requirements.txt", "README.linux.md",
                         "README.linux.zh-CN.md", "docs/DEPLOYMENT.md", "docs/DEPLOYMENT.zh-CN.md",
                         "docs/QUICKSTART.md", "docs/PAIRING.md",
                         "docs/rfc/RFC-0031-local-module-install.md"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, root / name)
            rfc = "docs/rfc/RFC-0031-local-module-install.md"
            (root / "docs/rfc/never-ship.md").write_bytes(b"private-fixture-marker")
            for name in ("README.md", "README.zh-CN.md", "protocol/core/python/vade_protocol.py",
                         "libvade_protocol.so"):
                (root / name).touch()
            cmd = ["bash", str(ROOT / "tools/package_core.sh"), "local", "x86_64",
                   "libvade_protocol.so", "out"]
            built = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True)
            archive = root / built.stdout.strip()
            staging = archive.parent / archive.name.removesuffix(".tar.gz")
            installer = staging / "install.sh"
            subprocess.run(["bash", "-n", installer], check=True)
            for args in (["--offline"], ["--offline", "relative"], ["--online"]):
                refused = subprocess.run([installer, *args], capture_output=True)
                self.assertEqual(refused.returncode, 2)
                self.assertFalse((staging / ".venv").exists())
            for version, arch in (("local/../invalid", "x86_64"), ("local", "../invalid")):
                refused = subprocess.run([*cmd[:2], version, arch, *cmd[4:]], cwd=root, capture_output=True)
                self.assertNotEqual(refused.returncode, 0)
            with tarfile.open(archive) as package:
                paths = set()
                for file in package:
                    if file.isfile() and "/deploy/" in file.name:
                        paths.add(file.name.split("/deploy/", 1)[1])
                        self.assertNotIn(b"private-fixture-marker", package.extractfile(file).read())
                self.assertEqual(paths, TEMPLATES)
                files = {f.name.split("/", 1)[1]: f for f in package.getmembers() if f.isfile()}
                self.assertEqual({name for name in files if name.startswith("docs/rfc/")}, {rfc})
                self.assertEqual(package.extractfile(files[rfc]).read(), (root / rfc).read_bytes())
                for src, dest in (("README.linux.md", "README.md"), ("README.linux.zh-CN.md", "README.zh-CN.md")):
                    self.assertEqual(package.extractfile(files[dest]).read(), (root / src).read_bytes())
                for name, entry in files.items():
                    if not name.endswith(".md") or name.startswith(("sdk/", "protocol/", "core/", "schema/")):
                        continue
                    text = package.extractfile(entry).read().decode()
                    for link in re.findall(r"\]\(([^)]+)\)", text):
                        target = link.split("#", 1)[0]
                        if target and "://" not in target:
                            relative = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
                            self.assertIn(relative, files, f"{name}: {link}")
            for required in ("NOTICE", "README.linux.zh-CN.md", "docs/PAIRING.md", rfc):
                with self.subTest(required=required):
                    saved = root / "absent-fixture"
                    (root / required).rename(saved)
                    denied = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
                    self.assertNotEqual(denied.returncode, 0)
                    self.assertIn(required, denied.stderr)
                    saved.rename(root / required)
            rfc_dir = root / "docs/rfc"
            rfc_dir.rename(root / "off-allowlist")
            rfc_dir.symlink_to(root / "off-allowlist", target_is_directory=True)
            denied = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn(rfc, denied.stderr)
            rfc_dir.unlink()
            (root / "off-allowlist").rename(rfc_dir)
            sample = root / "deploy/env.example"
            sample.rename(root / "original")
            sample.symlink_to(root / "deploy/vade.env")
            denied = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
            self.assertNotEqual(denied.returncode, 0)
            self.assertIn("symlinked", denied.stderr)

    @unittest.skipUnless(sys.platform == "linux", "the tarball packager targets Linux")
    def test_release_archive_has_matching_runtime_versions_without_editing_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder in ("core/vade", "sdk/python/vade_sdk", "protocol/core/python",
                           "schema", "admin-ui/dist"):
                (root / folder).mkdir(parents=True)
            for item in ("README.linux.md", "README.linux.zh-CN.md", "LICENSE", "NOTICE",
                         "requirements.txt", "docs/DEPLOYMENT.md", "docs/DEPLOYMENT.zh-CN.md",
                         "docs/PAIRING.md", "docs/QUICKSTART.md", "docs/rfc/RFC-0031-local-module-install.md",
                         "protocol/core/python/vade_protocol.py",
                         "libvade_protocol.so", "admin-ui/dist/index.html", *("deploy/" + t for t in TEMPLATES)):
                (root / item).parent.mkdir(parents=True, exist_ok=True)
                (root / item).write_bytes(b"fixture")
            core = root / "core/vade/__init__.py"
            sdk = root / "sdk/python/vade_sdk/__init__.py"
            stable_source = (ROOT / "core/vade/__init__.py").read_bytes()
            cmd = ["bash", str(ROOT / "tools/package_core.sh"), "0.8.0-beta",
                   "x86_64", "libvade_protocol.so", "out"]
            for version, expected in (("0.8.0-beta", "0.8.0+b00"), ("0.8.0-beta.1", "0.8.0+b01"),
                                      ("0.10.0", "0.10.0")):
                with self.subTest(version=version):
                    cmd[2] = version
                    original = (stable_source if version == "0.10.0" else
                                stable_source.replace(b'"0.10.0"', b'"0.2.0-beta.1"'))
                    core.write_bytes(original)
                    sdk.write_text('__version__ = "0.1.0"')
                    self.assertNotEqual(subprocess.run(cmd, cwd=root, capture_output=True).returncode, 0)
                    sdk.write_text(f'__version__ = "{expected}"')
                    result = subprocess.run(cmd, cwd=root, capture_output=True, text=True, check=True)
                    with tarfile.open(root / result.stdout.strip()) as package:
                        prefix = f"vade-core-{version}-linux-x86_64/"
                        self.assertIn(f'__version__ = "{version}"'.encode(),
                                      package.extractfile(prefix + "core/vade/__init__.py").read())
                        self.assertEqual(package.extractfile(prefix + "sdk/python/vade_sdk/__init__.py").read(),
                                         sdk.read_bytes())
                    self.assertEqual(core.read_bytes(), original)
            cmd[2] = "0.10.1"
            self.assertNotEqual(subprocess.run(cmd, cwd=root, capture_output=True).returncode, 0)
            cmd[2] = "0.10.0"
            core.write_bytes(original + b'__version__ = "wrong"')
            self.assertNotEqual(subprocess.run(cmd, cwd=root, capture_output=True).returncode, 0)

    def test_module_overlay_is_independent_and_uses_only_public_core_material(self):
        text = (DEPLOY / "docker-compose.modules.yml").read_text()
        cfg = yaml.safe_load(text)
        names = {"echo", "fs", "shell", "web", "model", "memory", "mcp-bridge"}
        self.assertEqual(set(cfg["services"]), {"vade-" + n for n in names})
        self.assertEqual(set(cfg["volumes"]), {n + "-data" for n in names})
        env = (DEPLOY / "modules.env.example").read_text()
        variables = set(re.findall(r"^([A-Z0-9_]+)=$", env, re.M))
        self.assertEqual(variables - {"VADE_ARCHIVE_SHA256"}, set(re.findall(r"\$\{([A-Z0-9_]+):\?", text)))
        for name in names:
            service = cfg["services"]["vade-" + name]
            self.assertNotIn("ports", service)
            self.assertTrue(service["read_only"])
            self.assertEqual(set(service["depends_on"]), {"vade-core"})
            self.assertEqual(service["command"], ["--core", "wss://vade-core:8443"])
            self.assertTrue(service["env_file"][0].endswith("/modules/" + name + ".env"))
            self.assertTrue(service["build"]["context"].lower().endswith("/vade-module-" + name))
            args = service["build"]["args"]
            self.assertIn(name.upper().replace("-", "_") + "_SHA256:?", args["VADE_MODULE_SHA256"])
            self.assertIn("VADE_SDK_SHA256:?", args["VADE_SDK_SHA256"])
            volume, ca, binding = service["volumes"]
            self.assertEqual(volume, name + "-data:/data")
            self.assertTrue(ca["source"].endswith("/tls/ca.crt"))
            self.assertTrue(binding["source"].endswith("/protocol"))
            for mount in (ca, binding):
                self.assertTrue(mount["read_only"])
                self.assertFalse(mount["bind"]["create_host_path"])

    def test_service_refuses_startup_codes_and_checks_effective_config(self):
        unit = (DEPLOY / "systemd/vade-core.service").read_text()
        for prefix in ("ExecStartPre=", "ExecStart="):
            line, = [s for s in unit.splitlines() if s.startswith(prefix)]
            self.assertIn("--config /etc/vade/core.toml", line)
            self.assertIn("--production", line)
            self.assertEqual("--check-config" in line, prefix == "ExecStartPre=")
            self.assertNotIn("--print-setup-token", line)
        self.assertIn("--no-pair-banner", line)

    def test_health_probe_verifies_identity_and_response(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            status, body = 200, b'{"ok":true}'

            def do_GET(self):
                self.send_response(self.status if self.path == "/readyz" else 404)
                self.end_headers()
                self.wfile.write(self.body)

            def log_message(self, *args):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            # Independent local certificate for each server, valid only for the chosen SAN.
            for addr in ("127.0.0.1", "192.0.2.10"):
                key = ec.generate_private_key(ec.SECP256R1())
                now = dt.datetime.now(dt.timezone.utc)
                subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "probe-test")])
                cert = (
                    x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                    .public_key(key.public_key()).serial_number(x509.random_serial_number())
                    .not_valid_before(now - dt.timedelta(minutes=1))
                    .not_valid_after(now + dt.timedelta(minutes=10))
                    .add_extension(x509.SubjectAlternativeName(
                        [x509.IPAddress(ipaddress.ip_address(addr))]), critical=False)
                    .sign(key, hashes.SHA256())
                )
                pem, private = Path(tmp) / "fixture.pem", Path(tmp) / "fixture.key"
                pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
                private.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                    serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.load_cert_chain(pem, private)
                with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
                    server.socket = tls.wrap_socket(server.socket, server_side=True)
                    worker = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
                    worker.start()
                    try:
                        port = server.server_port
                        Handler.status, Handler.body = 200, b'{"ok":true}'
                        self.assertEqual(container_health.ready(str(pem), port), addr == "127.0.0.1")
                        for status, body in ((302, b'{"ok":true}'), (200, b'{"ok":false}'),
                                             (200, b"not-json"), (200, b'{"ok":true}' + b" " * 8192)):
                            Handler.status, Handler.body = status, body
                            self.assertFalse(container_health.ready(str(pem), port))
                    finally:
                        server.shutdown()
                        worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
