"""
第二轮检查补的测试：清空购物车要核对、预热后又被加进来的商品、网络中断不误报失败、银行卡并行启动浏览器。
"""
import sys

from fake_site import FakeSite, FakeTransport
from test_purchase import buy, make_session

api = sys.modules["oyunforgiftcard_offline.api"]
browser = sys.modules["oyunforgiftcard_offline.browser"]
flow = sys.modules["oyunforgiftcard_offline.flow"]


def test_user_case_warmed_up_then_leftover_100_is_removed():
    """截图：开着「下单前清空购物车」，预热时清过，买 250 时购物车里却还有 100 TL —— 现在会移出它再买"""
    site = FakeSite(balance=5000)
    session, _ = make_session(site)
    prepared = flow.prepare(session)
    assert prepared and prepared["cleared"]
    # 预热之后、点「购买」之前，购物车里又有了 100 TL（网站上加的 / 上次没删掉）
    site.cart.append({"id": "10159", "type": "1", "qty": 1, "price": 100.0})
    result, _, _ = buy(site, amount=250, session=session, prepared=prepared)
    assert result.status == "success", result.message
    assert site.orders[0]["total"] == 250.0 and [i["id"] for i in site.orders[0]["items"]] == ["10160"]
    assert site.posts("/basket/removeBasketProduct")[-1]["productID"] == "10159-1"


def test_clear_is_verified_and_retried():
    site = FakeSite(balance=5000)
    site.cart = [{"id": "10159", "type": "1", "qty": 1, "price": 100.0}]
    site.remove_fail = 1          # 第一次删除网站说没删掉
    result, _, _ = buy(site, amount=250)
    assert result.status == "success", result.message
    assert site.orders[0]["total"] == 250.0
    assert len(site.posts("/basket/removeBasketProduct")) == 2


def test_clear_failing_stops_with_site_reply():
    site = FakeSite(balance=5000)
    site.cart = [{"id": "10159", "type": "1", "qty": 1, "price": 100.0}]
    site.remove_fail = 99
    result, _, _ = buy(site, amount=250)
    assert result.status == "failed" and not result.paid
    assert "清空购物车失败" in result.message and "silinemedi" in result.message
    assert not site.posts("/orders/siparisTamamla") and not site.posts("/basket/addBasket")


def test_warm_up_clear_failure_is_not_reported_as_cleared():
    site = FakeSite(balance=5000)
    site.cart = [{"id": "10159", "type": "1", "qty": 1, "price": 100.0}]
    site.remove_fail = 99
    session, _ = make_session(site)
    prepared = flow.prepare(session)
    assert prepared and prepared["cleared"] is False


def test_order_response_lost_but_order_placed_is_success():
    site = FakeSite(balance=1000)
    site.order_drop = True
    result, _, _ = buy(site, amount=250)
    assert result.status == "success" and result.codes == site.orders[0]["codes"]


def test_order_request_lost_is_unknown_not_failed():
    """没收到回应、商品还在购物车里：多半没下单，但不能说成「失败」让人马上重买"""
    site = FakeSite(balance=1000)
    site.order_lost = True
    result, _, _ = buy(site, amount=250)
    assert result.status == "unknown" and result.paid
    assert "确认" in result.message and not site.orders


def test_card_launches_browser_while_cart_is_prepared_and_opens_topup_directly():
    site = FakeSite(balance=1650)
    result, session, state = buy(site, amount=1750, pay_mode="card")
    assert result.status == "success", result.message
    assert any("一边启动浏览器" in step for step in result.steps)
    shop = state["shop"]
    # 差额算得出来：直接打开补差额页，不在浏览器里先开购物车
    assert shop.topup_direct is True and "/sepetim" not in shop.visited
    assert result.charge == 100.0 and site.paid_topups == [100.0]


def test_card_parallel_with_cloudflare_on_direct_redoes_in_browser():
    site = FakeSite(balance=1650)
    site.challenge_add_http = True    # 后台线程直连加入购物车时被拦：回到前台在浏览器里重做
    result, _, state = buy(site, amount=1750, pay_mode="card")
    assert result.status == "success", result.message
    assert any("一边启动浏览器" in step for step in result.steps)
    assert state["browser_launches"] == 1
    assert len(site.orders) == 1 and site.orders[0]["total"] == 1750.0


def test_card_mode_enough_balance_does_not_launch_browser_in_parallel():
    site = FakeSite(balance=5000)
    result, _, state = buy(site, amount=250, pay_mode="card")
    assert result.status == "success" and state["browser_launches"] == 0


def test_cookie_domains_and_cleanup_cure_zombie_inbasket():
    assert api.cookie_domain_for("cf_clearance", "www.oyunfor.com") == ".oyunfor.com"
    assert api.cookie_domain_for("__cf_bm", "www.oyunfor.com") == ".oyunfor.com"
    assert api.cookie_domain_for("InBasket", "www.oyunfor.com") == "www.oyunfor.com"
    assert api.cookie_domain_for("PHPSESSID", "www.oyunfor.com") == "www.oyunfor.com"
    assert api.cookie_domain_for("auth_token", "www.oyunfor.com") == "www.oyunfor.com"

    dirty = [
        {"name": "InBasket", "value": "stale_100tl", "domain": ".oyunfor.com", "path": "/"},
        {"name": "PHPSESSID", "value": "old_sid", "domain": ".oyunfor.com", "path": "/"},
        {"name": "PHPSESSID", "value": "new_sid", "domain": "www.oyunfor.com", "path": "/"},
        {"name": "cf_clearance", "value": "cf_ok", "domain": ".oyunfor.com", "path": "/"},
        {"name": "remember", "value": "keep_me", "domain": ".oyunfor.com", "path": "/"},
        {"name": "paytr_sid", "value": "card_ok", "domain": ".paytr.com", "path": "/"},
    ]
    cleaned = api.clean_cookies(dirty, "www.oyunfor.com")
    by_name = [(c["name"], c["domain"], c["value"]) for c in cleaned]
    assert ("InBasket", ".oyunfor.com", "stale_100tl") not in by_name
    assert ("PHPSESSID", "www.oyunfor.com", "new_sid") in by_name
    assert ("PHPSESSID", ".oyunfor.com", "old_sid") not in by_name
    assert ("cf_clearance", ".oyunfor.com", "cf_ok") in by_name
    assert ("remember", ".oyunfor.com", "keep_me") in by_name
    assert ("paytr_sid", ".paytr.com", "card_ok") in by_name

    # 只有旧版主域 PHPSESSID 时迁到主机域，不丢登录态
    migrated = api.clean_cookies([{"name": "PHPSESSID", "value": "only_sid", "domain": ".oyunfor.com", "path": "/"}],
                                 "www.oyunfor.com")
    assert migrated == [{"name": "PHPSESSID", "value": "only_sid", "domain": "www.oyunfor.com", "path": "/"}]


def test_http_transport_drop_cookie_and_export_state_never_resurrects_inbasket():
    http = api.HttpTransport("https://www.oyunfor.com", [
        {"name": "PHPSESSID", "value": "sid1", "domain": "www.oyunfor.com", "path": "/"},
        {"name": "InBasket", "value": "zombie", "domain": ".oyunfor.com", "path": "/"},
        {"name": "InBasket", "value": "live", "domain": "www.oyunfor.com", "path": "/"},
    ])
    # 主域 zombie 在初始化时就被清掉了
    names_doms = [(c["name"], c["domain"]) for c in http.export_cookies()]
    assert ("InBasket", ".oyunfor.com") not in names_doms
    assert ("InBasket", "www.oyunfor.com") in names_doms
    assert http.drop_cookie("InBasket") is True
    assert not any(c["name"] == "InBasket" for c in http.export_cookies())
    assert any(c["name"] == "PHPSESSID" for c in http.export_cookies())

    # export_state 不能把 previous 里已经删掉的 InBasket 带回 session 文件
    site = FakeSite(balance=1000)
    session, _ = make_session(site, direct=True)
    session.connect()
    exported = session.export_state({
        "cookies": [
            {"name": "InBasket", "value": "old_100", "domain": "www.oyunfor.com", "path": "/"},
            {"name": "InBasket", "value": "old_dot", "domain": ".oyunfor.com", "path": "/"},
            {"name": "paytr_sid", "value": "p1", "domain": ".paytr.com", "path": "/"},
        ],
        "origins": [],
    })
    names = {c["name"] for c in exported["cookies"]}
    assert "InBasket" not in names and {"PHPSESSID", "paytr_sid"} <= names


def test_js_fetch_disables_http_cache():
    assert "cache: 'no-store'" in api.JS_FETCH


def test_browser_request_filter_blocks_hanging_scripts_but_keeps_core_and_payment():
    blocked = [
        "https://cdn.polyfill.io/v2/polyfill.min.js?features=IntersectionObserver",
        "https://translate.google.com/translate_a/element.js?cb=googleTranslateElementInit",
        "https://unpkg.com/magic-snowflakes/dist/snowflakes.min.js",
        "https://www.googletagmanager.com/gtag/js?id=G-7W445Z4TGB",
        "https://www.oyunfor.com/Public/standart/web/dist/js/3rd/criteo/ld.js",
        "https://c.amazon-adsystem.com/aax2/apstag.js",
        "https://static.hotjar.com/c/hotjar-123.js",
        "https://mc.yandex.ru/metrika/tag.js",
        "https://connect.facebook.net/en_US/fbevents.js",
        "https://www.facebook.com/tr?id=123&ev=PageView",
    ]
    allowed = [
        "https://www.oyunfor.com/sepetim",
        "https://www.oyunfor.com/profil/odemeyap/250/00",
        "https://www.oyunfor.com/Public/standart/web/dist/js/custom.js?v=96",
        "https://challenges.cloudflare.com/turnstile/v0/api.js",
        "https://www.paytr.com/odeme/guvenli/token123",
        "https://pay.binance.com/en/checkout/abc",
        "https://cdnjs.cloudflare.com/ajax/libs/intl-tel-input/9.0.6/css/intlTelInput.css",
        "https://www.google.com/recaptcha/api.js",
        "https://acs.garantibbva.com.tr/3ds/challenge",
        "http://127.0.0.1:18799/sepetim",
    ]
    for url in blocked:
        assert browser.should_block_request(url), f"should block: {url}"
    for url in allowed:
        assert not browser.should_block_request(url), f"must allow: {url}"


def test_browser_add_and_clear_cookie_domains():
    class ModernCtx:
        def __init__(self):
            self.stored = []
            self.cleared = []

        def add_cookies(self, items):
            self.stored.extend(items)

        def cookies(self):
            return list(self.stored)

        def clear_cookies(self, name=None):
            self.cleared.append(name)
            self.stored = [c for c in self.stored if c["name"] != name]

    ctx = ModernCtx()
    browser.add_cookies(ctx, {"cf_clearance": "cf1", "PHPSESSID": "p1", "InBasket": "b1"}, "https://www.oyunfor.com")
    domains = {c["name"]: c["domain"] for c in ctx.stored}
    assert domains == {"cf_clearance": ".oyunfor.com", "PHPSESSID": "www.oyunfor.com", "InBasket": "www.oyunfor.com"}
    assert browser.clear_browser_cookie(ctx, "InBasket", "https://www.oyunfor.com") is True
    assert ctx.cleared == ["InBasket"] and {c["name"] for c in ctx.stored} == {"cf_clearance", "PHPSESSID"}

    # 老版本 Playwright：clear_cookies 不收 name 参数，绝不能误调无参 clear_cookies()
    class LegacyCtx:
        def __init__(self):
            self.stored = [{"name": "InBasket", "value": "b1", "domain": ".oyunfor.com", "path": "/"},
                           {"name": "PHPSESSID", "value": "p1", "domain": "www.oyunfor.com", "path": "/"}]
            self.expired = []

        def cookies(self):
            return list(self.stored)

        def clear_cookies(self):
            raise AssertionError("不得调用无参 clear_cookies()")

        def add_cookies(self, items):
            self.expired.extend(items)

    legacy = LegacyCtx()
    assert browser.clear_browser_cookie(legacy, "InBasket", "https://www.oyunfor.com") is True
    assert {(c["name"], c["domain"], c["expires"]) for c in legacy.expired} == {
        ("InBasket", "www.oyunfor.com", 1),
        ("InBasket", ".oyunfor.com", 1),
    }


def test_prepare_open_browser_keeps_direct_http_and_skips_cart_navigation():
    """银行卡模式预热只提前拉起浏览器进程，不切走直连也不强行在浏览器里打开 /sepetim"""
    site = FakeSite(balance=0)
    session, state = make_session(site, direct=True)
    prepared = flow.prepare(session, clear_cart=True, open_browser=True)
    assert prepared is not None
    assert state["browser_launches"] == 1
    assert session.in_browser is False
    assert state["shop"].visited == []


def test_clear_drops_lingering_inbasket_cookie_when_item_survives():
    site = FakeSite(balance=5000)
    site.cart = [{"id": "10159", "type": "1", "qty": 1, "price": 100.0}]

    class StickyCookieTransport(FakeTransport):
        def __init__(self):
            super().__init__(site, "http")
            self.dropped = []

        def request(self, method, path, data=None):
            # 模拟主域残留 InBasket：removeBasketProduct 返回成功，但服务器视角里旧商品还在，直到本地清掉 InBasket
            if method == "POST" and path.rstrip("/").endswith("removeBasketProduct"):
                return api.Reply(200, "https://www.oyunfor.com/basket/removeBasketProduct",
                                 '{"status":1,"msg":"Ürün Sepetten Silindi"}')
            return super().request(method, path, data)

        def drop_cookie(self, name):
            self.dropped.append(name)
            site.cart.clear()
            return True

    transport = StickyCookieTransport()
    client = api.OyunforApi(transport, log=lambda _: None, retry_scale=0)
    client.clear()
    assert transport.dropped == ["InBasket"] and site.cart == []
