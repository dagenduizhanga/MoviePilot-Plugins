"""确认新订单归属、发码进度、请求重试边界。"""
import sys

import pytest

from fake_site import BASE, FakeSite, FakeTransport, Reply
from test_purchase import buy, make_session, shop_mod

api = sys.modules["oyunforgiftcard_offline.api"]
ORDERS = "/profil/aldiklarim"
ORDER = "/orders/siparisTamamla"
OLD = "XOLDCODE00000001"


def test_hidden_codes_skip_fixed_wait(clock):
    site = FakeSite()
    site.hidden_codes = True
    result, _, state = buy(site)
    assert result.codes == site.orders[0]["codes"] and result.status == "success"
    assert clock.slept == 0 and state["browser_launches"] == 1
    assert sum(path == ORDERS for _, path, _ in site.log) == 2


@pytest.mark.parametrize("delay", [0, 1, 10])
def test_codes_arriving_in_batches_are_accumulated(delay, clock):
    site = FakeSite()
    count = 0

    def delivered():
        nonlocal count
        if not site.orders:
            return f"<p>{OLD}</p>"
        count += 1
        codes = site.orders[0]["codes"]
        visible = codes[:1] if count <= delay else codes[1:]
        return f"<p>{OLD} " + " ".join(visible) + "</p>"

    site.orders_html = delivered
    if not delay:
        site.orders_html = lambda: f"<p>{OLD}</p>" + (" ".join(site.orders[0]["codes"]) if site.orders else "")
    result, _, state = buy(site, quantity=3)
    assert len(site.posts(ORDER)) == 1 and state["browser_launches"] == 0
    assert result.paid and result.elapsed == clock.slept
    if delay == 10:
        assert result.status == "partial" and "1/3" in result.message
        assert result.codes == site.orders[0]["codes"][:1]
    else:
        assert result.codes == site.orders[0]["codes"] and result.status == "success"
        assert clock.slept == delay


def test_cannot_deliver_old_code_when_baseline_unreadable():
    site = FakeSite()
    site.server_errors[ORDERS] = 4
    site.orders_html = lambda: f"<p>{OLD}</p>"
    result, _, _ = buy(site)
    assert result.status == "paid_no_code" and result.paid and not result.codes
    assert len(site.posts(ORDER)) == 1


@pytest.mark.parametrize("path", ["https://example.org/hesabim/siparis/1", "//example.org/orders/42",
                                 "https://www.oyunfor.com.example.org/orders/42", "/cikis", "/orders/42?a=b",
                                 "/orders/42;key", "/orders/abc", "javascript:alert(1)", "/basket/addBasket"])
def test_ignore_untrusted_order_links(path):
    page = api.parse_order_page(f'<a href="{path}">Detay</a>', BASE + ORDERS)
    assert not page.details


def test_read_only_one_new_same_origin_order_detail(clock):
    site = FakeSite()
    old = '<a href="/hesabim/siparis/1000">Detay</a>'
    # 列表里一张历史卡刚补发，不能混进本次新订单。
    site.orders_html = lambda: old + (f'<p>{OLD}</p><a href="/hesabim/siparis/1001">Detay</a>' if site.orders else "")
    original = site.handle

    def detail(method, path, data, via):
        if path.startswith("/hesabim/siparis/"):
            assert method == "GET" and path == "/hesabim/siparis/1001"
            site.log.append((method, path, {}))
            return Reply(200, BASE + path, "<p>" + " ".join(site.orders[0]["codes"]) + "</p>")
        return original(method, path, data, via)

    site.handle = detail
    result, _, state = buy(site, quantity=2)
    assert result.codes == site.orders[0]["codes"] and result.status == "success"
    assert clock.slept == 0 and state["browser_launches"] == 0
    assert result.order_url == BASE + "/hesabim/siparis/1001"


@pytest.mark.parametrize("additional", [0, 2])
def test_do_not_guess_when_list_is_unchanged_or_ambiguous(additional):
    site = FakeSite()
    site.orders_html = lambda: "".join(
        f'<a href="/orders/{i}">Detay</a>' for i in range(1 + (additional if site.orders else 0))
    )
    result, _, state = buy(site)
    assert result.status == "paid_no_code" and not result.codes
    assert not any(p.startswith("/orders/") and m == "GET" for m, p, _ in site.log)
    assert state["browser_launches"] == 0


def test_order_page_updates_csrf_and_ignores_hidden_tokens():
    site = FakeSite()
    site.orders_html = lambda: (
        f'<meta name="csrf_token" content="{site._rotate()}">'
        f'<input type="hidden" value="{OLD}">' +
        (" ".join(site.orders[0]["codes"]) if site.orders else ""))
    result, _, _ = buy(site)
    assert result.status == "success" and result.codes == site.orders[0]["codes"]
    assert len(site.posts(ORDER)) == 1
    assert not api.page_codes(f'<input type="hidden" value="{OLD}">')


def test_ignore_template_and_script_contents():
    hidden = f'<a href="/orders/1002">Detay</a><input value="{OLD}"><button>Kodu Göster</button>'
    html = "".join(f"<{tag}>{hidden}</{tag}>" for tag in ("template", "noscript", "script", "style"))
    page = api.parse_order_page(html, BASE + ORDERS)
    assert not page.details and not page.codes and not page.reveal_count


def test_ambiguous_old_hidden_code_is_not_revealed():
    site = FakeSite()
    site.orders_html = lambda: "<button>Kodu Göster</button>" + (f"<div>{OLD}</div>" if site.orders else "")
    result, _, state = buy(site)
    assert result.status == "paid_no_code" and not result.codes and not state["browser_launches"]


def test_order_list_redirect_to_home_is_not_a_baseline():
    site = FakeSite()
    transport = FakeTransport(site)
    transport.request = lambda *args: Reply(200, BASE + "/", "<html>Home</html>")
    with pytest.raises(api.SiteError):
        api.OyunforApi(transport).orders()


@pytest.mark.parametrize("url", ["https://example.org/orders/1", "//example.org/orders/1",
                                 "https://www.oyunfor.com@example.org/", "http://127.0.0.1/"])
def test_external_url_is_rejected_before_request(url):
    site = FakeSite()
    with pytest.raises(api.SiteError):
        api.OyunforApi(FakeTransport(site)).catalog(url)
    assert not site.log


@pytest.mark.parametrize("url,allowed", [
    ("https://pay.binance.com/checkout/123", True), ("bnc://app.binance.com/payment", True),
    ("https://example.org/binance/checkout", False), ("https://fakebinance.com/pay", False),
    ("http://pay.binance.com/checkout", False), ("https://binance.com@example.org/pay", False),
])
def test_binance_checkout_host(url, allowed):
    assert shop_mod.OyunforShop._is_binance_host(url) is allowed


def test_no_silent_redirect_of_post(monkeypatch):
    client = api.HttpTransport(BASE)
    calls = []

    def redirect(url, **kwargs):
        calls.append((url, kwargs["allow_redirects"]))
        return type("Response", (), {"status_code": 307, "url": url, "text": "", "headers": {}})()

    monkeypatch.setattr(client.session, "post", redirect)
    shop = api.OyunforApi(client)
    shop.csrf = "test"
    with pytest.raises(api.TransportError):
        shop.place_order()
    assert calls == [(BASE + ORDER, False)]
    client.close()


def test_fetch_timeout_and_post_redirect_guard():
    assert "AbortController" in api.JS_FETCH and "clearTimeout(timer)" in api.JS_FETCH
    assert "method === 'POST' ? 'error'" in api.JS_FETCH


@pytest.mark.parametrize("status,retry,attempts,wait", [(503, "4", 4, 14), (503, "60", 1, 0), (429, "", 1, 0)])
def test_temporary_outage_has_limited_retry_budget(status, retry, attempts, wait, clock):
    calls = []
    transport = FakeTransport(FakeSite(), "http")

    def unavailable(method, path, data):
        calls.append(path)
        return Reply(status, BASE + path, "offline", {"retry-after": retry})

    transport.request = unavailable
    client = api.OyunforApi(transport)
    with pytest.raises(api.SiteDownError):
        client.cart()
    assert len(calls) == attempts and clock.slept == wait


def test_payment_button_is_not_clicked_again_on_timeout():
    class Locator:
        clicks = 0

        def locator(self, selector):
            self.first = self
            return self

        def scroll_into_view_if_needed(self, **kwargs):
            pass

        def click(self, **kwargs):
            self.clicks += 1
            raise TimeoutError("navigation timed out after dispatch")

        def evaluate(self, *args):
            raise AssertionError("must not use a second click")

    page = Locator()
    shop = shop_mod.OyunforShop(object(), page, log=lambda _: None)
    assert not shop.click({"id": "pay"}, once=True)
    assert page.clicks == 1


def test_browser_cookie_jar_is_authoritative_after_handoff():
    site = FakeSite()
    session, _ = make_session(site)
    session.connect()

    class Context:
        writes = 0

        def add_cookies(self, cookies):
            self.writes += 1

    session.browser()
    session.context = Context()
    session.use_browser()
    assert session.context.writes == 1
    session.sync_cookies()
    assert session.context.writes == 1


def test_progress_is_immediate_and_final_log_is_complete(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(shop_mod, "time", type("Clock", (), {
        "monotonic": clock.monotonic, "strftime": shop_mod.time.strftime}))
    progress, writes = [], []
    recorder = shop_mod.StepRecorder(tmp_path, progress.append)
    recorder.write = lambda name, data: writes.append(data.decode("utf-8"))
    for i in range(20):
        recorder.note(f"step-{i}")
    assert len(progress) == 20 and len(writes) == 1
    clock.sleep(1.1)
    recorder.note("next")
    recorder.note("done")
    assert len(writes) == 2
    recorder.flush()
    recorder.flush()
    assert len(writes) == 3
    assert [line.split(" ", 1)[1] for line in writes[-1].splitlines()] == progress
