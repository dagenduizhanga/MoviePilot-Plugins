"""资金操作回归测试。只访问内存模拟站，特别检查写请求的次数和内容。"""
import sys

import pytest

from fake_site import FakeSite
from test_purchase import buy, flow, make_session, shop_mod

api = sys.modules["oyunforgiftcard_offline.api"]
ORDER = "/orders/siparisTamamla"
ADD = "/basket/addBasket"
REMOVE = "/basket/removeBasketProduct"
ORDERS = "/profil/aldiklarim"


def line(pid="10160", price=250, qty=1):
    return {"id": pid, "type": "1", "qty": qty, "price": price}


def intercept(site, path, change):
    original = site.handle

    def handle(method, target, data, via):
        reply = original(method, target, data, via)
        if "/" + target.lstrip("/") == path:
            change(reply)
        return reply

    site.handle = handle


@pytest.mark.parametrize("lost", [True, False])
def test_topup_uncertain_order_is_never_resubmitted(lost):
    site = FakeSite(balance=100)
    site.auto_complete = False
    site.order_lost, site.order_drop = lost, not lost
    result, _, _ = buy(site, pay_mode="card")
    assert site.paid_topups == [150]
    assert len(site.posts(ORDER)) == 1
    assert result.paid and result.status == ("unknown" if lost else "success")
    assert len(site.orders) == (0 if lost else 1)


@pytest.mark.parametrize("change", ["qty", "price", "other", "login", "discount", "stock"])
@pytest.mark.parametrize("topup", [False, True])
def test_changed_cart_never_passes_second_authorization(change, topup):
    site = FakeSite(balance=100 if topup else 3000)
    site.auto_complete = False
    site.token_errors = 0 if topup else 1

    def modify(reply):
        if not (site.paid_topups or site.posts(ORDER)):
            return
        if change == "qty":
            site.cart[0]["qty"] = 2
        elif change == "price":
            site.cart[0]["price"] = 230
        elif change == "other":
            site.cart.append(line("10159", 100))
        elif change == "login":
            site.logged_in = False
        site.balance = 3000
        reply.text = site.cart_html()
        if change == "discount":
            reply.text += '<div class="indirimgenelToplam">240.00 TL</div>'
        if change == "stock":
            reply.text += '<div class="stokUyariVer"></div>'

    intercept(site, "/sepetim", modify)
    result, _, _ = buy(site, pay_mode="card" if topup else "balance")
    assert not site.orders
    assert len(site.posts(ORDER)) == (0 if topup else 1)
    if topup:
        assert result.status == "unknown" and result.paid and site.paid_topups == [150]
    else:
        assert result.status != "success" and not result.paid


@pytest.mark.parametrize("when", ["start", "cart", "baseline", "token", "bank", "after_topup"])
def test_cancellation_is_observed_before_writes(when):
    site = FakeSite(balance=100 if when in ("bank", "after_topup") else 1000)
    site.token_errors = int(when == "token")
    site.auto_complete = False
    session, state = make_session(site)

    class Stop(shop_mod.Interaction):
        def cancelled(self):
            return {"start": True, "cart": bool(site.log), "baseline": any(p == ORDERS for _, p, _ in site.log),
                    "token": bool(site.posts(ORDER)), "bank": bool(state["shop"] and state["shop"].filled_card),
                    "after_topup": bool(site.paid_topups)}[when]

    request = shop_mod.PurchaseRequest(amount=250, pay_mode="card", dry_run=False)
    result = flow.run_purchase(session, request, Stop())
    assert not site.orders and len(site.posts(ORDER)) == int(when == "token")
    assert result.status == ("unknown" if when == "after_topup" else "cancelled")
    assert site.paid_topups == ([150] if when == "after_topup" else [])
    if when in ("start", "cart"):
        assert not site.posts(ADD)


@pytest.mark.parametrize("fault", ["missing", "qty", "price", "wrong_face", "type", "extra", "total", "due", "guest"])
def test_invalid_cart_is_not_paid_even_without_limit(fault):
    site = FakeSite()

    def modify(reply):
        if not site.cart:
            return
        if fault == "price":
            site.cart[0]["price"] = 500
            reply.text = site.cart_html()
        elif fault == "extra":
            site.cart.append(dict(line(), type="2"))
            reply.text = site.cart_html()
        elif fault == "guest":
            site.logged_in = False
            reply.text = site.cart_html()
        else:
            before, after = {
                "missing": ("sepettenCikar", "unrecognized"),
                "qty": ('value="1"', 'value="0"'),
                "wrong_face": ("250 TL App Store Card", "500 TL App Store Card"),
                "type": ('data-productType="1"', 'data-productType="2"'),
                "total": ("genelToplam", "unrecognized"),
                "due": ("</body>", '<div class="indirimgenelToplam">9000 TL</div></body>'),
            }[fault]
            reply.text = reply.text.replace(before, after)

    intercept(site, "/sepetim", modify)
    result, _, _ = buy(site, max_total=0)
    assert not site.posts(ORDER) and not result.paid and not site.paid_topups


def test_preparation_is_read_only_and_does_not_launch_unneeded_browser():
    site = FakeSite(balance=3000)
    site.cart = [line("10433", 500)]
    session, state = make_session(site)
    work = flow.prepare(session, open_browser=True, estimated_total=250)
    assert work and not work["cleared"]
    assert site.cart == [line("10433", 500)] and all(method == "GET" for method, _, _ in site.log)
    assert state["browser_launches"] == 0


def test_unchanged_cart_reuses_verified_line_and_does_not_write_before_order():
    site = FakeSite()
    site.cart = [line()]
    result, _, _ = buy(site)
    assert result.status == "success"
    assert [p for m, p, _ in site.log if m == "POST"] == [ORDER]


def test_clear_off_leaves_foreign_cart_intact():
    site = FakeSite()
    site.cart = [line("10433", 500)]
    result, _, _ = buy(site, clear_cart=False)
    assert result.status == "failed" and site.cart == [line("10433", 500)]
    assert all(m == "GET" for m, _, _ in site.log)


def test_warm_cart_is_revalidated_before_reuse():
    site = FakeSite()
    site.cart = [line()]
    session, _ = make_session(site)
    prepared = flow.prepare(session)
    site.cart = [line("10433", 500)]
    result, _, _ = buy(site, session=session, prepared=prepared)
    assert result.status == "success" and site.orders[0]["items"] == [line()]


def test_custom_cached_id_and_price_cannot_change_requested_amount():
    site = FakeSite()
    custom = api.find_custom_item(api.parse_catalog_html(site.category_html()), 375)
    custom["tutar"] = "1000.0"
    result, _, _ = buy(site, amount=375, quick_item=custom)
    assert result.status == "success" and len(site.posts(ORDER)) == 1 and site.orders[0]["total"] == 375


def test_ambiguous_order_reply_cannot_be_reported_as_unpaid():
    site = FakeSite()
    site.order_reply = {"msg": "processing"}
    result, _, _ = buy(site)
    assert len(site.posts(ORDER)) == 1 and result.status == "unknown" and result.paid


@pytest.mark.parametrize("status", [True, False, None, "processing", 0.4, 1.3, 3, "01"])
def test_unexpected_status_with_tokenref_does_not_authorize_a_retry(status):
    site = FakeSite()
    site.order_reply = {"status": status, "tokenref": "new"}
    result, _, _ = buy(site)
    assert result.status == "unknown" and result.paid
    assert len(site.posts(ORDER)) == 1


def test_token_rotation_on_success_never_replays_order():
    site = FakeSite()
    intercept(site, ORDER, lambda r: setattr(r, "text", '{"status":1,"tokenref":"new"}'))
    result, _, _ = buy(site)
    assert result.status == "success" and len(site.posts(ORDER)) == 1


@pytest.mark.parametrize("received", [True, False])
def test_add_connection_lost_only_reads_back_cart(received):
    site = FakeSite()

    def lose_response(reply):
        if not received:
            site.cart.clear()
        raise api.TransportError("response lost")

    intercept(site, ADD, lose_response)
    result, _, _ = buy(site)
    assert result.status == ("success" if received else "failed")
    assert len(site.posts(ADD)) == 1 and len(site.posts(ORDER)) == int(received)


def test_cancel_interrupts_read_retry(clock):
    site = FakeSite()
    site.server_errors["/sepetim"] = 4
    session, _ = make_session(site)
    session.retry_scale = 1

    class Stop(shop_mod.Interaction):
        def cancelled(self):
            return clock.slept >= 0.25

    request = shop_mod.PurchaseRequest(amount=250, quantity=1, pay_mode="balance", dry_run=False)
    result = flow.run_purchase(session, request, Stop())
    assert result.status == "cancelled" and clock.slept == 0.25
    assert len(site.log) == 1 and not site.posts(ADD)


def test_order_is_not_replayed_after_a_redirect_or_challenge():
    site = FakeSite()
    site.order_reply = {"msg": "processing"}

    def challenge(reply):
        reply.status = 403
        reply.headers["cf-mitigated"] = "challenge"

    intercept(site, ORDER, challenge)
    result, _, _ = buy(site)
    assert len(site.posts(ORDER)) == 1 and result.status == "unknown"


def test_refused_order_after_topup_reports_paid_and_stops():
    site = FakeSite(balance=100)
    site.auto_complete = False
    site.order_reply = {"status": 0, "msg": "limit"}
    result, _, _ = buy(site, pay_mode="card")
    assert result.paid and result.status == "unknown" and "limit" in result.message
    assert len(site.posts(ORDER)) == 1 and site.paid_topups == [150]
