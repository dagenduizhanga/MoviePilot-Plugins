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

URL = ""
ADMIN = requests.Session()
ADMIN.trust_env = False


@pytest.fixture(scope="module")
def mock_site():
    global URL
    spec = importlib.util.spec_from_file_location("mock_oyunfor_offline", MOCK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    server = module.start_background(0)
    URL = f"http://127.0.0.1:{server.server_port}"
    try:
        yield module
    finally:
        ADMIN.close()
        server.shutdown()
        server.server_close()


def admin(path, **params):
    response = ADMIN.get(f"{URL}/__admin/{path}", params=params, timeout=5)
    response.raise_for_status()
    return response


@pytest.fixture(params=["auto", "requests"])
def site(mock_site, request, monkeypatch):
    if request.param == "requests":
        monkeypatch.setitem(sys.modules, "curl_cffi", None)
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
        http.session.trust_env = False
        return http

    return flow.Session(URL, recorder, http_factory=transport, browser_factory=no_browser)


def request(**kwargs):
    base = dict(amount=250, quantity=1, pay_mode="balance", dry_run=False, max_total=5000.0)
    base.update(kwargs)
    return shop_mod.PurchaseRequest(**base)


def buy(cookie="VALID", setup=None, **kwargs):
    if setup:
        set_site(**setup)
    session = session_for(cookie)
    try:
        return flow.run_purchase(session, request(**kwargs), shop_mod.Interaction())
    finally:
        session.close()


def test_cookie_domain():
    assert api.cookie_domain("www.oyunfor.com") == ".oyunfor.com"
    assert api.cookie_domain("127.0.0.1") == "127.0.0.1"
    assert api.cookie_domain("localhost") == "localhost"


def test_balance_purchase_over_http(site):
    result = buy(setup={"cart": "100"})
    # 不启动浏览器，直接读取唯一新增订单的详情，历史订单的码不能混入。
    assert result.status == "success" and result.codes == ["X01001QZ1ABCDEFG"], result.message
    data = state()
    assert data["balance"] == 1500.0 - 262.5 and data["cart"] == []
    order = data["orders"]["1001"]
    pages = [item["path"] for item in data["log"] if item["method"] == "GET"]
    assert pages.count("/profil/aldiklarim") == 2
    assert pages.count("/hesabim/siparis/1001") == 1 and "/hesabim/siparis/1000" not in pages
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


@pytest.mark.parametrize("fault", ["disconnect", "307", "308", "malformed", "503"])
def test_http_response_lost_after_charge_never_replays_post(site, monkeypatch, fault):
    """真实 TCP。服务端已经扣过一次模拟余额，返回响应前突然断开，或只返回重定向/错误。"""
    original = site.Handler.send_json
    order = "/orders/siparisTamamla"

    def lose_reply(handler, data, status=200):
        if handler.path != order:
            return original(handler, data, status)
        if fault == "disconnect":
            handler.close_connection = True
        elif fault == "malformed":
            handler.send_html("not JSON")
        else:
            handler.send_html("unavailable", int(fault), {"Location": order})

    monkeypatch.setattr(site.Handler, "send_json", lose_reply)
    result = buy()
    data = state()
    posts = [e["path"] for e in data["log"] if e["method"] == "POST"]
    assert posts.count(order) == 1
    assert data["balance"] == 1500.0 - 262.5 and len(data["orders"]) == 2
    assert result.status == "success" and result.codes == ["X01001QZ1ABCDEFG"]


def test_drop_before_order_is_processed_stops_at_unknown(site, monkeypatch):
    order = "/orders/siparisTamamla"
    original = site.Handler.do_POST
    attempts = []

    def drop(handler):
        if handler.path != order:
            return original(handler)
        attempts.append(handler.form())
        handler.close_connection = True

    monkeypatch.setattr(site.Handler, "do_POST", drop)
    result = buy()
    assert len(attempts) == 1
    assert result.status == "unknown" and not result.codes
    assert state()["balance"] == 1500.0 and len(state()["orders"]) == 1


def test_real_disconnect_after_adding_cart_item_is_recovered_without_repost(site, monkeypatch):
    original = site.Handler.send_json

    def drop_after_add(handler, data, status=200):
        if handler.path == "/basket/addBasket":
            handler.close_connection = True
            return
        return original(handler, data, status)

    monkeypatch.setattr(site.Handler, "send_json", drop_after_add)
    result = buy()
    data = state()
    posts = [e["path"] for e in data["log"] if e["method"] == "POST"]
    assert posts == ["/basket/addBasket", "/orders/siparisTamamla"]
    assert data["orders"]["1001"]["qty"] == 1 and result.status == "success"
