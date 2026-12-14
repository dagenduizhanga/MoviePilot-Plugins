"""
购买流程（离线）：直连 + 内存模拟网站；银行卡付款用假的浏览器。
"""
import sys

import pytest

from fake_site import FakeShop, FakeSite, FakeTransport

flow = sys.modules["oyunforgiftcard_offline.flow"]
shop_mod = sys.modules["oyunforgiftcard_offline.shop"]
PurchaseRequest = shop_mod.PurchaseRequest
StepRecorder = shop_mod.StepRecorder
Interaction = shop_mod.Interaction


class Known:
    def __init__(self, codes=()):
        self.codes = set(codes)

    def __contains__(self, code):
        return code in self.codes


def make_session(site, shop_outcome="success", direct=True):
    recorder = StepRecorder(None, lambda text: None)
    state = {"browser_launches": 0, "shop": None}

    def browser_factory(cookies):
        state["browser_launches"] += 1
        state["shop"] = FakeShop(site, recorder, outcome=shop_outcome)
        return object(), (lambda: None), state["shop"]

    session = flow.Session("https://www.oyunfor.com", recorder,
                           http_factory=(lambda: FakeTransport(site, "http")) if direct else None,
                           browser_factory=browser_factory,
                           page_transport=lambda shop: FakeTransport(site, "browser"), retry_scale=0)
    return session, state


def buy(site, amount=250, quantity=1, pay_mode="balance", dry_run=False, max_total=5000.0, quick_item=None,
        known=(), shop_outcome="success", clear_cart=True, direct=True, login=None, prepared=None, session=None):
    if session is None:
        session, state = make_session(site, shop_outcome, direct)
    else:
        state = None
    request = PurchaseRequest(amount=amount, quantity=quantity, pay_mode=pay_mode, dry_run=dry_run,
                              max_total=max_total, quick_item=quick_item, known_codes=Known(known))
    result = flow.run_purchase(session, request, Interaction(), login=login, clear_cart=clear_cart, prepared=prepared)
    return result, session, state


def test_balance_purchase_without_browser():
    site = FakeSite(balance=1000)
    result, session, state = buy(site, amount=250)
    assert result.status == "success", result.message
    assert len(result.codes) == 1 and result.codes == site.orders[0]["codes"]
    assert result.total == 250.0 and result.paid_by == "balance" and result.paid
    assert state["browser_launches"] == 0
    assert site.balance == 750.0 and site.cart == []
    assert site.posts("/basket/addBasket")[0]["productID"] == "10160"
    assert len(site.posts("/orders/siparisTamamla")) == 1


def test_dry_run_never_places_order():
    site = FakeSite(balance=1000)
    result, _, state = buy(site, amount=250, dry_run=True)
    assert result.status == "dry_run" and "Alışverişi Tamamla" in result.message and "付款前一步" in result.message
    assert not site.posts("/orders/siparisTamamla") and site.balance == 1000
    assert state["browser_launches"] == 0


def test_old_codes_are_not_reported_as_new():
    site = FakeSite(balance=1000)
    buy(site, amount=100)
    first = list(site.orders[0]["codes"])
    # 插件没记过第一次的码（比如是在网站上手动买的）：靠下单前的「已购商品」页基线排除
    result, _, _ = buy(site, amount=100)
    assert result.status == "success"
    assert result.codes == site.orders[0]["codes"] and result.codes != first


def test_user_case_card_mode_with_partial_balance_tops_up_difference():
    """截图里的情况：余额 1650、买 1750 TL、银行卡。以前误判「应付 100 明显低于商品价格」；现在补 100 TL 后取码"""
    site = FakeSite(balance=1650)
    result, session, state = buy(site, amount=1750, pay_mode="card")
    assert result.status == "success", result.message
    assert result.total == 1750.0 and result.charge == 100.0 and result.paid_by == "card"
    assert site.paid_topups == [100.0]
    assert state["shop"].filled_card and state["shop"].clicked_pay
    assert result.codes == site.orders[0]["codes"]
    assert site.orders[0]["method"] == "kart"
    # 网站已经自动下单：插件不能再下一次
    assert not site.posts("/orders/siparisTamamla")


def test_card_topup_credited_but_not_ordered_plugin_completes_with_balance():
    site = FakeSite(balance=1650)
    site.auto_complete = False
    result, _, _ = buy(site, amount=1750, pay_mode="card")
    assert result.status == "success", result.message
    assert site.paid_topups == [100.0]
    assert len(site.posts("/orders/siparisTamamla")) == 1
    assert site.balance == 0.0 and len(site.orders) == 1


def test_card_dry_run_stops_at_card_page():
    site = FakeSite(balance=1650)
    result, _, state = buy(site, amount=1750, pay_mode="card", dry_run=True)
    assert result.status == "dry_run" and "100.00" in result.message
    assert not state["shop"].filled_card and not state["shop"].clicked_pay and site.paid_topups == []


def test_card_mode_with_enough_balance_uses_balance_without_browser():
    site = FakeSite(balance=5000)
    result, _, state = buy(site, amount=1750, pay_mode="card")
    assert result.status == "success" and result.paid_by == "balance"
    assert state["browser_launches"] == 0 and site.paid_topups == []


def test_card_declined_is_failure_not_paid():
    site = FakeSite(balance=100)
    result, _, _ = buy(site, amount=250, pay_mode="card", shop_outcome="failed")
    assert result.status == "failed" and not result.paid and "reddedildi" in result.message


def test_card_unknown_outcome_never_says_failed():
    site = FakeSite(balance=100)
    result, _, _ = buy(site, amount=250, pay_mode="card", shop_outcome="unknown")
    assert result.status == "unknown" and result.paid


def test_card_paid_but_site_never_completes(clock):
    site = FakeSite(balance=1650)
    site.auto_complete = False
    site.order_reply = None

    original = site.handle

    def handle(method, path, data, via):
        # 付款后购物车一直显示「Ödeme Yap」（钱没到账）
        if path.rstrip("/") == "/sepetim" and site.paid_topups:
            site.balance = 1650
        return original(method, path, data, via)

    site.handle = handle
    result, _, _ = buy(site, amount=1750, pay_mode="card")
    assert result.status == "unknown" and result.paid and "不要重复付款" in result.message
    assert not site.posts("/orders/siparisTamamla")


def test_balance_mode_insufficient_balance_stops_before_paying():
    site = FakeSite(balance=100)
    result, _, state = buy(site, amount=250)
    assert result.status == "insufficient" and "100.00" in result.message
    assert not site.posts("/orders/siparisTamamla") and state["browser_launches"] == 0


def test_site_rejects_order_with_its_own_message():
    site = FakeSite(balance=1000)
    site.order_reply = {"status": 0, "msg": "Satın alma yapabilmek için telefon numaranızı doğrulamanız gerekmektedir."}
    result, _, _ = buy(site, amount=250)
    assert result.status == "failed" and not result.paid
    assert "telefon numaranızı" in result.message and "账户验证" in result.message


def test_expired_token_is_retried_once():
    site = FakeSite(balance=1000)
    site.token_errors = 1
    result, _, _ = buy(site, amount=250)
    assert result.status == "success"
    assert len(site.posts("/orders/siparisTamamla")) == 2


def test_cloudflare_on_direct_falls_back_to_browser():
    site = FakeSite(balance=1000)
    site.challenge_http = True
    result, _, state = buy(site, amount=250)
    assert result.status == "success"
    assert state["browser_launches"] == 1


def test_purchases_page_challenged_establishes_baseline_in_browser():
    """已购商品页直连被拦时重新核对浏览器里的购物车，避免用旧码冒充新码。"""
    site = FakeSite(balance=1000)
    site.challenge_orders_http = True
    launches_at_order = []
    original = site.handle

    def handle(method, path, data, via):
        if "siparisTamamla" in path:
            launches_at_order.append(via)
        return original(method, path, data, via)

    site.handle = handle
    result, _, state = buy(site, amount=250)
    assert result.status == "success" and result.codes == site.orders[0]["codes"]
    assert launches_at_order == ["browser"] and state["browser_launches"] == 1


def test_not_logged_in_reply_from_order_endpoint():
    site = FakeSite(balance=1000)
    site.order_reply = {"status": 2, "msg": "Üye Girişi Yapmalısınız"}
    result, _, _ = buy(site, amount=250)
    assert result.status == "login_required" and not result.paid


def test_site_520_is_retried_then_gives_up(clock):
    site = FakeSite(balance=1000)
    site.server_errors = {"/apple-store/apple-store-itunes-gift-card": 2}
    result, _, _ = buy(site, amount=250)
    assert result.status == "success"
    site = FakeSite(balance=1000)
    site.server_errors = {"/apple-store/apple-store-itunes-gift-card": 9}
    result, _, state = buy(site, amount=250)
    assert result.status == "site_error" and "520" in result.message and "稍后再试" in result.message
    assert not site.posts("/basket/addBasket") and state["browser_launches"] == 0
    site = FakeSite(balance=1000)
    site.server_errors = {"/sepetim": 9}
    result, _, _ = buy(site, amount=250)
    assert result.status == "site_error"


def test_out_of_stock_and_limit_messages():
    site = FakeSite(balance=1000)
    site.stock = False
    result, _, _ = buy(site, amount=250)
    assert result.status == "out_of_stock" and "stokta" in result.message
    site = FakeSite(balance=1000)
    site.limit_msg = "Bu üründen günlük en fazla 2 adet alabilirsiniz"
    result, _, _ = buy(site, amount=250)
    assert result.status == "limit" and "günlük" in result.message


def test_leftover_cart_is_cleared_and_quantity_two():
    site = FakeSite(balance=10000)
    site.cart = [{"id": "10433", "type": "1", "qty": 3, "price": 500.0}]
    result, _, _ = buy(site, amount=1750, quantity=2)
    assert result.status == "success"
    assert site.orders[0]["total"] == 3500.0 and len(result.codes) == 2
    assert site.posts("/basket/removeBasketProduct")[0]["productID"] == "10433-1"


def test_leftover_cart_without_clearing_stops():
    site = FakeSite(balance=10000)
    site.cart = [{"id": "10433", "type": "1", "qty": 1, "price": 500.0}]
    result, _, _ = buy(site, amount=250, clear_cart=False)
    assert result.status == "failed" and "其他商品" in result.message
    assert not site.posts("/orders/siparisTamamla")


def test_custom_amount_card():
    site = FakeSite(balance=1000)
    result, _, _ = buy(site, amount=375)
    assert result.status == "success"
    add = site.posts("/basket/addBasket")[0]
    assert add["productID"] == "10161" and add["tutar"] == "375.0"
    assert site.orders[0]["total"] == 375.0


def test_saved_id_skips_category_page_and_stale_id_falls_back():
    site = FakeSite(balance=1000)
    quick = {"id": "10160", "type": "1", "price": 250.0, "title": "250 TL App Store Card"}
    result, _, _ = buy(site, amount=250, quick_item=quick)
    assert result.status == "success"
    assert not [entry for entry in site.log if entry[1] == "/apple-store/apple-store-itunes-gift-card"]
    site.stale_ids = {"99999"}
    stale = {"id": "99999", "type": "1", "price": 250.0, "title": "250 TL App Store Card"}
    result, session, _ = buy(site, amount=250, quick_item=stale)
    assert result.status == "success", result.message
    assert session.catalog_seen  # 重新读了分类页，插件会把新编号存下来


def test_limit_checked_against_real_total():
    site = FakeSite(balance=10000)
    result, _, _ = buy(site, amount=2000, quantity=2, max_total=3000)
    assert result.status == "limit" and not site.posts("/basket/addBasket")


def test_logged_out_without_password_and_with_password():
    site = FakeSite(balance=1000, logged_in=False)
    result, _, _ = buy(site, amount=250)
    assert result.status == "login_required"
    site = FakeSite(balance=1000, logged_in=False)
    result, _, state = buy(site, amount=250, login=("user@example.com", "secret"))
    assert result.status == "success" and state["browser_launches"] == 1


def test_codes_hidden_behind_button_use_browser():
    site = FakeSite(balance=1000)
    site.hidden_codes = True
    result, _, state = buy(site, amount=250)
    assert result.status == "success" and result.codes == site.orders[0]["codes"]
    assert state["browser_launches"] == 1


def test_prepare_then_buy_reuses_connection():
    site = FakeSite(balance=1000)
    site.cart = [{"id": "10433", "type": "1", "qty": 1, "price": 500.0}]
    session, state = make_session(site)
    prepared = flow.prepare(session)
    assert prepared and not prepared["cleared"] and len(site.cart) == 1
    assert not site.posts("/basket/removeBasketProduct")
    gets_before = len([e for e in site.log if e[1] == "/sepetim"])
    result, _, _ = buy(site, amount=250, session=session, prepared=prepared)
    assert result.status == "success"
    # 非空购物车可能在确认前被修改，先重读再处理
    assert len([e for e in site.log if e[1] == "/sepetim"]) - gets_before >= 1


def test_check_account_direct():
    site = FakeSite(balance=1234.5)
    session, state = make_session(site)
    info = flow.check_account(session)
    assert info["logged_in"] is True and info["balance"] == 1234.5 and state["browser_launches"] == 0
    site = FakeSite(logged_in=False)
    session, _ = make_session(site)
    assert flow.check_account(session)["logged_in"] is False


@pytest.mark.parametrize("direct", [True, False])
def test_export_state_keeps_cookies(direct):
    site = FakeSite(balance=1000)
    session, _ = make_session(site, direct=direct)
    session.connect()
    state = session.export_state({"cookies": [{"name": "old", "value": "1", "domain": ".oyunfor.com", "path": "/"}],
                                  "origins": []})
    if direct:
        names = {cookie["name"] for cookie in state["cookies"]}
        assert {"old", "PHPSESSID"} <= names
