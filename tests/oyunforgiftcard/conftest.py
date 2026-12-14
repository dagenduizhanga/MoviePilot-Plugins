"""
Oyunfor 插件测试装配：插件复制到真实的 MoviePilot V2 宿主里加载，站点指向本地模拟服务器。
（宿主环境、CONFIG_DIR、数据库初始化由上级 tests/conftest.py 负责）
"""
import os
import shutil
import sys
import time
from pathlib import Path

import pytest
import requests

# 测试用的加密口令（真实环境由 docker 环境变量提供）
TEST_SECRET = "unit-test-secret-9f3K-7Qp2-Lm8x"
os.environ["OYUNFOR_SECRET"] = TEST_SECRET

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
HOST = Path(os.environ.get("MP_HOST_DIR", "")).resolve()
PLUGIN_SRC = REPO / "plugins.v2" / "oyunforgiftcard"
PLUGIN_DST = HOST / "app" / "plugins" / "oyunforgiftcard"

if PLUGIN_DST.exists():
    shutil.rmtree(PLUGIN_DST)
shutil.copytree(PLUGIN_SRC, PLUGIN_DST, ignore=shutil.ignore_patterns("__pycache__"))
sys.path.insert(0, str(HERE))

import mock_oyunfor  # noqa: E402

if (HOST / "app" / "testing" / "bootstrap.py").exists():
    from app.testing.bootstrap import ensure_sites_stub
    ensure_sites_stub()

PORT = 18766
URL = f"http://127.0.0.1:{PORT}"
CARD = {"card_number": "4242424242424242", "card_holder": "TEST USER", "card_expiry": "12/30", "card_cvv": "123"}
COOKIE = "oyf_session=VALID"


@pytest.fixture(scope="session", autouse=True)
def oyun_server():
    srv = mock_oyunfor.start_background(PORT)
    yield srv
    Site.client.close()
    srv.shutdown()
    srv.server_close()


class Site:
    url = URL
    client = requests.Session()
    client.trust_env = False

    @staticmethod
    def set(**kwargs):
        Site.client.get(f"{URL}/__admin/set", params=kwargs, timeout=5).raise_for_status()

    @staticmethod
    def state():
        return Site.client.get(f"{URL}/__admin/state", timeout=5).json()

    @staticmethod
    def reset():
        Site.client.get(f"{URL}/__admin/reset", timeout=5).raise_for_status()

    @staticmethod
    def binance_pay(order):
        Site.client.get(f"{URL}/__admin/binance_pay", params={"order": order}, timeout=5).raise_for_status()

    @staticmethod
    def approve(order):
        Site.client.get(f"{URL}/__admin/approve", params={"order": order}, timeout=5).raise_for_status()

    @classmethod
    def posts(cls, path):
        return [item for item in cls.state()["log"] if item["method"] == "POST" and item["path"] == path]


def make_config(**overrides):
    config = {
        "enabled": True, "notify": True, "onlyonce": False, "dry_run": False,
        "amount": "250", "product_url": "", "quantity": 1,
        "pay_mode": "balance", "pay_timeout": 15,
        "max_total": 2000, "daily_limit": 0, "verify_timeout": 120,
        "cron": "", "use_proxy": False, "proxy_url": "", "nav_timeout": 30,
        "headless": True, "clear_cart": True, "show_code": True, "keep_runs": 100,
        "selectors": "", "history_days": 180,
    }
    config.update(overrides)
    return config


def set_secrets(instance, **values):
    """模拟在安全录入页保存（None = 删除）"""
    instance.store_secrets(values)


def codes_of(instance, record):
    """历史记录里的兑换码是加密的：解密后返回"""
    if not record.get("codes_enc"):
        return []
    return instance._vault.decrypt(record["codes_enc"], purpose="codes")


def browser_env(monkeypatch):
    """测试默认用 Playwright + 本机 Chromium（CloakBrowser 需要联网下载内核）"""
    monkeypatch.setitem(sys.modules, "cloakbrowser", None)
    if os.environ.get("TEST_CHROMIUM"):
        monkeypatch.setenv("OYUNFOR_BROWSER_EXECUTABLE", os.environ["TEST_CHROMIUM"])


def reset_plugin_data(instance):
    for key in ("history", "known_codes", "known_fp", "account", "last_screenshot", "state_hash", "vault",
                "vault_meta", "catalog"):
        instance.del_data(key)
    data_path = instance.get_data_path()
    for name in ("storage_state.json", "session.enc"):
        (data_path / name).unlink(missing_ok=True)
    shutil.rmtree(data_path / "runs", ignore_errors=True)


@pytest.fixture()
def site():
    Site.reset()
    return Site


@pytest.fixture()
def oyun(site, monkeypatch):
    """全新的插件实例：清空数据、站点指向模拟服务器、通知改为收集"""
    from app.plugins.oyunforgiftcard import OyunforGiftCard

    browser_env(monkeypatch)
    instance = OyunforGiftCard()
    reset_plugin_data(instance)
    instance._base_url = URL
    instance._pause_scale = 0
    instance.messages = []

    def fake_post_message(**kwargs):
        instance.messages.append(kwargs)

    monkeypatch.setattr(instance, "post_message", fake_post_message)
    instance.init_plugin(make_config())
    set_secrets(instance, cookie=COOKIE)
    yield instance
    instance.stop_warmup()
    if instance._job:
        instance.cancel_job()
    assert wait_idle(instance, 60), "测试结束时，任务未正常退出"


def wait_idle(instance, timeout=120):
    """等任务结束（包括快速下单预热的浏览器关掉）"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if instance._job is None and getattr(instance, "_warm", None) is None:
            return True
        time.sleep(0.3)
    return False


def wait_message(instance, keyword, timeout=90, start=0, grace=8):
    began = time.time()
    deadline = began + timeout
    while time.time() < deadline:
        for message in instance.messages[start:]:
            if keyword in (message.get("title") or "") or keyword in (message.get("text") or ""):
                return message
        # 任务可能还没开始（事件异步分发），给一点宽限时间再判断任务是否已结束
        if instance._job is None and time.time() - began > grace:
            for message in instance.messages[start:]:
                if keyword in (message.get("title") or "") or keyword in (message.get("text") or ""):
                    return message
            return None
        time.sleep(0.3)
    return None


def run(instance, timeout=150, **kwargs):
    ok, message = instance.start_purchase(**kwargs)
    assert ok, message
    assert wait_idle(instance, timeout), "任务没有结束"
    return instance.get_data("history")[-1]
