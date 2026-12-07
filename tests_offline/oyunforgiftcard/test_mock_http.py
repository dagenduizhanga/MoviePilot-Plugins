"""
真实的 HttpTransport（requests / curl_cffi）走真实 HTTP，对着 tests/oyunforgiftcard/mock_oyunfor.py 的本地模拟站点：
验证 Cookie、跳转、csrf 轮换、购物车页解析在真正的 HTTP 上都对得上。
"""
import importlib.util
import sys
from pathlib import Path

import pytest
import requests

HERE = Path(__file__).resolve().parent
MOCK = HERE.parents[1] / "tests" / "oyunforgiftcard" / "mock_oyunfor.py"
api = sys.modules["oyunforgiftcard_offline.api"]
flow = sys.modules["oyunforgiftcard_offline.flow"]
shop_mod = sys.modules["oyunforgiftcard_offline.shop"]

PORT = 18799
URL = f"http://127.0.0.1:{PORT}"


@pytest.fixture(scope="module")
def mock_site():
    spec = importlib.util.spec_from_file_location("mock_oyunfor_offline", MOCK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = module.start_background(PORT)
    yield module
    server.shutdown()


def admin(path, **params):
    """模拟站点的管理接口（Windows 本机回环偶尔重置连接：重试）"""
    for attempt in range(3):
        try:
            return requests.get(f"{URL}/__admin/{path}", params=params, timeout=5,
                                headers={"Connection": "close"})
        except requests.ConnectionError:
            if attempt == 2:
                raise


@pytest.fixture()
def site(mock_site):
    admin("reset")
    return mock_site


def state():
    return admin("state").json()


def set_site(**kwargs):
    admin("set", **kwargs)


def session_for(cookie="VALID"):
    recorder = shop_mod.StepRecorder(None, lambda text: None)
    cookies = [{"name": "oyf_session", "value": cookie, "domain": api.cookie_domain("127.0.0.1"), "path": "/"}]

    def no_browser(_cookies):
        raise shop_mod.FlowError("error", "测试里没有浏览器")

    def transport():
        http = api.HttpTransport(URL, cookies)
        http.session.headers["Connection"] = "close"
        # Windows 本机回环上 http.server 偶尔会被重置连接（和插件无关）：测试里除了下单都重试一次
        original = http.request

        def request(method, path, data=None):
            try:
                return original(method, path, data)
            except api.TransportError:
                if "siparisTamamla" in path:
                    raise
                return original(method, path, data)

        http.request = request
        return http

    return flow.Session(URL, recorder, http_factory=transport, browser_factory=no_browser)


def request(**kwargs):
    base = dict(amount=250, quantity=1, pay_mode="balance", dry_run=False, max_total=5000.0)
    base.update(kwargs)
    return shop_mod.PurchaseRequest(**base)


RESET_MARKERS = ("10054", "Connection broken", "Connection aborted", "ConnectionReset")


def buy(cookie="VALID", setup=None, **kwargs):
    """
    跑一次购买。Windows 本机回环上 http.server 偶尔会重置连接（和插件无关；插件会把它当成「网络不确定」
    老实报告）：碰到就重置模拟站点重跑，最多 3 次。
    """
    for attempt in range(3):
        admin("reset")
        if setup:
            set_site(**setup)
        result = flow.run_purchase(session_for(cookie), request(**kwargs), shop_mod.Interaction())
        text = result.message + " ".join(result.steps)
        if not any(marker in text for marker in RESET_MARKERS) or attempt == 2:
            return result


def test_cookie_domain():
    assert api.cookie_domain("www.oyunfor.com") == ".oyunfor.com"
    assert api.cookie_domain("127.0.0.1") == "127.0.0.1"
    assert api.cookie_domain("localhost") == "localhost"


def test_balance_purchase_over_http(site):
    result = buy(setup={"cart": "100"})
    # 模拟站点的已购商品页上新码藏在详情页里（要浏览器点「显示」），这里没有浏览器：已下单、没取到码
    assert result.status == "paid_no_code", result.message
    data = state()
    assert data["balance"] == 1500.0 - 262.5 and data["cart"] == []
    order = data["orders"]["1001"]
    assert order["product"] == "250" and order["method"] == "bakiye"
    posts = [item for item in data["log"] if item["method"] == "POST"]
    paths = [item["path"] for item in posts]
    assert paths.count("/orders/siparisTamamla") == 1 and "/basket/removeBasketProduct" in paths


def test_dry_run_over_http(site):
    result = buy(dry_run=True)
    assert result.status == "dry_run" and result.total == 262.5
    assert not [item for item in state()["log"] if item["path"] == "/orders/siparisTamamla"]


def test_expired_cookie_over_http(site):
    result = buy(cookie="EXPIRED")
    assert result.status == "login_required"


def test_site_refusal_message_over_http(site):
    result = buy(setup={"order_reply": '{"status": 0, "msg": "G\\u00fcnl\\u00fck al\\u0131m limitinize ula\\u015ft\\u0131n\\u0131z"}'})
    assert result.status == "failed" and "Günlük alım limitinize" in result.message and not result.paid


def test_quantity_and_insufficient_balance_over_http(site):
    result = buy(setup={"balance": "300"}, quantity=2)
    assert result.status == "insufficient" and result.total == 525.0
    assert state()["cart"][0]["qty"] == 2
