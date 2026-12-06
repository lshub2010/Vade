"""远端管理面的写权限边界。

背景（实测，不是推测）：

  * `guard()` 的写权限判断只看 **会话模式**（`app.py:978`）：
    `session.mode == "browser"` 且方法非 GET/HEAD ⇒ 403 `READ_ONLY_SESSION`。
    它**不看请求来自 loopback 还是远端**。
  * `AdminConfig.remote_writes_require_device`（`app.py:240`）全仓**零读取点**。
  * `AdminConfig.allow_remote_readonly`（`app.py:239`）只有 `login` 读
    `ctx.allow_remote_readonly`（`app.py:1280`），而 `ctx` 上那个字段来自
    `from_app`（`app.py:369`）——**`from_app` 从不读这个配置键**，所以恒为
    dataclass 默认值 `True`。

结论：写权限事实上是「device 全可写 / browser 全只读」，与远端无关。
这组测试钉住这个**真实**边界，并钉住「配置键必须真的被读进来」。

为什么这组测试重要：产品决策是「允许手机连管理面」。那意味着远端 browser
（手机浏览器打开 /admin）与远端 device（App 绑定后）会同时存在，写权限的
分界线必须是被测试钉死的，而不是被一个没人读的配置项暗示的。
"""

from __future__ import annotations

import pytest

from .conftest import bearer, client_for, login_browser, login_with_device, new_device

#: 一个确定不是 loopback 的地址（TEST-NET-1，RFC 5737）。
REMOTE_IP = "192.0.2.44"


class TestWriteAuthorityIsBySessionMode:
    """写权限只由会话模式决定：device 可写、browser 只读。"""

    @pytest.mark.asyncio
    async def test_remote_browser_session_is_read_only(self, app):
        remote = client_for(app, ip=REMOTE_IP)
        logged = await login_browser(remote, app.ctx)
        assert logged.status_code == 200, logged.text
        assert logged.json()["mode"] == "browser"

        response = await remote.patch(
            "/admin/api/skills/anything",
            json={"status": "enabled"},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert response.status_code == 403, response.text
        assert "READ_ONLY_SESSION" in response.text

    @pytest.mark.asyncio
    async def test_loopback_browser_session_is_also_read_only(self, app):
        """这条是关键：远端**不是**只读的原因。本机 browser 同样只读。"""
        local = client_for(app, ip="127.0.0.1")
        logged = await login_browser(local, app.ctx)
        assert logged.status_code == 200, logged.text

        response = await local.patch(
            "/admin/api/skills/anything",
            json={"status": "enabled"},
            headers={"Sec-Fetch-Site": "same-origin"},
        )
        assert response.status_code == 403, (
            "本机 browser 会话也必须只读 —— 写权限按会话模式分，不按来源 IP 分；"
            f"实际 {response.status_code} {response.text[:200]}"
        )

    @pytest.mark.asyncio
    async def test_remote_device_session_can_write(self, app):
        """设备绑定（Bearer）是远端写的正路。"""
        device, key = new_device(app.ctx, label="phone")
        remote = client_for(app, ip=REMOTE_IP)
        token = (await login_with_device(remote, app.ctx, device, key)).json()["access_token"]

        response = await remote.patch(
            "/admin/api/skills/anything",
            json={"status": "enabled"},
            headers={**bearer(token), "Sec-Fetch-Site": "same-origin"},
        )
        # 404/400 都可以（skill 不存在），**403 不行**：403 说明被会话模式挡住了。
        assert response.status_code != 403, f"设备会话必须能写：{response.text[:200]}"


class TestRemoteReadonlySwitch:
    """`allow_remote_readonly=False` ⇒ 远端密码登录被拒，本机不受影响。"""

    @pytest.mark.asyncio
    async def test_remote_login_refused_when_disabled(self, app):
        app.ctx.allow_remote_readonly = False

        remote = client_for(app, ip=REMOTE_IP)
        response = await login_browser(remote, app.ctx)

        assert response.status_code == 401, (
            f"allow_remote_readonly=False 时远端密码登录必须被拒；实际 "
            f"{response.status_code} {response.text[:200]}"
        )

    @pytest.mark.asyncio
    async def test_loopback_login_unaffected_when_disabled(self, app):
        app.ctx.allow_remote_readonly = False

        local = client_for(app, ip="127.0.0.1")
        response = await login_browser(local, app.ctx)

        assert response.status_code == 200, response.text


class TestPolicyConfigIsActuallyRead:
    """两个策略键必须真的被 `from_app` 读进来（现在都不读）。"""

    def test_from_app_reads_allow_remote_readonly(self, tmp_path):
        from vade.admin.app import AdminConfig

        parsed = AdminConfig.from_app(_FakeApp({
            "core.data_dir": str(tmp_path),
            "admin.allow_remote_readonly": False,
        }))
        assert parsed.allow_remote_readonly is False, (
            "admin.allow_remote_readonly=false 必须被 from_app 读进来；"
            "现在恒为 dataclass 默认值 True，配置形同虚设"
        )

    def test_from_app_reads_remote_writes_require_device(self, tmp_path):
        from vade.admin.app import AdminConfig

        parsed = AdminConfig.from_app(_FakeApp({
            "core.data_dir": str(tmp_path),
            "admin.remote_writes_require_device": False,
        }))
        assert parsed.remote_writes_require_device is False


class _FakeApp:
    """`from_app` 只用到 `app.config.get`。"""

    def __init__(self, values):
        self.config = _FakeCfg(values)


class _FakeCfg:
    def __init__(self, values):
        self._v = values

    def get(self, key, default=None):
        return self._v.get(key, default)
