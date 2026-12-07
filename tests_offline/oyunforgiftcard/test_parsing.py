"""
用真实网站页面（裁剪过）测试解析：购物车、分类页、挑商品、质询识别。
"""
import sys

api = sys.modules["oyunforgiftcard_offline.api"]
shop = sys.modules["oyunforgiftcard_offline.shop"]


def test_real_guest_cart_with_item(fixture_text):
    cart = api.parse_cart_html(fixture_text("cart_guest_item.html"))
    assert cart.logged_in is False and cart.mode == "guest"
    assert cart.csrf == "a1e153530b57f7d5f68c9331fedd4da2"
    assert cart.total == 3500.0 and cart.pay_total == 3500.0
    assert cart.balance is None
    # 页面脚本里提到 stokUyariVer / giftInput / siparisTamamla，不代表页面上真有
    assert not cart.stock_problem and not cart.needs_input
    assert len(cart.items) == 1
    item = cart.items[0]
    assert (item.key, item.product_id, item.product_type, item.qty, item.price) == ("11811-1", "11811", "1", 2, 1750.0)
    assert item.name == "1750 TL App Store Card"
    assert cart.find("11811") is item and cart.find("11812") is None


def test_logged_in_cart_button_and_balance():
    page = ('<meta name="csrf_token" content="t1"><div class="sepetDetail"></div>'
            '<div class="float-right genelToplam ">1750.00 TL</div>'
            '<div class="alisverisTamamlaRealDiv"> <button type="button" class="btn checkCart odmbttn '
            'alisVerisiTamamlaOdemeYap">Ödeme Yap</button></div>'
            '<script>var userPrice = parseFloat("1650.00");</script>')
    cart = api.parse_cart_html(page)
    assert cart.logged_in is True and cart.mode == "topup"
    assert cart.balance == 1650.0 and cart.total == 1750.0
    assert cart.topup_amount() == 100.0
    enough = page.replace("odmbttn alisVerisiTamamlaOdemeYap", "siparisTamamla alisVerisiTamamla")
    assert api.parse_cart_html(enough).mode == "order"


def test_discounted_total_is_what_is_due():
    page = ('<div class="genelToplam">500.00 TL</div><div class="indirimgenelToplam">450.00 TL</div>'
            '<div class="alisverisTamamlaRealDiv"><button class="siparisTamamla">x</button></div>'
            '<script>var userPrice = parseFloat("100");</script>')
    cart = api.parse_cart_html(page)
    assert cart.total == 500.0 and cart.due == 450.0 and cart.topup_amount() == 350.0


def test_stock_warning_and_required_input_are_detected():
    page = ('<div class="sepetItem"><div class="stokUyariVer">Stokta yok</div><input class="giftInput"></div>'
            '<div class="alisverisTamamlaRealDiv"><button class="siparisTamamla">x</button></div>')
    cart = api.parse_cart_html(page)
    assert cart.stock_problem and cart.needs_input


def test_real_category_page(fixture_text):
    items = api.parse_catalog_html(fixture_text("category.html"))
    ids = [item["id"] for item in items]
    # 页面脚本里的模板（data-id='__id__'）不算
    assert "__id__" not in ids
    assert ids[:3] == ["10161", "10159", "10160"]
    table = shop.parse_catalog(items)
    assert table[250]["id"] == "10160" and table[1750]["id"] == "11811" and table[100]["price"] == 100.0
    # 「100 - 2000 TL」自定义金额卡不在固定面额表里，但能用来买 375
    assert all(value["id"] != "10161" for value in table.values())
    custom = api.find_custom_item(items, 375)
    assert custom["id"] == "10161" and custom["tutar"] == "375.0" and custom["price"] == 375.0
    assert api.find_custom_item(items, 5000) is None


def test_challenge_detection():
    assert api.is_challenge(403, "<html><head><title>Just a moment...</title>", {})
    assert api.is_challenge(200, "", {"cf-mitigated": "challenge"})
    assert not api.is_challenge(403, "Forbidden", {})
    assert not api.is_challenge(200, "<title>Just a moment</title>", {})


def test_page_codes_ignores_scripts_and_reads_inputs():
    page = ('<script>var token = "XABCDEFGHIJKLMNO";</script><p>Kod: XQWERTYUIOPASDFG</p>'
            '<input value="XZXCVBNMLKJHGFDS" readonly>')
    assert api.page_codes(page) == ["XQWERTYUIOPASDFG", "XZXCVBNMLKJHGFDS"]


def test_sanitize_page_removes_codes_and_card_numbers():
    page = '<p>XQWERTYUIOPASDFG 4242 4242 4242 4242</p><input value="secret">'
    clean = api.sanitize_page(page)
    assert "XQWERTY" not in clean and "4242" not in clean and "secret" not in clean
