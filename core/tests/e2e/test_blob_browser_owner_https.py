"""Real TLS data-plane smoke; optional cloud Chromium checks actual Fetch headers."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import threading
import time

import httpx
import pytest

from vade.blob.http import BlobApp
from vade.blob.service import BlobService
from vade.blob.settings import AttachSettings
from vade.identity.pairing import PairingStore, Purpose
from vade.identity.tls import ensure_certificates
from vade.transport.server import CoreApp


@pytest.fixture
def origin_fixture(tmp_path):
    import uvicorn

    pairing = PairingStore(tmp_path / "codes.db")
    service = BlobService(tmp_path / "data", AttachSettings(part_size=1024))
    cert, key = ensure_certificates(None, None, tmp_path)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        base = f"https://127.0.0.1:{port}"
        mount = BlobApp(service, origins=(base,))
        core = CoreApp(config={"server.ui_origins": [base]}, pairing=pairing, blob=mount)
        observed = []

        async def app(scope, receive, send):
            if scope.get("path") == "/_owned-browser-contract-test":
                await send({"type": "http.response.start", "status": 200,
                            "headers": [(b"content-type", b"text/html")]})
                await send({"type": "http.response.body", "body": b"<!doctype html><title>Local test</title>"})
                return
            if scope.get("path") == "/ui/blob/read":
                hdr = dict(scope["headers"])
                observed.append((scope["method"], hdr.get(b"origin"), hdr.get(b"sec-fetch-site")))
            await core(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(
            app, ssl_certfile=cert, ssl_keyfile=key, lifespan="off", log_level="error",
            access_log=False, proxy_headers=False,
        ))
        thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "TLS fixture failed to start"
                time.sleep(0.025)
            yield base, cert, pairing, core, observed
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive(), "TLS fixture did not stop"
            service.close()
            pairing.close()


def _login(client, base, pairing):
    reply = client.post("/ui/session", headers={"origin":base}, json={"pair_code":pairing.create(Purpose.BROWSER)})
    assert reply.status_code == 200
    return {"origin":base, "sec-fetch-site":"same-origin", "x-vade-csrf":client.cookies["__Host-ac_csrf"]}


def _upload(client, h):
    content = b"loopback synthetic attachment\n"
    digest = hashlib.sha256(content).hexdigest()
    begun = client.post("/ui/blob", headers=h, json={"kind":"file", "mime":"text/plain",
                        "name":"local.txt", "sha256":digest, "size":len(content)})
    assert begun.status_code == 201
    route = "/ui/blob/upload/" + begun.json()["upload_id"]
    p = client.put(route+"?offset=0", headers={**h, "content-type":"application/octet-stream"}, content=content)
    assert p.status_code == 200
    c = client.post(route+"/complete", headers=h, json={"sha256":digest, "size":len(content)})
    assert c.status_code == 201
    return c.json()["file_id"], content


def test_real_https_owner_revocation_expiry_and_fresh_login(origin_fixture):
    base, cert, pairing, core, _ = origin_fixture
    ctx = ssl.create_default_context(cafile=cert)
    with httpx.Client(base_url=base, verify=ctx, trust_env=False) as owner, \
         httpx.Client(base_url=base, verify=ctx, trust_env=False) as other:
        h = _login(owner, base, pairing)
        other_h = _login(other, base, pairing)
        file_id, content = _upload(owner, h)
        body = {"file_id":file_id, "variant":"stored"}
        good = owner.post("/ui/blob/read", headers=h, json=body)
        assert good.status_code == 200 and good.content == content
        # Synthetic malformed credential octets reach the mounted route and
        # cause a controlled rejection before any session/content access.
        for key in ("cookie", "x-vade-csrf"):
            malformed = [(k.encode(), v.encode()) for k, v in h.items() if k != key]
            malformed.append((key.encode(), bytes([255])))
            rejected = owner.post("/ui/blob/read", headers=malformed, json=body)
            assert rejected.status_code == 403 and rejected.json()["code"] == "ORIGIN_MISMATCH"
        assert other.post("/ui/blob/read", headers=other_h, json=body).status_code == 404
        stale_cookie = owner.cookies["__Host-ac_ui"]
        old_csrf = h["x-vade-csrf"]
        assert owner.delete("/ui/session", headers=h).status_code == 204
        old_headers = {**h, "cookie": f"__Host-ac_ui={stale_cookie}; __Host-ac_csrf={old_csrf}"}
        assert owner.post("/ui/blob/read", headers=old_headers, json=body).status_code == 401
        fresh = _login(owner, base, pairing)
        assert owner.post("/ui/blob/read", headers=fresh, json=body).status_code == 404
        new_id, _ = _upload(owner, fresh)
        assert owner.post("/ui/blob/read", headers=fresh, json={"file_id":new_id, "variant":"stored"}).status_code == 200
        core._sessions[owner.cookies["__Host-ac_ui"]]["created_at"] = 0
        assert owner.post("/ui/blob/read", headers=fresh, json={"file_id":new_id, "variant":"stored"}).status_code == 401


_SCRIPT = r"""
async (first, second) => {
  const base = location.origin;
  const test = (x, name) => { if (!x) throw new Error(name); };
  const opt = (more = {}) => ({mode:'same-origin', credentials:'same-origin',
                              referrerPolicy:'strict-origin', ...more});
  const csrf = () => document.cookie.split('; ').find(x => x.startsWith('__Host-ac_csrf='))?.split('=')[1];
  const json = (method, body, check = true) => opt({
    method, headers: {'content-type':'application/json', ...(check ? {'x-vade-csrf':csrf()} : {})},
    body: JSON.stringify(body)
  });
  const reply = await fetch('/ui/blob/read', opt({method:'OPTIONS', credentials:'omit'}));
  test(reply.status === 204 && reply.headers.get('x-vade-blob-read') === 'owner-post-v1', 'discovery');
  const login = async (code) => test((await fetch('/ui/session', json('POST',{pair_code:code},false))).ok && !!csrf(), 'login');
  await login(first);
  const tiny = new TextEncoder().encode('real browser local attachment\n');
  const sha = [...new Uint8Array(await crypto.subtle.digest('SHA-256',tiny))]
    .map(x=>x.toString(16).padStart(2,'0')).join('');
  const begin = await fetch('/ui/blob',json('POST',{kind:'file',mime:'text/plain',name:'local.txt',sha256:sha,size:tiny.length}));
  test(begin.status === 201,'upload begin');
  const url='/ui/blob/upload/'+(await begin.json()).upload_id;
  const part = await fetch(url+'?offset=0',opt({method:'PUT',headers:{'Content-Type':'application/octet-stream','x-vade-csrf':csrf()},body:tiny}));
  test(part.status===200,'upload part');
  const done = await fetch(url+'/complete',json('POST',{sha256:sha,size:tiny.length}));
  test(done.status===201,'upload complete');
  const request={file_id:(await done.json()).file_id,variant:'stored'};
  const result=await fetch('/ui/blob/read',json('POST',request));
  test(result.status===200 && result.headers.get('x-vade-blob-read')==='owner-post-v1' &&
    result.headers.get('x-vade-file-id')===request.file_id && result.headers.get('etag')===('"sha256:'+sha+'"') &&
    result.headers.get('content-type')==='application/octet-stream' &&
    result.headers.get('cache-control')==='private, no-store' &&
    (await result.text())==='real browser local attachment\n','owner read');
  test((await fetch('/ui/blob/read',json('POST',request,false))).status===403,'missing csrf');
  const logout=await fetch('/ui/session',opt({method:'DELETE',headers:{'x-vade-csrf':csrf()}}));
  test(logout.status===204 && !csrf(),'logout');
  test((await fetch('/ui/blob/read',json('POST',request,false))).status===401,'no cookie after logout');
  await login(second);
  test((await fetch('/ui/blob/read',json('POST',request))).status===404,'other owner');
  return true;
}
"""


@contextmanager
def _browser(base, cert, tmp_path, page, *, device_token=None):
    from websockets.sync.client import connect

    # Isolated test NSS profile; no system trust change or certificate bypass.
    home = tmp_path / "chrome-home"
    nss = home / ".pki/nssdb"
    nss.mkdir(parents=True)
    env = dict(os.environ, HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_CACHE_HOME=str(home / ".cache"), XDG_DATA_HOME=str(home / ".local/share"))
    db = "sql:" + str(nss)
    for args in (["-N", "--empty-password", "-d", db],
                 ["-A", "-d", db, "-n", "owned loopback fixture", "-t", "C,,", "-i", cert]):
        subprocess.run(["certutil", *args], env=env, check=True, stdout=subprocess.DEVNULL, timeout=10)
    # CDP listens only on loopback in the isolated cloud test process. Chromium
    # executes the native Fetch API and sandbox stays enabled.
    profile = home / "profile"
    proc = subprocess.Popen(
        [str(Path(os.environ["VADE_TEST_CHROMIUM"]).resolve(strict=True)),
         "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
         f"--user-data-dir={profile}", "--disable-background-networking", "--no-first-run",
         "--no-proxy-server", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost",
         "about:blank"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        marker = profile / "DevToolsActivePort"
        deadline = time.monotonic() + 18
        while not marker.is_file():
            assert proc.poll() is None and time.monotonic() < deadline, "sandbox Chromium did not start"
            time.sleep(0.05)
        port = int(marker.read_text().splitlines()[0])
        with httpx.Client(trust_env=False,timeout=4) as cli:
            target = next(x for x in cli.get(f"http://127.0.0.1:{port}/json/list").json() if x["type"] == "page")
        with connect(target["webSocketDebuggerUrl"], proxy=None, open_timeout=5, max_size=65536) as cdp:
            message_id = 0

            def command(method, params=None, *, session=None):
                nonlocal message_id
                message_id += 1
                packet = {"id": message_id, "method": method, "params": params or {}}
                if session:
                    packet["sessionId"] = session
                cdp.send(json.dumps(packet))
                while True:
                    msg = json.loads(cdp.recv(timeout=28))
                    if msg.get("id") == message_id:
                        assert "result" in msg, "local browser command failed"
                        return msg["result"]

            if device_token:
                # Simulate only the documented one-shot projection. No native
                # password, signing key or refresh grant goes into the page.
                # Enable the Page domain before registering the pre-document
                # script. Otherwise Chrome may never install the host grant.
                command("Page.enable")
                projection = {"mode": "webview", "session": {"access_token": device_token}}
                command("Emulation.setDeviceMetricsOverride", {
                    "width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True,
                })
                injection = command("Page.addScriptToEvaluateOnNewDocument", {
                    "source": f"if (location.origin === {json.dumps(base)} && self === top) "
                              f"window.__AC_HOST__ = {json.dumps(projection)};",
                })
            url = base + page
            result = command("Page.navigate", {"url":url})
            assert "errorText" not in result, "local HTTPS test navigation failed"
            deadline = time.monotonic() + 10
            while True:
                value = command("Runtime.evaluate", {"expression":"location.href","returnByValue":True})
                if value.get("result",{}).get("value", "").split("#")[0] == url:
                    break
                assert time.monotonic() < deadline, "HTTPS test page did not settle"
                time.sleep(0.1)
            if device_token:
                command("Page.removeScriptToEvaluateOnNewDocument", {"identifier": injection["identifier"]})
                probe = command("Runtime.evaluate", {
                    "expression": "window.__AC_HOST__?.mode === 'webview'", "returnByValue": True,
                })
                assert probe["result"].get("value") is True, "device projection missing on owned origin"
            yield command
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=8)


@pytest.mark.skipif(not os.environ.get("VADE_TEST_CHROMIUM"), reason="no approved cloud Chromium binary")
def test_real_chromium_origin_fetch_site_and_owner_cookie(origin_fixture, tmp_path):
    base, cert, pairing, _, seen = origin_fixture
    with _browser(base, cert, tmp_path, "/_owned-browser-contract-test") as command:
        first, second = pairing.create(Purpose.BROWSER), pairing.create(Purpose.BROWSER)
        checks = command("Runtime.evaluate", {
            "expression":f"({_SCRIPT})({json.dumps(first)},{json.dumps(second)})",
            "returnByValue":True, "awaitPromise":True,
        })
        if "exceptionDetails" in checks:
            # The only surfaced diagnostics are known labels, never the
            # expression, browser cookies or test pairing codes.
            desc = checks["exceptionDetails"].get("exception", {}).get("description", "")
            phases = ("discovery", "login", "upload begin", "upload part", "upload complete",
                      "owner read", "missing csrf", "logout", "no cookie after logout", "other owner")
            phase = next((k for k in phases if desc.startswith("Error: " + k + "\n")), "unexpected")
            pytest.fail(f"browser owner-read check failed at {phase}")
        assert checks["result"]["value"] is True
    assert ("OPTIONS", base.encode(), b"same-origin") in seen
    assert sum(m == "POST" and o == base.encode() and f == b"same-origin" for m,o,f in seen) == 4


_ADMIN_CHECK = r"""
async (password) => {
  const wait = async (predicate, phase) => {
    for (let i=0; i<150; i++) {
      if (predicate()) return;
      await new Promise(resolve => setTimeout(resolve, 50));
    }
    throw new Error(phase);
  };
  const find = selector => document.querySelector(selector);
  await wait(() => find('#login-title') && find('input[type=password]'), 'login form');
  const input = find('input[type=password]');
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, password);
  input.dispatchEvent(new Event('input', {bubbles:true}));
  await wait(() => find('button[type=submit]:enabled'), 'submit');
  find('button[type=submit]').click();
  await wait(() => find('#nodes-title') && find('.pill-readonly'), 'nodes');
  await wait(() => find('[data-group=all] strong')?.textContent === '0', 'overview');
  find('[data-group=attention]').click();
  await wait(() => find('[data-group=attention][aria-pressed=true]'), 'filter');
  const csrf = sessionStorage.getItem('vade.admin.csrf');
  if (!csrf) throw new Error('cookie session');
  const denied = await fetch('/admin/api/invites', {
    method:'POST', headers:{'Content-Type':'application/json','X-CSRF-Token':csrf},
    body:JSON.stringify({purpose:'browser',ttl:180})
  });
  if ((await fetch('/admin/api/invites')).status !== 403) throw new Error('inventory');
  if (denied.status !== 403 || !(await denied.text()).includes('READ_ONLY_SESSION'))
    throw new Error('read only');
  find('a[href="#/settings"]').click();
  await wait(() => find('#settings-title'), 'settings');
  await wait(() => find('.audit-counters dd'), 'counters');
  if (find('#issue-browser') || find('#invites-title')) throw new Error('inventory');
  const search = find('input[aria-label="筛选只读配置"]');
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(search, 'never-match-this-key');
  search.dispatchEvent(new Event('input', {bubbles:true}));
  await wait(() => !find('.readonly-row .config-key'), 'config filter');
  return true;
}
"""


_SECOND_TAB = r"""
async () => {
  const find = selector => document.querySelector(selector);
  const wait = async (predicate, phase) => {
    for (let i=0; i<120; i++) {
      if (predicate()) return;
      await new Promise(resolve => setTimeout(resolve, 50));
    }
    throw new Error(phase);
  };
  await wait(() => find('.pill-readonly') && find('#nodes-title'), 'shared cookie');
  if (sessionStorage.getItem('vade.admin.csrf')) throw new Error('tab isolation');
  const original = window.fetch;
  let rejected = false;
  window.fetch = (url, opts) => {
    if (url === '/admin/api/logout') {
      rejected = true;
      return Promise.resolve(Response.json({code:'ORIGIN_MISMATCH'}, {status:403}));
    }
    return original(url, opts);
  };
  find('.shell-meta button').click();
  await wait(() => rejected && find('.logout-error') && find('.shell-meta button:enabled'), 'logout warning');
  if (find('#login-title') || !(await original('/admin/api/nodes')).ok) throw new Error('false logout');
  window.fetch = original;
  find('.shell-meta button').click();
  await wait(() => find('#login-title') && !sessionStorage.getItem('vade.admin.csrf'), 'logout');
  return (await fetch('/admin/api/nodes')).status === 401;
}
"""


@pytest.mark.skipif(not os.environ.get("VADE_TEST_CHROMIUM"), reason="no approved cloud Chromium binary")
def test_admin_dist_on_real_https_listener(tmp_path):
    from ..admin.conftest import PASSWORD, make_context
    from ..test_admin_listener import _start_core, _stop_core

    ctx = make_context(tmp_path)
    ctx.audit.close()
    ctx.pairing.close()
    tls = ensure_certificates(None, None, tmp_path)
    running = _start_core(tmp_path, tls=tls)
    try:
        with _browser(running[0]["admin_url"], tls[0], tmp_path, "/") as command:
            checks = command("Runtime.evaluate", {
                "expression": f"({_ADMIN_CHECK})({json.dumps(PASSWORD)})",
                "returnByValue": True, "awaitPromise": True,
            })
            if "exceptionDetails" in checks:
                desc = checks["exceptionDetails"].get("exception", {}).get("description", "")
                phases = ("login form", "submit", "nodes", "overview", "filter", "cookie session",
                          "read only", "settings", "inventory", "counters", "config filter", "logout")
                phase = next((k for k in phases if desc.startswith("Error: " + k + "\n")), "unexpected")
                pytest.fail(f"browser admin check failed at {phase}")
            assert checks["result"]["value"] is True
            # No opener: login cookie shared, sessionStorage deliberately independent.
            target = command("Target.createTarget", {"url": "about:blank"})["targetId"]
            tab = command("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
            url = running[0]["admin_url"] + "/"
            command("Page.navigate", {"url": url}, session=tab)
            deadline = time.monotonic() + 10
            while True:
                ready = command("Runtime.evaluate", {"expression": "location.href"}, session=tab)
                if ready["result"].get("value", "").split("#")[0] == url:
                    break
                assert time.monotonic() < deadline, "second tab did not load"
                time.sleep(0.05)
            result = command("Runtime.evaluate", {
                "expression": f"({_SECOND_TAB})()", "returnByValue": True, "awaitPromise": True,
            }, session=tab)
            if "exceptionDetails" in result:
                desc = result["exceptionDetails"].get("exception", {}).get("description", "")
                phases = ("shared cookie", "tab isolation", "logout warning", "false logout", "logout")
                phase = next((k for k in phases if desc.startswith("Error: " + k + "\n")), "unexpected")
                pytest.fail(f"cross-tab logout failed at {phase}")
            assert result["result"]["value"] is True
            original = command("Runtime.evaluate", {
                "expression": "fetch('/admin/api/nodes').then(r=>r.status)", "awaitPromise": True,
            })
            assert original["result"]["value"] == 401
    finally:
        _stop_core(*running)


_DEVICE_CHECK = r"""
async function* () {
  const find = selector => document.querySelector(selector);
  const wait = async (predicate, phase) => {
    for (let i = 0; i < 100; i++) {
      if (predicate()) return;
      await new Promise(resolve => setTimeout(resolve, 50));
    }
    throw new Error(phase);
  };
  const fits = () => document.documentElement.scrollWidth <= innerWidth && innerWidth === 390;
  await wait(() => find('.pill-full') && find('[data-group=all] strong')?.textContent === '0', 'device');
  if (window.__AC_HOST__.session || !fits()) throw new Error('phone nodes');
  find('a[href="#/settings"]').click();
  await wait(() => find('#issue-browser:enabled'), 'settings');
  find('#issue-browser').click();
  await wait(() => find('.invite-reveal code') && find('.invitation-list li'), 'issue');
  const code = find('.invite-reveal code').textContent;
  if (!fits()) throw new Error('phone settings');
  if (!code || location.href.includes(code) || JSON.stringify(localStorage).includes(code) ||
      JSON.stringify(sessionStorage).includes(code)) throw new Error('storage');
  find('.invite-reveal button').click();
  await wait(() => !find('.invite-reveal'), 'hide');
  // A synthetic gap in the event stream must trigger a real snapshot before
  // the 30-second periodic fallback. Wait out the initial open reconciliation.
  let stream, snapshots = 0;
  const original = window.fetch;
  window.fetch = (url, opts) => {
    if (url === '/admin/api/stream') {
      return Promise.resolve(new Response(new ReadableStream({start(controller) {stream = controller;}}),
        {headers:{'Content-Type':'text/event-stream','X-Content-Type-Options':'nosniff'}}));
    }
    if (url.startsWith('/admin/api/nodes?')) snapshots++;
    return original(url, opts);
  };
  find('a[href="#/nodes"]').click();
  await wait(() => find('#nodes-title') && stream && snapshots > 0, 'leave');
  await new Promise(resolve => setTimeout(resolve, 1200));
  const baseline = snapshots;
  stream.enqueue(new TextEncoder().encode('data: {"type":"resync","data":{"reason":"gap"}}\n\n'));
  await wait(() => snapshots > baseline, 'resync');
  window.fetch = original;
  find('a[href="#/settings"]').click();
  await wait(() => find('.invitation-list button:enabled'), 'reopen');
  if (document.body.textContent.includes(code)) throw new Error('redisplay');
  const trigger = find('.invitation-list button');
  trigger.focus();
  trigger.click();
  await wait(() => find('.modal-actions .Button-ghost'), 'confirm');
  const cancel = find('.modal-actions .Button-ghost');
  const confirm = find('.modal-actions .Button-danger');
  if (document.activeElement !== cancel) throw new Error('focus');
  yield 'Tab';
  if (document.activeElement !== confirm) throw new Error('tab');
  const remaining = find('.invitation-list p').textContent;
  await wait(() => find('.invitation-list p').textContent !== remaining, 'tick');
  if (document.activeElement !== confirm) throw new Error('focus');
  yield 'Tab';
  if (document.activeElement !== cancel) throw new Error('wrap');
  yield 'Shift+Tab';
  if (document.activeElement !== confirm) throw new Error('reverse wrap');
  yield 'Shift+Tab';
  if (document.activeElement !== cancel) throw new Error('reverse tab');
  // Model changes to the available actions without sending a revoke request.
  confirm.disabled = true;
  yield 'Tab';
  if (document.activeElement !== cancel) throw new Error('single action');
  cancel.disabled = true;
  yield 'Shift+Tab';
  if (document.activeElement !== cancel.closest('[role=dialog]')) throw new Error('busy');
  cancel.disabled = confirm.disabled = false;
  yield 'Tab';
  if (document.activeElement !== cancel) throw new Error('resume');
  yield 'Escape';
  await wait(() => !find('[role=dialog]') && document.activeElement === trigger, 'escape');
  trigger.click();
  await wait(() => find('.modal-actions .Button-ghost'), 'confirm');
  find('.modal-actions .Button-ghost').click();
  await wait(() => !find('[role=dialog]') && document.activeElement === trigger, 'cancel');
  find('.invitation-list button').click();
  await wait(() => find('.modal-actions .Button-danger'), 'confirm');
  find('.modal-actions .Button-danger').click();
  await wait(() => !find('.invitation-list li') && find('#issue-browser:enabled'), 'revoke');
  return !find('.invite-reveal') && !document.body.textContent.includes(code);
}
"""


@pytest.mark.skipif(not os.environ.get("VADE_TEST_CHROMIUM"), reason="no approved cloud Chromium binary")
def test_cloud_chrome_device_projection_and_invite_management(tmp_path):
    import asyncio

    from ..admin.conftest import login_with_device, make_context, new_device
    from ..test_admin_listener import _start_core, _stop_core

    ctx = make_context(tmp_path)
    device, key = new_device(ctx)
    ctx.audit.close()
    ctx.pairing.close()
    tls = ensure_certificates(None, None, tmp_path)
    running = _start_core(tmp_path, tls=tls)
    base = running[0]["admin_url"]

    async def signin():
        async with httpx.AsyncClient(base_url=base, headers={"Origin": base},
                                     verify=ssl.create_default_context(cafile=tls[0]), trust_env=False) as client:
            response = await login_with_device(client, ctx, device, key, origin=base)
            assert response.status_code == 200
            return response.json()["access_token"]

    try:
        token = asyncio.run(signin())
        with _browser(base, tls[0], tmp_path, "/", device_token=token) as command:
            # JS yields each key to CDP so Chromium runs its actual focus traversal.
            probe = command("Runtime.evaluate", {"expression": f"({_DEVICE_CHECK})()"})
            while True:
                checks = command("Runtime.callFunctionOn", {
                    "objectId": probe["result"]["objectId"], "functionDeclaration": "function(){return this.next()}",
                    "returnByValue": True, "awaitPromise": True,
                })
                if "exceptionDetails" in checks:
                    desc = checks["exceptionDetails"].get("exception", {}).get("description", "")
                    phases = ("device", "phone nodes", "settings", "issue", "phone settings", "storage",
                              "hide", "leave", "resync", "reopen", "redisplay", "confirm", "focus",
                              "tick", "tab", "wrap", "reverse wrap", "reverse tab", "single action",
                              "busy", "resume", "escape", "cancel", "revoke")
                    phase = next((k for k in phases if desc.startswith("Error: " + k + "\n")), "unexpected")
                    pytest.fail(f"device projection check failed at {phase}")
                step = checks["result"]["value"]
                if step["done"]:
                    assert step["value"] is True
                    break
                chord = step["value"]
                assert chord in ("Tab", "Shift+Tab", "Escape")
                key = chord.removeprefix("Shift+")
                for event in ("rawKeyDown", "keyUp"):
                    command("Input.dispatchKeyEvent", {
                        "type": event, "key": key, "code": key, "windowsVirtualKeyCode": 9 if key == "Tab" else 27,
                        "modifiers": 8 if chord == "Shift+Tab" else 0,
                    })
        res = httpx.get(base + "/admin/api/invites", headers={"Authorization": f"Bearer {token}"},
                        verify=ssl.create_default_context(cafile=tls[0]), trust_env=False)
        assert res.status_code == 200 and res.json() == {"items": []}
    finally:
        _stop_core(*running)
