"""
宿主集成测试：按 MoviePilot V2 真实启动流程（lifespan）拉起后端，经宿主 HTTP 接口
读取表单/详情页、保存配置触发「立即购买一次」、网页提交验证码、调用插件 API，
并检查远程命令与按钮回调是否注册到宿主。

需要单独一个进程运行：pytest tests/oyunforgiftcard/test_host_integration.py
"""
import io
import json
import os
import re
import time
import zipfile
from pathlib import Path

import pytest

from .conftest import (CARD, COOKIE, URL, Site, browser_env, codes_of, make_config, reset_plugin_data, set_secrets,
                       wait_idle, wait_message)

PID = "OyunforGiftCard"


@pytest.fixture(scope="module")
def host():
    from app.db.systemconfig_oper import SystemConfigOper
    from app.schemas.types import SystemConfigKey

    oper = SystemConfigOper()
    installed = oper.get(SystemConfigKey.UserInstalledPlugins) or []
    if PID not in installed:
        installed.append(PID)
        oper.set(SystemConfigKey.UserInstalledPlugins, installed)
    oper.set(f"plugin.{PID}", {})

    from fastapi.testclient import TestClient
    from app.factory import app
    from app.core.security import create_access_token
    from app.db.user_oper import UserOper

    mp = pytest.MonkeyPatch()
    browser_env(mp)
    from app.core.config import settings
    from app.helper.sites import SitesHelper
    if SitesHelper.__module__ == "app.testing.bootstrap":
        # V2 自带的离线测试替身默认等级为 0。模拟可加载公开插件的普通用户。
        mp.setattr(SitesHelper, "auth_level", 1)
    mp.setattr(settings, "PLUGIN_MARKET", "")
    mp.setattr(settings, "API_TOKEN", "test-api-token-0123456789")
    with TestClient(app) as client:
        user = UserOper().get_by_name(name="admin")
        assert user, "宿主应已创建超级管理员"
        token = create_access_token(userid=user.id, username=user.name, super_user=True, level=2)
        client.headers.update({"Authorization": f"Bearer {token}"})

        from app.core.plugin import PluginManager
        instance = PluginManager().running_plugins.get(PID)
        assert instance is not None, "宿主没有加载插件"
        type(instance)._base_url = URL
        type(instance)._pause_scale = 0
        reset_plugin_data(instance)
        instance.messages = []
        original = instance.post_message

        def collect(**kwargs):
            instance.messages.append(kwargs)

        instance.post_message = collect
        set_secrets(instance, cookie=COOKIE)
        Site.reset()
        yield client, instance
        instance.post_message = original
    mp.undo()


def test_host_loaded_plugin(host):
    client, instance = host
    resp = client.get("/api/v1/plugin/installed")
    assert resp.status_code == 200 and PID in resp.json()
    manifest = json.loads((Path(__file__).resolve().parents[2] / "package.v2.json").read_text(encoding="utf-8"))
    assert instance.plugin_version == manifest[PID]["version"]
    assert instance.get_state() is False


def test_form_endpoint(host):
    client, _ = host
    resp = client.get(f"/api/v1/plugin/form/{PID}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["render_mode"] == "vuetify"
    assert data["conf"][0]["component"] == "VForm"
    assert data["model"]["dry_run"] is True
    components = set()

    def walk(node):
        if isinstance(node, dict):
            components.add(node.get("component"))
            for child in node.get("content") or []:
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(data["conf"])
    assert components <= {"VForm", "VRow", "VCol", "VSwitch", "VTextField", "VTextarea", "VSelect",
                          "VCronField", "VAlert", "VBtn", "VExpansionPanels", "VExpansionPanel",
                          "VExpansionPanelText"}
    # 设置表里没有任何敏感字段
    for key in ("cookie", "username", "password", "card_number", "card_cvv", "card_expiry", "card_holder"):
        assert key not in data["model"]


def test_save_config_runs_dry_run_once(host):
    client, instance = host
    Site.reset()
    resp = client.put(f"/api/v1/plugin/{PID}", json=make_config(onlyonce=True, dry_run=True))
    assert resp.status_code == 200 and resp.json()["success"] is True
    stored = client.get(f"/api/v1/plugin/{PID}").json()
    assert stored["onlyonce"] is False and stored["enabled"] is True
    assert wait_idle(instance, 120)
    history = instance.get_data("history")
    assert history and history[-1]["code"] == "dry_run", history
    page = client.get(f"/api/v1/plugin/page/{PID}").json()["page"]
    assert "演练完成" in json.dumps(page, ensure_ascii=False)


def test_commands_registered(host):
    from app.command import Command

    commands = Command().get_commands()
    # 菜单里只显示 /oyunfor，其他命令不显示但照样注册、能用
    for name in ("/oyunfor", "/oyunfor_buy", "/oyunfor_code", "/oyunfor_paid", "/oyunfor_cancel", "/oyunfor_status"):
        assert name in commands, list(commands.keys())


def test_status_command_through_event_bus(host):
    client, instance = host
    from app.core.event import eventmanager
    from app.schemas.types import EventType

    assert client.put(f"/api/v1/plugin/{PID}", json=make_config()).json()["success"] is True
    start = len(instance.messages)
    eventmanager.send_event(EventType.PluginAction, {"action": "oyunforgiftcard_status", "channel": None,
                                                     "user": "7"})
    assert wait_message(instance, "【Oyunfor 账户】", timeout=90, start=start), instance.messages[start:]
    assert wait_idle(instance, 60)
    account = instance.get_data("account")
    assert account["logged_in"] is True and account["balance"] == 1500.0


def _secure_link(client):
    """从设置页拿到一次性的安全录入链接"""
    form = json.dumps(client.get(f"/api/v1/plugin/form/{PID}").json()["conf"], ensure_ascii=False)
    match = re.search(r"(/api/v1/plugin/OyunforGiftCard/secure\?t=[A-Za-z0-9_\-]+)", form)
    assert match, form[:500]
    return match.group(1)


def test_secure_entry_page(host):
    """敏感信息走安全录入页：匿名但必须带一次性令牌；校验卡号；不进设置表；一次性"""
    client, instance = host
    link = _secure_link(client)
    token = link.split("t=", 1)[1]
    anon = {"Authorization": "Bearer invalid"}
    page = client.get(link, headers=anon)
    assert page.status_code == 200 and "安全录入" in page.text
    assert page.headers["cache-control"].startswith("no-store") and page.headers["x-frame-options"] == "DENY"
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert client.get(f"/api/v1/plugin/{PID}/secure?t=wrong", headers=anon).status_code == 403
    # 卡号校验位不对：什么都不保存，链接还能用
    bad = client.post(f"/api/v1/plugin/{PID}/secure", data={"t": token, "card_number": "4242424242424241"},
                      headers=anon)
    assert bad.status_code == 400 and "校验位" in bad.text
    assert "card_number" not in (instance.get_data("vault_meta") or {})
    good = client.post(f"/api/v1/plugin/{PID}/secure", headers=anon, data={
        "t": token, "card_number": "4242 4242 4242 4242", "card_expiry": "12/30", "card_cvv": "123",
        "card_holder": "Test User", "username": "user@example.com", "password": "Pw-HostLeak-77aa"})
    assert good.status_code == 200 and "已加密保存" in good.text
    # 回显只有打码后的提示
    assert "4242 4242" not in good.text and "•••• 4242" in good.text and "Pw-HostLeak" not in good.text
    # 一次性：再用同一个令牌提交被拒绝
    again = client.post(f"/api/v1/plugin/{PID}/secure", data={"t": token, "card_cvv": "999"}, headers=anon)
    assert again.status_code == 403
    secrets_now = instance.read_secrets()
    assert secrets_now["card_number"] == "4242424242424242" and secrets_now["card_holder"] == "TEST USER"
    config = client.get(f"/api/v1/plugin/{PID}").json()
    assert not any(key in config for key in ("card_number", "card_cvv", "password", "cookie", "username"))
    # 整个配置目录（MoviePilot 数据库、日志、插件数据）里没有明文
    root = Path(os.environ["CONFIG_DIR"])
    needles = [b"4242424242424242", b"Pw-HostLeak-77aa", b"TEST USER", b"user@example.com"]
    hits = [(str(p), n) for p in root.rglob("*") if p.is_file() for n in needles if n in p.read_bytes()]
    assert not hits, hits


def test_card_purchase_with_secure_card(host):
    """用安全录入的卡完成一次 3DS（验证码经 HTTP 接口提交）"""
    from app.core.config import settings

    client, instance = host
    Site.reset()
    Site.set(balance="0")
    instance.del_data("known_fp")
    assert client.put(f"/api/v1/plugin/{PID}", json=make_config(pay_mode="card")).json()["success"]
    start = len(instance.messages)
    ok, message = instance.start_purchase()
    assert ok, message
    assert wait_message(instance, "付款验证", start=start), instance.messages[start:]
    resp = client.get(f"/api/v1/plugin/{PID}/code", params={"code": "123456", "apikey": settings.API_TOKEN})
    assert resp.status_code == 200 and resp.json()["success"] is True, resp.text
    assert wait_idle(instance, 90)
    record = instance.get_data("history")[-1]
    assert record["code"] == "success", record
    assert codes_of(instance, record) == ["X01001QZ1ABCDEFG"]


def test_card_purchase_with_code_from_api_and_button(host):
    client, instance = host
    Site.reset()
    Site.set(balance="0")
    from app.core.config import settings
    from app.core.event import eventmanager
    from app.schemas.types import EventType

    assert client.put(f"/api/v1/plugin/{PID}", json=make_config(pay_mode="card")).json()["success"]
    set_secrets(instance, **CARD)
    # 模拟站点重置后订单号会重复，清掉插件记住的旧兑换码指纹
    instance.del_data("known_fp")
    start = len(instance.messages)
    ok, message = instance.start_purchase()
    assert ok, message
    assert wait_message(instance, "付款验证", start=start)
    resp = client.get(f"/api/v1/plugin/{PID}/code", params={"code": "123456", "apikey": settings.API_TOKEN})
    assert resp.status_code == 200 and resp.json()["success"] is True, resp.text
    assert wait_idle(instance, 90)
    assert instance.get_data("history")[-1]["code"] == "success"

    # 按钮回调经由宿主事件总线送达
    Site.reset()
    Site.set(acs_mode="app", balance="0")
    start = len(instance.messages)
    ok, _ = instance.start_purchase()
    assert ok
    assert wait_message(instance, "付款验证", start=start)
    eventmanager.send_event(EventType.MessageAction, {"plugin_id": PID, "text": "cancel", "userid": "7",
                                                      "channel": None})
    assert wait_idle(instance, 60)
    assert instance.get_data("history")[-1]["code"] == "cancelled"


def test_binance_qr_endpoint_is_anonymous_with_token(host):
    """MoviePilot 取二维码图片时不带登录信息：接口要匿名可用，但必须带对一次性令牌"""
    client, instance = host
    Site.reset()
    Site.set(balance="0")
    assert client.put(f"/api/v1/plugin/{PID}", json=make_config(pay_mode="binance")).json()["success"]
    instance.del_data("known_fp")
    start = len(instance.messages)
    ok, message = instance.start_purchase()
    assert ok, message
    prompt = wait_message(instance, "请用币安付款", start=start)
    assert prompt, instance.messages[start:]
    token = instance._job.qr_token
    path = f"/api/v1/plugin/{PID}/qr"
    resp = client.get(path, params={"token": token}, headers={"Authorization": "Bearer invalid"})
    assert resp.status_code == 200 and resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert client.get(path, params={"token": "x" * 32}).status_code == 404
    Site.binance_pay(1001)
    assert wait_idle(instance, 90)
    assert instance.get_data("history")[-1]["code"] == "success"
    assert client.get(path, params={"token": token}).status_code == 404


def test_debug_zip_endpoint(host):
    client, instance = host
    from app.core.config import settings

    resp = client.get(f"/api/v1/plugin/{PID}/debug", params={"apikey": settings.API_TOKEN})
    assert resp.status_code == 200, resp.text
    archive = zipfile.ZipFile(io.BytesIO(resp.content))
    names = archive.namelist()
    assert any(name.endswith("steps.log") for name in names)
    assert any(name.endswith(".jpg") for name in names)
    resp = client.get(f"/api/v1/plugin/{PID}/debug")
    assert resp.status_code in (401, 403)


def test_disable_keeps_no_service(host):
    client, instance = host
    resp = client.put(f"/api/v1/plugin/{PID}", json=make_config(enabled=False, cron="0 9 1 * *"))
    assert resp.json()["success"] is True
    assert instance.get_state() is False and instance.get_service() == []
    resp = client.put(f"/api/v1/plugin/{PID}", json=make_config(enabled=True, cron="0 9 1 * *"))
    assert instance.get_service()[0]["id"] == PID
    from app.scheduler import Scheduler
    time.sleep(1)
    assert [job for job in Scheduler().list() if "Oyunfor" in (job.name or "")]
