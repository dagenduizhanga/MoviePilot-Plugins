"""
端到端流程：真实 MoviePilot V2 宿主 + 真实 Chromium + 本地模拟 Oyunfor/支付网关/银行 3DS。
2.0 起购物车和余额下单走网站接口（不开浏览器），银行卡 / 币安在余额不够时补差额。
"""
import json
import os
import sys
import time

import pytest

from app.core.event import Event
from app.schemas.types import EventType

from .conftest import CARD, Site, codes_of, make_config, run, set_secrets, wait_idle, wait_message

OLD_CODE = "XOLDCODE00000001"
CATEGORY = "/apple-store/apple-store-itunes-gift-card"


def orders(site):
    return {int(k): v for k, v in site.state()["orders"].items()}


def added(site):
    """加入购物车的请求（POST /basket/addBasket）"""
    return [item["data"] for item in site.posts("/basket/addBasket")]


# ---------------------------------------------------------------- 余额
def test_history_write_failure_still_notifies_and_counts_once(oyun, site, monkeypatch):
    oyun.init_plugin(make_config(daily_limit=1, notify=False))
    original = oyun.save_data

    def fail_history(key, value):
        if key == "history":
            raise OSError("storage unavailable")
        return original(key, value)

    monkeypatch.setattr(oyun, "save_data", fail_history)
    assert oyun.start_purchase()[0] and wait_idle(oyun)
    assert "购买成功" in oyun.messages[-1]["title"]
    assert "暂未写入" in oyun.messages[-1]["text"]
    assert "X01001QZ1ABCDEFG" in oyun.messages[-1]["text"]
    assert "X01001QZ1ABCDEFG" not in str(oyun._history())
    assert not oyun.start_purchase()[0]
    assert len(site.posts("/orders/siparisTamamla")) == 1
    monkeypatch.setattr(oyun, "save_data", original)
    assert run(oyun, force_dry=True)["code"] == "dry_run"
    assert [h["code"] for h in oyun.get_data("history")] == ["success", "dry_run"]
    assert oyun.today_spent_count() == 1 and not oyun._pending_history


def test_code_encryption_failure_does_not_store_plaintext(oyun, site, monkeypatch):
    oyun.init_plugin(make_config(show_code=False, notify=False))
    encrypt = oyun._vault.encrypt

    def fail_codes(value, purpose):
        if purpose == "codes":
            raise OSError("encryption unavailable")
        return encrypt(value, purpose=purpose)

    monkeypatch.setattr(oyun._vault, "encrypt", fail_codes)
    record = run(oyun)
    assert record["code"] == "success" and not record["codes_enc"]
    assert "加密失败" in oyun.messages[-1]["text"]
    assert "X01001QZ1ABCDEFG" not in str(record) + str(oyun.messages)


def test_failed_thread_start_never_leaves_plugin_busy(oyun, monkeypatch):
    import threading

    def fail_start(_thread):
        raise RuntimeError("cannot start another thread")

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", fail_start)
        assert not oyun.start_purchase()[0]
        assert not oyun.start_check()[0]
        oyun.start_warmup(None)
        assert not oyun._job and not oyun._warm and not oyun._lock.locked()
    assert run(oyun, force_dry=True)["code"] == "dry_run"


def test_dry_run_balance_stops_before_paying(oyun, site):
    oyun.init_plugin(make_config(dry_run=True))
    record = run(oyun)
    assert record["code"] == "dry_run", record
    assert record["dry_run"] is True
    assert "未付款" in record["message"]
    assert record["total"] == 262.5
    state = site.state()
    assert list(orders(site)) == [1000]
    assert state["balance"] == 1500.0
    assert not site.posts("/orders/siparisTamamla")
    run_dir = oyun.get_data_path() / "runs" / record["run"]
    names = [p.name for p in run_dir.iterdir()]
    assert any(".html.enc" in n for n in names), names
    assert "steps.log.enc" in names
    assert all(n.endswith(".enc") for n in names), names


def test_balance_purchase_reveals_code_on_success_page(oyun, site):
    record = run(oyun)
    assert record["code"] == "success", record
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]
    assert record["total"] == 262.5
    assert site.state()["balance"] == 1237.5
    # 查重只存不可逆指纹，不存兑换码明文
    assert oyun.get_data("known_codes") is None and len(oyun.get_data("known_fp")) == 1
    assert "X01001QZ1ABCDEFG" not in json.dumps(oyun.get_data("known_fp"))
    final = oyun.messages[-1]
    assert "购买成功" in final["title"] and "X01001QZ1ABCDEFG" in final["text"]
    # 含兑换码的通知不写进 MoviePilot 的消息历史
    assert final.get("save_history") is False
    # 必须真的调用了下单接口
    assert len(site.posts("/orders/siparisTamamla")) == 1


@pytest.mark.parametrize("fault", ["disconnect", "redirect", "add_disconnect"])
def test_browser_post_does_not_replay_after_charge(oyun, site, monkeypatch, fault):
    """关闭直连时，同样用真实浏览器验证响应丢失后只查单。"""
    from .conftest import mock_oyunfor

    original = mock_oyunfor.Handler.send_json
    order = "/orders/siparisTamamla"
    target = "/basket/addBasket" if fault == "add_disconnect" else order

    def lose_reply(handler, data, status=200):
        if handler.path != target:
            return original(handler, data, status)
        if fault.endswith("disconnect"):
            handler.close_connection = True
        else:
            handler.send_html("redirect", 307, {"Location": order})

    monkeypatch.setattr(mock_oyunfor.Handler, "send_json", lose_reply)
    oyun.init_plugin(make_config(direct=False))
    record = run(oyun)
    assert len(site.posts(order)) == 1 and len(added(site)) == 1
    assert record["code"] == "success" and codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]
    assert site.state()["balance"] == 1237.5


def test_codes_from_newest_order_not_old_ones(oyun, site):
    site.set(success_shows_code="0")
    record = run(oyun)
    assert record["code"] == "success", record
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]
    assert OLD_CODE not in codes_of(oyun, record)


def test_quantity_two(oyun, site):
    record = run(oyun, quantity=2)
    assert record["code"] == "success", record
    assert record["total"] == 525.0
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG", "X01001QZ2ABCDEFG"]


def test_leftover_cart_is_cleared(oyun, site):
    site.set(cart="100")
    record = run(oyun)
    assert record["code"] == "success", record
    assert record["total"] == 262.5
    assert orders(site)[1001]["product"] == "250"



# ---------------------------------------------------------------- 银行卡 + 3DS
def _card(oyun, **extra):
    """银行卡模式：卡信息走保险箱（相当于在安全录入页填写）；余额为 0，整单都要用银行卡补"""
    Site.set(balance="0")
    oyun.init_plugin(make_config(pay_mode="card", **extra))
    set_secrets(oyun, **CARD)


def test_card_dry_run_reaches_gateway_without_submitting(oyun, site):
    _card(oyun, dry_run=True)
    record = run(oyun)
    assert record["code"] == "dry_run", record
    assert "银行卡页面" in record["message"]
    assert not site.posts("/paytr/pay")


def test_card_otp_wrong_then_right(oyun, site):
    _card(oyun)
    ok, message = oyun.start_purchase()
    assert ok, message
    prompt = wait_message(oyun, "付款验证")
    assert prompt, oyun.messages
    # 第一行就说清楚：要输入验证码
    assert "需要输入验证码" in prompt["title"]
    assert "/oyunfor_code" in prompt["text"]
    assert prompt["buttons"][-1][-1] == {"text": "❌ 取消购买", "callback_data": "[PLUGIN]OyunforGiftCard|cancel"}
    assert prompt.get("save_history") is False
    assert oyun._job.waiting == "otp"
    # 错误验证码：通过远程命令事件提交
    start = len(oyun.messages)
    oyun.handle_command(Event(EventType.PluginAction, {"action": "oyunforgiftcard_code", "arg_str": "111111",
                                                       "channel": None, "user": "u1"}))
    assert wait_message(oyun, "验证码错误", start=start), oyun.messages[start:]
    # 正确验证码
    ok, message = oyun.submit_code("123 456")
    assert ok, message
    assert wait_idle(oyun, 90)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "success", record
    assert record["verification"] == "otp"
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]
    assert site.state()["otp_attempts"] == 2
    posted = site.posts("/paytr/pay")[-1]["data"]
    assert posted["card_number"].replace(" ", "") == "4242424242424242"
    assert posted["expiry_month"] == "12" and posted["expiry_year"] == "2030" and posted["cvv"] == "123"
    # 填卡之后的截图仍然正常（遮挡卡号输入框）；运行文件全部加密，解密后的页面源码里也没有卡号
    run_dir = oyun.get_data_path() / "runs" / record["run"]
    steps = oyun._read_run_file(run_dir / "steps.log.enc").decode("utf-8")
    assert steps.count("截图失败") <= 1
    assert any("result-success.jpg" in p.name for p in run_dir.iterdir())
    for path in run_dir.iterdir():
        raw = path.read_bytes()
        assert path.name.endswith(".enc") and b"4242" not in raw, path.name
        if ".html" in path.name:
            text = oyun._read_run_file(path).decode("utf-8")
            assert "4242424242424242" not in text and "4242 4242 4242 4242" not in text, path.name
            assert "X01001QZ1ABCDEFG" not in text, path.name


def test_card_app_approval(oyun, site):
    site.set(acs_mode="app")
    _card(oyun)
    ok, _ = oyun.start_purchase()
    assert ok
    prompt = wait_message(oyun, "付款验证")
    # 银行卡一律按「需要输入验证码」提醒，同时说明只在 App 确认的会自动继续
    assert prompt and "需要输入验证码" in prompt["title"] and "App 里点确认" in prompt["text"], oyun.messages
    assert oyun._job.waiting == "otp"
    # 用户点了按钮（只是告知），然后在银行 App 里批准
    oyun.handle_button(Event(EventType.MessageAction, {"plugin_id": "OyunforGiftCard", "text": "approved",
                                                       "userid": "u1", "channel": None}))
    order_id = max(orders(site))
    site.approve(order_id)
    assert wait_idle(oyun, 90)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "success", record
    assert record["verification"] == "otp"
    assert codes_of(oyun, record) == [f"X{order_id:05d}QZ1ABCDEFG"]


def test_saved_card(oyun, site):
    site.set(saved_card="1", acs_mode="none", balance="0")
    oyun.init_plugin(make_config(pay_mode="card"))
    record = run(oyun)
    assert record["code"] == "success", record
    assert site.posts("/paytr/pay")[-1]["data"].get("saved") == "tok_4242"



def test_paytr_2026_page_saved_card_and_pay_button(oyun, site):
    """真实 PayTR 新页面（2026）：已保存卡是 label 包着 Radix 单选；「Ödeme Yap」是 type=button，
    class 里带 Tailwind 的「disabled:…」样式但按钮并没禁用 —— 之前被误判成禁用，报「没有找到最终的付款按钮」"""
    site.set(saved_card="1", acs_mode="none", gateway_style="paytr2026",
             cart_button="oyunfor", cart_path="/sepetim", header_cart="icon", balance="0")
    oyun.init_plugin(make_config(pay_mode="card"))
    record = run(oyun)
    assert record["code"] == "success", record
    assert site.posts("/paytr/pay")[-1]["data"].get("saved") == "tok_4242"
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]

def test_card_cancel_from_button(oyun, site):
    _card(oyun)
    ok, _ = oyun.start_purchase()
    assert ok
    assert wait_message(oyun, "付款验证")
    oyun.handle_button(Event(EventType.MessageAction, {"plugin_id": "OyunforGiftCard", "text": "cancel",
                                                       "userid": "u1", "channel": None}))
    assert wait_idle(oyun, 60)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "cancelled", record
    assert orders(site)[1001]["status"] == "Ödeme Bekleniyor"


def test_card_verify_timeout(oyun, site):
    _card(oyun)
    oyun._verify_timeout = 4
    record = run(oyun)
    assert record["code"] == "timeout", record
    assert orders(site)[1001]["status"] == "Ödeme Bekleniyor"


# ---------------------------------------------------------------- 登录
def test_login_with_password_and_sms_then_reuse_state(oyun, site):
    site.set(require_sms_login="1")
    oyun.init_plugin(make_config(dry_run=True))
    set_secrets(oyun, cookie="oyf_session=EXPIRED", username="user@example.com", password="secret")
    ok, _ = oyun.start_purchase()
    assert ok
    prompt = wait_message(oyun, "登录验证")
    assert prompt and "邮箱" in prompt["text"], oyun.messages
    oyun.submit_code("654321")
    assert wait_idle(oyun, 90)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "dry_run", record
    assert len(site.posts("/giris")) == 1
    # 登录状态加密保存，不留明文
    assert (oyun.get_data_path() / "session.enc").exists()
    assert not (oyun.get_data_path() / "storage_state.json").exists()
    assert b"oyf_session" not in (oyun.get_data_path() / "session.enc").read_bytes()
    # 第二次：沿用保存的登录状态，不再登录
    record = run(oyun)
    assert record["code"] == "dry_run", record
    assert len(site.posts("/giris")) == 1


def test_expired_cookie_without_password(oyun, site):
    set_secrets(oyun, cookie="oyf_session=EXPIRED")
    record = run(oyun)
    assert record["code"] == "login_required", record
    assert "Cookie" in record["message"]


# ---------------------------------------------------------------- 限制与保护
def test_limits_and_guards(oyun, site):
    oyun.init_plugin(make_config(max_total=100))
    assert run(oyun)["code"] == "limit"

    oyun.init_plugin(make_config())
    site.set(balance="100")
    assert run(oyun)["code"] == "insufficient"

    site.reset()
    site.set(stock="0")
    assert run(oyun)["code"] == "out_of_stock"

    # 商品页链接写 1000，页面却是 2000 TL：面额对不上就停
    site.reset()
    record = run(oyun, amount=1000, product_url=f"{site.url}{CATEGORY}/1000-tl-tutarinda-app-store-itunes-hediye-karti")
    assert record["code"] == "failed" and "2000" in record["message"], record
    assert not added(site)


def test_daily_limit_and_busy(oyun, site):
    oyun.init_plugin(make_config(daily_limit=1))
    assert run(oyun)["code"] == "success"
    ok, message = oyun.start_purchase()
    assert not ok and "每日上限" in message
    # 演练不受每日次数限制；任务进行中拒绝新的任务
    ok, message = oyun.start_purchase(force_dry=True)
    assert ok, message
    ok2, message2 = oyun.start_purchase(force_dry=True)
    assert not ok2 and "进行中" in message2
    assert wait_idle(oyun)


def test_buy_command_arguments(oyun):
    assert oyun.parse_buy_args("") == (None, "", 0, False, "")
    assert oyun.parse_buy_args("250 2") == (250, "", 2, False, "")
    assert oyun.parse_buy_args("100 x3 dry") == (100, "", 3, True, "")
    url = "https://www.oyunfor.com/apple-store/apple-store-itunes-gift-card/250-tl-tutarinda-app-store-itunes-hediye-karti"
    assert oyun.parse_buy_args(f"{url} 1") == (None, url, 1, False, "")
    assert oyun.parse_buy_args("250 99")[4]
    assert oyun.parse_buy_args("abc")[4]
    assert oyun.parse_buy_args("250") == (250, "", 1, False, "")
    for invalid in ("0", "250 0", "250 x0", "250 x2 x5", "250 2 x3"):
        assert oyun.parse_buy_args(invalid)[4], invalid


def test_buy_command_event_replies_to_sender(oyun, site):
    oyun.init_plugin(make_config(dry_run=True, notify=False))
    oyun.handle_command(Event(EventType.PluginAction, {"action": "oyunforgiftcard_buy", "arg_str": "100",
                                                       "channel": "Telegram", "user": "42"}))
    assert wait_idle(oyun, 120)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "dry_run" and record["face"] == 100 and record["total"] == 105.0, record
    assert record["trigger"] == "命令"
    # 通知关闭时，命令触发的结果仍回复给发起人
    assert oyun.messages and all(m.get("userid") == "42" for m in oyun.messages)
    assert any("演练完成" in m["title"] for m in oyun.messages)


def test_page_and_form_render(oyun, site):
    form, model = oyun.get_form()
    models = set()

    def walk(node):
        if isinstance(node, dict):
            props = node.get("props") or {}
            if props.get("model"):
                models.add(props["model"])
            for child in node.get("content") or []:
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(form)
    assert models == set(model.keys()) - {"history_days"}
    assert model["dry_run"] is True and model["pay_mode"] == "balance"
    page = oyun.get_page()
    assert "暂无记录" in json.dumps(page, ensure_ascii=False)
    run(oyun)
    text = json.dumps(oyun.get_page(), ensure_ascii=False)
    assert "X01001QZ1ABCDEFG" in text and "购买成功" in text
    assert "耗时(秒)" in text and "购买前余额" in text
    assert "data:image/jpeg;base64," not in text  # 已走直连，未启动浏览器


@pytest.mark.skipif(not os.environ.get("TEST_CHROMIUM"), reason="需要本机 Chromium 充当 CloakBrowser 内核")
def test_cloakbrowser_engine(oyun, site, monkeypatch):
    """MoviePilot v2.12+ 默认引擎：CloakBrowser（这里用本机 Chromium 代替它的定制内核）"""
    monkeypatch.delitem(sys.modules, "cloakbrowser", raising=False)
    monkeypatch.setenv("CLOAKBROWSER_BINARY_PATH", os.environ["TEST_CHROMIUM"])
    monkeypatch.setenv("CLOAKBROWSER_AUTO_UPDATE", "false")
    monkeypatch.setenv("CLOAKBROWSER_SUPPRESS_FONT_WARNING", "1")
    oyun.init_plugin(make_config(dry_run=True, direct=False))
    record = run(oyun)
    assert record["code"] == "dry_run", record
    steps = oyun._read_run_file(oyun.get_data_path() / "runs" / record["run"] / "steps.log.enc").decode("utf-8")
    assert "CloakBrowser" in steps


def test_code_sent_before_verification_page(oyun, site):
    """验证码比验证页先到（用户手快 / 短信先到），也要等输入框出现后填进去"""
    _card(oyun)
    ok, _ = oyun.start_purchase()
    assert ok
    assert oyun.submit_code("123456")[0]
    assert wait_idle(oyun, 120)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "success", record
    assert site.state()["otp_attempts"] == 1



# ---------------------------------------------------------------- 整页链接（分类页）里按面额挑商品
def _cart_posts(site):
    return added(site)


def test_listing_url_picks_card_by_amount(oyun, site):
    """商品链接填整页分类地址，按面额挑：不能点到第一张「100 - 2000 TL」自定义金额卡"""
    oyun.init_plugin(make_config(product_url=f"{site.url}{CATEGORY}", amount="100"))
    record = run(oyun)
    assert record["code"] == "success", record
    assert record["product"] == "100 TL App Store Card"
    assert record["total"] == 105.0
    assert [item["productID"] for item in _cart_posts(site)] == ["10159"]
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]


def test_listing_250_not_2500(oyun, site):
    oyun.init_plugin(make_config(product_url=f"{site.url}{CATEGORY}", amount="250"))
    record = run(oyun)
    assert record["code"] == "success", record
    assert [item["productID"] for item in _cart_posts(site)] == ["10160"]


def test_custom_amount_card(oyun, site):
    """固定面额里没有 150：用「100 - 2000 TL」自定义金额那一项，填 150"""
    oyun.init_plugin(make_config(amount="150"))
    record = run(oyun)
    assert record["code"] == "success", record
    posted = _cart_posts(site)
    assert [(item["productID"], item["tutar"]) for item in posted] == [("10161", "150.0")]
    assert record["total"] == 150.0
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]


def test_amount_not_available(oyun, site):
    oyun.init_plugin(make_config(amount="5000"))
    record = run(oyun)
    assert record["code"] == "failed", record
    assert "5000" in record["message"]
    assert not _cart_posts(site)


def test_command_url_only_uses_configured_amount_on_listing(oyun, site):
    oyun.init_plugin(make_config(amount="100", dry_run=True))
    record = run(oyun, product_url=f"{site.url}{CATEGORY}")
    assert record["code"] == "dry_run", record
    assert record["product"] == "100 TL App Store Card"


def test_single_product_page_url_and_quantity(oyun, site):
    url = f"{site.url}{CATEGORY}/250-tl-tutarinda-app-store-itunes-hediye-karti"
    oyun.init_plugin(make_config(product_url=url, amount="250"))
    record = run(oyun, quantity=2)
    assert record["code"] == "success", record
    assert record["total"] == 525.0
    assert len(codes_of(oyun, record)) == 2


def test_card_rejected_by_gateway_fails_fast(oyun, site):
    """支付页提示卡信息有误：直接判失败，不把持卡人输入框当成验证码框、也不傻等到超时"""
    _card(oyun)
    set_secrets(oyun, card_number="4000000000000002")
    record = run(oyun, timeout=90)
    assert record["code"] == "failed", record
    assert "支付页提示" in record["message"] and "hatali" in record["message"]
    assert not any("付款验证" in (m.get("title") or "") for m in oyun.messages)


# ---------------------------------------------------------------- 验证提醒的写法
def test_okx_style_app_only_confirmation(oyun, site):
    """OKX 卡：验证页上没有输入框，只能在 App 里确认。提醒仍按「需要输入验证码」，并说明 App 确认会自动继续"""
    site.set(acs_mode="okx")
    _card(oyun)
    ok, _ = oyun.start_purchase()
    assert ok
    prompt = wait_message(oyun, "付款验证")
    assert prompt and "需要输入验证码" in prompt["title"], oyun.messages
    assert "OKX" in prompt["text"] and "不用回复" in prompt["text"]
    assert prompt["buttons"][0][0]["callback_data"] == "[PLUGIN]OyunforGiftCard|approved"
    assert oyun._job.waiting == "otp"
    site.approve(max(orders(site)))
    assert wait_idle(oyun, 90)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "success" and record["verification"] == "otp", record


def test_login_code_in_six_boxes_with_retry(oyun, site):
    """Cookie 失效 → 账号密码登录 → 邮箱验证码（六个一位的框），先错一次再对"""
    site.set(require_sms_login="1", login_code_style="boxes")
    oyun.init_plugin(make_config(dry_run=True))
    set_secrets(oyun, cookie="oyf_session=EXPIRED", username="user@example.com", password="secret")
    ok, _ = oyun.start_purchase()
    assert ok
    prompt = wait_message(oyun, "登录验证")
    assert prompt, oyun.messages
    start = len(oyun.messages)
    oyun.submit_code("111111")
    assert wait_message(oyun, "验证码不对", start=start), oyun.messages[start:]
    oyun.submit_code("654321")
    assert wait_idle(oyun, 90)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "dry_run", record
    # 账号不能出现在日志 / 步骤记录里
    steps = oyun._read_run_file(oyun.get_data_path() / "runs" / record["run"] / "steps.log.enc").decode()
    assert "user@example.com" not in steps


# ---------------------------------------------------------------- 没有口令 / 旧版本迁移
def test_without_secret_nothing_is_stored(oyun, site, monkeypatch):
    from app.plugins.oyunforgiftcard.vault import VaultError

    monkeypatch.delenv("OYUNFOR_SECRET", raising=False)
    oyun.init_plugin(make_config())
    ok, message = oyun.start_purchase()
    assert not ok and "OYUNFOR_SECRET" in message
    try:
        oyun.store_secrets({"card_number": "4242424242424242"})
        raise AssertionError("没有口令时不应保存")
    except VaultError:
        pass
    form, _ = oyun.get_form()
    text = str(form)
    assert "还不能保存账号信息" in text and "OYUNFOR_SECRET=" in text


def test_legacy_plaintext_is_migrated_and_wiped(oyun, site):
    """旧版本把 Cookie / 卡号明文放在配置里、登录状态和兑换码明文落盘：升级后全部加密并清除明文"""
    data_path = oyun.get_data_path()
    (data_path / "storage_state.json").write_text(json.dumps({"cookies": [], "origins": []}))
    oyun.save_data("known_codes", ["XOLDCODE00000001"])
    oyun.save_data("history", [{"date": "2026-01-01 00:00:00", "code": "success", "codes": ["XOLDCODE00000001"]}])
    legacy = make_config(cookie="oyf_session=VALID", card_number="4242 4242 4242 4242", card_cvv="123",
                         card_expiry="12/30", password="secret", username="user@example.com", verify_code="")
    oyun.update_config(legacy)
    oyun.init_plugin(legacy)
    config = oyun.get_config()
    for key in ("cookie", "card_number", "card_cvv", "card_expiry", "password", "username", "verify_code"):
        assert key not in config, key
    assert oyun.read_secrets()["card_number"] == "4242424242424242"
    assert not (data_path / "storage_state.json").exists() and (data_path / "session.enc").exists()
    assert oyun.get_data("known_codes") is None and len(oyun.get_data("known_fp")) == 1
    history = oyun.get_data("history")
    assert history[0]["codes"] == [] and codes_of(oyun, history[0]) == ["XOLDCODE00000001"]
    assert "XOLDCODE00000001" not in json.dumps(history)



def test_bank_page_needs_send_code_click_and_early_code(oyun, site):
    """银行验证页要先点「Kod Gönder」才出现输入框；验证码比输入框先到也要等着填进去"""
    site.set(acs_mode="request")
    _card(oyun)
    ok, _ = oyun.start_purchase()
    assert ok
    prompt = wait_message(oyun, "付款验证")
    assert prompt and "需要输入验证码" in prompt["title"], oyun.messages
    oyun.submit_code("123456")
    assert wait_idle(oyun, 90)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "success", record
    assert len(site.posts("/acs/request")) == 1 and site.state()["otp_attempts"] == 1



# ---------------------------------------------------------------- 真实分类页的几种写法



# ---------------------------------------------------------------- 购物车 → 结算的几种写法
def test_icon_only_cart_link_and_other_cart_path(oyun, site):
    """页头只有购物车图标（没有文字），购物车地址也不是 /sepet"""
    site.set(header_cart="icon", cart_path="/sepetim")
    record = run(oyun)
    assert record["code"] == "success", record
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]




def test_oyunfor_cart_enough_balance_order_button_not_clicked_in_dry_run(oyun, site):
    """真实购物车、余额够：按钮是「Alışverişi Tamamla」(.siparisTamamla)，点了直接用余额下单。
    演练停在它前面；实买时它就是付款按钮"""
    site.set(cart_button="oyunfor", cart_path="/sepetim", header_cart="icon")
    oyun.init_plugin(make_config(dry_run=True))
    record = run(oyun)
    assert record["code"] == "dry_run", record
    assert "付款前一步" in record["message"] and "Alışverişi Tamamla" in record["message"], record
    assert record["total"] == 262.5
    assert not site.posts("/orders/siparisTamamla") and site.state()["balance"] == 1500.0
    oyun.init_plugin(make_config())
    record = run(oyun)
    assert record["code"] == "success", record
    assert len(site.posts("/orders/siparisTamamla")) == 1
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]


def test_oyunfor_cart_enough_balance_card_mode_uses_balance(oyun, site):
    """余额够付时网站只给「Alışverişi Tamamla」（用余额下单）：设置的是银行卡也直接用余额买，不进银行卡页面"""
    site.set(cart_button="oyunfor", cart_path="/sepetim", header_cart="icon")
    oyun.init_plugin(make_config(pay_mode="card", dry_run=True))
    set_secrets(oyun, **CARD)
    record = run(oyun)
    assert record["code"] == "dry_run" and "余额够付" in record["message"], record
    assert not site.posts("/orders/siparisTamamla") and not site.posts("/payment/paymentSender")
    oyun.init_plugin(make_config(pay_mode="card"))
    record = run(oyun)
    assert record["code"] == "success", record
    assert record["pay_mode"] == "balance"
    assert len(site.posts("/orders/siparisTamamla")) == 1 and not site.posts("/payment/paymentSender")
    assert not site.posts("/paytr/pay")
    result = [m for m in oyun.messages if "购买成功" in (m.get("title") or "")][-1]
    assert "余额够付，直接用余额支付，没有刷卡" in result["text"]


def test_oyunfor_cart_enough_balance_binance_mode_uses_balance(oyun, site):
    site.set(cart_button="oyunfor", cart_path="/sepetim", header_cart="icon")
    oyun.init_plugin(make_config(pay_mode="binance"))
    record = run(oyun)
    assert record["code"] == "success", record
    assert record["pay_mode"] == "balance" and len(site.posts("/orders/siparisTamamla")) == 1


def test_oyunfor_cart_short_balance_goes_to_topup_page(oyun, site):
    """真实购物车、余额不够：按钮是「Ödeme Yap」，只跳到 /profil/odemeyap/<差额> 补差额页（不下单）；
    选「Kredi Kartı」→ 付款渠道 →「Ödeme Yap」在新标签页打开 PayTR，演练停在卡表单前"""
    site.set(cart_button="oyunfor", cart_path="/sepetim", header_cart="icon", balance="0")
    _card(oyun, dry_run=True)
    record = run(oyun)
    assert record["code"] == "dry_run", record
    assert "银行卡页面" in record["message"], record
    assert record["total"] == 262.5
    assert any(item["path"] == "/profil/odemeyap/262/50" for item in site.state()["log"])
    assert len(site.posts("/payment/paymentSender")) == 1
    assert site.posts("/payment/paymentSender")[0]["data"]["method"] == "kart"
    assert not site.posts("/paytr/pay") and not site.posts("/orders/siparisTamamla")



# ---------------------------------------------------------------- 网站出错
def test_cloudflare_520_is_retried(oyun, site):
    """Oyunfor 偶尔返回 Cloudflare 520（源服务器出错）：等一会儿重试，恢复后照常购买"""
    site.set(cf_error_left="2")
    record = run(oyun)
    assert record["code"] == "success", record
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]


def test_cloudflare_520_keeps_failing(oyun, site):
    """一直 520：重试几次后停下，说明是网站的问题；不会把错误页标题当成商品名，也不会加购物车"""
    site.set(cf_error_left="9")
    oyun.init_plugin(make_config(dry_run=True))
    record = run(oyun)
    assert record["code"] == "site_error", record
    assert "520" in record["message"] and "稍后再试" in record["message"], record
    assert "Web server" not in (record.get("product") or "")
    assert not added(site)


# ---------------------------------------------------------------- 机器人选面额
def _button(event_text, **extra):
    data = {"plugin_id": "OyunforGiftCard", "text": event_text, "channel": "Telegram", "userid": "42"}
    data.update(extra)
    return Event(EventType.MessageAction, data)


def _callbacks(message):
    return [b.get("callback_data", "").split("|", 1)[-1] for row in message.get("buttons") or [] for b in row]


def test_bot_buy_without_args_shows_amount_menu(oyun, site):
    """/oyunfor_buy 不带参数：不直接买，发面额按钮（超过单笔上限的面额不显示）"""
    oyun.init_plugin(make_config(max_total=1000))
    oyun.handle_command(Event(EventType.PluginAction, {"action": "oyunforgiftcard_buy", "arg_str": "",
                                                       "channel": "Telegram", "user": "42"}))
    assert oyun._job is None
    menu = oyun.messages[-1]
    assert "选择面额" in menu["title"] and menu["userid"] == "42"
    assert _callbacks(menu) == ["pick:100:1", "pick:250:1", "pick:500:1", "pick:1000:1", "nobuy"]


def test_bot_pick_confirm_then_dry_run(oyun, site):
    """点面额 → 确认消息（可改数量）→ 点「演练」才开始；演练模式下主按钮也是演练"""
    oyun.init_plugin(make_config(dry_run=True, notify=False))
    oyun.handle_button(_button("pick:100:2"))
    assert oyun._job is None
    confirm = oyun.messages[-1]
    assert "确认购买" in confirm["title"] and "100 TL App Store 卡 × 2" in confirm["text"]
    assert "演练模式" in confirm["text"]
    go = [c for c in _callbacks(confirm) if c.startswith("dry:100:2:")]
    assert go and not [c for c in _callbacks(confirm) if c.startswith("buy:")]
    oyun.handle_button(_button("pick:100:1"))
    go = [c for c in _callbacks(oyun.messages[-1]) if c.startswith("dry:100:1:")][0]
    oyun.handle_button(_button(go))
    assert wait_idle(oyun, 120)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "dry_run" and record["face"] == 100 and record["trigger"] == "按钮", record
    assert all(m.get("userid") == "42" for m in oyun.messages)


def test_bot_expired_or_bad_buy_button_does_not_buy(oyun, site):
    oyun.handle_button(_button("buy:100:1:1"))          # 1970 年的时间戳 = 过期
    assert oyun._job is None and "过期" in oyun.messages[-1]["text"]
    assert "选择面额" in oyun.messages[-1]["title"]
    oyun.handle_button(_button("buy:100:1"))            # 没有时间戳
    assert oyun._job is None
    oyun.handle_button(_button("buy:5000:1:ffffffffff"))  # 面额超范围
    assert oyun._job is None and "100~2000" in oyun.messages[-1]["text"]
    assert not added(site)


def test_confirm_only_once_for_correct_user_quantity_and_mode(oyun, site):
    oyun.handle_button(_button("pick:250:1"))
    buttons = _callbacks(oyun.messages[-1])
    go = next(c for c in buttons if c.startswith("buy:"))
    dry = next(c for c in buttons if c.startswith("dry:"))
    assert len(f"[PLUGIN]OyunforGiftCard|{go}".encode()) <= 64
    oyun.handle_button(_button(go, userid="99"))
    oyun.handle_button(_button(go.replace(":1:", ":2:")))
    oyun.handle_button(_button(go.replace(":250:", ":500:")))
    assert not oyun.get_data("history") and not added(site)
    oyun.handle_button(_button(go))
    assert wait_idle(oyun, 30)
    oyun.handle_button(_button(go))
    oyun.handle_button(_button(dry))
    assert wait_idle(oyun, 30)
    assert len(oyun.get_data("history")) == 1
    assert len(site.posts("/orders/siparisTamamla")) == 1 and len(added(site)) == 1
    assert oyun.get_data("history")[0]["elapsed"] >= 0


def test_confirmation_cannot_be_consumed_concurrently(oyun):
    from concurrent.futures import ThreadPoolExecutor
    reply = {"channel": "Telegram", "userid": "42"}
    stamp = oyun._issue_confirmation(reply, 250, 1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = list(pool.map(lambda _: oyun._consume_confirmation(reply, stamp, "buy", 250, 1), range(32)))
    assert sum(attempts) == 1
    stamp = oyun._issue_confirmation(reply, 250, 1)
    oyun.init_plugin(make_config(pay_mode="card"))
    assert not oyun._consume_confirmation(reply, stamp, "buy", 250, 1)


def test_cancel_warmup_keeps_cart_and_rejects_stale_confirmation(oyun, site):
    site.set(cart="100")
    oyun.handle_button(_button("pick:250:1"))
    go = next(c for c in _callbacks(oyun.messages[-1]) if c.startswith("buy:"))
    until = time.monotonic() + 10
    while not site.state()["log"] and time.monotonic() < until:
        time.sleep(0.05)
    assert site.state()["log"] and "预热" in oyun.start_check()[1]
    oyun.handle_button(_button("nobuy"))
    assert wait_idle(oyun, 15)
    oyun.handle_button(_button(go))
    assert not oyun._job and not oyun.get_data("history")
    assert site.state()["cart"] == [{"product": "100", "qty": 1}]
    assert all(item["method"] == "GET" for item in site.state()["log"])


def test_status_shows_progress_without_second_task(oyun, site):
    from app.plugins.oyunforgiftcard import _Job
    reply = {"channel": "Telegram", "userid": "42"}
    job = _Job("purchase", "命令", reply)
    job.waiting = "otp"
    oyun._job = job
    try:
        ok, current = oyun.start_check(reply)
        assert ok and "银行卡验证" in current and "秒" in current
        ok, outsider = oyun.start_check(dict(reply, userid="2"))
        assert not ok and "银行卡验证" not in outsider
        assert oyun._job is job and not site.state()["log"]
    finally:
        oyun._job = None


def test_status_reminds_user_of_incomplete_purchase_without_code(oyun, site):
    oyun.init_plugin(make_config(daily_limit=3))
    oyun.save_data("history", [
        {"date": oyun._now_str(), "code": "partial", "status": "已付款·部分取码", "codes": [OLD_CODE]},
        {"date": oyun._now_str(), "code": "dry_run", "dry_run": True},
    ])
    assert oyun.start_check({"userid": "42", "source": "tg1"})[0] and wait_idle(oyun, 30)
    response = oyun.messages[-1]
    assert "1/3" in response["text"] and "部分取码" in response["text"]
    assert "/profil/aldiklarim" in response["text"] and OLD_CODE not in str(response)
    assert response["source"] == "tg1"
    assert not any(entry["method"] == "POST" for entry in site.state()["log"])


def test_only_originating_conversation_controls_chat_purchase(oyun, site):
    from app.plugins.oyunforgiftcard import _Job, _PluginInteraction

    reply = {"channel": "Telegram", "userid": "42", "source": "tg1"}
    job = _Job("purchase", "命令", reply)
    job.waiting = "otp"
    oyun._job = job
    try:
        oyun.handle_button(_button("cancel", userid="9", source="tg1"))
        oyun.handle_button(_button("approved", source="tg2"))
        oyun.handle_button(_button("plugin_input|code", source="tg2", input_text="000000"))
        oyun.handle_command(Event(EventType.PluginAction, {"action": "oyunforgiftcard_code", "user": "9",
                            "channel": "Telegram", "source": "tg1", "arg_str": "000000"}))
        assert not job.cancel.is_set() and job.inbox.empty()
        oyun.handle_button(_button("approved", source="tg1"))
        assert job.inbox.get_nowait() == "ok"
        _PluginInteraction(oyun, job).interaction_done()
        assert not job.waiting
        assert not site.state()["log"]
    finally:
        oyun._job = None


def test_confirmation_shows_separate_face_value_and_cached_price(oyun, site):
    oyun._save_catalog([{"id": "10160", "name": "250 TL App Store Card", "type": "1", "price": "262.50"}])
    oyun.handle_button(_button("pick:250:2"))
    text = oyun.messages[-1]["text"]
    assert "面额合计 500 TL" in text and "参考总价 525.00 TL" in text and "购物车为准" in text
    oyun.handle_button(_button("nobuy"))
    assert wait_idle(oyun, 20)
    assert not site.posts("/basket/addBasket")


def test_unsafe_product_link_is_rejected_before_cart_access(oyun, site):
    for url in ("https://other.example/x", "https://www.oyunfor.com@other.example/x", "http://[", "//other.example"):
        assert not oyun.start_purchase(product_url=url)[0]
    assert not site.state()["log"]
    record = run(oyun, product_url=f"{site.url}{CATEGORY}?tracking=sample-secret", force_dry=True)
    assert record["code"] == "dry_run" and "sample-secret" not in str(record) + str(oyun.messages)


def test_stale_price_stops_and_only_invalidates_affected_item(oyun, site):
    _real_listing(site)
    oyun._save_catalog([{"id": "10160", "name": "250 TL App Store Card", "type": "1", "price": "250.00"},
                        {"id": "10159", "name": "100 TL App Store Card", "type": "1", "price": "102.50"}])
    result = run(oyun, amount=250)
    assert result["code"] == "failed" and "262.50" in result["message"]
    assert 250 not in oyun._catalog_table() and 100 in oyun._catalog_table()
    assert not site.posts("/orders/siparisTamamla")
    assert run(oyun, amount=250, force_dry=True)["total"] == 262.5
    assert oyun._catalog_table()[250]["price"] == 262.5
    assert not site.posts("/orders/siparisTamamla")


def test_fresh_custom_amount_cache_skips_category(oyun, site):
    first = run(oyun, amount=375, force_dry=True)
    assert first["total"] == 375
    site.reset()
    second = run(oyun, amount=415)
    assert second["code"] == "success" and second["total"] == 415
    assert not [e for e in site.state()["log"] if e["path"] == CATEGORY]
    assert added(site)[0]["tutar"] == "415.0"


def test_catalog_write_failure_does_not_replace_paid_result(oyun, site, monkeypatch):
    def fail(items):
        raise OSError("read-only test cache")

    monkeypatch.setattr(oyun, "_save_catalog", fail)
    record = run(oyun)
    assert record["code"] == "success" and codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]
    assert len(site.posts("/orders/siparisTamamla")) == 1


def test_verification_message_hides_card(oyun):
    """验证提醒里不再写「如 OKX」，页面摘要里的卡号片段打码"""
    from app.plugins.oyunforgiftcard import _Job
    job = _Job("purchase", "命令", {"channel": "Telegram", "userid": "42"})
    oyun.notify_verification(job, "otp", "mastercard identity check paytr try 102.50 533171*****1307 verify")
    text = oyun.messages[-1]["text"]
    assert "OKX" not in text and "533171" not in text and "1307" not in text
    assert "102.50" in text


@pytest.mark.parametrize("card", ["533171*****1307", "4242 42** **** 4242", "4242 4242 4242 4242", "**** **** **** 1307"])
def test_mask_card_keeps_adjacent_amount(oyun, card):
    from app.plugins.oyunforgiftcard.shop import mask_card_text

    assert mask_card_text(f"TRY 262,50 {card} test") == "TRY 262,50 **** test"


def test_bot_buttons_update_the_same_message(oyun, site):
    """点按钮时 MoviePilot 会带上原消息 ID：菜单 → 确认 → 开始 都在同一条消息上原地更新，结果消息才新发"""
    oyun.init_plugin(make_config(dry_run=True, notify=False))
    origin = {"source": "tg1", "original_message_id": 555, "original_chat_id": 42}

    def edited(message):
        return (message.get("original_message_id") == 555 and message.get("original_chat_id") == "42"
                and bool(message.get("buttons")))

    oyun.handle_button(_button("pick:100:1", **origin))
    confirm = oyun.messages[-1]
    assert "确认购买" in confirm["title"] and edited(confirm)
    oyun.handle_button(_button("menu", **origin))
    assert "选择面额" in oyun.messages[-1]["title"] and edited(oyun.messages[-1])
    oyun.handle_button(_button("nobuy", **origin))
    assert "不买了" in oyun.messages[-1]["text"] and edited(oyun.messages[-1])
    go = [c for c in _callbacks(confirm) if c.startswith("dry:100:1:")][0]
    oyun.handle_button(_button(go, **origin))
    assert "已取消" in oyun.messages[-1]["text"] and not oyun.get_data("history")
    assert wait_idle(oyun, 15)
    oyun.handle_button(_button("pick:100:1", **origin))
    go = [c for c in _callbacks(oyun.messages[-1]) if c.startswith("dry:100:1:")][0]
    oyun.handle_button(_button(go, **origin))
    assert wait_idle(oyun, 120)
    start = [m for m in oyun.messages if "开始" in m["title"]][-1]
    assert edited(start) and _callbacks(start) == ["cancel"]
    later = oyun.messages[oyun.messages.index(start) + 1:]
    assert later and all("original_message_id" not in m for m in later)
    assert oyun.get_data("history")[-1]["code"] == "dry_run"


def test_slow_paytr_page_in_fast_mode(oyun, site):
    """PayTR 页面过几秒才把已保存的卡画出来：等它（按真实时间），不能因为停顿被缩短就判「没有找到已保存的卡」"""
    site.set(saved_card="1", acs_mode="none", gateway_style="paytr2026", gateway_delay="4000",
             cart_button="oyunfor", cart_path="/sepetim", header_cart="icon", balance="0")
    oyun.init_plugin(make_config(pay_mode="card"))
    record = run(oyun)
    assert record["code"] == "success", record
    assert site.posts("/paytr/pay")[-1]["data"].get("saved") == "tok_4242"




# ---------------------------------------------------------------- PayTR 付款前的验证、直接回复验证码
def _paytr_card_site(site, **extra):
    site.set(saved_card="1", acs_mode="none", gateway_style="paytr2026", cart_button="oyunfor", cart_path="/sepetim",
             header_cart="icon", balance="0", **extra)


def _reply_text(oyun, text):
    """用户在聊天里直接发一条普通消息（MoviePilot 把它转给插件）"""
    oyun.handle_button(Event(EventType.MessageAction, {"plugin_id": "OyunforGiftCard", "text": "plugin_input|abc123",
                                                       "input_text": text, "channel": "Telegram", "userid": "42"}))


def test_paytr_phone_verification_before_payment(oyun, site):
    """PayTR 在不认识的浏览器上要先短信验证手机号才显示已保存的卡：这一步还没付款。
    插件点「Kod Gönder」，提示用户直接回复验证码；错了再要，对了继续用已保存的卡付款"""
    _paytr_card_site(site, gateway_delay="2000", gateway_phone_otp="1")
    oyun.init_plugin(make_config(pay_mode="card"))
    ok, message = oyun.start_purchase(reply={"channel": "Telegram", "userid": "42"})
    assert ok, message
    prompt = wait_message(oyun, "支付页验证")
    assert prompt, oyun.messages
    assert "还没付款" in prompt["title"] and "直接把验证码发给我" in prompt["text"]
    assert "/oyunfor_code" not in prompt["text"] and "0147" not in prompt["text"]
    assert [b["text"] for row in prompt["buttons"] for b in row] == ["🔁 重新发送验证码", "❌ 取消购买"]
    assert site.state()["paytr_otp_sent"] == 1
    oyun.handle_button(Event(EventType.MessageAction, {"plugin_id": "OyunforGiftCard", "text": "resend",
                                                       "channel": "Telegram", "userid": "42"}))
    time.sleep(3)
    assert site.state()["paytr_otp_sent"] == 2
    start = len(oyun.messages)
    _reply_text(oyun, "111111")
    assert wait_message(oyun, "验证码不对", start=start), oyun.messages[start:]
    _reply_text(oyun, "246810")
    assert wait_idle(oyun, 120)
    record = oyun.get_data("history")[-1]
    assert record["code"] == "success", record
    assert site.posts("/paytr/pay")[-1]["data"].get("saved") == "tok_4242"
    assert not any("结果未知" in (m.get("title") or "") for m in oyun.messages)


def test_paytr_loading_text_does_not_stop_or_ping(oyun, site):
    """卡片出来之前页面上写着「doğrulanıyor」：只是加载提示，不打扰用户、不停下"""
    _paytr_card_site(site, gateway_delay="4000", gateway_loading_text="1")
    oyun.init_plugin(make_config(pay_mode="card"))
    record = run(oyun, reply={"channel": "Telegram", "userid": "42"})
    assert record["code"] == "success", record
    assert not any("验证" in (m.get("title") or "") for m in oyun.messages)


def test_plain_reply_when_nothing_is_waiting(oyun):
    _reply_text(oyun, "123456")
    assert "没有在等验证码" in oyun.messages[-1]["text"]


def test_menu_shows_only_short_command(oyun):
    """机器人菜单里只显示 /oyunfor，其他命令隐藏但照样能用"""
    shown = {c["cmd"]: c.get("show", True) for c in oyun.get_command()}
    assert shown == {"/oyunfor": True, "/oyunfor_buy": False, "/oyunfor_code": False, "/oyunfor_paid": False,
                     "/oyunfor_cancel": False, "/oyunfor_status": False}


def test_code_lookup_opens_purchases_page_directly(oyun, site):
    """付款成功页上没有兑换码：直接打开「已购商品」页（/profil/aldiklarim），不先打开首页找链接；拿到的是新订单的码"""
    site.set(success_shows_code="0")
    record = run(oyun)
    assert record["code"] == "success", record
    assert codes_of(oyun, record) == ["X01001QZ1ABCDEFG"]
    log = site.state()["log"]
    paid_at = max(i for i, e in enumerate(log) if e["method"] == "POST" and e["path"] == "/orders/siparisTamamla")
    pages = [e["path"] for e in log[paid_at:] if e["method"] == "GET"]
    assert "/profil/aldiklarim" in pages and "/" not in pages, pages



# ---------------------------------------------------------------- 快速下单：保存的商品编号、预热
def _real_listing(site, **extra):
    """仿真实分类页：div.addToCart 带 data-id，加入购物车是 POST /basket/addBasket"""
    site.set(listing_style="oyunfor", cart_path="/sepetim", header_cart="icon", cart_row_style="real", **extra)


def _pick_and_buy(oyun, amount, wait=0.0):
    oyun.handle_button(_button(f"pick:{amount}:1"))
    confirm = oyun.messages[-1]
    if wait:
        time.sleep(wait)
    go = [c for c in _callbacks(confirm) if c.startswith(f"buy:{amount}:1:") or c.startswith(f"dry:{amount}:1:")][0]
    oyun.handle_button(_button(go))
    assert wait_idle(oyun, 150)
    return oyun.get_data("history")[-1]


def test_quick_buy_learns_ids_then_skips_list_page(oyun, site, monkeypatch):
    """第一次买时从分类页记下各面额的商品编号；之后点面额就预热（直连），点「购买」直接用编号加入购物车，不再打开分类页。
    模拟站点唯一新增的订单详情可以直接取码，不需要启动浏览器。"""
    import app.plugins.oyunforgiftcard as plugin_module

    launches = []
    real_launch = plugin_module.launch_browser

    def counting_launch(*args, **kwargs):
        launches.append(1)
        return real_launch(*args, **kwargs)

    monkeypatch.setattr(plugin_module, "launch_browser", counting_launch)
    _real_listing(site)
    record = _pick_and_buy(oyun, 250)
    assert record["code"] == "success", record
    table = oyun._catalog_table()
    assert table[250]["id"] == "10160" and table[100]["id"] == "10159", table

    site.reset()
    _real_listing(site)
    oyun.del_data("known_fp")
    launches.clear()
    record = _pick_and_buy(oyun, 250, wait=3)
    assert record["code"] == "success", record
    assert not launches, "已识别到新订单详情，不应再启动浏览器"
    gets = [e["path"] for e in site.state()["log"] if e["method"] == "GET"]
    assert CATEGORY not in gets, gets
    assert site.posts("/basket/addBasket")


def test_quick_buy_wrong_saved_id_falls_back(oyun, site):
    """保存的商品编号不对（下架 / 换了编号）：自动改回打开分类页，照样买到"""
    _real_listing(site)
    oyun.save_data("catalog", {"time": "x", "items": [{"id": "99999", "name": "250 TL App Store Card", "type": "1",
                                                        "price": "262.50", "options": "[]"}]})
    record = run(oyun, amount=250)
    assert record["code"] == "success", record
    gets = [e["path"] for e in site.state()["log"] if e["method"] == "GET"]
    assert CATEGORY in gets
    assert oyun._catalog_table()[250]["id"] == "10160"


def test_quick_buy_out_of_stock(oyun, site):
    _real_listing(site, stock="0")
    oyun.save_data("catalog", {"time": "x", "items": [{"id": "10160", "name": "250 TL App Store Card", "type": "1",
                                                        "price": "262.50", "options": "[]"}]})
    record = run(oyun, amount=250)
    assert record["code"] == "out_of_stock", record


def test_warm_up_closed_by_nobuy_and_by_timeout(oyun, site, monkeypatch):
    import app.plugins.oyunforgiftcard as plugin_module

    _real_listing(site)
    oyun.handle_button(_button("pick:100:1"))
    time.sleep(2)
    oyun.handle_button(_button("nobuy"))
    assert wait_idle(oyun, 30)
    monkeypatch.setattr(plugin_module, "WARM_TTL", 3)
    oyun.handle_button(_button("pick:100:1"))
    assert wait_idle(oyun, 40)
    assert not oyun.get_data("history")


def test_nightly_refresh_saves_ids(oyun, site):
    _real_listing(site)
    assert not oyun._catalog_table()
    oyun.refresh_catalog()
    deadline = time.time() + 60
    while time.time() < deadline and not oyun._catalog_table():
        time.sleep(0.5)
    assert oyun._catalog_table()[250]["id"] == "10160"
    # 默认每天 09:00 检查 Cookie 时一起刷新；不检查 Cookie 时单独在凌晨刷新
    assert any(s["id"].endswith("Keepalive") for s in oyun.get_service())
    oyun.init_plugin(make_config(keepalive_cron=""))
    assert any(s["id"].endswith("Catalog") for s in oyun.get_service())



# ---------------------------------------------------------------- 每天检查 Cookie（保活）
def _wait_check(oyun, timeout=90):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if oyun._job is None and oyun._lock.acquire(blocking=False):
            oyun._lock.release()
            return True
        time.sleep(0.3)
    return False


def _cookie_alerts(oyun):
    return [m for m in oyun.messages if "Cookie 已失效" in (m.get("title") or "")]


def test_keepalive_valid_cookie_is_silent(oyun, site):
    """Cookie 有效：不发消息，只更新账户状态（顺便刷新快速下单的商品编号）"""
    site.set(listing_style="oyunfor", cart_path="/sepetim", header_cart="icon")
    oyun.init_plugin(make_config(notify=True))
    oyun.run_keepalive()
    time.sleep(0.5)
    assert _wait_check(oyun)
    assert not oyun.messages, oyun.messages
    assert (oyun.get_data("account") or {}).get("logged_in") is True
    assert oyun._catalog_table()[250]["id"] == "10160"


def test_keepalive_expired_cookie_alerts_even_with_notify_off(oyun, site):
    """Cookie 失效（也没有账号密码可以自动登录）：发一条提醒，「发送通知」关着也发"""
    site.set(sessions="EXPIRED")
    oyun.init_plugin(make_config(notify=False))
    oyun.run_keepalive()
    time.sleep(0.5)
    assert _wait_check(oyun)
    alerts = _cookie_alerts(oyun)
    assert len(alerts) == 1, oyun.messages
    assert "安全录入" in alerts[0]["text"]
    assert (oyun.get_data("account") or {}).get("logged_in") is False


def test_keepalive_relogs_in_with_saved_password(oyun, site):
    """Cookie 失效但存了账号密码：自动重新登录，不打扰"""
    site.set(sessions="EXPIRED")
    set_secrets(oyun, username="user@example.com", password="secret")
    oyun.run_keepalive()
    time.sleep(0.5)
    assert _wait_check(oyun)
    assert not _cookie_alerts(oyun), oyun.messages
    assert (oyun.get_data("account") or {}).get("logged_in") is True


def test_keepalive_site_down_retries_without_alert(oyun, site, monkeypatch):
    """网站打不开、没能确认：过一会儿再试，不发消息，也不把账户状态改成未知"""
    import app.plugins.oyunforgiftcard as plugin_module

    monkeypatch.setattr(plugin_module, "KEEPALIVE_RETRY_DELAY", 2)
    site.set(cf_error_path="/sepetim", cf_error_left="999")
    oyun.run_keepalive()
    for _ in range(3):
        time.sleep(3)
        assert _wait_check(oyun)
    assert not oyun.messages and not oyun.get_data("account")
    carts = [e for e in site.state()["log"] if e["method"] == "GET" and e["path"] == "/sepetim"]
    assert len(carts) >= 8


def test_keepalive_schedule_cron_and_migration(oyun):
    """检查 Cookie 用 cron（默认每天 09:00）；1.2.2 存的时间（如 21点半）自动换算成 cron"""
    def trigger_of(config):
        oyun.init_plugin(make_config(**config))
        found = [s for s in oyun.get_service() if s["id"].endswith("Keepalive")]
        return str(found[0]["trigger"]) if found else None

    default = trigger_of({})
    assert default and "hour='9'" in default and "minute='0'" in default
    twice = trigger_of({"keepalive_cron": "0 9,21 * * 1-5"})
    assert "hour='9,21'" in twice and "day_of_week='1-5'" in twice
    assert trigger_of({"keepalive_cron": ""}) is None
    assert trigger_of({"keepalive_cron": "nope nope"}) is None
    legacy = make_config()
    legacy.pop("keepalive_cron", None)
    legacy["keepalive_time"] = "21点半"
    saved = {}
    monkeypatch_config = oyun.update_config
    oyun.update_config = lambda config, *args, **kwargs: saved.update(config)
    try:
        oyun.init_plugin(legacy)
    finally:
        oyun.update_config = monkeypatch_config
    assert oyun._keepalive_cron == "30 21 * * *"
    # 换算后的 cron 写回设置，设置页上显示的就是实际用的周期
    assert saved.get("keepalive_cron") == "30 21 * * *" and "keepalive_time" not in saved
    form, model = oyun.get_form()
    assert model["keepalive_cron"] == "0 9 * * *" and "keepalive_time" not in model
