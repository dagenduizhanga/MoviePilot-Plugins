"""
第二轮检查补的测试：清空购物车要核对、预热后又被加进来的商品、网络中断不误报失败、银行卡并行启动浏览器。
"""
import sys

from fake_site import FakeSite
from test_purchase import buy, make_session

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
