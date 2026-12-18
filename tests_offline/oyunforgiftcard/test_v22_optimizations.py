"""v2.2.0 安全性、稳定性、速度与体验优化的离线回归测试。"""
import concurrent.futures
import sys
from types import SimpleNamespace

import pytest

from fake_site import BASE, FakeSite, FakeTransport, Reply
from test_purchase import buy, make_session

api = sys.modules["oyunforgiftcard_offline.api"]
browser = sys.modules["oyunforgiftcard_offline.browser"]
flow = sys.modules["oyunforgiftcard_offline.flow"]
shop_mod = sys.modules["oyunforgiftcard_offline.shop"]


# ------------------------------------------------------------------ 1. 安全：on_site / goto / 凭据脱敏 / 选卡后清零
def test_on_site_two_label_host_and_exact_ip_localhost():
    shop = shop_mod.OyunforShop(object(), SimpleNamespace(url="https://oyunfor.com/sepetim"),
                                base_url="https://oyunfor.com", log=lambda _: None)
    assert shop.on_site("https://oyunfor.com/sepetim") is True
    assert shop.on_site("https://www.oyunfor.com/profil/aldiklarim") is True
    assert shop.on_site("https://www.oyunfor.com:443/profil/aldiklarim") is True
    assert shop.on_site("http://www.oyunfor.com/sepetim") is False
    assert shop.on_site("https://www.oyunfor.com:8443/sepetim") is False
    assert shop.on_site("https://www.oyunfor.com:99999/sepetim") is False
    assert shop.on_site("https://www.oyunfor.com:abc/sepetim") is False
    assert shop.on_site("https://evil.com/oyunfor.com") is False
    assert shop.on_site("https://fakeoyunfor.com/") is False
    assert shop.on_site("https://oyunfor.com.evil.com/") is False
    assert shop.on_site("") is False
    assert shop.on_site("javascript:alert(1)") is False

    www_shop = shop_mod.OyunforShop(object(), SimpleNamespace(url="https://www.oyunfor.com/sepetim"),
                                    base_url="https://www.oyunfor.com", log=lambda _: None)
    assert www_shop.on_site("http://www.oyunfor.com/giris") is False
    assert www_shop.on_site("https://www.oyunfor.com:8443/giris") is False
    assert www_shop.on_site("https://www.oyunfor.com/giris") is True

    ip_shop = shop_mod.OyunforShop(object(), SimpleNamespace(url="http://127.0.0.1:8080/sepetim"),
                                   base_url="http://127.0.0.1:8080", log=lambda _: None)
    assert ip_shop.on_site("http://127.0.0.1:8080/sepetim") is True
    assert ip_shop.on_site("http://127.0.0.2:8080/sepetim") is False

    local_shop = shop_mod.OyunforShop(object(), SimpleNamespace(url="http://localhost:8080/sepetim"),
                                      base_url="http://localhost:8080", log=lambda _: None)
    assert local_shop.on_site("http://localhost:8080/sepetim") is True
    assert local_shop.on_site("http://evil.localhost:8080/sepetim") is False


def test_goto_rejects_external_and_stale_page_on_error():
    visited = []

    class Page:
        def __init__(self):
            self.url = BASE + "/sepetim"

        def goto(self, target, **kwargs):
            visited.append(target)
            if "fail-stale" in target:
                raise TimeoutError("navigation timeout")
            if "fail-moved" in target:
                self.url = target
                raise TimeoutError("domcontentloaded timeout")
            self.url = target

        def title(self):
            return "Sepetim"

        def evaluate(self, script, *args):
            return ""

        def wait_for_load_state(self, *args, **kwargs):
            pass

    page = Page()
    shop = shop_mod.OyunforShop(object(), page, base_url=BASE, log=lambda _: None, pause_scale=0)

    # 拒绝外部域名、javascript:、含凭据 URL、反斜杠
    for bad in ("https://evil.com/steal", "javascript:alert(1)", "https://user:pass@www.oyunfor.com/sepetim",
                "/sepetim\\evil"):
        with pytest.raises(shop_mod.FlowError):
            shop.goto(bad, "测试")
    assert not visited

    # allow_external=True 时允许外链
    shop.goto("https://pay.binance.com/checkout/1", "外部支付", wait_load=False, allow_external=True)
    assert visited[-1] == "https://pay.binance.com/checkout/1"

    # page.goto 异常但 URL 仍停留在旧页面（/sepetim），必须抛错而不是继续在旧页面操作
    page.url = BASE + "/sepetim"
    with pytest.raises(shop_mod.FlowError) as exc_info:
        shop.goto("/profil/fail-stale", "新页面", wait_load=False)
    assert exc_info.value.status == "site_error"

    # page.goto 异常但 URL 已经到达目标路径，允许继续
    shop.goto("/profil/fail-moved", "新页面", wait_load=False)
    assert page.url == BASE + "/profil/fail-moved"


def test_redact_credentials_and_sanitize_page_and_browser(monkeypatch):
    assert api.redact_credentials("http://user:pass@proxy:8080") == "http://***@proxy:8080"
    assert browser.redact_credentials("socks5://u:p@1.2.3.4:1080/err") == "socks5://***@1.2.3.4:1080/err"
    # 正常 URL 路径中的 @ 不应被误伤
    assert api.redact_credentials("https://example.com/@handle") == "https://example.com/@handle"

    raw_html = (
        '<input value=unquoted_secret name="a">'
        '<textarea name="note">my private textarea token</textarea>'
        '<p>proxy http://alice:s3cr3t@10.0.0.1:8080</p>'
        '<p>custom: MYKEY-99887766</p>'
    )
    cleaned = api.sanitize_page(raw_html, custom_regex=r"MYKEY-\d{8}")
    assert "unquoted_secret" not in cleaned
    assert "my private textarea token" not in cleaned
    assert "alice" not in cleaned and "s3cr3t" not in cleaned
    assert "MYKEY-99887766" not in cleaned and "[code]" in cleaned
    assert "http://***@10.0.0.1:8080" in cleaned

    cleaned_shop = shop_mod.sanitize_html(raw_html, custom_regex=r"MYKEY-\d{8}")
    assert "unquoted_secret" not in cleaned_shop
    assert "my private textarea token" not in cleaned_shop
    assert "s3cr3t" not in cleaned_shop

    # browser.launch_browser 和 browser.add_cookies 异常日志脱敏
    logs = []

    class BadCtx:
        def add_cookies(self, items):
            raise RuntimeError("connect http://u1:p1@proxy.local:8888 failed")

    browser.add_cookies(BadCtx(), {"PHPSESSID": "abc"}, BASE, log=logs.append)
    assert logs and all("u1" not in msg and "p1" not in msg for msg in logs)

    fake_pw = SimpleNamespace(
        sync_playwright=lambda: SimpleNamespace(
            start=lambda: (_ for _ in ()).throw(RuntimeError("proxy http://admin:hunter2@1.2.3.4:8080 failed"))
        )
    )
    monkeypatch.setitem(sys.modules, "cloakbrowser", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_pw)
    with pytest.raises(RuntimeError) as err:
        browser.launch_browser(headless=True)
    msg = str(err.value)
    assert "admin" not in msg and "hunter2" not in msg and "http://***@1.2.3.4:8080" in msg


def test_fill_card_zeros_sensitive_fields_in_finally():
    class FakeLocator:
        def __init__(self, page, value=""):
            self.page = page
            self._value = value
            self.first = self

        def click(self, **kwargs):
            pass

        def fill(self, val, **kwargs):
            self._value = val

        def press_sequentially(self, val, **kwargs):
            self._value = val

        def input_value(self, **kwargs):
            return self._value

        def count(self):
            return 1

    class FakeFrame:
        def __init__(self):
            self.locs = {}

        def evaluate(self, script, arg=None):
            if isinstance(arg, list) and arg:
                kind = arg[0]
                if kind in ("number", "holder", "expiry", "cvv"):
                    return {"id": kind, "tag": "input", "type": "text", "maxlength": -1}
            return None

        def locator(self, sel):
            return self.locs.setdefault(sel, FakeLocator(self))

        def is_detached(self):
            return False

    frame = FakeFrame()
    page = SimpleNamespace(url=BASE + "/paytr", main_frame=frame, frames=[frame],
                           wait_for_timeout=lambda ms: None)
    shop = shop_mod.OyunforShop(object(), page, log=lambda _: None, pause_scale=0)
    card = shop_mod.CardInfo(number="4242424242424242", holder="Test", expiry="12/29",
                             cvv="123", saved_last4="4242", use_saved=False)
    how = shop.fill_card(card)
    assert how == "manual"
    assert card.number == "" and card.cvv == ""
    assert card.saved_last4 == "4242"


# ------------------------------------------------------------------ 2. 解析与购物车校验
def test_parse_cart_html_malformed_endtag_userprice_qty_and_currency():
    # 未闭合内层 captured 标签、let/const/无引号 userPrice、空/冲突数量框、外币标识
    html = (
        '<div class="genelToplam"><span class="indirimgenelToplam">$ 250.00</div>'
        '<div class="removeBasket sepettenCikar" data-productName="250 TL App Store Card" '
        'data-productPrice="250.00" data-productID="10160-1" data-productType="1"></div>'
        '<input class="adetonChange" data-productID="10160-1" value="2">'
        '<input class="adetonChange2" data-productID="10160-1" value="">'
        '<script>const userPrice = parseFloat(1650.50);</script>'
        '<div class="alisverisTamamlaRealDiv"><button class="siparisTamamla">Alışverişi Tamamla</button></div>'
    )
    cart = api.parse_cart_html(html)
    assert cart.total == 250.0 and cart.pay_total == 250.0
    assert cart.currency == "USD"
    assert cart.balance == 1650.5
    assert len(cart.items) == 1 and cart.items[0].qty == 2

    # 冲突的正整数数量仍然必须置为 0（防错买）
    conflict_html = (
        '<div class="removeBasket sepettenCikar" data-productName="250 TL App Store Card" '
        'data-productPrice="250.00" data-productID="10160-1" data-productType="1"></div>'
        '<input class="adetonChange" data-productID="10160-1" value="2">'
        '<input class="adetonChange2" data-productID="10160-1" value="3">'
    )
    assert api.parse_cart_html(conflict_html).items[0].qty == 0

    # EUR / GBP / TL 识别
    assert api.parse_cart_html('<div class="genelToplam">100.00 EUR</div>').currency == "EUR"
    assert api.parse_cart_html('<div class="genelToplam">£ 100.00</div>').currency == "GBP"
    assert api.parse_cart_html('<div class="genelToplam">250.00 TL</div>').currency == "TL"

    # verify_cart 拦截非 TL 购物车
    site = FakeSite(balance=5000)
    orig_handle = site.handle

    def usd_cart(method, path, data, via):
        reply = orig_handle(method, path, data, via)
        if path.rstrip("/") == "/sepetim":
            reply.text = reply.text.replace(" TL</div>", " USD</div>")
        return reply

    site.handle = usd_cart
    result, _, _ = buy(site, amount=250)
    assert result.status == "failed" and "USD" in result.message and not site.posts("/orders/siparisTamamla")


# ------------------------------------------------------------------ 3. 会话、传输、去重与并发安全
def test_api_clear_populates_last_cart_and_fill_cart_skips_redundant_get():
    site = FakeSite(balance=5000)
    site.cart = [{"id": "10159", "type": "1", "qty": 1, "price": 100.0}]
    transport = FakeTransport(site, "http")
    client = api.OyunforApi(transport, log=lambda _: None, retry_scale=0)
    removed = client.clear()
    assert isinstance(removed, int) and removed == 1
    assert client.last_cart is not None and client.last_cart.items == []

    # 模拟在 add 之后购物车里冒出别的商品：clear_cart_now(keep=...) 后直接复用 last_cart，不多发 GET /sepetim
    site2 = FakeSite(balance=5000)
    orig_handle = site2.handle

    def inject_extra_on_add(method, path, data, via):
        reply = orig_handle(method, path, data, via)
        if method == "POST" and "/" + path.strip("/") == "/basket/addBasket":
            site2.cart.append({"id": "10159", "type": "1", "qty": 1, "price": 100.0})
        return reply

    site2.handle = inject_extra_on_add
    result, _, _ = buy(site2, amount=250)
    assert result.status == "success"
    assert site2.posts("/basket/removeBasketProduct")[-1]["productID"] == "10159-1"
    cart_gets = [1 for m, p, _ in site2.log if m == "GET" and p == "/sepetim"]
    # connect(1) + add后读取(1) + clear内部验证(1) = 3 次（不再第 4 次冗余读取）
    assert len(cart_gets) == 3


def test_page_transport_resets_tab_after_evaluate_exception():
    tabs_created = []

    class FakeTab:
        def __init__(self, fail_eval=False):
            self.fail_eval = fail_eval
            self.closed = False
            self.url = BASE + "/sepetim"

        def is_closed(self):
            return self.closed

        def goto(self, *args, **kwargs):
            pass

        def evaluate(self, *args):
            if self.fail_eval:
                raise RuntimeError("Target crashed")
            return {"status": 200, "url": BASE + "/sepetim", "text": "ok"}

        def close(self):
            self.closed = True

    def new_page():
        tab = FakeTab(fail_eval=(len(tabs_created) == 0))
        tabs_created.append(tab)
        return tab

    shop = SimpleNamespace(
        base_url=BASE,
        nav_timeout=10,
        page=SimpleNamespace(url="https://pay.paytr.com/odeme", is_closed=lambda: False),
        context=SimpleNamespace(new_page=new_page),
        on_site=lambda u: "oyunfor.com" in (u or ""),
    )
    pt = api.PageTransport(shop)
    with pytest.raises(api.TransportError):
        pt.request("GET", "/sepetim")
    assert tabs_created[0].closed is True and pt._tab is None

    # 下一次请求打开全新健康的标签页
    reply = pt.request("GET", "/sepetim")
    assert reply.status == 200 and len(tabs_created) == 2 and pt._tab is tabs_created[1]


def test_step_recorder_thread_safety_and_masking(tmp_path):
    locator_calls = []

    class FakeLocator:
        def __init__(self, sel):
            self.sel = sel

        def count(self):
            return 1

    class FakePage:
        url = BASE + "/sepetim"
        frames = []

        def locator(self, sel):
            locator_calls.append(sel)
            return FakeLocator(sel)

        def screenshot(self, **kwargs):
            return b"jpg"

        def content(self):
            return "<html></html>"

    rec = shop_mod.StepRecorder(tmp_path, lambda _: None)
    page = FakePage()

    # 普通步骤不扫描全页兑换码；login-filled 遮挡密码框；otp-submitted 遮挡 OTP 框；order-* 扫描兑换码
    rec.snap(page, "cart", html=False)
    assert "text=/X[A-Z0-9]{15}/" not in locator_calls

    rec.snap(page, "login-filled", html=False)
    assert "input[type=password]" in locator_calls
    assert "text=/X[A-Z0-9]{15}/" not in locator_calls

    locator_calls.clear()
    rec.snap(page, "otp-submitted-1", html=False)
    assert any("one-time-code" in s for s in locator_calls)
    assert "text=/X[A-Z0-9]{15}/" not in locator_calls

    rec.snap(page, "order-detail", html=False)
    assert "text=/X[A-Z0-9]{15}/" in locator_calls

    # 并发 snap + dump_pages 序号严格唯一
    rec2 = shop_mod.StepRecorder(tmp_path, lambda _: None)
    sess = flow.Session(BASE, rec2)
    sess.api = SimpleNamespace(pages={f"p{i}": f"<html>{i}</html>" for i in range(10)})
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(rec2.snap, page, f"step-{i}", False) for i in range(10)]
        futs.append(pool.submit(sess.dump_pages, "end"))
        for f in futs:
            f.result()
    assert rec2.index == 20


# ------------------------------------------------------------------ 4. 3DS App 验证、脱敏、脱离 frame 保护、心跳与流控优化
def test_submit_and_wait_app_verification_masks_snippet_and_ignores_detached_frames(monkeypatch, clock):
    clicked_buttons = []
    prompted = []
    monkeypatch.setattr(shop_mod, "time", type("Clock", (), {
        "time": clock.time, "monotonic": clock.monotonic, "sleep": clock.sleep,
        "strftime": shop_mod.time.strftime,
    }))

    class DetachedFrame:
        def is_detached(self):
            return True

        @property
        def url(self):
            raise RuntimeError("frame detached")

    class BankFrame:
        url = "https://acs.bank.example/3ds"

        def is_detached(self):
            return False

        def evaluate(self, script, arg=None):
            if script is shop_mod.JS_VERIFY_STATE:
                return {
                    "verifyText": True,
                    "appText": True,
                    "errorText": False,
                    "otp": None,
                    "inputs": 0,
                    "snippet": "Kart 4242 42** **** 4242 tel +905551234567 onaylayin",
                    "focus": "Kart 4242 42** **** 4242 tel +905551234567 onaylayin",
                    "url": self.url,
                }
            if script is shop_mod.JS_FIND_CLICKABLE:
                patterns = arg[0] if isinstance(arg, list) and arg else []
                if any("onayla|dogrula" in p for p in patterns):
                    return {"id": "cont1", "text": "devam", "tag": "button", "disabled": False}
                return None
            if script is shop_mod.JS_PAGE_TEXT:
                return {"text": "", "title": "3DS", "url": self.url}
            return None

        def locator(self, sel):
            class Loc:
                def __init__(self):
                    self.first = self

                def scroll_into_view_if_needed(self, **kwargs):
                    pass

                def click(self, **kwargs):
                    clicked_buttons.append(sel)

            return Loc()

    bank = BankFrame()

    class MainFrame:
        url = BASE + "/pay"

        def is_detached(self):
            return False

        def locator(self, sel):
            return bank.locator(sel)

        def evaluate(self, script, arg=None):
            if script is shop_mod.JS_PAGE_TEXT:
                if approved_polled["done"]:
                    return {"text": "Siparişiniz başarıyla oluşturuldu", "title": "OK", "url": BASE + "/aldiklarim?islem=ok"}
                return {"text": "", "title": "Pay", "url": self.url}
            if script is shop_mod.JS_DIALOG_OPEN:
                return ""
            return None

    approved_polled = {"done": False}
    main = MainFrame()

    class Page:
        main_frame = main
        url = BASE + "/pay"
        frames = [main, DetachedFrame(), bank]

        def evaluate(self, script, arg=None):
            return main.evaluate(script, arg)

        def locator(self, sel):
            return bank.locator(sel)

        def wait_for_timeout(self, ms):
            clock.sleep(ms / 1000.0)

    class AppInteraction(shop_mod.Interaction):
        def __init__(self):
            self.polls = ["", "ok"]

        def verification_needed(self, kind, detail, attempt, screenshot):
            prompted.append((kind, detail))

        def poll(self):
            val = self.polls.pop(0) if self.polls else None
            if val == "ok":
                approved_polled["done"] = True
            return val

    shop = shop_mod.OyunforShop(object(), Page(), base_url=BASE, log=lambda _: None, pause_scale=0)
    outcome, detail, verification = shop.submit_and_wait(main, {"id": "pay1", "text": "Ödeme Yap"},
                                                         AppInteraction(), verify_timeout=30, settle_timeout=10)
    assert outcome == shop_mod.OUT_SUCCESS
    assert verification == "otp"
    assert prompted and prompted[0][0] == "otp"
    assert "4242" not in prompted[0][1] and "5551234567" not in prompted[0][1]
    assert '[data-mpx="cont1"]' not in clicked_buttons
    assert clicked_buttons == ['[data-mpx="pay1"]']


def test_page_text_detached_fast_exit_and_reveal_short_poll():
    class DetachedTarget:
        def is_detached(self):
            return True

        def evaluate(self, *args):
            raise AssertionError("detached target must not be evaluated or retried")

    shop = shop_mod.OyunforShop(object(), SimpleNamespace(url=BASE, frames=[]), base_url=BASE, log=lambda _: None)
    assert shop.page_text(DetachedTarget()) == {"text": "", "title": "", "url": ""}

    # reveal_codes 出现新码立即退出，不执行 pause/settle
    revealed = []

    class RevealShop(shop_mod.OyunforShop):
        def find(self, key, frame=None, **opts):
            return {"id": "rev1", "text": "Kodu Göster"} if not revealed else None

        def click(self, found, frame=None, what="", once=False):
            revealed.append("XNEWCODE12345678")
            return True

        def scan_codes(self):
            return list(revealed)

    rshop = RevealShop(object(), SimpleNamespace(url=BASE, locator=lambda s: SimpleNamespace(first=None),
                                                 wait_for_timeout=lambda ms: (_ for _ in ()).throw(AssertionError("should exit immediately"))),
                       base_url=BASE, log=lambda _: None)
    assert rshop.reveal_codes() == 1


def test_cart_from_browser_skips_duplicate_goto_and_actionable_errors():
    site = FakeSite(balance=100)
    visited = []

    class DummyPage:
        def __init__(self):
            self.url = "about:blank"
            self.main_frame = object()

        def is_closed(self):
            return False

        def content(self):
            return site.cart_html()

        def evaluate(self, script, *args):
            return "FakeBrowser/1.0"

    class DummyShop:
        def __init__(self):
            self.page = DummyPage()
            self.base_url = BASE
            self.nav_timeout = 30
            self.overrides = {}

        def on_site(self, url=None):
            return "oyunfor.com" in (url or self.page.url)

        def goto(self, path, what="", wait_load=True):
            visited.append(path)
            self.page.url = BASE + path

        def cart_button_mode(self):
            return "topup"

        def snap(self, *args, **kwargs):
            pass

        def page_summary(self):
            return ""

    dummy_shop = DummyShop()
    recorder = shop_mod.StepRecorder(None, lambda _: None)
    session = flow.Session(
        BASE, recorder,
        http_factory=lambda: FakeTransport(site, "http"),
        browser_factory=lambda cookies: (object(), (lambda: None), dummy_shop),
        page_transport=lambda s: FakeTransport(site, "browser"),
        retry_scale=0,
    )
    run = flow._Run(session, shop_mod.PurchaseRequest(amount=250, pay_mode="card"), shop_mod.Interaction(),
                    login=None, clear_cart=True)
    run.item = {"id": "10160", "type": "1", "price": 250.0, "title": "250 TL App Store Card"}
    run.result.product = shop_mod.Product(url=shop_mod.CATEGORY_PATH, title="250 TL App Store Card",
                                          price=250.0, face_value=250)
    site.cart = [{"id": "10160", "type": "1", "qty": 1, "price": 250.0}]
    cart = run.cart_from_browser()
    assert cart.mode == "topup"
    # use_browser 已经访问过一次 /sepetim，cart_from_browser 不应再重复 goto
    assert visited == ["/sepetim"]

    # resolve_item 缺失面额时输出固定面额汇总 + 自定义范围
    missing_req = shop_mod.PurchaseRequest(amount=9999)
    run2 = flow._Run(session, missing_req, shop_mod.Interaction(), login=None, clear_cart=True)
    with pytest.raises(shop_mod.FlowError) as err_item:
        run2.resolve_item()
    assert "固定面额：100 TL、250 TL、500 TL、1750 TL、2000 TL" in err_item.value.message
    assert "自定义范围：100-2000 TL" in err_item.value.message

    # fill_cart clear=False 且同商品数量不同时明确提示当前数量与目标数量
    run3 = flow._Run(session, shop_mod.PurchaseRequest(amount=250, quantity=2), shop_mod.Interaction(),
                     login=None, clear_cart=False)
    run3.item = {"id": "10160", "type": "1", "price": 250.0, "title": "250 TL App Store Card"}
    existing_cart = api.Cart(
        logged_in=True,
        items=[api.CartItem(key="10160-1", product_id="10160", product_type="1",
                            name="250 TL App Store Card", price=250.0, qty=1)],
    )
    with pytest.raises(shop_mod.FlowError) as err_qty:
        run3.fill_cart(existing_cart, clear=False)
    assert "当前数量 1" in err_qty.value.message and "本次需要 2" in err_qty.value.message

    # collect_codes 在 baseline.reveal_count > 0 时给出明确操作提示
    site_hidden = FakeSite(balance=1000)
    site_hidden.orders_html = lambda: "<button>Kodu Göster</button>" + ("<div>XOLD000000000001</div>" if site_hidden.orders else "")
    res_hidden, _, _ = buy(site_hidden, amount=250)
    assert res_hidden.status == "paid_no_code"
    assert any("历史隐藏兑换码" in s and "点一次显示" in s for s in res_hidden.steps)


def test_heartbeats_in_wait_challenge_wait_gateway_and_finish_after_topup(monkeypatch, clock):
    notes = []

    class FakeChallengeShop(shop_mod.OyunforShop):
        def _challenge_state(self):
            return True, "Just a moment"

    cshop = FakeChallengeShop(
        object(),
        SimpleNamespace(url=BASE, frames=[], wait_for_timeout=lambda ms: clock.sleep(ms / 1000.0)),
        base_url=BASE, log=notes.append,
    )
    monkeypatch.setattr(shop_mod, "time", type("Clock", (), {
        "time": clock.time, "monotonic": clock.monotonic, "sleep": clock.sleep,
        "strftime": shop_mod.time.strftime,
    }))
    ok, _ = cshop.wait_challenge(35)
    assert not ok
    assert any("仍在等待 Cloudflare 质询通过" in n for n in notes)

    gnotes = []
    gshop = shop_mod.OyunforShop(
        object(),
        SimpleNamespace(url=BASE, frames=[], wait_for_timeout=lambda ms: clock.sleep(ms / 1000.0)),
        base_url=BASE, log=gnotes.append, pause_scale=1.0,
    )
    assert gshop.wait_gateway(shop_mod.Interaction(), lambda: False, timeout=20, verify_timeout=30) is False
    assert any("仍在等待支付页加载银行卡表单" in n for n in gnotes)

    # finish_after_topup 20 秒心跳
    site = FakeSite(balance=1650)
    site.auto_complete = False
    orig_handle = site.handle

    def slow_cart(method, path, data, via):
        if path.rstrip("/") == "/sepetim" and site.paid_topups:
            site.balance = 1650
        return orig_handle(method, path, data, via)

    site.handle = slow_cart
    result, _, _ = buy(site, amount=1750, pay_mode="card")
    assert result.status == "unknown"
    assert any("等待 Oyunfor 确认到账或生成订单" in s for s in result.steps)


def test_js_selectors_have_try_catch_and_check_codes_in_tab_uses_fast_fetch():
    assert "try {" in shop_mod.JS_FIND_INPUT and "catch (_)" in shop_mod.JS_FIND_INPUT
    assert "try {" in shop_mod.JS_VERIFY_STATE and "catch (_)" in shop_mod.JS_VERIFY_STATE

    # 当浏览器当前停留在 Oyunfor 站内页时，check_codes_in_tab 优先走 JS_FETCH，不另开 tab
    new_page_calls = []

    class Page:
        url = BASE + "/profil/odemeyap/100/00"

        def evaluate(self, script, args=None):
            if script is api.JS_FETCH:
                return {"status": 200, "url": BASE + "/profil/aldiklarim",
                        "text": "<html><body><b>XFASTFETCH000001</b></body></html>", "mitigated": ""}
            return None

    shop = shop_mod.OyunforShop(
        SimpleNamespace(new_page=lambda: new_page_calls.append(1)),
        Page(), base_url=BASE, log=lambda _: None,
    )
    baseline = api.OrderPage(url=BASE + "/profil/aldiklarim", codes=["XOLDCODE00000001"], details=[], reveal_count=0)
    codes, url = shop.check_codes_in_tab({"XOLDCODE00000001"}, 1, orders_before=baseline)
    assert codes == ["XFASTFETCH000001"] and url == BASE + "/profil/aldiklarim"
    assert not new_page_calls


# ------------------------------------------------------------------ 5. 诊断脱敏容错、站外跳转拦截与登录验证码重发
@pytest.mark.parametrize("bad_regex", [["invalid-list"], "[unclosed"])
def test_diagnostic_sanitization_invalid_code_regex_preserves_purchase_result(tmp_path, bad_regex):
    assert api.sanitize_page("<html><body>X01001QZ1ABCDEFG</body></html>", bad_regex)
    assert shop_mod.sanitize_html("<html><body>X01001QZ1ABCDEFG</body></html>", bad_regex)

    site = FakeSite(balance=1000)
    site.orders_html = lambda: "<html><body><h1>Aldıklarım</h1></body></html>"
    rec = shop_mod.StepRecorder(tmp_path / f"diag-{type(bad_regex).__name__}", lambda _: None)
    session = flow.Session(
        BASE, rec, overrides={"code_regex": bad_regex},
        http_factory=lambda: FakeTransport(site, "http"),
        page_transport=lambda s: FakeTransport(site, "browser"),
        retry_scale=0,
    )
    req = shop_mod.PurchaseRequest(amount=250, quantity=1, pay_mode="balance", dry_run=False, max_total=5000.0)
    result = flow.run_purchase(session, req, shop_mod.Interaction(), clear_cart=True)
    assert result.status == "paid_no_code"
    assert result.paid is True
    assert list(rec.directory.glob("*-end-paid_no_code-*.html"))


def test_goto_and_login_reject_post_redirect_offsite_without_filling(monkeypatch):
    fill_calls = []

    class RedirectPage:
        def __init__(self):
            self.url = BASE + "/sepetim"
            self.frames = []
            self.main_frame = self

        def goto(self, target, **kwargs):
            self.url = "https://evil.example/login"

        def title(self):
            return "Evil Login"

        def evaluate(self, script, arg=None):
            if script is shop_mod.JS_CHALLENGE:
                return False
            if script is shop_mod.JS_CF_ERROR:
                return ""
            if script is shop_mod.JS_FIND_INPUT and isinstance(arg, list) and arg:
                return {"id": arg[0], "tag": "input", "type": arg[0], "maxlength": -1}
            if script is shop_mod.JS_FIND_CLICKABLE:
                return None
            return None

        def wait_for_load_state(self, *args, **kwargs):
            pass

        def wait_for_timeout(self, ms):
            pass

    page = RedirectPage()
    shop = shop_mod.OyunforShop(object(), page, base_url=BASE, log=lambda _: None, pause_scale=0)
    monkeypatch.setattr(shop, "_fill", lambda *a, **kw: fill_calls.append((a, kw)))

    # 1) page.goto() 跳转到站外后，goto() 必须拒绝
    with pytest.raises(shop_mod.FlowError) as err_goto:
        shop.goto("/giris", "登录页", wait_load=False)
    assert err_goto.value.status == "site_error"
    assert "站外" in err_goto.value.message

    # 2) login() 经过重定向后也绝不能调用 _fill()
    with pytest.raises(shop_mod.FlowError) as err_login:
        shop.login("user@example.com", "secret-pw")
    assert err_login.value.status == "site_error"
    assert len(fill_calls) == 0

    # 3) 即使点击登录入口直接跳去站外（绕开 goto），login() 显式校验也要阻止 _fill()
    page.url = BASE + "/sepetim"
    monkeypatch.setattr(shop, "find_and_click", lambda *a, **kw: setattr(page, "url", "https://evil.example/login") or True)
    with pytest.raises(shop_mod.FlowError) as err_click:
        shop.login("user@example.com", "secret-pw")
    assert err_click.value.status == "site_error"
    assert len(fill_calls) == 0


def test_relay_codes_handles_resend_and_clicks_button(monkeypatch):
    clicked = []
    submitted = []
    feedbacks = []

    class DummyFrame:
        url = BASE + "/giris"

    frame = DummyFrame()

    class RelayInteraction(shop_mod.Interaction):
        def __init__(self, polls):
            self.polls = list(polls)

        def poll(self):
            return self.polls.pop(0) if self.polls else None

        def verification_feedback(self, text):
            feedbacks.append(text)

    class RelayShop(shop_mod.OyunforShop):
        def __init__(self, has_btn=True):
            super().__init__(object(), SimpleNamespace(url=BASE + "/giris", frames=[frame],
                                                       wait_for_timeout=lambda ms: None),
                             base_url=BASE, log=lambda _: None, pause_scale=0)
            self.has_btn = has_btn

        def _login_form_showing(self):
            return False

        def _verify_frame_state(self, ignore=None, same_site_only=False):
            return frame, {"otp": {"id": "otp1"}, "snippet": "Email kodunu girin"}

        def find(self, key, frame=None, **opts):
            if self.has_btn and key == "otp_request":
                return {"id": "resend1", "text": "Tekrar Gönder"}
            return None

        def click(self, found, frame=None, what="", once=False):
            clicked.append(found["id"])
            return True

        def settle(self, timeout=8.0, idle_max=3.0):
            pass

        def _submit_otp(self, f, otp, code):
            submitted.append(code)

        def is_logged_in(self):
            return True

    rshop = RelayShop(has_btn=True)
    ok = rshop._relay_codes(RelayInteraction(["resend", "654321"]), timeout=10, purpose="login")
    assert ok is True
    assert clicked == ["resend1"]
    assert submitted == ["654321"]
    assert any("已点击重新发送验证码" in fb for fb in feedbacks)

    # 页面无重发按钮时，反馈提示且不崩溃
    feedbacks.clear()
    submitted.clear()
    rshop_no_btn = RelayShop(has_btn=False)
    ok2 = rshop_no_btn._relay_codes(RelayInteraction(["resend", "654321"]), timeout=10, purpose="login")
    assert ok2 is True
    assert submitted == ["654321"]
    assert any("未找到重发按钮" in fb for fb in feedbacks)


def test_login_aborts_on_offsite_redirect_between_username_password_and_submit(monkeypatch):
    fill_calls = []
    click_calls = []
    press_calls = []

    class LoginPage:
        def __init__(self):
            self.url = BASE + "/giris"
            self.main_frame = self
            self.frames = [self]

        def goto(self, target, **kwargs):
            self.url = target

        def title(self):
            return "Login"

        def evaluate(self, script, arg=None):
            if script is shop_mod.JS_CHALLENGE:
                return False
            if script is shop_mod.JS_CF_ERROR:
                return ""
            if script is shop_mod.JS_CAPTCHA:
                return False
            if script is shop_mod.JS_FIND_INPUT and isinstance(arg, list) and arg:
                return {"id": arg[0], "tag": "input", "type": arg[0], "maxlength": -1}
            if script is shop_mod.JS_FIND_CLICKABLE and isinstance(arg, list) and len(arg) > 1 and arg[1].get("scope"):
                return {"id": "submit1", "text": "Giriş Yap", "tag": "button", "disabled": False}
            return None

        def locator(self, sel):
            return SimpleNamespace(press=lambda key: press_calls.append((sel, key)))

        def wait_for_load_state(self, *args, **kwargs):
            pass

        def wait_for_timeout(self, ms):
            pass

    # 1) 填写账号后发生站外跳转：绝不填写密码
    page = LoginPage()
    shop = shop_mod.OyunforShop(object(), page, base_url=BASE, log=lambda _: None, pause_scale=0)

    def fill_redirect_after_email(found, value, what, **kwargs):
        fill_calls.append(what)
        if what == "账号":
            page.url = "https://evil.example/phish"

    monkeypatch.setattr(shop, "_fill", fill_redirect_after_email)
    monkeypatch.setattr(shop, "click", lambda *a, **kw: click_calls.append(a) or True)
    with pytest.raises(shop_mod.FlowError) as err_pw:
        shop.login("user@example.com", "secret-pw")
    assert err_pw.value.status == "site_error"
    assert fill_calls == ["账号"]
    assert not click_calls and not press_calls

    # 2) 填写密码后发生站外跳转：绝不提交登录表单
    fill_calls.clear()
    page2 = LoginPage()
    shop2 = shop_mod.OyunforShop(object(), page2, base_url=BASE, log=lambda _: None, pause_scale=0)

    def fill_redirect_after_pw(found, value, what, **kwargs):
        fill_calls.append(what)
        if what == "密码":
            page2.url = "https://evil.example/phish-submit"

    monkeypatch.setattr(shop2, "_fill", fill_redirect_after_pw)
    monkeypatch.setattr(shop2, "click", lambda *a, **kw: click_calls.append(a) or True)
    with pytest.raises(shop_mod.FlowError) as err_sub:
        shop2.login("user@example.com", "secret-pw")
    assert err_sub.value.status == "site_error"
    assert fill_calls == ["账号", "密码"]
    assert not click_calls and not press_calls


def test_relay_codes_ignores_cross_origin_otp_iframe_and_preserves_3ds(monkeypatch):
    submit_calls = []
    click_calls = []

    class MainFrame:
        url = BASE + "/giris"

        def is_detached(self):
            return False

        def evaluate(self, script, arg=None):
            if script is shop_mod.JS_VERIFY_STATE:
                return {"verifyText": False, "appText": False, "errorText": False, "otp": None,
                        "inputs": 0, "title": "Login", "snippet": "", "focus": "", "url": self.url}
            if script is shop_mod.JS_FIND_INPUT:
                return None
            return None

    class EvilOtpFrame:
        url = "https://evil.example/steal-otp"

        def is_detached(self):
            return False

        def evaluate(self, script, arg=None):
            if script is shop_mod.JS_VERIFY_STATE:
                return {"verifyText": True, "appText": False, "errorText": False,
                        "otp": {"id": "evil_otp", "score": 0}, "inputs": 1,
                        "title": "OTP", "snippet": "Enter OTP", "focus": "Enter OTP", "url": self.url}
            if script is shop_mod.JS_FIND_INPUT:
                return None
            return None

    main = MainFrame()
    evil = EvilOtpFrame()
    page = SimpleNamespace(url=BASE + "/giris", main_frame=main, frames=[main, evil],
                           wait_for_timeout=lambda ms: None)
    shop = shop_mod.OyunforShop(object(), page, base_url=BASE, log=lambda _: None, pause_scale=0)
    monkeypatch.setattr(shop, "_submit_otp", lambda f, otp, code: submit_calls.append((f.url, code)))
    monkeypatch.setattr(shop, "click", lambda *a, **kw: click_calls.append(a) or True)

    # 3DS 支付场景（默认 same_site_only=False）仍可识别跨域 iframe
    assert shop._verify_frame_state(same_site_only=False)[0] is evil
    # 登录场景（same_site_only=True）必须跳过跨域 iframe
    assert shop._verify_frame_state(same_site_only=True) is None

    class OnceInteraction(shop_mod.Interaction):
        def __init__(self):
            self.items = ["654321"]

        def poll(self):
            return self.items.pop(0) if self.items else None

    assert shop._relay_codes(OnceInteraction(), timeout=5, purpose="login") is False
    assert submit_calls == []
    assert click_calls == []

    # 即使 _verify_frame_state 被绕过返回跨域 frame，_relay_codes 提交/重发前断言也要拦截
    monkeypatch.setattr(shop, "_verify_frame_state", lambda ignore=None, same_site_only=False: (
        evil, {"otp": {"id": "evil_otp"}, "snippet": "Enter OTP", "focus": "Enter OTP"}
    ))
    assert shop._relay_codes(OnceInteraction(), timeout=5, purpose="login") is False
    assert submit_calls == []
    assert click_calls == []


@pytest.mark.parametrize("bad_regex", ["x{99999999999}", "(" * 600 + "a" + ")" * 600])
def test_pathological_regex_never_raises(bad_regex):
    sample_html = '<input value="sec"><p>X01001QZ1ABCDEFG</p>'
    cleaned_api = api.sanitize_page(sample_html, custom_regex=bad_regex)
    cleaned_shop = shop_mod.sanitize_html(sample_html, custom_regex=bad_regex)
    codes = shop_mod.extract_codes("Kod: X01001QZ1ABCDEFG", custom=bad_regex)
    assert "X01001QZ1ABCDEFG" not in cleaned_api and "[code]" in cleaned_api
    assert "X01001QZ1ABCDEFG" not in cleaned_shop and "[code]" in cleaned_shop
    assert codes == ["X01001QZ1ABCDEFG"]


def test_login_aborts_on_redirect_during_submit_lookup_and_enter_fallback(monkeypatch):
    for stage in ("during_find", "after_click_fail"):
        clicks = []
        enters = []

        class FakeLocator:
            def press(self, key):
                enters.append(key)

        class FakePage:
            def __init__(self):
                self.url = BASE + "/giris"

            def evaluate(self, script, arg=None):
                if script is shop_mod.JS_CAPTCHA:
                    return False
                if script is shop_mod.JS_FIND_INPUT:
                    if arg and arg[0] == "email":
                        return {"id": "u1"}
                    if arg and arg[0] == "password":
                        return {"id": "p1"}
                return None

            def locator(self, selector):
                return FakeLocator()

            def wait_for_timeout(self, ms):
                pass

        page = FakePage()
        shop = shop_mod.OyunforShop(object(), page, base_url=BASE, log=lambda _: None, pause_scale=0)
        monkeypatch.setattr(shop, "goto", lambda path, what="", wait_load=True: None)
        monkeypatch.setattr(shop, "_fill", lambda info, val, what, secret=False: None)
        monkeypatch.setattr(shop, "snap", lambda *a, **kw: None)

        def fake_find(key, **kw):
            if key == "login_submit":
                if stage == "during_find":
                    page.url = "https://evil.example/phish"
                return {"id": "btn1", "text": "Giriş"}
            return None

        def fake_click(info, **kw):
            clicks.append(page.url)
            if stage == "after_click_fail":
                page.url = "https://evil.example/phish"
                return False
            return True

        monkeypatch.setattr(shop, "find", fake_find)
        monkeypatch.setattr(shop, "click", fake_click)

        with pytest.raises(shop_mod.FlowError, match="站外"):
            shop.login("user@example.com", "secret-pw")

        if stage == "during_find":
            assert clicks == []
        assert enters == []


def test_relay_codes_rejects_same_site_other_subdomain_iframe(monkeypatch):
    submit_calls = []

    class MainFrame:
        url = BASE + "/giris"

        def is_detached(self):
            return False

        def evaluate(self, script, arg=None):
            if script is shop_mod.JS_VERIFY_STATE:
                return {"verifyText": False, "appText": False, "errorText": False,
                        "otp": None, "inputs": 0, "title": "", "snippet": "", "focus": "", "url": self.url}
            return None

    class SubdomainFrame:
        url = "https://other.oyunfor.com/steal-otp"

        def is_detached(self):
            return False

        def evaluate(self, script, arg=None):
            if script is shop_mod.JS_VERIFY_STATE:
                return {"verifyText": True, "appText": False, "errorText": False,
                        "otp": {"id": "sub_otp", "score": 0}, "inputs": 1,
                        "title": "OTP", "snippet": "Enter OTP", "focus": "Enter OTP", "url": self.url}
            return None

    main = MainFrame()
    sub = SubdomainFrame()
    page = SimpleNamespace(url=BASE + "/giris", main_frame=main, frames=[main, sub],
                           wait_for_timeout=lambda ms: None)
    shop = shop_mod.OyunforShop(object(), page, base_url=BASE, log=lambda _: None, pause_scale=0)
    monkeypatch.setattr(shop, "_submit_otp", lambda f, otp, code: submit_calls.append((f.url, code)))

    assert shop.same_origin(BASE + "/verify") is True
    assert shop.same_origin(sub.url) is False
    # 银行 3DS（same_site_only=False）仍可识别跨子域 iframe，登录（same_site_only=True）严格拦截
    assert shop._verify_frame_state(same_site_only=False)[0] is sub
    assert shop._verify_frame_state(same_site_only=True) is None

    class OnceInteraction(shop_mod.Interaction):
        def __init__(self):
            self.items = ["654321"]

        def poll(self):
            return self.items.pop(0) if self.items else None

    assert shop._relay_codes(OnceInteraction(), timeout=5, purpose="login") is False
    assert submit_calls == []
