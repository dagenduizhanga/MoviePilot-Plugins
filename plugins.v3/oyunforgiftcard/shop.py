"""
Oyunfor 浏览器操作（Playwright 同步接口）

购物车、下单这些都改成直接调用网站接口了（见 api.py / flow.py），浏览器只用来：
过 Cloudflare 质询、账号密码登录、补差额付款页 → PayTR 银行卡 / 币安付款、点「显示」查看兑换码。
页面元素采用「多候选文本/属性启发式」定位，允许用户在插件设置里用 JSON 覆盖选择器。

本模块不依赖 MoviePilot，便于单独测试。
"""
import json
import random
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlparse

from .browser import redact_credentials

BASE_URL = "https://www.oyunfor.com"
# App Store 礼品卡分类页与商品页地址规律（来自公开的商品链接）
CATEGORY_PATH = "/apple-store/apple-store-itunes-gift-card"
LOGIN_PATHS = ("/giris", "/giris-yap", "/uye-girisi", "/login", "/hesabim/giris")

# App Store / iTunes 兑换码：16 位，以 X 开头；也兼容 4-4-4-4 分组写法
APPLE_CODE_RE = re.compile(r"(?<![A-Z0-9])X[A-Z0-9]{15}(?![A-Z0-9])")
APPLE_CODE_GROUPED_RE = re.compile(r"(?<![A-Z0-9])(X[A-Z0-9]{3})[- ]([A-Z0-9]{4})[- ]([A-Z0-9]{4})[- ]([A-Z0-9]{4})(?![A-Z0-9])")

# ---------------------------------------------------------------- 文本启发式
# 所有模式都作用于「折叠后」的文本：土耳其字母转 ASCII、小写、合并空白。
TEXT_PATTERNS: Dict[str, List[str]] = {
    "buy_now": [r"^hemen al\b", r"^hemen satin al\b", r"^satin al$", r"^buy now\b"],
    "add_to_cart": [r"^sepete ekle\b", r"^add to (cart|basket)\b", r"sepete ekle"],
    "go_cart": [r"^sepete git\b", r"^sepeti (goruntule|onayla)\b", r"^sepetim\b", r"^sepet\b", r"^(go to |view )?cart\b"],
    "checkout": [r"^odemeye gec\b", r"^odeme adimina gec\b", r"^odeme sayfasina (git|gec)\b", r"^sepeti onayla\b",
                 r"^kasaya git\b", r"^alisverisi tamamla\b", r"^siparisi tamamla\b",
                 r"^satin al\b", r"^devam et\b", r"^devam\b", r"^checkout\b", r"^proceed\b", r"^odeme yap\b"],
    "pay_balance": [r"bakiye ile (ode|odeme|satin al)", r"^(hesap )?bakiye(m|si|niz)?\b", r"bakiyemden",
                    r"\bbakiye(m|si|niz|den)?\b", r"oyunfor ?(pay|bakiye|cuzdan)", r"\bcuzdan(im|dan)?\b",
                    r"\bbalance\b", r"\bwallet\b"],
    "pay_card": [r"kredi ?(karti)? ?/ ?banka karti", r"kredi karti", r"banka karti", r"kart ile (ode|odeme)",
                 r"kredi kart", r"banka kart", r"credit ?/ ?debit", r"credit card", r"debit card"],
    "pay_binance": [r"binance ?pay", r"\bbinance\b", r"kripto ?(para)? ile", r"\bkripto\b", r"\bcrypto\b",
                    r"\busdt\b"],
    "remove_item": [r"^sil$", r"^kaldir$", r"^urunu (sil|kaldir)$", r"^sepeti (bosalt|temizle)$", r"^tumunu (sil|kaldir)$",
                    r"^remove$", r"^delete$", r"^empty cart$", r"^clear cart$"],
    "pay_submit": [r"^odemeyi tamamla\b", r"^odemeyi onayla\b", r"^odeme yap\b", r"^guvenli odeme\b", r"^ode\b",
                   r"^siparisi (tamamla|onayla|olustur)\b", r"^satin al\b", r"^satin almayi tamamla\b", r"^onayla\b",
                   r"^tamamla\b", r"^pay\b", r"^complete (order|payment|purchase)\b", r"^place order\b",
                   r"^confirm (order|payment)\b"],
    "confirm_dialog": [r"^evet\b", r"^onayla\b", r"^onayliyorum\b", r"^tamam\b", r"^devam\b", r"^yes\b", r"^confirm\b",
                       r"^ok$"],
    "reveal_code": [r"kodu? (goster|gor|al)\b", r"kodlari (goster|gor)\b", r"^goster$", r"^show (code|pin)\b",
                    r"^reveal\b", r"epin(i)? goster"],
    "login_link": [r"^giris yap$", r"^giris$", r"^uye girisi$", r"^giris yap ?/ ?uye ol$", r"^login$", r"^sign in$"],
    "login_submit": [r"^giris yap$", r"^giris$", r"^oturum ac$", r"^login$", r"^sign in$", r"^devam$"],
    "otp_submit": [r"^(gonder|onayla|dogrula|devam|devam et|tamam|ileri|submit|confirm|continue|verify|ok|next)\b"],
    "otp_request": [r"^(sms|kod|sifre|dogrulama kodu) ?(gonder|iste|al)\b", r"^(send|get|request) (sms|code|otp|passcode)\b",
                    r"^(kodu? |sms(i)? |dogrulama kodunu? )?(tekrar|yeniden) gonder\b", r"^dogrulama kodu gonder\b",
                    r"^(re-?send|send again)\b", r"^kod gonder\b",
                    r"^(kodu|sifreyi) gonder\b"],
}
# 这些文字说明元素不是「付款方式选项」，而是充值/保存卡之类的入口
PAYMENT_EXCLUDE = [r"yukle", r"top ?up", r"\bload\b", r"kaydet", r"\bsave\b", r"ekle$", r"talep", r"cek(im)?\b"]
# 付款方式选项可能出现的元素（不含普通 <a>，避免点到页头链接）
OPTION_SELECTOR = ("label,input[type=radio],[role=radio],[role=tab],li[data-value],[data-payment],[data-method],"
                   "[data-type],button,div[class*=payment i],div[class*=odeme i],div[class*=method i],"
                   "div[class*=bankaGetir i],"
                   "li[class*=payment i],li[class*=odeme i],a[class*=payment i],a[class*=odeme i],a[class*=tab i]")
BUTTON_SELECTOR = "button,input[type=submit],input[type=button],a,[role=button]"
DIALOG_SCOPE = ("[role=dialog],[role=alertdialog],.modal.show,.modal.in,.swal2-popup,.sweet-alert,.jconfirm-box,"
                ".popup.active,.mfp-content,.fancybox-content,.offcanvas.show,.drawer.open,.drawer.active,"
                "[class*=minicart i],[class*=mini-cart i],[class*=side-cart i],[class*=sepet-popup i],[class*=cart-popup i]")
# Oyunfor 购物车「Sipariş Özeti」里只有一个按钮，网站按「余额够不够付」切换它（站点 custom.js 与购物车页脚本）：
#  - 余额够：「Alışverişi Tamamla」(.siparisTamamla) → POST orders/siparisTamamla，直接用余额下单（点了就买了）
#  - 余额不够：「Ödeme Yap」(.alisVerisiTamamlaOdemeYap) → 只跳到 /profil/odemeyap/<差额 TL>/<差额 kuruş>，不下单
OYUNFOR_ORDER_BUTTON = ".alisverisTamamlaRealDiv button.siparisTamamla, button.siparisTamamla"
OYUNFOR_TOPUP_BUTTON = ".alisverisTamamlaRealDiv button.alisVerisiTamamlaOdemeYap, button.alisVerisiTamamlaOdemeYap"
# 补差额付款页：付款方式是 div.bankaGetir 方块（Kredi Kartı / BinancePay / ATM-HAVALE-EFT），
# 点了以后加载付款渠道 div.listItem（如 PayTR）和「Ödeme Yap」按钮 button.paymentSender（点它才去网关）
TOPUP_PATH_RE = re.compile(r"/profil/odemeyap/(\d+)/(\d+)", re.I)
OYUNFOR_TOPUP_OPTION = "div.bankaGetir, .bankaGetir"
OYUNFOR_PROVIDER = ".listItem, [data-bankid]:not(.bankaGetir)"
OYUNFOR_SEND_BUTTON = "button.paymentSender, .paymentSender"
# 购物车地址：按路径段精确匹配（避免把 /mocanetwork/yemeksepeti 这类当成购物车）
CART_PATH_RE = re.compile(r"(^|/)(sepet|sepetim|sepetiniz|alisveris-sepeti|cart|basket|shopping-cart)(/|$|\.)", re.I)
OYUNFOR_CART_PATH = "/sepetim"
# Oyunfor 的「已购商品」页（每笔订单和兑换码都在这里）
OYUNFOR_ORDERS_PATH = "/profil/aldiklarim"
SUCCESS_TEXT = [
    r"siparis(iniz)? (basariyla )?(alindi|olusturuldu|tamamlandi|onaylandi)",
    r"odeme(niz)? (basariyla )?(alindi|tamamlandi|basarili)", r"odeme islemi(niz)? basari",
    r"satin alma islemi(niz)? (basariyla )?tamamlandi", r"isleminiz basariyla (tamamlandi|gerceklesti)",
    r"tesekkur ederiz", r"order (has been )?(placed|completed|confirmed)", r"payment (was )?successful",
    r"thank you for your (order|purchase)",
]
FAIL_TEXT = [
    r"odeme(niz)? (basarisiz|alinamadi|reddedildi|gerceklestirilemedi)", r"islem(iniz)? (basarisiz|reddedildi)",
    r"yetersiz bakiye", r"bakiye(niz)? yetersiz", r"kart(iniz)? (reddedildi|gecersiz)",
    r"3d (dogrulama|secure)? ?(islemi)? basarisiz", r"dogrulama basarisiz", r"islem onaylanmadi",
    r"payment (failed|declined)", r"insufficient (balance|funds)", r"transaction (failed|declined)",
    r"authentication failed", r"(odeme|islem|siparis)(nin|in)? suresi (doldu|gecti)", r"payment (expired|timed out)",
]
# 币安收银台上的状态文字
BINANCE_PAID_TEXT = [r"payment (successful|completed|success)", r"paid successfully", r"successfully paid",
                     r"odeme (basarili|tamamlandi|alindi)", r"支付成功", r"付款成功"]
BINANCE_EXPIRED_TEXT = [r"\bexpired\b", r"order (has been )?(closed|cancell?ed)", r"suresi doldu", r"已过期",
                        r"订单已关闭", r"payment failed"]
PAY_MODE_TEXT = {"balance": "余额支付", "card": "银行卡支付", "binance": "币安支付（Binance Pay）"}
# Oyunfor 用余额下单成功后跳到 /profil/aldiklarim?islem=ok
SUCCESS_URL = (r"(basarili|success|tamamlandi|tesekkur|siparis-?(onay|tamam|basari)|order-?(complete|success|confirm)|"
               r"odeme-?basari|aldiklarim\?islem=ok)")
FAIL_URL = r"(basarisiz|odeme-?hata|payment-?(fail|error)|/fail)"
OUT_OF_STOCK_TEXT = [r"stokta yok", r"\btukendi\b", r"stok(ta)? kalmadi", r"out of stock", r"sold out",
                     r"gecici olarak temin edilemiyor", r"stok bekleniyor"]
LOGGED_IN_TEXT = [r"^cikis( yap)?$", r"^hesabim$", r"^siparislerim$", r"^bakiye yukle$", r"^profilim$",
                  r"^logout$", r"^my account$", r"^hesap ayarlari$"]
LOGGED_OUT_TEXT = [r"^giris yap$", r"^uye ol$", r"^kayit ol$", r"^giris$", r"^giris yap ?/ ?uye ol$",
                   r"^login$", r"^sign in$", r"^register$"]
CAPTCHA_HOSTS = ("google.com/recaptcha", "recaptcha.net", "hcaptcha.com", "challenges.cloudflare.com")
CARD_GATEWAY_HOSTS = ("paytr.com", "iyzipay.com", "param.com.tr", "sipay.com.tr")
CHALLENGE_TITLES = ("just a moment", "bir dakika", "lutfen bekleyin", "checking your browser", "attention required",
                    "access denied", "請稍候", "请稍候")

# 页面上能用于显示的「状态」
OUT_SUCCESS = "success"
OUT_FAILED = "failed"
OUT_CANCELLED = "cancelled"
OUT_TIMEOUT = "timeout"
OUT_UNKNOWN = "unknown"

_TR_MAP = str.maketrans({"ı": "i", "İ": "i", "ş": "s", "Ş": "s", "ğ": "g", "Ğ": "g", "ü": "u", "Ü": "u",
                         "ö": "o", "Ö": "o", "ç": "c", "Ç": "c", "â": "a", "Â": "a", "î": "i", "û": "u"})


def fold(text: Optional[str]) -> str:
    """土耳其字母转 ASCII、小写、合并空白，供启发式匹配"""
    value = (text or "").translate(_TR_MAP).lower()
    value = value.replace("̇", "")
    return re.sub(r"\s+", " ", value).strip()


def parse_number(raw: str) -> Optional[float]:
    """解析 1.234,56 / 1,234.56 / 250 / 250,00 这类金额数字"""
    text = (raw or "").strip().replace(" ", "").replace(" ", "")
    if not text:
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        head, _, tail = text.rpartition(",")
        text = f"{head.replace(',', '')}.{tail}" if len(tail) in (1, 2) else text.replace(",", "")
    elif "." in text:
        parts = text.split(".")
        if len(parts) > 2 or len(parts[-1]) == 3:
            text = text.replace(".", "")
    try:
        return float(text)
    except ValueError:
        return None


_MONEY_RE = re.compile(
    r"(?:₺|\btl\b|\btry\b)\s*(\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)"
    r"|(\d{1,3}(?:[.,\s]\d{3})*(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*(?:₺|\btl\b|\btry\b)",
    re.I)


def find_money(text: Optional[str]) -> List[float]:
    """找出文本里所有带 TL/₺ 的金额"""
    values = []
    for match in _MONEY_RE.finditer(text or ""):
        number = parse_number(match.group(1) or match.group(2) or "")
        if number is not None:
            values.append(number)
    return values


def amount_pattern(amount: int) -> re.Pattern:
    """匹配面额，如 250 TL / 250,00 ₺ / 250-tl，避免 250 误中 2500"""
    return re.compile(rf"(?<![\d.,]){amount}(?:[.,]0{{1,2}})?\s*-?\s*(?:tl|₺|try)(?![a-z0-9])", re.I)


def extract_codes(text: Optional[str], custom: Optional[str] = None) -> List[str]:
    """从文本中提取兑换码（去重保序）"""
    upper = (text or "").upper()
    found: List[str] = []
    if isinstance(custom, str) and custom and len(custom) <= 512:
        try:
            compiled = re.compile(custom)
            for match in compiled.finditer(text or ""):
                value = match.group(1) if match.groups() else match.group(0)
                value = (value or "").strip()
                if value and value not in found:
                    found.append(value)
        except (re.error, OverflowError, RecursionError, TypeError, ValueError):
            pass
    for match in APPLE_CODE_RE.finditer(upper):
        if match.group(0) not in found:
            found.append(match.group(0))
    for match in APPLE_CODE_GROUPED_RE.finditer(upper):
        value = "".join(match.groups())
        if value not in found:
            found.append(value)
    return found


RANGE_RE = re.compile(r"(?<![\d.,])(\d{2,6})\s*(?:-|–|~|ile)\s*(\d{2,6})\s*(?:tl|₺|try)(?![a-z0-9])", re.I)


def pick_card(cards: Sequence[Dict[str, Any]], amount: int) -> Tuple[Optional[Dict[str, Any]], bool]:
    """
    在商品卡片里按面额挑选。
    :return: (卡片, 是否为自定义金额商品)。固定面额优先；没有时用金额范围覆盖它的「自定义金额」商品。
    """
    pattern = amount_pattern(amount)
    for card in cards:
        title = fold(card.get("title"))
        if RANGE_RE.search(title):
            continue
        if pattern.search(title):
            return card, False
    for card in cards:
        matched = RANGE_RE.search(fold(card.get("title")))
        if matched and card.get("inputs") and int(matched.group(1)) <= amount <= int(matched.group(2)):
            return card, True
    return None, False


def mask_code(code: str) -> str:
    if len(code) <= 8:
        return code[:2] + "*" * max(0, len(code) - 2)
    return f"{code[:4]}{'*' * (len(code) - 8)}{code[-4:]}"


# 页面上的卡号片段（如 533171*****1307、**** **** **** 1307、4242 42** **** 4242）：前 6 位能看出发卡机构
# 金额和卡号常紧挨着显示。不要把 102.50 的 50 当成卡号的第一组。
_CARD_RUN_RE = re.compile(r"(?<!\d[.,])(?<![\w*•])[\d*•]{2,}(?:[ -][\d*•]{2,})*(?![\w*•])")
_CARD_FULL_RE = re.compile(r"(?<!\d[.,])(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)")


_PHONE_RE = re.compile(r"\+?\d[\d\s().-]{6,}\d")


def _mask_phone(match: "re.Match") -> str:
    raw = match.group(0)
    digits = re.sub(r"\D", "", raw)
    if len(digits) >= 9 or (raw.startswith("+") and len(digits) >= 7):
        return "***" + digits[-2:]
    return raw


def mask_card_text(text: Optional[str]) -> str:
    """去掉文字里的卡号片段和手机号（发给聊天的页面摘要用）"""
    masked = _CARD_RUN_RE.sub(lambda m: "****" if re.search(r"[*•]", m.group(0)) else m.group(0), text or "")
    masked = _CARD_FULL_RE.sub("****", masked)
    return _PHONE_RE.sub(_mask_phone, masked)


def parse_cookie(cookie_str: Optional[str]) -> Dict[str, str]:
    """解析浏览器复制的 Cookie 字符串"""
    text = (cookie_str or "").strip()
    if text.lower().startswith("cookie:"):
        text = text[7:]
    result: Dict[str, str] = {}
    for part in re.split(r"[;\r\n]+", text):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name:
            result[name] = value
    return result


def parse_expiry(raw: Optional[str]) -> Optional[Tuple[str, str]]:
    """把 MM/YY、MM/YYYY、MMYY 解析为 ('MM', 'YYYY')"""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 4:
        month, year = digits[:2], "20" + digits[2:]
    elif len(digits) == 6:
        month, year = digits[:2], digits[2:]
    else:
        return None
    if not 1 <= int(month) <= 12:
        return None
    return month, year


# ---------------------------------------------------------------- 页面脚本
_JS_FOLD = r"""
const fold = s => (s || '').replace(/[ıİI]/g, 'i').replace(/[şŞ]/g, 's').replace(/[ğĞ]/g, 'g').replace(/[üÜ]/g, 'u')
    .replace(/[öÖ]/g, 'o').replace(/[çÇ]/g, 'c').replace(/[âÂ]/g, 'a').toLowerCase().replace(/\s+/g, ' ').trim();
const visible = el => {
    if (!el || !el.getBoundingClientRect) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const st = getComputedStyle(el);
    return !(st.visibility === 'hidden' || st.display === 'none' || parseFloat(st.opacity || '1') === 0);
};
// 元素是否处于禁用状态。class 只认独立的 disabled 类名：Tailwind 的「disabled:bg-gray」这类只是
// 「禁用时的样式」，按钮本身并没有禁用（PayTR 付款页的「Ödeme Yap」就是这样，之前被误判成禁用）
const isDisabled = el => !!el.disabled || el.getAttribute('aria-disabled') === 'true'
    || (typeof el.className === 'string' ? el.className : '').split(/\s+/).some(c => /^(is-|btn-)?disabled$/i.test(c));
// 按钮文字前后常带图标字符（🛒、ℹ、图标字体私有区字符），匹配前去掉
const label = s => fold(s).replace(/^[^a-z0-9₺*•·]+/, '').replace(/[^a-z0-9₺)*•·]+$/, '');
const mark = el => {
    let id = el.getAttribute('data-mpx');
    if (!id) { id = 'm' + Math.random().toString(36).slice(2, 10); el.setAttribute('data-mpx', id); }
    return id;
};
"""

JS_FIND_CLICKABLE = "([patterns, opts]) => {" + _JS_FOLD + r"""
    opts = opts || {};
    const regs = patterns.map(p => new RegExp(p, 'i'));
    const excludes = (opts.exclude || []).map(p => new RegExp(p, 'i'));
    const sel = opts.selector || 'a,button,input[type=submit],input[type=button],input[type=radio],[role=button],[role=radio],[role=tab],label,[onclick],li[data-value],[data-payment],[data-method],div[class*=btn i],span[class*=btn i]';
    const roots = opts.scope ? Array.from(document.querySelectorAll(opts.scope)).filter(visible) : [document];
    const maxLen = opts.maxLen || 60;
    let best = null;
    for (const root of roots) {
        for (const el of root.querySelectorAll(sel)) {
            if (!visible(el)) {
                if (!(el.tagName === 'INPUT' && el.type === 'radio')) continue;
            }
            const disabled = isDisabled(el);
            if (disabled && !opts.allowDisabled) continue;
            let raw = el.innerText || el.value || '';
            if (!/[a-z0-9]/.test(fold(raw))) raw = el.getAttribute('aria-label') || el.getAttribute('title') || raw;
            if (el.tagName === 'INPUT' && el.type === 'radio') {
                const lab = (el.id && document.querySelector('label[for="' + CSS.escape(el.id) + '"]')) || el.closest('label');
                raw = (lab ? lab.innerText : '') + ' ' + (el.value || '');
            }
            raw = raw || el.getAttribute('aria-label') || el.getAttribute('title') || '';
            const text = label(raw);
            if (!text || text.length > maxLen) continue;
            if (excludes.some(r => r.test(text))) continue;
            if (opts.skipMarked && el.getAttribute('data-mpx-skip')) continue;
            for (let i = 0; i < regs.length; i++) {
                if (regs[i].test(text)) {
                    const score = i * 1000 + text.length;
                    if (!best || score < best.score) best = {el, score, text, disabled};
                    break;
                }
            }
        }
    }
    if (!best) return null;
    return {id: mark(best.el), text: best.text, tag: best.el.tagName.toLowerCase(), disabled: best.disabled,
            href: best.el.getAttribute('href') || ''};
}
"""

JS_PAGE_TEXT = "() => {" + _JS_FOLD + r"""
    const body = document.body;
    return {text: body ? (body.innerText || '').slice(0, 30000) : '', title: document.title || '', url: location.href};
}
"""

JS_INPUT_VALUES = r"""
() => Array.from(document.querySelectorAll('input,textarea')).filter(el => el.type !== 'password' && el.type !== 'hidden')
    .map(el => el.value || '').filter(v => v && v.length < 80).join('\n')
"""

JS_FIND_INPUT = "([kind, overrideSel]) => {" + _JS_FOLD + r"""
    const labelText = el => {
        let t = '';
        try {
            if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l) t += ' ' + l.innerText; }
            const pl = el.closest('label'); if (pl) t += ' ' + pl.innerText;
            const prev = el.previousElementSibling; if (prev && prev.tagName === 'LABEL') t += ' ' + prev.innerText;
        } catch (e) {}
        return t;
    };
    const desc = el => fold([el.name, el.id, el.getAttribute('placeholder'), el.getAttribute('aria-label'),
        el.getAttribute('autocomplete'), el.getAttribute('data-name'), el.getAttribute('formcontrolname'),
        typeof el.className === 'string' ? el.className : '', labelText(el)].join(' '));
    const rules = {
        email: {ac: /^(email|username)$/, re: /(e-?posta|email|mail|kullanici adi|username|uye adi|telefon veya e-?posta)/, not: /(sifre|password)/, types: /^(email|text|)$/},
        password: {ac: /current-password/, re: /(sifre|parola|password)/, not: /(tekrar|confirm|yeni)/, types: /^password$/},
        number: {ac: /^cc-number$/, re: /(card.?num|cardnumber|kart.?(no|num)|cc.?num|\bpan\b|kart numarasi|card number|ccno|cardno|kredi karti numarasi)/, not: /(cvv|cvc|holder|sahibi|month|year|expir|son kullanma)/, types: /^(text|tel|number|)$/},
        holder: {ac: /^cc-name$/, re: /(holder|owner|card.?name|kart (sahibi|uzerindeki)|ad ?soyad|isim|name on card|cc.?name|cardname|nameoncard)/, not: /(number|numara|cvv|cvc|e-?posta|email)/, types: /^(text|)$/},
        expiry: {ac: /^cc-exp$/, re: /(expir|exp.?date|son kullanma|\bskt\b|mm ?\/ ?yy|aa ?\/ ?yy|ay ?\/ ?yil|valid thru|gecerlilik)/, not: /(month|year|cvv|cvc)/, types: /^(text|tel|)$/},
        month: {ac: /^cc-exp-month$/, re: /(exp.?month|expmonth|month|\bay\b|cc.?month|\bmm\b)/, not: /(year|yil|cvv)/, types: /^(text|tel|number|select-one|)$/},
        year: {ac: /^cc-exp-year$/, re: /(exp.?year|expyear|year|\byil\b|cc.?year|\byy(yy)?\b)/, not: /(month|cvv)/, types: /^(text|tel|number|select-one|)$/},
        cvv: {ac: /^cc-csc$/, re: /(cvv|cvc|cvc2|cv2|\bcsc\b|guvenlik kodu|security code|card.?code)/, not: /(number|numara|name|isim)/, types: /^(text|tel|number|password|)$/},
        quantity: {ac: /^$/, re: /(adet|quantity|\bqty\b|miktar|piece)/, not: /(sepet)/, types: /^(text|tel|number|)$/},
    };
    if (overrideSel) {
        try {
            for (const el of document.querySelectorAll(overrideSel)) { if (visible(el)) return {id: mark(el), tag: el.tagName.toLowerCase(), type: el.type || '', maxlength: el.maxLength || -1, how: 'custom'}; }
        } catch (_) {}
    }
    const rule = rules[kind];
    if (!rule) return null;
    let best = null;
    for (const el of document.querySelectorAll('input,select')) {
        if (!visible(el) || el.disabled || el.readOnly) continue;
        const type = (el.tagName === 'SELECT') ? 'select-one' : (el.getAttribute('type') || '').toLowerCase();
        if (!rule.types.test(type)) continue;
        const ac = (el.getAttribute('autocomplete') || '').toLowerCase();
        const d = desc(el);
        let score = null;
        if (rule.ac.source !== '^$' && rule.ac.test(ac)) score = 0;
        else if (rule.re.test(d) && !rule.not.test(d)) score = 1;
        if (score === null) continue;
        if (!best || score < best.score) best = {el, score};
    }
    if (!best) return null;
    const el = best.el;
    return {id: mark(el), tag: el.tagName.toLowerCase(), type: el.type || '', maxlength: el.maxLength || -1, how: best.score === 0 ? 'autocomplete' : 'attr'};
}
"""

JS_VERIFY_STATE = "([otpSel, loose]) => {" + _JS_FOLD + r"""
    // 关键词匹配用归一化文本，提醒保留银行原文大小写与土耳其语字符。
    const original = (document.body ? document.body.innerText : '').replace(/\s+/g, ' ').trim().slice(0, 8000);
    const text = fold(original);
    const verifyRe = /(3d ?secure|3-d secure|\b3ds\b|dogrulama|tek kullanimlik|one[- ]?time|\botp\b|verification|\bsms\b|authenticat|authoris|authoriz|approve|digital token|digibank|secure ?code|id check|visa secure|safekey|guvenlik kodu|onay kodu|sifre)/;
    const verifyText = verifyRe.test(text);
    // 验证提示那句话（发给用户看）：第一个验证关键词前后的一段
    const hit = text.match(verifyRe);
    const focus = hit ? original.slice(Math.max(0, hit.index - 100), hit.index + 160) : '';
    const appText = /(approve|authoris|authoriz|push notification|notification|digital token|digibank|banking app|mobile app|in-app|\bin (the|your) [a-z0-9 ]{0,20}\bapp\b|confirm (the |this |your )?(payment|purchase|transaction)|waiting for (your )?(confirmation|approval)|\bokx\b|revolut|\bwise\b|uygulama(niz|si)?(dan| uzerinden| ile)|mobil uygulama|onaylayin|onay bekleniyor|check your (phone|device|app)|open your)/.test(text);
    const errorText = /(hatali|yanlis|incorrect|invalid|wrong|gecersiz|tekrar deneyin|try again|did not match|eslesmedi)/.test(text);
    // 一定不是验证码框的（卡信息、优惠券、搜索、数量等）
    const cardRe = /(card|kart|cc[-_]|owner|holder|isim|ad ?soyad|cvv|cvc|cvc2|expir|son kullanma|month|year|sahibi|\bpan\b|kupon|coupon|indirim|promo|referans|reference|search|arama|posta ?kodu|postal|zip|adet|quantity|qty)/;
    // 邮箱/手机号输入框：除非同时写着「验证码」，否则不是验证码框
    const contactRe = /(e-?posta|email|e-mail|\bmail\b|telefon|phone|gsm)/;
    const otpRe = /(otp|sms|code|kod|sifre|password|passcode|\bpin\b|token|verif|dogrula|onay)/;
    let otp = null, inputs = 0;
    const consider = [];
    // 一格一位的验证码（4~8 个 maxlength=1 的输入框）
    const singles = Array.from(document.querySelectorAll('input')).filter(el => visible(el) && !el.disabled && !el.readOnly
        && /^(text|tel|number|password)$/.test((el.getAttribute('type') || 'text').toLowerCase()) && el.maxLength === 1);
    if (singles.length >= 4 && singles.length <= 8) {
        return {verifyText, appText, errorText, otp: {id: mark(singles[0]), group: singles.map(mark), score: 0},
                inputs: singles.length, title: document.title || '', snippet: text.slice(0, 240), focus, url: location.href};
    }
    if (otpSel) { try { for (const el of document.querySelectorAll(otpSel)) { if (visible(el)) { consider.push({el, score: -1}); } } } catch (_) {} }
    for (const el of document.querySelectorAll('input')) {
        const type = (el.getAttribute('type') || 'text').toLowerCase();
        if (!/^(text|tel|number|password)$/.test(type)) continue;
        if (!visible(el) || el.disabled || el.readOnly) continue;
        inputs++;
        const d = fold([el.name, el.id, el.getAttribute('placeholder'), el.getAttribute('aria-label'), el.getAttribute('autocomplete'), typeof el.className === 'string' ? el.className : ''].join(' '));
        if (cardRe.test(d) && !/(otp|sms|one-time-code)/.test(d)) continue;
        if (contactRe.test(d) && !/(otp|sms|one-time-code|code|kod|dogrula|verif)/.test(d)) continue;
        if (/(current-password|new-password)/.test((el.getAttribute('autocomplete') || '').toLowerCase())) continue;
        let score = null;
        if (/one-time-code/.test((el.getAttribute('autocomplete') || '').toLowerCase()) || otpRe.test(d)) score = 0;
        else if (el.maxLength >= 4 && el.maxLength <= 10) score = 1;
        else score = 2;
        consider.push({el, score});
    }
    consider.sort((a, b) => a.score - b.score);
    if (consider.length && (verifyText || consider[0].score <= 0)) {
        const c = consider[0];
        // loose：银行验证页（外站）上只要有能输入的框，就当成验证码框
        if (c.score <= 1 || consider.length === 1 || (loose && verifyText)) otp = {id: mark(c.el), score: c.score};
    }
    return {verifyText, appText, errorText, otp, inputs, title: document.title || '', snippet: original.slice(0, 240), focus, url: location.href};
}
"""

JS_BINANCE_STATE = "([ignoreIds]) => {" + _JS_FOLD + r"""
    const body = document.body ? (document.body.innerText || '') : '';
    const text = fold(body).slice(0, 8000);
    const links = [];
    for (const a of document.querySelectorAll('a[href]')) {
        const href = a.getAttribute('href') || '';
        if (!/(binance\.(com|me|info)|^bnc:\/\/)/i.test(href)) continue;
        // 只要像付款单的链接（收银台 / secpay / 带订单参数），不要页脚的币安首页链接
        if (!/^bnc:\/\//i.test(href) && !/(checkout|payment|secpay|\/pay\b|\/pay\/|qrcode|prepay|linktoken|order)/i.test(href)) continue;
        if (links.indexOf(href) < 0) links.push(href);
    }
    // 二维码：接近正方形、足够大的 img/canvas/svg，带 qr 字样或旁边有扫码/币安提示
    const cands = [];
    for (const el of document.querySelectorAll('img,canvas,svg')) {
        if (!visible(el)) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 80 || r.height < 80) continue;
        const ratio = r.width / r.height;
        if (ratio < 0.8 || ratio > 1.25) continue;
        const cls = typeof el.className === 'string' ? el.className : ((el.className && el.className.baseVal) || '');
        const pcls = el.parentElement && typeof el.parentElement.className === 'string' ? el.parentElement.className : '';
        const src = (el.getAttribute('src') || '').slice(0, 200);
        const attrs = fold([el.id, cls, pcls, el.getAttribute('alt'), src, el.getAttribute('aria-label'), el.getAttribute('title')].join(' '));
        let score = 0;
        if (/qr/.test(attrs)) score += 3;
        if (/binance/.test(attrs)) score += 1;
        if (el.tagName === 'CANVAS') score += 1;
        if (src.startsWith('data:image')) score += 1;
        let p = el.parentElement, depth = 0, near = '';
        while (p && depth < 5) { near = fold(p.innerText || ''); if (near.length > 20) break; p = p.parentElement; depth++; }
        if (/(binance|qr|okut|tara|scan|usdt)/.test(near)) score += 2;
        if (/(logo|icon|avatar|banner|flag)/.test(attrs)) score -= 5;
        const id = mark(el);
        if ((ignoreIds || []).indexOf(id) >= 0) continue;
        cands.push({id, score, w: r.width});
    }
    cands.sort((a, b) => (b.score - a.score) || (b.w - a.w));
    const qr = cands.length && cands[0].score >= 2 ? cands[0] : null;
    const money = body.match(/(\d+(?:[.,]\d+)?)\s*(USDT|USDC|FDUSD|BUSD|BNB|BTC|ETH)\b/i);
    const timer = body.match(/(?:^|[^\d:])(\d{1,2}:\d{2})(?![\d:])/);
    return {
        url: location.href, links, qr,
        binanceText: /(binance|usdt|kripto|crypto)/.test(text),
        amount: money ? money[1] : '', currency: money ? money[2].toUpperCase() : '',
        countdown: timer ? timer[1] : '', snippet: text.slice(0, 240), text: text.slice(0, 4000)
    };
}
"""

def parse_catalog(items: Iterable[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """
    从分类页读到的商品信息里挑出固定面额的 App Store 卡：{面额: {"id", "type", "price", "title"}}。
    「100 - 2000 TL」这种自定义金额的、需要填选项的、不是 App Store 的都不要。
    """
    table: Dict[int, Dict[str, Any]] = {}
    for item in items or []:
        name = str(item.get("name") or item.get("title") or "").strip()
        low = fold(name)
        if not re.search(r"(app ?store|itunes|apple)", low):
            continue
        if re.search(r"\d\s*-\s*\d", low):
            continue
        if str(item.get("options") or "[]").strip() not in ("", "[]"):
            continue
        match = re.match(r"^\s*(\d{2,5})\s*(tl|try|₺)\b", low)
        if not match or not str(item.get("id") or "").strip():
            continue
        face = int(match.group(1))
        price = parse_number(str(item.get("price") or ""))
        table[face] = {"id": str(item["id"]).strip(), "type": str(item.get("type") or "1").strip() or "1",
                       "price": price, "title": name}
    return table


# 失败时报告「插件在页面上看到了什么」，方便对照真实页面调整
JS_PAGE_SUMMARY = "() => {" + _JS_FOLD + r"""
    const h1 = Array.from(document.querySelectorAll('h1')).find(visible);
    const sel = 'a,button,input[type=submit],input[type=button],[role=button],[onclick],div[class*=btn i],span[class*=btn i]';
    const seen = [];
    for (const el of document.querySelectorAll(sel)) {
        if (!visible(el)) continue;
        const t = (el.innerText || el.value || el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
        if (!t || t.length > 24 || seen.indexOf(t) >= 0) continue;
        seen.push(t);
        if (seen.length >= 40) break;
    }
    return {title: document.title || '', h1: h1 ? h1.innerText.trim().slice(0, 60) : '', path: location.pathname,
            buttons: seen};
}
"""

JS_FIND_TOPUP_SEND = "() => {" + _JS_FOLD + r"""
    const regs = [/^odeme yap\b/, /^odemeyi tamamla\b/, /^odemeyi onayla\b/, /^guvenli odeme\b/, /^devam et\b/, /^pay\b/];
    const excl = /(bakiye yukle|kupon|uygula|iptal|vazgec|geri)/;
    const sel = 'button,input[type=submit],input[type=button],a.btn,a[class*=btn i],[role=button]';
    let best = null;
    for (const el of document.querySelectorAll(sel)) {
        if (!visible(el) || isDisabled(el)) continue;
        if (el.closest('header,nav,footer,.header-middle,.navigation-menu,.sticky-menu')) continue;
        const raw = el.innerText || el.value || el.getAttribute('aria-label') || '';
        const text = label(raw);
        if (!text || text.length > 40 || excl.test(text)) continue;
        for (let i = 0; i < regs.length; i++) {
            if (regs[i].test(text)) {
                const score = i * 1000 + text.length;
                if (!best || score < best.score) best = {el, score, text};
                break;
            }
        }
    }
    if (!best) return null;
    return {id: mark(best.el), text: best.text, tag: best.el.tagName.toLowerCase(), disabled: false,
            href: best.el.getAttribute('href') || ''};
}
"""

JS_LIST_SAVED_CARDS = "() => {" + _JS_FOLD + r"""
    const maskRe = /(?:[*•·]{2,}|(?:\b|\d)x{2,}|\.{2,})[\s-]*(\d{4})(?!\d)/g;
    const extractMasks = s => {
        const t = fold(s);
        const out = [];
        maskRe.lastIndex = 0;
        let m;
        while ((m = maskRe.exec(t)) !== null) out.push(m[1]);
        return out;
    };
    const findRadio = el => {
        if (!el) return null;
        if (el.matches('[role=radio],input[type=radio]')) return el;
        const inside = el.querySelector('[role=radio],input[type=radio]');
        if (inside) return inside;
        if (el.tagName === 'LABEL' && el.htmlFor) {
            const byId = document.getElementById(el.htmlFor);
            if (byId && byId.matches('[role=radio],input[type=radio]')) return byId;
        }
        return null;
    };
    const radioChecked = r => !!(r && (r.checked || r.getAttribute('aria-checked') === 'true'
        || r.getAttribute('data-state') === 'checked'));
    const detectBrand = (el, raw) => {
        const parts = [raw || ''];
        for (const img of el.querySelectorAll('img')) {
            const alt = img.getAttribute('alt') || '';
            const title = img.getAttribute('title') || '';
            const src = (img.getAttribute('src') || '').split('?')[0].split('/').pop() || '';
            parts.push(alt, title, src.replace(/\.[a-z0-9]{2,5}$/i, '').replace(/[_-]+/g, ' '));
        }
        let hasMcRed = false, hasMcOrange = false;
        for (const svg of el.querySelectorAll('svg')) {
            parts.push(svg.getAttribute('aria-label') || '', svg.getAttribute('title') || '',
                svg.id || '', typeof svg.className === 'string' ? svg.className : (svg.className && svg.className.baseVal) || '');
            const t = svg.querySelector('title');
            if (t) parts.push(t.textContent || '');
            const markup = (svg.innerHTML || '').toLowerCase();
            if (/#eb001b|#e4001b|#ff0000/.test(markup)) hasMcRed = true;
            if (/#f79e1b|#ff5f00|#f79f1a/.test(markup)) hasMcOrange = true;
        }
        const hay = fold(parts.join(' '));
        const brands = [
            [/ziraat/, 'Ziraat'], [/garanti/, 'Garanti'], [/akbank/, 'Akbank'],
            [/yapi ?kredi|world/, 'Yapı Kredi'], [/is ?bank|maximum/, 'İş Bankası'],
            [/vakif/, 'VakıfBank'], [/halkbank|paraf/, 'Halkbank'], [/qnb|finansbank/, 'QNB'],
            [/enpara/, 'Enpara'], [/denizbank/, 'DenizBank'], [/fibabanka/, 'Fibabanka'],
            [/kuveyt/, 'Kuveyt Türk'], [/albaraka/, 'Albaraka'], [/\bteb\b/, 'TEB'],
            [/\bing\b/, 'ING'], [/hsbc/, 'HSBC'], [/papara/, 'Papara'], [/ininal/, 'Ininal'],
            [/sipay/, 'Sipay'], [/param/, 'Param'], [/ozan/, 'Ozan'], [/fups/, 'Fups'],
            [/tosla/, 'Tosla'], [/paycell/, 'Paycell'], [/nays/, 'Nays'], [/\bokx\b/, 'OKX'],
            [/revolut/, 'Revolut'], [/\bwise\b/, 'Wise'], [/redotpay/, 'RedotPay'],
            [/bybit/, 'Bybit'], [/mastercard|master/, 'Mastercard'], [/\bvisa\b/, 'Visa'],
            [/\btroy\b/, 'Troy'], [/amex|american ?express/, 'Amex']
        ];
        for (const [re, name] of brands) {
            if (re.test(hay)) return name;
        }
        if (hasMcRed && hasMcOrange) return 'Mastercard';
        return '';
    };
    const isRowVisible = el => {
        if (visible(el)) return true;
        if (el.tagName === 'INPUT' && el.type === 'radio') {
            const lab = (el.id && document.querySelector('label[for="' + CSS.escape(el.id) + '"]')) || el.closest('label');
            return !!(lab && visible(lab));
        }
        return false;
    };
    const rawFor = el => {
        if (el.tagName === 'INPUT' && el.type === 'radio') {
            const lab = (el.id && document.querySelector('label[for="' + CSS.escape(el.id) + '"]')) || el.closest('label');
            if (lab) return lab.innerText || lab.getAttribute('aria-label') || '';
        }
        return el.innerText || el.getAttribute('aria-label') || el.getAttribute('title') || '';
    };
    const safeClickTarget = (row, textEl, radio) => {
        if (radio && visible(radio)) return radio;
        if (row.tagName === 'LABEL' && !row.querySelector('button:not([role=radio])')) return row;
        if (textEl && visible(textEl) && !textEl.querySelector('button:not([role=radio])')) return textEl;
        return row;
    };
    // PayTR 2026 展开「Tüm Kayıtlı Kartlarım」下拉列表时，顶部预览框仍会重复显示当前卡：用标题坐标过滤顶部重复框
    let allHeaderRect = null;
    let allHeaderArea = Infinity;
    for (const el of document.querySelectorAll('div,p,span,h1,h2,h3,h4,h5,h6,label')) {
        if (!visible(el)) continue;
        const f = fold(el.innerText || '');
        if (!f || f.length > 36) continue;
        if (/^(tum kayitli kartlarim|all saved cards|saved cards)\b/.test(f)) {
            const r = el.getBoundingClientRect();
            const area = r.width * r.height;
            if (area > 0 && area < allHeaderArea) {
                allHeaderArea = area;
                allHeaderRect = r;
            }
        }
    }
    const candidates = [];
    for (const el of document.querySelectorAll('label,[role=radio],input[type=radio],li,tr,button,a,div,span')) {
        if (!isRowVisible(el)) continue;
        const raw = rawFor(el);
        if (!raw || raw.length > 260) continue;
        const masks = extractMasks(raw);
        if (masks.length !== 1) continue;
        if (el.querySelectorAll('[role=radio],input[type=radio]').length > 1) continue;
        let row = el;
        let p = row.parentElement;
        for (let depth = 0; depth < 6 && p; depth++, p = p.parentElement) {
            if (/^(BODY|HTML|FORM|MAIN)$/.test(p.tagName) || !visible(p)) break;
            if (row.matches('label,button,a,[role=radio]')) break;
            const pText = p.innerText || '';
            if (pText.length > 260 || extractMasks(pText).length !== 1) break;
            if (/yeni kartla odeme|tum kayitli kartlarim/.test(fold(pText))) break;
            if (p.querySelectorAll('[role=radio],input[type=radio]').length > 1) break;
            if (p.matches('label,button,a,li,tr,[role=radio]')
                    || (!!findRadio(p) && !findRadio(row))
                    || (!!p.querySelector('img,svg') && !row.querySelector('img,svg'))) {
                row = p;
            }
        }
        const finalRaw = rawFor(row) || raw;
        const r = findRadio(row);
        if (isDisabled(row) || (r && isDisabled(r))) continue;
        const interactive = row.matches('label,button,a,li,tr,[role=radio],input[type=radio]');
        const score = (r ? 100 : 0) + (interactive ? 20 : 0) - Math.min(finalRaw.length, 260) * 0.05;
        candidates.push({row, textEl: el, last4: masks[0], raw: finalRaw, hasRadio: !!r, checked: radioChecked(r), score});
    }
    let kept = [];
    for (const cand of candidates) {
        let merged = false;
        for (let i = 0; i < kept.length; i++) {
            const prev = kept[i];
            if (prev.row === cand.row || prev.row.contains(cand.row) || cand.row.contains(prev.row)) {
                if (cand.score > prev.score) kept[i] = cand;
                merged = true;
                break;
            }
        }
        if (!merged) kept.push(cand);
    }
    if (allHeaderRect) {
        const below = kept.filter(c => {
            const cr = c.row.getBoundingClientRect();
            return cr.top >= allHeaderRect.top - 4;
        });
        if (below.length >= 1) kept = below;
    }
    return kept.map(c => {
        const r = findRadio(c.row);
        const clickEl = safeClickTarget(c.row, c.textEl, r);
        return {
            id: mark(c.row),
            clickId: mark(clickEl),
            last4: c.last4,
            brand: detectBrand(c.row, c.raw),
            hasRadio: c.hasRadio,
            checked: c.checked,
        };
    });
}
"""

JS_SAVED_CARDS_EXPANDED = "() => {" + _JS_FOLD + r"""
    for (const el of document.querySelectorAll('div,p,span,h1,h2,h3,h4,h5,h6,label')) {
        if (!visible(el)) continue;
        const f = fold(el.innerText || '');
        if (f && f.length <= 36 && /^(tum kayitli kartlarim|all saved cards)\b/.test(f)) return true;
    }
    return false;
}
"""

JS_FIND_SAVED_CARDS_TOGGLE = "([cardId]) => {" + _JS_FOLD + r"""
    const maskRe = /(?:[*•·]{2,}|(?:\b|\d)x{2,}|\.{2,})[\s-]*(\d{4})(?!\d)/g;
    const countMasks = s => {
        const t = fold(s);
        let n = 0;
        maskRe.lastIndex = 0;
        while (maskRe.exec(t) !== null) n++;
        return n;
    };
    const cardEl = document.querySelector('[data-mpx="' + cardId + '"]');
    if (!cardEl || !visible(cardEl)) return null;
    const cardRect = cardEl.getBoundingClientRect();
    let container = cardEl;
    let p = cardEl.parentElement;
    for (let d = 0; d < 4 && p; d++, p = p.parentElement) {
        if (/^(BODY|HTML|FORM|MAIN)$/.test(p.tagName) || !visible(p)) break;
        const pt = fold(p.innerText || '');
        if (pt.length > 320 || /yeni kartla odeme|odeme yap|tum kayitli kartlarim/.test(pt)) break;
        if (countMasks(pt) !== 1) break;
        if (p.querySelectorAll('[role=radio],input[type=radio]').length > 1) break;
        container = p;
    }
    const cRect = container.getBoundingClientRect();
    const forbid = /(sil|delete|remove|trash|cop|kaldir|odeme|pay|yeni kart|kayitli kart|iptal|cancel|kapat|close|gonder|send)/;
    let best = null;
    for (const btn of container.querySelectorAll('button,[role=button],[aria-expanded],[aria-haspopup],a,div,span')) {
        if (!visible(btn) || isDisabled(btn)) continue;
        if (btn === cardEl || btn.contains(cardEl)) continue;
        if (btn.matches('[role=radio],input[type=radio]') || btn.querySelector('[role=radio],input[type=radio]')) continue;
        if (countMasks(btn.innerText || '') > 0) continue;
        const clickable = btn.matches('button,[role=button],[aria-expanded],[aria-haspopup],a')
            || getComputedStyle(btn).cursor === 'pointer';
        if (!clickable) continue;
        const br = btn.getBoundingClientRect();
        if (br.width < 16 || br.width > 120 || br.height < 16 || br.height > 120) continue;
        if (br.left < cRect.left + cRect.width * 0.55) continue;
        if (br.bottom < cardRect.top - 16 || br.top > cardRect.bottom + 16) continue;
        const meta = fold([btn.innerText, btn.getAttribute('aria-label'), btn.getAttribute('title'),
            btn.id, btn.name, typeof btn.className === 'string' ? btn.className : ''].join(' '));
        if (forbid.test(meta)) continue;
        const svgs = btn.querySelectorAll('svg').length;
        const hasIcon = svgs > 0 || !!btn.querySelector('img,i');
        const ariaExp = btn.getAttribute('aria-expanded') === 'false';
        const ariaPopup = !!btn.getAttribute('aria-haspopup');
        const txt = (btn.innerText || '').trim();
        const isBtnTag = btn.tagName === 'BUTTON' || btn.getAttribute('role') === 'button';
        if (!(ariaExp || ariaPopup || hasIcon || (isBtnTag && txt.length <= 4))) continue;
        let score = 0;
        if (ariaExp || ariaPopup) score += 100;
        if (svgs >= 2) score += 60;
        else if (svgs === 1) score += 45;
        else if (hasIcon) score += 30;
        if (txt.length === 0) score += 25;
        if (isBtnTag) score += 20;
        if (/(chevron|arrow|down|up|expand|toggle|dropdown|select|ac|list|more|diger|tum)/.test(meta)) score += 15;
        // 若外层 button 已匹配，跳过它里面的子 div/span
        if (best && best.el.contains(btn) && best.isBtnTag && !isBtnTag) continue;
        const area = br.width * br.height;
        if (!best || score > best.score || (score === best.score && area < best.area)) {
            best = {el: btn, score, area, isBtnTag};
        }
    }
    if (!best) return null;
    return {id: mark(best.el), tag: best.el.tagName.toLowerCase(), text: '展开全部已保存银行卡'};
}
"""

_JS_ENSURE_RADIO = r"""([id, clickIfUnchecked]) => {
    const el = document.querySelector('[data-mpx="' + id + '"]');
    if (!el) return 'missing';
    const radioOf = node => {
        if (!node) return null;
        if (node.matches('[role=radio],input[type=radio]')) return node;
        const inside = node.querySelector('[role=radio],input[type=radio]');
        if (inside) return inside;
        if (node.tagName === 'LABEL' && node.htmlFor) {
            const byId = document.getElementById(node.htmlFor);
            if (byId && byId.matches('[role=radio],input[type=radio]')) return byId;
        }
        return null;
    };
    let radio = radioOf(el);
    if (!radio) {
        let p = el.parentElement;
        for (let d = 0; d < 3 && p; d++, p = p.parentElement) {
            if (p.querySelectorAll('[role=radio],input[type=radio]').length === 1) {
                radio = radioOf(p);
                if (radio) break;
            }
        }
    }
    if (!radio) return 'none';
    const isChecked = !!(radio.checked || radio.getAttribute('aria-checked') === 'true'
        || radio.getAttribute('data-state') === 'checked');
    if (isChecked) return 'checked';
    if (!clickIfUnchecked) return 'unchecked';
    radio.click();
    return 'clicked';
}"""

JS_TOPUP_DIAG = "() => {" + _JS_FOLD + r"""
    const countSel = sel => {
        const els = Array.from(document.querySelectorAll(sel));
        return [els.length, els.filter(visible).length];
    };
    const [tiles, tilesVis] = countSel('.bankaGetir');
    const [providers, providersVis] = countSel('.listItem, [data-bankid]:not(.bankaGetir)');
    const [sendBtns, sendBtnsVis] = countSel('button.paymentSender, .paymentSender');
    const [iframes, iframesVis] = countSel('iframe');
    const alertSel = '.swal2-popup,.sweet-alert,.jconfirm-box,.alert,.toast,[class*=bildirim i],[role=alert],.modal.show,.modal.in';
    const alerts = [];
    for (const el of document.querySelectorAll(alertSel)) {
        if (!visible(el)) continue;
        const t = (el.innerText || '').replace(/\s+/g, ' ').trim();
        if (t && alerts.indexOf(t) < 0) alerts.push(t.slice(0, 100));
        if (alerts.length >= 3) break;
    }
    const root = document.querySelector('.bakiyeYukle-content, main, #content, .content');
    const content = root ? (root.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 140) : '';
    return {
        ready: document.readyState || '',
        hasJQ: typeof window.jQuery !== 'undefined',
        vw: window.innerWidth || 0,
        vh: window.innerHeight || 0,
        tiles, tilesVis, providers, providersVis, sendBtns, sendBtnsVis, iframes, iframesVis,
        alerts, content,
    };
}
"""

JS_CAPTCHA = r"""
() => !!document.querySelector('iframe[src*="recaptcha"], iframe[src*="hcaptcha"], iframe[src*="challenges.cloudflare.com"], .g-recaptcha, .h-captcha, .cf-turnstile')
"""

JS_DIALOG_OPEN = "() => {" + _JS_FOLD + r"""
    const sel = '[role=dialog],[role=alertdialog],.modal.show,.modal.in,.modal[style*="display: block"],.swal2-popup,.sweet-alert,.jconfirm-box,.popup.active,.mfp-content,.fancybox-content';
    const els = Array.from(document.querySelectorAll(sel)).filter(visible);
    return els.length ? fold(els.map(e => e.innerText || '').join(' ')).slice(0, 400) : '';
}
"""

JS_CHALLENGE = r"""
() => {
    if (typeof window._cf_chl_opt !== 'undefined') { return true; }
    return !!document.querySelector('#challenge-form, #challenge-running, #cf-challenge-running, #challenge-stage, #cf-please-wait, #challenge-error-text');
}
"""

# Cloudflare 的 5xx 错误页（520 = 网站源服务器返回了异常响应，一般是 Oyunfor 自己暂时出错）：返回错误码，否则返回空串
JS_CF_ERROR = r"""
() => {
    const title = document.title || '';
    const h1 = (document.querySelector('h1') || {}).innerText || '';
    const cf = !!document.querySelector('#cf-wrapper, #cf-error-details, .cf-error-code');
    const text = title + ' ' + h1 + ' ' + ((document.querySelector('#cf-error-details, #cf-wrapper') || {}).innerText || '');
    let m = text.match(/error code:?\s*(5\d\d)\b/i) || title.match(/\|\s*(5\d\d):/);
    if (!m && cf) {
        const el = document.querySelector('.cf-error-code');
        m = el && el.innerText.match(/(5\d\d)/);
    }
    return m && (cf || /cloudflare/i.test(document.body ? document.body.innerText : '')) ? m[1] : '';
}
"""
# Cloudflare 5xx 错误页重试前等待的秒数
CF_ERROR_RETRY_WAITS = (5, 15, 30)
# 点击后等「网络空闲」、打开页面后等「全部加载完」的上限（秒）
SETTLE_IDLE_MAX = 3.0
PAGE_LOAD_MAX = 6.0
# 等页面上的东西出现的时限（秒，按真实时间算，不受「快速模式」影响 —— 快速模式只缩短点击之间的停顿）
GATEWAY_WAIT = 45.0        # 点「进入支付页」后，等 PayTR 页面上出现已保存的卡 / 卡表单
GATEWAY_VERIFY_GRACE = 8.0  # 支付页上只有「doğrulama」之类的字样、没有输入框时，先等这么久再告诉用户（多半只是加载中的提示）
TOPUP_BUTTON_WAIT = 20.0   # 补差额页选了付款方式后，等付款渠道和「Ödeme Yap」按钮
# 平常步骤的截图最多等几秒；连续失败这么多次，本次运行后面的平常截图就跳过（出错时的截图不受影响）
ROUTINE_SNAP_TIMEOUT = 4.0
ROUTINE_SNAP_MAX_FAILS = 2
# 币安付款页：链接出来后最多再等几秒二维码，再推送（只推一条带二维码的消息）
BINANCE_QR_GRACE = 8.0
# 这些步骤的截图存整页 + 页面源码（出错、停下、演练结束时排查用）；其余步骤只截可见区域、不存源码，省时间
DETAIL_SNAP_RE = re.compile(r"^(stop-|exception|no-|dry-run|product-no-button|product-mismatch|payment-options|"
                            r"challenge|site-error|listing-unrecognized|gateway-error|card-missing|binance-not-shown|"
                            r"binance-timeout|binance-expired|timeout|verify-timeout|result-failed|login-)")


# ---------------------------------------------------------------- 数据结构
@dataclass
class CardInfo:
    """银行卡信息（只在内存中传递）"""
    number: str = ""
    holder: str = ""
    expiry: str = ""
    cvv: str = ""
    saved_last4: str = ""
    use_saved: bool = True

    @property
    def has_manual(self) -> bool:
        return bool(re.sub(r"\D", "", self.number)) and bool(parse_expiry(self.expiry)) and bool(self.cvv)


@dataclass
class Product:
    """商品页信息"""
    url: str
    title: str = ""
    price: Optional[float] = None
    in_stock: Optional[bool] = None
    face_value: Optional[int] = None


@dataclass
class PurchaseRequest:
    """一次购买请求"""
    amount: Optional[int] = None
    product_url: str = ""
    quantity: int = 1
    pay_mode: str = "balance"  # balance / card
    dry_run: bool = True
    max_total: float = 0.0
    card: CardInfo = field(default_factory=CardInfo)
    verify_timeout: int = 300
    known_codes: Sequence[str] = ()
    pay_timeout: int = 900
    pick_amount: Optional[int] = None
    # 保存好的商品编号（直接加入购物车，不打开商品列表页）：{"id", "type", "price", "title"}
    quick_item: Optional[Dict[str, Any]] = None


@dataclass
class PurchaseResult:
    """一次购买的结果"""
    status: str
    message: str
    product: Optional[Product] = None
    total: Optional[float] = None
    balance: Optional[float] = None
    codes: List[str] = field(default_factory=list)
    order_url: str = ""
    paid: bool = False
    verification: str = ""
    steps: List[str] = field(default_factory=list)
    # 实际付款方式（余额够付时即使设置的是银行卡 / 币安，也直接用余额下单）
    paid_by: str = ""
    # 余额不够时用银行卡 / 币安补的差额（TL）
    charge: Optional[float] = None
    elapsed: float = 0.0


class FlowError(Exception):
    """流程中断（附带结果状态）"""

    def __init__(self, status: str, message: str, paid: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.paid = paid


class Interaction:
    """插件与流程之间的交互接口（3DS 验证码转发、取消）"""

    def verification_needed(self, kind: str, detail: str, attempt: int, screenshot: Optional[Path]) -> None:
        """需要用户完成验证：kind = otp（输入验证码）/ app（在银行 App 确认）/ unknown"""

    def verification_feedback(self, text: str) -> None:
        """验证过程中的提示（如验证码错误）"""

    def payment_needed(self, info: Dict[str, Any], qr: Optional[Path], screenshot: Optional[Path]) -> None:
        """需要用户用币安付款：info 含 links / amount / currency / countdown / url"""

    def payment_feedback(self, text: str) -> None:
        """币安付款过程中的提示"""

    def interaction_done(self) -> None:
        """验证或付款等待结束，释放对日常消息的接管。"""

    def can_choose_card(self) -> bool:
        """是否允许在 PayTR 支付页多张已绑定银行卡时暂停并让用户点选。"""
        return False

    def saved_cards_seen(self, cards: Sequence[Dict[str, Any]]) -> None:
        """在 PayTR 支付页发现已绑定银行卡列表时的回调（供插件加密缓存）。"""

    def card_choice_needed(self, cards: Sequence[Dict[str, Any]], missing_last4: str = "",
                           screenshot: Optional[Path] = None) -> None:
        """PayTR 支付页有多张已绑定银行卡（或指定尾号未找到）时请求用户选择。"""

    def poll(self) -> Optional[str]:
        """非阻塞取用户输入：数字验证码 / 'ok' / 'cancel'；没有输入返回 None"""
        return None

    def cancelled(self) -> bool:
        return False


_CODE_SNAP_RE = re.compile(r"(order|code|result|stop|end|exception)", re.I)


class StepRecorder:
    """
    每一步的截图与页面源码，保存在插件数据目录，便于排查和适配。
    传入 vault 时所有文件都先加密再落盘（文件名以 .enc 结尾），只在需要查看时解密到内存。
    """

    def __init__(self, directory: Optional[Path], log: Callable[[str], None], vault: Any = None):
        self.directory = directory
        self.log = log
        self.vault = vault
        self.index = 0
        self.steps: List[str] = []
        self.lines: List[str] = []
        self._last_flush: Optional[float] = None
        self._written_lines = 0
        self.last_screenshot: Optional[Path] = None
        # 平常步骤截图连续失败的次数
        self.snap_fails = 0
        # 购物车可能在后台线程里准备（同时前台启动浏览器）：记录步骤要加锁
        self._lock = threading.RLock()
        if directory:
            directory.mkdir(parents=True, exist_ok=True)

    def write(self, name: str, data: bytes) -> Optional[Path]:
        """写一个诊断文件（有 vault 时加密）"""
        if not self.directory:
            return None
        if self.vault is not None:
            return self.vault.write_file(self.directory / f"{name}.enc", data, purpose="run")
        path = self.directory / name
        path.write_bytes(data)
        return path

    def note(self, text: str):
        with self._lock:
            self.steps.append(text)
            self.log(text)
            self.lines.append(f"{time.strftime('%H:%M:%S')} {text}")
            # 进度立即推给 MP。合并短时间内的多条记录，避免每步在 NAS 上重写整个加密日志。
            if self.directory and (self._last_flush is None or time.monotonic() - self._last_flush >= 1):
                self.flush()

    def flush(self):
        """提交前、结束时补写诊断日志。写盘失败不改变交易结果。"""
        with self._lock:
            if not self.directory or self._written_lines == len(self.lines):
                return
            self._last_flush = time.monotonic()
            try:
                self.write("steps.log", ("\n".join(self.lines) + "\n").encode("utf-8"))
                self._written_lines = len(self.lines)
            except Exception:  # noqa
                pass

    def snap(self, page: Any, name: str, html: bool = True, mask: Optional[List[Any]] = None,
             full_page: bool = True, mask_codes: Optional[bool] = None) -> Optional[Path]:
        if not self.directory or page is None:
            return None
        routine = not full_page
        with self._lock:
            if routine and self.snap_fails >= ROUTINE_SNAP_MAX_FAILS:
                # 平常步骤的截图连续失败：后面的不再试，免得每步白等几秒（出错 / 停下时的整页截图照常）
                return None
            self.index += 1
            idx = self.index
        stem = f"{idx:02d}-{re.sub(r'[^a-zA-Z0-9_-]+', '_', name)[:40]}"
        shot = None
        try:
            kwargs: Dict[str, Any] = {"type": "jpeg", "quality": 60, "full_page": full_page,
                                      "timeout": int(ROUTINE_SNAP_TIMEOUT * 1000) if routine else 15000}
            # 兑换码在截图里也遮住（文件本身已加密，这是第二道保险）
            masks = list(mask or [])
            scan_codes = mask_codes if mask_codes is not None else bool(_CODE_SNAP_RE.search(name))
            if scan_codes:
                try:
                    codes = page.locator("text=/X[A-Z0-9]{15}/")
                    if codes.count():
                        masks.append(codes)
                except Exception:  # noqa
                    pass
            if name.startswith("login-filled"):
                try:
                    pw = page.locator("input[type=password]")
                    if pw.count():
                        masks.append(pw)
                except Exception:  # noqa
                    pass
            elif name.startswith("otp-submitted"):
                try:
                    otp_loc = page.locator("input[autocomplete=one-time-code], input[type=password], input[maxlength='1']")
                    if otp_loc.count():
                        masks.append(otp_loc)
                except Exception:  # noqa
                    pass
            if masks:
                kwargs["mask"] = masks
            raw_shot = page.screenshot(**kwargs)
            with self._lock:
                shot = self.write(f"{stem}.jpg", raw_shot)
                self.last_screenshot = shot
                if routine:
                    self.snap_fails = 0
        except Exception as err:
            with self._lock:
                self.log(f"截图失败（{name}）：{redact_credentials(str(err))[:120]}")
                if routine:
                    self.snap_fails += 1
                    if self.snap_fails >= ROUTINE_SNAP_MAX_FAILS:
                        self.log("截图连续失败，本次运行后面的步骤截图跳过（出错时仍会截图），不影响购买")
        if html:
            try:
                frames = [frame.url for frame in page.frames]
                header = "<!-- url: %s\n frames:\n %s\n-->\n" % (page.url, "\n ".join(frames))
                page_html = (header + sanitize_html(page.content())).encode("utf-8")
                with self._lock:
                    self.write(f"{stem}.html", page_html)
                for i, frame in enumerate(page.frames[1:6], start=1):
                    try:
                        if not frame.url or frame.url.startswith("about:"):
                            continue
                        frame_html = (f"<!-- url: {frame.url} -->\n" + sanitize_html(frame.content())).encode("utf-8")
                        with self._lock:
                            self.write(f"{stem}.frame{i}.html", frame_html)
                    except Exception:  # noqa
                        continue
            except Exception as err:
                with self._lock:
                    self.log(f"保存页面源码失败（{name}）：{redact_credentials(str(err))[:120]}")
        return shot


def sanitize_html(content: str, custom_regex: Optional[str] = None) -> str:
    """保存页面源码前去掉输入框里的值、凭据 URL、像卡号的长数字和兑换码（文件还会再加密，这是第二道保险）"""
    text = re.sub(r'(<input\b[^>]*?\bvalue=")([^"]*)(")', r"\1***\3", content or "", flags=re.I)
    text = re.sub(r"(<input\b[^>]*?\bvalue=')([^']*)(')", r"\1***\3", text, flags=re.I)
    text = re.sub(r"(<input\b[^>]*?\bvalue=)([^\s\"'>][^\s>]*)", r"\1***", text, flags=re.I)
    text = re.sub(r"(<textarea\b[^>]*>)(.*?)(</textarea>)", r"\1***\3", text, flags=re.I | re.S)
    text = redact_credentials(text)
    text = re.sub(r'(<meta\b[^>]*?\bname=["\']csrf_token["\'][^>]*?\bcontent=["\'])([^"\']*)(["\'])', r"\1***\3",
                  text, flags=re.I)
    text = re.sub(r'(<meta\b[^>]*?\bcontent=["\'])([^"\']*)(["\'][^>]*?\bname=["\']csrf_token["\'])', r"\1***\3",
                  text, flags=re.I)
    text = re.sub(
        r'(["\']?(?:csrf_token|paytrTokens|PHPSESSID|cf_clearance|__cf_bm|_cfuvid)["\']?\s*[:=]\s*["\']?)[^"\';,\s}<>]+',
        r"\1***", text, flags=re.I)
    if isinstance(custom_regex, str) and custom_regex and len(custom_regex) <= 512:
        try:
            compiled = re.compile(custom_regex)
            text = compiled.sub("[code]", text)
        except (re.error, OverflowError, RecursionError, TypeError, ValueError):
            pass
    text = APPLE_CODE_RE.sub("[code]", text)
    text = APPLE_CODE_GROUPED_RE.sub("[code]", text)
    return re.sub(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)", "[redacted]", text)


# ---------------------------------------------------------------- 站点操作
class OyunforShop:
    """在一个浏览器页面上完成 Oyunfor 的各个步骤"""

    def __init__(self, context: Any, page: Any, base_url: str = BASE_URL, log: Callable[[str], None] = print,
                 recorder: Optional[StepRecorder] = None, overrides: Optional[Dict[str, Any]] = None,
                 nav_timeout: int = 60, pause_scale: float = 1.0):
        self.context = context
        self.page = page
        self.base_url = base_url.rstrip("/")
        parsed_base = urlparse(self.base_url)
        self.host = parsed_base.hostname or ""
        self.scheme = (parsed_base.scheme or "https").lower()
        self.port = parsed_base.port or (443 if self.scheme == "https" else 80)
        self.log = log
        self.recorder = recorder or StepRecorder(None, log)
        self.overrides = overrides or {}
        self.nav_timeout = nav_timeout
        self.pause_scale = pause_scale
        # 等待元素出现的时限倍数：正常是 1（真实秒数）；只有停顿被完全关掉时（测试）才缩短
        self.wait_scale = 1.0 if pause_scale > 0 else 0.2
        # 填过卡信息的 frame 与输入框（截图时遮挡）
        self.card_frame: Any = None
        self.card_masks: List[Any] = []
        # 补差额页打开方式与金额（直接打开未加载渠道时，可安全回退到购物车点击「Ödeme Yap」重进一次）
        self._topup_via_cart: bool = False
        self._topup_amount: Optional[float] = None

    # ------------------------------------------------------------ 基础
    def note(self, text: str):
        self.recorder.note(text)

    def snap(self, name: str, html: bool = True, extra_masks: Optional[List[Any]] = None) -> Optional[Path]:
        # 只遮挡还在页面上的卡信息输入框（支付页跳走后旧的 frame 已失效，带着它截图会失败）
        live = []
        for locator in list(self.card_masks) + list(extra_masks or ()):
            try:
                if locator.count():
                    live.append(locator)
            except Exception:  # noqa
                continue
        # 平常的步骤只截可见区域、不存源码；出错 / 停下 / 演练结束才存整页和源码
        detail = bool(DETAIL_SNAP_RE.match(name))
        return self.recorder.snap(self.page, name, html=html and detail, mask=live or None, full_page=detail)

    def wait_until(self, check: Callable[[], Any], timeout: float, interval: float = 0.4) -> Any:
        """轮询等 check() 返回真值，最多 timeout 秒（真实时间，不受快速模式影响）；超时返回 None"""
        deadline = time.time() + timeout * self.wait_scale
        while True:
            value = check()
            if value:
                return value
            if time.time() >= deadline:
                return None
            try:
                self.page.wait_for_timeout(int(interval * 1000))
            except Exception:  # noqa
                time.sleep(interval)

    def pause(self, low: float = 0.6, high: float = 1.4):
        seconds = random.uniform(low, high) * self.pause_scale
        if seconds > 0:
            try:
                self.page.wait_for_timeout(int(seconds * 1000))
            except Exception:  # noqa
                time.sleep(seconds)

    def url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return urljoin(self.base_url + "/", path.lstrip("/"))

    def on_site(self, url: Optional[str] = None) -> bool:
        raw = self.page.url if url is None else url
        if not raw:
            return False
        try:
            parsed = urlparse(raw)
            port = parsed.port
        except ValueError:
            return False
        scheme = (parsed.scheme or "").lower()
        if scheme != self.scheme:
            return False
        effective_port = port if port is not None else (443 if scheme == "https" else 80)
        if effective_port != self.port:
            return False
        host = (parsed.hostname or "").lower()
        self_host = (self.host or "").lower()
        if not host or not self_host:
            return False
        if "." not in self_host or ":" in self_host or self_host.replace(".", "").isdigit():
            return host == self_host
        base = ".".join(self_host.split(".")[-2:])
        return host == base or host.endswith("." + base)

    def same_origin(self, url: Optional[str], ref_url: Optional[str] = None) -> bool:
        """严格同源校验（协议 + 精确主机名 + 端口一致，且在当前站点内），用于登录验证码等敏感交互。"""
        raw = self.page.url if url is None else url
        ref = (self.page.url or self.base_url) if ref_url is None else ref_url
        if not raw or not ref or not self.on_site(raw) or not self.on_site(ref):
            return False
        try:
            p1, p2 = urlparse(raw), urlparse(ref)
            port1 = p1.port
            port2 = p2.port
        except ValueError:
            return False
        s1, s2 = (p1.scheme or "").lower(), (p2.scheme or "").lower()
        if not s1 or s1 != s2:
            return False
        ep1 = port1 if port1 is not None else (443 if s1 == "https" else 80)
        ep2 = port2 if port2 is not None else (443 if s2 == "https" else 80)
        h1, h2 = (p1.hostname or "").lower(), (p2.hostname or "").lower()
        return bool(h1) and h1 == h2 and ep1 == ep2

    def override_selectors(self, key: str) -> List[str]:
        value = self.overrides.get(key)
        if not value:
            return []
        if isinstance(value, str):
            return [value]
        return [str(item) for item in value if item]

    def adopt_new_page(self):
        """点击可能打开新标签页（如支付网关），自动切换到最新的页面"""
        try:
            pages = [p for p in self.context.pages if not p.is_closed()]
        except Exception:  # noqa
            return
        if pages and pages[-1] is not self.page:
            self.page = pages[-1]
            self.note(f"切换到新打开的页面：{urlparse(self.page.url).hostname or '等待加载'}")

    def goto(self, path: str, what: str = "", wait_load: bool = True, allow_external: bool = False) -> None:
        """:param wait_load: 是否再等页面图片等全部加载完（后面会自己轮询元素的地方不用等）"""
        if "\\" in (path or ""):
            raise FlowError("failed", f"拒绝跳转到无效地址：{what or redact_credentials(path)}")
        target = self.url(path)
        parsed = urlparse(target)
        if not allow_external and (not self.on_site(target) or parsed.username is not None):
            raise FlowError("failed", f"拒绝跳转到站外地址：{what or parsed.hostname or redact_credentials(target)}")
        safe_target = redact_credentials(target)
        for attempt in range(len(CF_ERROR_RETRY_WAITS) + 1):
            try:
                self.page.goto(target, wait_until="domcontentloaded", timeout=self.nav_timeout * 1000)
            except Exception as err:
                safe_err = redact_credentials(str(err))[:160]
                self.note(f"打开 {what or safe_target} 时出现异常（继续）：{safe_err}")
                cur = ""
                try:
                    cur = self.page.url or ""
                except Exception:  # noqa
                    pass
                cur_path = urlparse(cur).path.rstrip("/") if cur else ""
                target_path = parsed.path.rstrip("/")
                chal_state, _ = self._challenge_state()
                on_target = bool(cur) and not cur.startswith("about:") and (allow_external or self.on_site(cur))
                if not on_target or (cur_path != target_path and not chal_state):
                    raise FlowError("site_error", f"打不开{what or '页面'}：{safe_err}")
            passed, reason = self.wait_challenge(self.nav_timeout)
            if not passed:
                self.snap("challenge")
                raise FlowError("blocked", reason)
            try:
                # 「load」要等所有图片加载完；页面结构在 DOMContentLoaded 时就有了，最多等 PAGE_LOAD_MAX 秒
                if wait_load:
                    self.page.wait_for_load_state("load", timeout=int(PAGE_LOAD_MAX * 1000))
            except Exception:  # noqa
                pass
            cur_url = ""
            try:
                cur_url = self.page.url or ""
            except Exception:  # noqa
                pass
            if not allow_external and cur_url and not self.on_site(cur_url):
                raise FlowError("site_error", "页面重定向到站外地址，已停止操作")
            code = self.cf_error_code()
            if not code:
                return
            if attempt >= len(CF_ERROR_RETRY_WAITS):
                break
            wait = CF_ERROR_RETRY_WAITS[attempt]
            self.note(f"打开 {what or target} 时 Oyunfor 网站返回 Cloudflare 错误 {code}（网站暂时出错），"
                      f"{wait} 秒后重试（第 {attempt + 1} 次）")
            try:
                self.page.wait_for_timeout(int(wait * 1000 * min(1.0, max(self.pause_scale, 0.02))))
            except Exception:  # noqa
                time.sleep(1)
        self.snap("site-error")
        raise FlowError("site_error", f"Oyunfor 网站暂时出错（Cloudflare 错误 {code}，打开{what or '页面'}时出现），"
                                      f"重试 {len(CF_ERROR_RETRY_WAITS)} 次仍不行。这是网站那边的问题，稍后再试即可")

    def cf_error_code(self) -> str:
        """当前页面如果是 Cloudflare 5xx 错误页（如 520），返回错误码"""
        try:
            return str(self.page.evaluate(JS_CF_ERROR) or "")
        except Exception:  # noqa
            return ""

    def page_text(self, frame: Any = None) -> Dict[str, str]:
        target = frame or self.page
        for attempt in range(3):
            if getattr(target, "is_detached", lambda: False)():
                return {"text": "", "title": "", "url": ""}
            try:
                data = target.evaluate(JS_PAGE_TEXT)
                if isinstance(data, dict):
                    return data
            except Exception:  # noqa
                if getattr(target, "is_detached", lambda: False)():
                    return {"text": "", "title": "", "url": ""}
                if attempt < 2:
                    time.sleep(0.5)
        return {"text": "", "title": "", "url": ""}

    def find(self, key: str, frame: Any = None, **opts) -> Optional[Dict[str, Any]]:
        """按覆盖选择器 → 文本启发式的顺序找可点击元素"""
        target = frame or self.page
        for selector in self.override_selectors(key):
            try:
                locator = target.locator(selector).first
                if locator.count() and locator.is_visible():
                    marker = locator.evaluate("el => { if (!el.getAttribute('data-mpx')) "
                                              "el.setAttribute('data-mpx', 'c' + Math.random().toString(36).slice(2, 10)); "
                                              "return el.getAttribute('data-mpx'); }")
                    return {"id": marker, "text": f"custom:{selector}", "tag": "custom", "disabled": False}
            except Exception:  # noqa
                continue
        patterns = opts.pop("patterns", None) or TEXT_PATTERNS.get(key) or []
        if not patterns:
            return None
        try:
            return target.evaluate(JS_FIND_CLICKABLE, [patterns, opts])
        except Exception as err:
            self.log(f"查找元素 {key} 失败：{redact_credentials(str(err))[:120]}")
            return None

    def click(self, found: Dict[str, Any], frame: Any = None, what: str = "", once: bool = False) -> bool:
        target = frame or self.page
        locator = target.locator(f'[data-mpx="{found["id"]}"]').first
        try:
            locator.scroll_into_view_if_needed(timeout=5000)
        except Exception:  # noqa
            pass
        for force in (False, True):
            try:
                locator.click(timeout=10000, force=force)
                self.note(f"点击「{what or found.get('text')}」")
                return True
            except Exception as err:
                if once:
                    # 点击可能已经送达，超时不能推断付款失败，禁止强制点击和脚本补点。
                    self.note(f"无法确认点击结果（{type(err).__name__}），不重复点击")
                    return False
                last = err
        try:
            locator.evaluate("el => el.click()")
            self.note(f"点击「{what or found.get('text')}」（脚本点击）")
            return True
        except Exception:  # noqa
            self.note(f"点击「{what or found.get('text')}」失败：{redact_credentials(str(last))[:120]}")
            return False

    def find_and_click(self, key: str, what: str, frame: Any = None, **opts) -> bool:
        found = self.find(key, frame=frame, **opts)
        if not found:
            return False
        return self.click(found, frame=frame, what=f"{what}（{found.get('text')}）")

    def settle(self, timeout: float = 8.0, idle_max: float = SETTLE_IDLE_MAX):
        """等待点击后的跳转/请求结束"""
        try:
            self.page.wait_for_load_state("domcontentloaded", timeout=int(timeout * 1000))
        except Exception:  # noqa
            pass
        # 「网络空闲」最多等 idle_max 秒：统计、在线客服之类的请求会让它一直等到超时，
        # 后面的步骤本来就会轮询页面元素，不需要死等
        try:
            self.page.wait_for_load_state("networkidle", timeout=int(min(timeout, idle_max) * 1000))
        except Exception:  # noqa
            pass
        self.adopt_new_page()

    # ------------------------------------------------------------ Cloudflare
    def _challenge_state(self) -> Tuple[Optional[bool], str]:
        try:
            title = self.page.title() or ""
        except Exception:  # noqa
            return None, ""
        low = fold(title)
        if any(keyword in low for keyword in CHALLENGE_TITLES):
            return True, title
        try:
            return bool(self.page.evaluate(JS_CHALLENGE)), title
        except Exception:  # noqa
            return None, title

    def wait_challenge(self, timeout: int) -> Tuple[bool, str]:
        start = time.time()
        seen = False
        clear_hits = 0
        last_click = 0.0
        last_heartbeat = start
        title = ""
        while time.time() - start < timeout:
            now = time.time()
            state, title = self._challenge_state()
            if state is False:
                clear_hits += 1
                if clear_hits >= 2 or not seen:
                    if seen:
                        self.note(f"已通过 Cloudflare 质询（{now - start:.0f} 秒）")
                    return True, ""
            elif state:
                clear_hits = 0
                if not seen:
                    self.note(f"遇到 Cloudflare 质询（{title}），等待通过，最长 {timeout} 秒")
                    last_heartbeat = now
                seen = True
                low = fold(title)
                if "attention required" in low or "access denied" in low:
                    return False, f"出口 IP 被 Cloudflare 拒绝（{title}），请更换网络或代理"
                if now - start > 5 and now - last_click > 7 and self._click_turnstile():
                    last_click = now
            if seen and now - last_heartbeat >= 15:
                last_heartbeat = now
                self.note(f"仍在等待 Cloudflare 质询通过（已等待 {now - start:.0f}/{timeout} 秒）")
            try:
                self.page.wait_for_timeout(1000)
            except Exception:  # noqa
                time.sleep(1)
        return False, f"{timeout} 秒内未能通过 Cloudflare 质询（页面标题：{title or '未知'}）"

    def _click_turnstile(self) -> bool:
        try:
            for frame in self.page.frames:
                if "challenges.cloudflare.com" not in (frame.url or ""):
                    continue
                box = frame.frame_element().bounding_box()
                if box and box.get("width", 0) > 40 and box.get("height", 0) > 20:
                    x = box["x"] + min(30.0, box["width"] * 0.12)
                    y = box["y"] + box["height"] / 2
                    self.page.mouse.click(x, y, delay=random.randint(60, 140))
                    self.note("已尝试点击 Turnstile 验证框")
                    return True
        except Exception:  # noqa
            pass
        return False

    # ------------------------------------------------------------ 登录
    def is_logged_in(self) -> Optional[bool]:
        for selector in self.override_selectors("logged_in"):
            try:
                if self.page.locator(selector).first.count():
                    return True
            except Exception:  # noqa
                continue
        if self.find("logged_in", patterns=LOGGED_IN_TEXT, maxLen=30):
            return True
        if self.find("logged_out", patterns=LOGGED_OUT_TEXT, maxLen=30):
            return False
        # 菜单可能折叠着：再看链接地址
        try:
            return self.page.evaluate(r"""() => {
                const links = Array.from(document.querySelectorAll('a[href]')).map(a => (a.getAttribute('href') || '').toLowerCase());
                if (links.some(h => /(cikis|logout|signout|siparislerim|hesabim)/.test(h))) return true;
                if (links.some(h => /(\/giris|\/login|uye-girisi|\/kayit|register)/.test(h))) return false;
                return null;
            }""")
        except Exception:  # noqa
            return None

    def login(self, username: str, password: str, interaction: Optional[Interaction] = None,
              verify_timeout: int = 300) -> Tuple[bool, str]:
        """账号密码登录（尽力而为：遇到图形验证码直接放弃）"""
        opened = False
        override = self.overrides.get("login_url")
        if override:
            self.goto(override, "登录页")
            opened = True
        elif self.find_and_click("login_link", "登录入口", maxLen=30):
            self.settle()
            opened = bool(self._find_input("password"))
        if not opened:
            for path in LOGIN_PATHS:
                self.goto(path, "登录页", wait_load=False)
                if self._find_input("password"):
                    opened = True
                    break
        if not self.on_site(self.page.url):
            raise FlowError("site_error", "登录页跳转到站外地址，已停止填写账号密码")
        password_input = self._find_input("password")
        if not password_input:
            self.snap("login-page")
            return False, "没有找到登录表单"
        email_input = self._find_input("email")
        if not email_input:
            self.snap("login-page")
            return False, "没有找到账号输入框"
        if not self.on_site(self.page.url):
            raise FlowError("site_error", "登录页跳转到站外地址，已停止填写账号密码")
        self._fill(email_input, username, "账号", secret=True)
        if not self.on_site(self.page.url):
            raise FlowError("site_error", "输入账号后页面跳转到站外地址，已停止填写密码")
        self._fill(password_input, password, "密码", secret=True)
        captcha = False
        try:
            captcha = bool(self.page.evaluate(JS_CAPTCHA))
        except Exception:  # noqa
            pass
        self.snap("login-filled", html=False)
        if not self.on_site(self.page.url):
            raise FlowError("site_error", "填写密码后页面跳转到站外地址，已停止提交登录")
        submit = (self.find("login_submit", maxLen=30, scope="form:has(input[type=password])", selector=BUTTON_SELECTOR)
                  or self.find("login_submit", maxLen=30, selector="button,input[type=submit],[role=button]"))
        if not self.on_site(self.page.url):
            raise FlowError("site_error", "查找登录按钮时页面跳转到站外地址，已停止提交登录")
        clicked = bool(submit and self.click(submit, what=f"登录（{submit.get('text')}）"))
        if not clicked:
            if not self.on_site(self.page.url):
                raise FlowError("site_error", "点击登录失败后页面跳转到站外地址，已停止提交登录")
            try:
                self.page.locator(f'[data-mpx="{password_input["id"]}"]').press("Enter")
            except Exception:  # noqa
                return False, "没有找到登录按钮"
        self.settle()
        self.pause(1.5, 2.5)
        if not self.on_site(self.page.url):
            raise FlowError("site_error", "登录提交后页面跳转到站外地址，已停止操作")
        state = self.is_logged_in()
        if state:
            return True, "登录成功"
        # 登录后要求验证码（Oyunfor 会发到邮箱）
        if interaction:
            verify = None if self._login_form_showing() else self._verify_frame_state(same_site_only=True)
            if verify and verify[1].get("otp"):
                ok = self._relay_codes(interaction, verify_timeout, purpose="login")
                if not self.on_site(self.page.url):
                    raise FlowError("site_error", "登录验证后页面跳转到站外地址，已停止操作")
                if ok:
                    self.settle()
                    if not self.on_site(self.page.url):
                        raise FlowError("site_error", "登录验证后页面跳转到站外地址，已停止操作")
                    if self.is_logged_in():
                        return True, "登录成功（已验证）"
        self.snap("login-result")
        if captcha:
            return False, "登录页有图形验证码，插件无法自动登录，请在浏览器登录后更新 Cookie"
        text = fold(self.page_text().get("text"))
        if re.search(r"(hatali|yanlis|gecersiz|incorrect|invalid)", text):
            return False, "账号或密码错误"
        return False, "登录后仍未检测到登录状态"

    # ------------------------------------------------------------ 信息读取
    def read_balance(self) -> Optional[float]:
        """读取页面上显示的账户余额（尽力而为）"""
        selectors = self.override_selectors("balance")
        texts: List[str] = []
        for selector in selectors:
            try:
                texts.append(self.page.locator(selector).first.inner_text(timeout=3000))
            except Exception:  # noqa
                continue
        if not texts:
            data = self.page_text()
            raw = data.get("text") or ""
            for line in raw.splitlines():
                if re.search(r"bakiye|balance", fold(line)) and find_money(line):
                    texts.append(line)
            if not texts:
                for match in re.finditer(r"(bakiye|balance)[^\n]{0,40}", raw, re.I):
                    texts.append(match.group(0))
                # 余额常在「Bakiye」下一行
                lines = raw.splitlines()
                for i, line in enumerate(lines):
                    if re.search(r"^\s*(bakiye(m|niz)?|balance)\s*:?\s*$", fold(line)) and i + 1 < len(lines):
                        texts.append(lines[i + 1])
        for text in texts:
            values = find_money(text)
            if values:
                return values[0]
        return None

    def page_summary(self) -> str:
        """一句话描述当前页面：标题、地址、看到的按钮"""
        try:
            info = self.page.evaluate(JS_PAGE_SUMMARY) or {}
        except Exception:  # noqa
            return ""
        buttons = "、".join(info.get("buttons") or []) or "（无）"
        return f"页面「{info.get('h1') or info.get('title')}」（{info.get('path')}）上看到的按钮：{buttons[:300]}"

    def _visible_marked(self, selector: str) -> Optional[Dict[str, Any]]:
        """按 CSS 选择器找第一个可见元素，打上 data-mpx 标记（给 click 用）"""
        try:
            locator = self.page.locator(selector)
            for index in range(min(locator.count(), 6)):
                item = locator.nth(index)
                if not item.is_visible():
                    continue
                return item.evaluate(r"""el => {
                    if (!el.getAttribute('data-mpx')) el.setAttribute('data-mpx', 'o' + Math.random().toString(36).slice(2, 10));
                    return {id: el.getAttribute('data-mpx'), text: (el.innerText || el.value || '').replace(/\s+/g, ' ').trim(),
                            tag: el.tagName.toLowerCase(), disabled: !!el.disabled, href: el.getAttribute('href') || ''};
                }""")
        except Exception:  # noqa
            return None
        return None

    def _find_topup_option(self, key: str) -> Optional[Dict[str, Any]]:
        """补差额页优先点 div.bankaGetir 付款方式方块，找不到再退回通用选择器"""
        return (self.find(key, maxLen=80, selector=OYUNFOR_TOPUP_OPTION, exclude=PAYMENT_EXCLUDE)
                or self.find(key, maxLen=80, selector=OPTION_SELECTOR, exclude=PAYMENT_EXCLUDE))

    def _describe_marked(self, found: Optional[Dict[str, Any]]) -> str:
        if not found or not found.get("id"):
            return ""
        try:
            info = self.page.evaluate(r"""id => {
                const el = document.querySelector('[data-mpx="' + id + '"]');
                if (!el) return '';
                const cls = (typeof el.className === 'string' ? el.className : '').trim().split(/\s+/).filter(Boolean).slice(0, 4).join('.');
                const attrs = [];
                for (const name of ['data-id', 'data-durum', 'data-bankid', 'data-type']) {
                    const v = el.getAttribute(name);
                    if (v) attrs.push(name + '=' + v);
                }
                return el.tagName.toLowerCase() + (cls ? '.' + cls : '') + (attrs.length ? '[' + attrs.join(' ') + ']' : '');
            }""", found["id"])
            return str(info or "")[:80]
        except Exception:  # noqa
            return ""

    def _find_topup_send_fallback(self) -> Optional[Dict[str, Any]]:
        """若网站改了 button.paymentSender 类名，在页面主体里兜底找可见且可用的「Ödeme Yap」按钮"""
        try:
            found = self.page.evaluate(JS_FIND_TOPUP_SEND)
            return found if isinstance(found, dict) and found.get("id") else None
        except Exception:  # noqa
            return None

    def _topup_dom_diagnostics(self) -> str:
        try:
            info = self.page.evaluate(JS_TOPUP_DIAG) or {}
        except Exception:  # noqa
            return ""
        if not isinstance(info, dict):
            return ""
        parts = [
            f"vp={info.get('vw', 0)}x{info.get('vh', 0)}",
            f"ready={info.get('ready') or '?'}",
            f"jQ={1 if info.get('hasJQ') else 0}",
            f"bankaGetir={info.get('tiles', 0)}({info.get('tilesVis', 0)})",
            f"listItem={info.get('providers', 0)}({info.get('providersVis', 0)})",
            f"paymentSender={info.get('sendBtns', 0)}({info.get('sendBtnsVis', 0)})",
        ]
        if info.get("iframes"):
            parts.append(f"iframe={info.get('iframes')}({info.get('iframesVis', 0)})")
        alerts = [mask_card_text(redact_credentials(str(a))) for a in (info.get("alerts") or []) if a]
        if alerts:
            parts.append("提示=" + " / ".join(alerts)[:100])
        content = mask_card_text(redact_credentials(str(info.get("content") or "")))
        if content:
            parts.append(f"内容={content[:80]}")
        return "，".join(parts)

    @staticmethod
    def _peek_response_snippet(resp: Any) -> str:
        """在事件回调外读取极短、已脱敏的接口返回摘要（仅用于排查）"""
        try:
            ctype = str((getattr(resp, "headers", None) or {}).get("content-type") or "").lower()
            if ctype and not any(k in ctype for k in ("json", "text", "html", "javascript")):
                return ""
            raw = resp.text()
        except Exception:  # noqa
            return ""
        if not raw:
            return ""
        text = re.sub(r"<[^>]+>", " ", raw)
        text = re.sub(r"\s+", " ", text).strip()
        if not text:
            return ""
        text = re.sub(
            r'(["\']?(?:token|csrf|csrf_token|paytrTokens|cookie|phpsessid|cf_clearance|__cf_bm|_cfuvid|'
            r'session|auth|authorization|bearer|apikey|api_key|password|secret)["\']?\s*[:=]\s*["\']?)[^"\',\s}]+',
            r"\1***", text, flags=re.I)
        text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "***@***", text)
        text = re.sub(r"\b[A-Za-z0-9_-]{24,}\b", "***", text)
        return mask_card_text(redact_credentials(text))[:70]

    def _ensure_desktop_viewport(self):
        """确保桌面宽屏视口（>= 1200px，目标 1600×900），避免 Oyunfor 补差额页切到窄屏布局隐藏右侧付款面板"""
        try:
            vp = getattr(self.page, "viewport_size", None)
            width = vp.get("width", 0) if isinstance(vp, dict) else 0
            if width < 1440 and callable(getattr(self.page, "set_viewport_size", None)):
                self.page.set_viewport_size({"width": 1600, "height": 900})
        except Exception:  # noqa
            pass

    def _topup_send_button(self, option_key: str = "", what: str = "", mode: str = "",
                           timeout: float = TOPUP_BUTTON_WAIT) -> Optional[Dict[str, Any]]:
        """补差额付款页：选了付款方式后若「Ödeme Yap」已出现直接返回，否则先点付款渠道（如 PayTR）再返回「Ödeme Yap」"""
        started = time.monotonic()
        state = {"picked": False, "picked_at": 0.0, "retried_provider": False, "retried_option": False}

        def find_send() -> Optional[Dict[str, Any]]:
            btn = self._visible_marked(OYUNFOR_SEND_BUTTON)
            if btn and not btn.get("disabled"):
                return btn
            return self._find_topup_send_fallback()

        def check() -> Optional[Dict[str, Any]]:
            now = time.monotonic()
            # 桌面宽屏下点完「Kredi Kartı」后 PayTR 常已默认高亮并直接显示「Ödeme Yap」，优先直接返回，避免误点切换
            send_btn = find_send()
            if send_btn:
                return send_btn
            provider = None if state["picked"] else self._visible_marked(OYUNFOR_PROVIDER)
            if provider:
                self.click(provider, what="付款渠道")
                state["picked"] = True
                state["picked_at"] = now
                send_btn = find_send()
                if send_btn:
                    return send_btn
            if mode == "card" and self.card_form_visible():
                return {"_direct_card": True}
            if (state["picked"] and not state["retried_provider"]
                    and now - state["picked_at"] >= 3.0 * self.wait_scale):
                state["retried_provider"] = True
                again_provider = self._visible_marked(OYUNFOR_PROVIDER)
                if again_provider:
                    self.click(again_provider, what="付款渠道（重试）")
            if (not state["picked"] and option_key and not state["retried_option"]
                    and now - started >= 3.5 * self.wait_scale):
                state["retried_option"] = True
                again_option = self._find_topup_option(option_key)
                if again_option:
                    self.click(again_option, what=f"{what or option_key}（重试）")
            return None

        return self.wait_until(check, timeout)

    def _looks_like_checkout(self) -> bool:
        return any(self.find(key, maxLen=80, selector=OPTION_SELECTOR, exclude=PAYMENT_EXCLUDE)
                   for key in ("pay_balance", "pay_card", "pay_binance"))

    def cart_button_mode(self) -> Optional[str]:
        """购物车页「Sipariş Özeti」里的按钮：order = Alışverişi Tamamla（余额够）/ topup = Ödeme Yap（余额不够）"""
        if self._visible_marked(OYUNFOR_ORDER_BUTTON):
            return "order"
        if self._visible_marked(OYUNFOR_TOPUP_BUTTON):
            return "topup"
        return None

    def _open_topup_via_cart(self) -> float:
        """从购物车页点击网站自己的「Ödeme Yap」(.alisVerisiTamamlaOdemeYap) 进入补差额页（不下单、不付款）"""
        self._ensure_desktop_viewport()
        if not CART_PATH_RE.search(urlparse(self.page.url or "").path):
            self.goto(self.overrides.get("cart_url") or OYUNFOR_CART_PATH, "购物车")
        button = self.wait_until(lambda: self._visible_marked(OYUNFOR_TOPUP_BUTTON), 10)
        if not button:
            if self._visible_marked(OYUNFOR_ORDER_BUTTON):
                raise FlowError("failed", "购物车按钮变成了「Alışverişi Tamamla」（余额已经够付），已停止，请重新购买")
            self.snap("no-topup-button")
            raise FlowError("failed", "购物车上没有找到「Ödeme Yap」按钮。" + self.page_summary())
        self.snap("cart")
        if not self.click(button, what=f"去补差额付款页（{button.get('text')}）"):
            raise FlowError("failed", f"点击「{button.get('text')}」失败。" + self.page_summary())
        try:
            self.page.wait_for_url(TOPUP_PATH_RE, timeout=15000)
        except Exception:  # noqa
            pass
        self.settle(8)
        match = TOPUP_PATH_RE.search(self.page.url or "")
        if not match:
            self.snap("no-topup-page")
            raise FlowError("failed", "点了「Ödeme Yap」后没有进入补差额付款页。" + self.page_summary())
        self._topup_via_cart = True
        self.wait_until(self._looks_like_checkout, TOPUP_BUTTON_WAIT)
        amount = float(f"{int(match.group(1))}.{match.group(2)[:2].ljust(2, '0')}")
        self._topup_amount = amount
        return amount

    def open_topup(self, amount: Optional[float] = None) -> float:
        """
        进补差额付款页（/profil/odemeyap/<TL>/<kuruş>），返回要付的金额。这一步不下单、不付款。
        :param amount: 已经算好的差额（和网站「Ödeme Yap」按钮的脚本一样：应付 - 余额），直接打开；
                       没有就到购物车点网站自己的按钮（差额由网站算）
        """
        self._topup_via_cart = False
        self._ensure_desktop_viewport()
        match = TOPUP_PATH_RE.search(self.page.url or "")
        if not match and amount is not None and amount > 0:
            lira, kurus = f"{amount:.2f}".split(".")
            # 等页面 load（上限 PAGE_LOAD_MAX 秒），避免 defer / 付款页脚本未绑定就点击
            self.goto(f"/profil/odemeyap/{int(lira)}/{kurus}", "补差额付款页", wait_load=True)
            self.settle(3, idle_max=1.5)
            match = TOPUP_PATH_RE.search(self.page.url or "")
            if not match:
                self.note(f"直接打开补差额页被跳到了 {(self.page.url or '')[:80]}，改为到购物车点「Ödeme Yap」")
        if not match:
            return self._open_topup_via_cart()
        # 付款方式方块可能晚一点才出来
        self.wait_until(self._looks_like_checkout, TOPUP_BUTTON_WAIT)
        parsed = float(f"{int(match.group(1))}.{match.group(2)[:2].ljust(2, '0')}")
        self._topup_amount = parsed
        return parsed

    def _attempt_select_payment(self, mode: str, wait_timeout: float) -> Tuple[str, Optional[Dict[str, Any]], bool, str]:
        """尝试在当前补差额页选中付款方式并拿到「Ödeme Yap」按钮，同时收集脱敏的网络/脚本诊断。"""
        key = {"card": "pay_card", "binance": "pay_binance"}.get(mode, "pay_card")
        what = PAY_MODE_TEXT.get(mode, mode)
        found = self._find_topup_option(key)
        if not found:
            self.snap("payment-options")
            raise FlowError("failed", f"补差额付款页没有找到「{what}」选项。" + self.page_summary())
        text = found.get("text") or ""
        clicked_desc = self._describe_marked(found)
        captured_resps: List[Tuple[str, str, int, str, Any]] = []
        failed_reqs: List[str] = []
        page_errors: List[str] = []
        console_errors: List[str] = []
        static_ext = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".woff", ".woff2", ".ttf", ".css", ".ico")

        def on_response(resp: Any):
            try:
                if len(captured_resps) >= 15:
                    return
                url = str(getattr(resp, "url", "") or "")
                parsed = urlparse(url)
                path = parsed.path or "/"
                low_path = path.lower()
                if any(low_path.endswith(ext) for ext in static_ext):
                    return
                req = getattr(resp, "request", None)
                method = str(getattr(req, "method", "GET") or "GET")
                rtype = str(getattr(req, "resource_type", "") or "")
                status = int(getattr(resp, "status", 0) or 0)
                interesting = (rtype in ("xhr", "fetch") or status >= 400
                               or any(k in low_path for k in ("payment", "banka", "odeme", "bakiye", "paytr", "binance")))
                if interesting and (self.on_site(url) or status >= 400):
                    captured_resps.append((method, path, status, rtype, resp))
            except Exception:  # noqa
                pass

        def on_requestfailed(req: Any):
            try:
                if len(failed_reqs) >= 6:
                    return
                url = str(getattr(req, "url", "") or "")
                if not self.on_site(url):
                    return
                path = urlparse(url).path or "/"
                if any(path.lower().endswith(ext) for ext in static_ext):
                    return
                method = str(getattr(req, "method", "GET") or "GET")
                failure = redact_credentials(str(getattr(req, "failure", "") or ""))[:40]
                failed_reqs.append(f"FAIL {method} {path}({failure})")
            except Exception:  # noqa
                pass

        def on_pageerror(err: Any):
            if len(page_errors) < 4:
                page_errors.append(redact_credentials(str(err))[:90])

        def on_console(msg: Any):
            try:
                if len(console_errors) < 4 and getattr(msg, "type", "") == "error":
                    console_errors.append(redact_credentials(str(getattr(msg, "text", "") or ""))[:90])
            except Exception:  # noqa
                pass

        listeners = (
            ("response", on_response),
            ("requestfailed", on_requestfailed),
            ("pageerror", on_pageerror),
            ("console", on_console),
        )
        attached = []
        on_fn = getattr(self.page, "on", None)
        if callable(on_fn):
            for event, handler in listeners:
                try:
                    on_fn(event, handler)
                    attached.append((event, handler))
                except Exception:  # noqa
                    pass
        try:
            self.click(found, what=f"{what}（{text}）" + (f" [{clicked_desc}]" if clicked_desc else ""))
            button = self._topup_send_button(option_key=key, what=what, mode=mode, timeout=wait_timeout)
        finally:
            rem_fn = getattr(self.page, "remove_listener", None)
            if callable(rem_fn):
                for event, handler in attached:
                    try:
                        rem_fn(event, handler)
                    except Exception:  # noqa
                        pass

        if button:
            if button.get("_direct_card"):
                return text, None, True, ""
            return text, button, True, ""

        diag_parts = []
        if clicked_desc:
            diag_parts.append(f"元素={clicked_desc}")
        dom_diag = self._topup_dom_diagnostics()
        if dom_diag:
            diag_parts.append(dom_diag)
        req_summaries = []
        for method, path, status, _rtype, resp in captured_resps[-6:]:
            item = f"{method} {path}->{status}"
            if status >= 400 or any(k in path.lower() for k in ("payment", "banka", "odeme", "bakiye")):
                snippet = self._peek_response_snippet(resp)
                if snippet:
                    item += f"({snippet})"
            if item not in req_summaries:
                req_summaries.append(item)
        for item in failed_reqs[:3]:
            if item not in req_summaries:
                req_summaries.append(item)
        diag_parts.append("接口=" + ("; ".join(req_summaries[:4]) if req_summaries else "无"))
        errs = list(dict.fromkeys(page_errors[:3] + console_errors[:3]))[:2]
        if errs:
            diag_parts.append("脚本错误=" + "; ".join(errs))
        return text, None, False, "；".join(diag_parts)

    def select_payment(self, mode: str) -> Tuple[str, Optional[Dict[str, Any]]]:
        """
        补差额付款页上选付款方式（div.bankaGetir：Kredi Kartı / BinancePay），再选付款渠道，
        返回 (选项文字, 「Ödeme Yap」按钮)。按钮这里不点（点了才去 PayTR / 币安）。
        """
        can_fallback = (not self._topup_via_cart and bool(TOPUP_PATH_RE.search(self.page.url or "")))
        first_wait = 12.0 if can_fallback else TOPUP_BUTTON_WAIT
        text, button, ok, diag = self._attempt_select_payment(mode, first_wait)
        if ok:
            return text, button
        if can_fallback:
            self.note(f"直接打开补差额页未加载付款渠道（{diag[:240]}），改从购物车点击「Ödeme Yap」重进一次")
            prev_amount = self._topup_amount
            retry_amount = self._open_topup_via_cart()
            if prev_amount is not None and abs(retry_amount - prev_amount) > 0.001:
                raise FlowError("failed", f"从购物车进入补差额页金额变为 {retry_amount:.2f} TL（原 {prev_amount:.2f} TL），已停止")
            text, button, ok, diag = self._attempt_select_payment(mode, 12.0)
            if ok:
                return text, button
        self.snap("payment-options")
        self.note(f"补差额页诊断：{diag}")
        brief_diag = f" 诊断：{diag[:320]}。" if diag else ""
        raise FlowError("failed", f"选了「{text}」以后没有出现「Ödeme Yap」按钮。{brief_diag}" + self.page_summary())

    def tick_agreements(self) -> int:
        """勾选「已阅读并同意销售协议」等必选复选框"""
        script = "() => {" + _JS_FOLD + r"""
            let n = 0;
            for (const box of document.querySelectorAll('input[type=checkbox]')) {
                if (box.checked || box.disabled) continue;
                const lab = (box.id && document.querySelector('label[for="' + CSS.escape(box.id) + '"]')) || box.closest('label') || box.parentElement;
                const t = fold(lab ? lab.innerText : '');
                if (/(sozlesme|okudum|onayliyorum|kabul (ediyorum|ettim)|i agree|accept|terms|kosul)/.test(t) && !/(kaydet|save|hatirla|remember|bulten|newsletter|kampanya|sms ile|e-?posta ile)/.test(t)) {
                    box.click(); if (!box.checked) { box.checked = true; box.dispatchEvent(new Event('change', {bubbles: true})); }
                    n++;
                }
            }
            return n;
        }"""
        count = 0
        for frame in self._frames():
            try:
                count += int(frame.evaluate(script) or 0)
            except Exception:  # noqa
                continue
        if count:
            self.note(f"已勾选 {count} 个协议复选框")
        return count

    def find_pay_button(self, prefer: Any = None) -> Tuple[Any, Optional[Dict[str, Any]]]:
        frames = self._frames()
        if prefer is not None and prefer in frames:
            frames = [prefer] + [f for f in frames if f is not prefer]
        for frame in frames:
            found = self.find("pay_submit", frame=frame, maxLen=40, selector=BUTTON_SELECTOR,
                              exclude=[r"bakiye yukle", r"kupon", r"uygula"])
            if found and not found.get("disabled"):
                return frame, found
        return None, None

    # ------------------------------------------------------------ 银行卡
    def _is_card_gateway_url(self, url: Optional[str]) -> bool:
        """只允许在受信任的 HTTPS 支付网关（或本地回环模拟站点）中检测/填写银行卡信息"""
        if not url or "\\" in url:
            return False
        try:
            parsed = urlparse(url)
            port = parsed.port
        except ValueError:
            return False
        if parsed.username is not None or not parsed.hostname:
            return False
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        if self.scheme == "http" and self.host in ("127.0.0.1", "localhost", "::1"):
            if scheme == "http" and host in ("127.0.0.1", "localhost", "::1") and (port or 80) == self.port:
                return True
        if scheme != "https" or port not in (None, 443):
            return False
        if self.on_site(url):
            return True
        allowed = list(CARD_GATEWAY_HOSTS)
        extra = self.overrides.get("card_hosts")
        if isinstance(extra, str):
            extra = [extra]
        if isinstance(extra, list):
            for entry in extra:
                cand = str(entry or "").strip().lower()
                if re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", cand):
                    allowed.append(cand)
        return any(host == d or host.endswith("." + d) for d in allowed)

    def _is_card_gateway_frame(self, frame: Any) -> bool:
        top_url = str(getattr(self.page, "url", "") or "")
        if not self._is_card_gateway_url(top_url):
            return False
        if frame is None or frame is self.page or frame is getattr(self.page, "main_frame", None):
            return True
        frame_url = str(getattr(frame, "url", "") or "")
        return self._is_card_gateway_url(frame_url)

    def card_form_visible(self) -> bool:
        return any(self._is_card_gateway_frame(frame) and bool(self._find_input("number", frame))
                   for frame in self._frames())

    def list_saved_cards(self) -> List[Dict[str, Any]]:
        """扫描受信任 HTTPS 支付网关上可见的已绑定银行卡（每行严格只含一张卡），返回脱敏信息列表。"""
        top_url = str(getattr(self.page, "url", "") or "")
        if not self._is_card_gateway_url(top_url):
            return []
        results: List[Dict[str, Any]] = []
        for frame in self._frames():
            if not self._is_card_gateway_frame(frame):
                continue
            try:
                rows = frame.evaluate(JS_LIST_SAVED_CARDS)
            except Exception:  # noqa
                continue
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict) or row.get("disabled"):
                    continue
                marker = str(row.get("id") or "").strip()
                last4 = str(row.get("last4") or "").strip()
                if not marker or not re.fullmatch(r"\d{4}", last4):
                    continue
                raw_brand = re.sub(r"[\d\x00-\x1f\x7f]+", "", str(row.get("brand") or "")).strip()[:16]
                results.append({
                    "index": len(results),
                    "id": marker,
                    "clickId": str(row.get("clickId") or marker).strip(),
                    "last4": last4,
                    "brand": raw_brand,
                    "hasRadio": bool(row.get("hasRadio")),
                    "checked": bool(row.get("checked")),
                    "frame": frame,
                })
        return results

    def expand_saved_cards(self) -> bool:
        """
        PayTR 2026 默认在「Kayıtlı Kartlarım」里只折叠展示第 1 张卡，右侧有上下箭头按钮（⌃/⌄），
        点开后才出现「Tüm Kayıtlı Kartlarım」下拉列表展示所有已绑卡。
        仅在受信任 HTTPS 支付网关且当前仅见 1 张折叠卡时点击该展开按钮。
        """
        top_url = str(getattr(self.page, "url", "") or "")
        if not self._is_card_gateway_url(top_url):
            return False
        cards = self.list_saved_cards()
        if len(cards) != 1:
            return False
        frame = cards[0].get("frame")
        if not self._is_card_gateway_frame(frame):
            return False
        try:
            if frame.evaluate(JS_SAVED_CARDS_EXPANDED):
                return False
            toggle = frame.evaluate(JS_FIND_SAVED_CARDS_TOGGLE, [cards[0]["id"]])
        except Exception:  # noqa
            return False
        if not isinstance(toggle, dict) or not toggle.get("id"):
            return False
        if not self.click(toggle, frame=frame, what="展开全部已保存银行卡"):
            return False
        self._saved_cards_toggle = (frame, toggle)
        deadline = time.time() + 2.5
        while time.time() < deadline:
            try:
                if frame.evaluate(JS_SAVED_CARDS_EXPANDED):
                    break
            except Exception:  # noqa
                pass
            if len(self.list_saved_cards()) >= 2:
                break
            try:
                self.page.wait_for_timeout(200)
            except Exception:  # noqa
                time.sleep(0.2)
        after = self.list_saved_cards()
        if len(after) >= 2:
            self.note(f"已展开全部已保存银行卡，共检测到 {len(after)} 张")
        return True

    def saved_card_option(self, last4: str = "") -> Tuple[Any, Optional[Dict[str, Any]]]:
        if last4 == "ask":
            return None, None
        if not self.override_selectors("saved_card"):
            cards = self.list_saved_cards()
            if cards:
                if last4:
                    for item in cards:
                        if item["last4"] == last4:
                            return item["frame"], item
                else:
                    return cards[0]["frame"], cards[0]
        patterns = []
        if last4:
            patterns.append(rf"(\*|x|•|\.){{2,}}[ -]?{re.escape(last4)}\b")
            patterns.append(rf"\b{re.escape(last4)}\b.*(kart|card)")
        else:
            patterns.append(r"(\*|x|•){4}[ -]?\d{4}\b")
            patterns.append(r"kayitli kart")
        for frame in self._frames():
            if not self._is_card_gateway_frame(frame):
                continue
            found = self.find("saved_card", frame=frame, patterns=patterns, maxLen=120,
                              exclude=[r"^kayitli kartlarim$", r"^tum kayitli kartlarim$", r"yeni kart"],
                              selector="label,input[type=radio],[role=radio],li,div[class*=card i],div[class*=kart i],button,a")
            if found:
                return frame, found
        return None, None

    def _ensure_radio_checked(self, found: Dict[str, Any], frame: Any = None) -> str:
        """点了已保存卡那一行后，确认里面的单选框真的选中了（PayTR 的单选是 Radix 的 button[role=radio]）"""
        target = frame or self.page
        try:
            state = str(target.evaluate(_JS_ENSURE_RADIO, [found["id"], True]) or "none")
        except Exception:  # noqa
            return "unchecked"
        if state == "clicked":
            self.note("已保存卡的单选框还没选中，直接点了单选框")
            self.pause(0.4, 0.8)
            try:
                verify = str(target.evaluate(_JS_ENSURE_RADIO, [found["id"], False]) or "unchecked")
            except Exception:  # noqa
                return "unchecked"
            if verify == "checked":
                return "clicked_ok"
            if verify in ("missing", "none"):
                return verify
            return "unchecked"
        return state

    def select_saved_card(self, item: Dict[str, Any], card: CardInfo) -> str:
        """点击并确认选中某一张已绑定银行卡（仅在受信任 HTTPS 支付网关下执行，避免误触右侧删除按钮）。"""
        top_url = str(getattr(self.page, "url", "") or "")
        if not self._is_card_gateway_url(top_url):
            raise FlowError("failed", "当前页面不是受信任的 HTTPS 支付网关，已拒绝操作银行卡")
        frame = item.get("frame")
        if frame is None:
            frame = self.page
        if not self._is_card_gateway_frame(frame):
            raise FlowError("failed", "检测到非授信域名的银行卡表单，已拒绝操作银行卡")
        idx = int(item.get("index", 0) or 0)
        item_tail = str(item.get("last4") or "")
        click_target = dict(item, id=str(item.get("clickId") or item["id"]))
        self.click(click_target, frame=frame, what=f"已保存的卡（第 {idx + 1} 张）")
        self.card_frame = frame
        self.pause()
        radio_state = self._ensure_radio_checked(item, frame)
        if radio_state == "missing" and re.fullmatch(r"\d{4}", item_tail):
            # PayTR 在下拉列表里点中某张卡后可能收起下拉并把该卡显示到顶部预览框，需复核顶部卡正是所选卡且单选已勾选
            after = self.list_saved_cards()
            matched_after = [c for c in after if c["last4"] == item_tail]
            if len(matched_after) == 1:
                after_item = matched_after[0]
                after_frame = after_item.get("frame") or frame
                if not self._is_card_gateway_frame(after_frame):
                    raise FlowError("failed", "检测到非授信域名的银行卡表单，已拒绝操作银行卡")
                self.card_frame = after_frame
                radio_state = self._ensure_radio_checked(after_item, after_frame)
                item = after_item
        if radio_state in ("missing", "unchecked") or (
                item.get("hasRadio") and radio_state not in ("checked", "clicked_ok")):
            raise FlowError("failed", "未能选中所选的已绑定银行卡，为防误刷其他卡已停止付款")
        # 若「Tüm Kayıtlı Kartlarım」浮层仍未自动收起，先收起浮层避免遮挡下方「Ödeme Yap」按钮（并复核所选卡未变）
        try:
            still_expanded = bool(frame.evaluate(JS_SAVED_CARDS_EXPANDED))
        except Exception:  # noqa
            still_expanded = False
        if still_expanded:
            stored = getattr(self, "_saved_cards_toggle", None)
            collapsed = False
            if stored and stored[0] is frame and isinstance(stored[1], dict):
                collapsed = self.click(stored[1], frame=frame, what="收起已保存银行卡列表")
            if not collapsed:
                try:
                    self.page.keyboard.press("Escape")
                except Exception:  # noqa
                    pass
            self.pause(0.3, 0.5)
            if re.fullmatch(r"\d{4}", item_tail):
                after_close = self.list_saved_cards()
                if after_close and not any(c["last4"] == item_tail for c in after_close):
                    raise FlowError("failed", "收起已保存银行卡列表后所选银行卡发生变化，为防误刷已停止付款")
        # 仅当没有填写卡号、或手动卡尾号与所选卡一致时才填入 CVV，避免把另一张卡的 CVV 填进其他卡
        card_tail = re.sub(r"\D", "", card.number or "")[-4:]
        if card.cvv and (not card_tail or card_tail == item_tail):
            for f in self._frames():
                if not self._is_card_gateway_frame(f):
                    continue
                cvv = self._find_input("cvv", f)
                if cvv:
                    self._fill(cvv, card.cvv, "CVV", frame=f, secret=True, digits=True)
                    break
        return "saved"

    def choose_saved_card(self, cards: Sequence[Dict[str, Any]], interaction: Interaction, timeout: int,
                          missing_last4: str = "") -> Dict[str, Any]:
        """当 PayTR 上有多张已绑定银行卡（或指定尾号不在列表）时，通知用户选择并等待回复。"""
        if interaction.cancelled():
            raise FlowError("cancelled", "已按你的指令取消（还没有付款）")
        while True:
            stale = interaction.poll()
            if stale is None:
                break
            if stale == "cancel" or interaction.cancelled():
                raise FlowError("cancelled", "已按你的指令取消（还没有付款）")
        public_cards = [
            {"index": i, "last4": c["last4"], "brand": c.get("brand", ""), "checked": bool(c.get("checked"))}
            for i, c in enumerate(cards)
        ]
        shot = self.snap("card-select")
        interaction.card_choice_needed(public_cards, missing_last4=missing_last4, screenshot=shot)
        deadline = time.time() + max(1, int(timeout or 300))
        try:
            while True:
                command = interaction.poll()
                if command == "cancel" or interaction.cancelled():
                    self.snap("cancelled")
                    raise FlowError("cancelled", "已按你的指令取消（还没有付款）")
                if command:
                    live = self.list_saved_cards()
                    if len(live) < len(cards) and self.expand_saved_cards():
                        live = self.list_saved_cards()
                    val = command.strip()
                    chosen = None
                    matched_cb = re.fullmatch(r"card:(\d{1,2}):(\d{4})", val)
                    if matched_cb:
                        idx, tail = int(matched_cb.group(1)), matched_cb.group(2)
                        if 0 <= idx < len(live) and live[idx]["last4"] == tail:
                            chosen = live[idx]
                        else:
                            tail_matches = [c for c in live if c["last4"] == tail]
                            if len(tail_matches) == 1:
                                chosen = tail_matches[0]
                    elif re.fullmatch(r"[1-9]\d?", val):
                        idx = int(val) - 1
                        if (0 <= idx < len(cards) and len(live) == len(cards)
                                and 0 <= idx < len(live) and live[idx]["last4"] == cards[idx]["last4"]):
                            chosen = live[idx]
                    else:
                        matched_tail = re.fullmatch(
                            r"(?:#|\*|card[:=\s]*|卡[:：\s]*|尾号[:：\s]*)?(\d{4})", val, re.I)
                        if matched_tail:
                            tail = matched_tail.group(1)
                            tail_matches = [c for c in live if c["last4"] == tail]
                            if len(tail_matches) == 1:
                                chosen = tail_matches[0]
                    if chosen is not None:
                        return chosen
                    if not live:
                        raise FlowError("failed", "支付页上的已绑定银行卡列表已变化，为防误刷已停止付款")
                    if matched_cb or re.fullmatch(r"[1-9]\d?", val) or re.fullmatch(
                            r"(?:#|\*|card[:=\s]*|卡[:：\s]*|尾号[:：\s]*)?(\d{4})", val, re.I):
                        raise FlowError("failed", "支付页上的已绑定银行卡列表已变化，为防误刷已停止付款")
                    interaction.verification_feedback("未识别卡号，请点击上方按钮或回复序号/4位尾号")
                if time.time() >= deadline:
                    self.snap("verify-timeout")
                    raise FlowError("timeout", "等待选择付款银行卡超时，未付款")
                try:
                    self.page.wait_for_timeout(300)
                except Exception:  # noqa
                    time.sleep(0.3)
        finally:
            interaction.interaction_done()

    def fill_card(self, card: CardInfo, cards: Optional[Sequence[Dict[str, Any]]] = None,
                  interaction: Optional[Interaction] = None, verify_timeout: int = 300) -> str:
        """选择已保存的卡，或填写卡信息；返回使用方式"""
        try:
            top_url = str(getattr(self.page, "url", "") or "")
            if not self._is_card_gateway_url(top_url):
                raise FlowError("failed", "当前页面不是受信任的 HTTPS 支付网关，已拒绝填写银行卡信息")
            if card.use_saved:
                wanted = (card.saved_last4 or "").strip()
                if self.override_selectors("saved_card") and not wanted:
                    frame, found = self.saved_card_option("")
                    if found:
                        return self.select_saved_card(
                            {"index": 0, "id": found["id"], "last4": "", "hasRadio": False, "frame": frame}, card)
                live_cards = list(cards) if cards is not None else self.list_saved_cards()
                if len(live_cards) == 1 and self.expand_saved_cards():
                    live_cards = self.list_saved_cards()
                if wanted == "ask":
                    if live_cards and interaction and interaction.can_choose_card():
                        chosen = self.choose_saved_card(live_cards, interaction, verify_timeout)
                        return self.select_saved_card(chosen, card)
                    if not live_cards:
                        raise FlowError("failed", "支付页上没有检测到已绑定的银行卡，未付款")
                    if len(live_cards) == 1:
                        return self.select_saved_card(live_cards[0], card)
                    raise FlowError("failed", "支付页检测到多张已绑定银行卡，请从消息会话发起并选择银行卡")
                if re.fullmatch(r"\d{4}", wanted):
                    matches = [c for c in live_cards if c["last4"] == wanted]
                    if len(matches) == 1:
                        return self.select_saved_card(matches[0], card)
                    if len(matches) >= 2:
                        if interaction and interaction.can_choose_card():
                            chosen = self.choose_saved_card(matches, interaction, verify_timeout)
                            return self.select_saved_card(chosen, card)
                        raise FlowError("failed", "支付页上有不止一张同尾号的已绑定银行卡，无法自动区分，已停止付款")
                    frame, found = self.saved_card_option(wanted)
                    if found:
                        return self.select_saved_card(
                            {"index": 0, "id": found["id"], "last4": wanted,
                             "hasRadio": bool(found.get("hasRadio")), "frame": frame}, card)
                    if live_cards and interaction and interaction.can_choose_card():
                        chosen = self.choose_saved_card(live_cards, interaction, verify_timeout, missing_last4=wanted)
                        return self.select_saved_card(chosen, card)
                    raise FlowError("failed", "支付页上未找到所选尾号的已绑定银行卡，为防误刷其他卡已停止付款")
                if len(live_cards) >= 2 and interaction and interaction.can_choose_card():
                    self.note(f"检测到 {len(live_cards)} 张已保存的银行卡，等待选择")
                    chosen = self.choose_saved_card(live_cards, interaction, verify_timeout)
                    return self.select_saved_card(chosen, card)
                if live_cards:
                    return self.select_saved_card(live_cards[0], card)
                frame, found = self.saved_card_option("")
                if found:
                    return self.select_saved_card(
                        {"index": 0, "id": found["id"], "last4": "",
                         "hasRadio": bool(found.get("hasRadio")), "frame": frame}, card)
                if not card.has_manual:
                    raise FlowError("failed", "没有找到已保存的卡，插件里也没有填写完整的卡信息")
                self.note("没有找到已保存的卡，改为填写卡信息")
            if not card.has_manual:
                raise FlowError("failed", "插件里没有填写完整的卡信息（卡号、有效期、CVV）")
            target = None
            saw_untrusted = False
            for frame in self._frames():
                if self._find_input("number", frame):
                    if self._is_card_gateway_frame(frame):
                        target = frame
                        break
                    saw_untrusted = True
            if target is None:
                if saw_untrusted:
                    raise FlowError("failed", "检测到非授信域名的银行卡表单，已拒绝填写银行卡信息")
                raise FlowError("failed", "没有找到卡号输入框")
            self.card_frame = target
            number = re.sub(r"\D", "", card.number)
            parsed_expiry = parse_expiry(card.expiry)
            if not parsed_expiry:
                raise FlowError("failed", "银行卡有效期格式无效")
            month, year = parsed_expiry
            self._fill(self._find_input("number", target), number, "卡号", frame=target, secret=True, digits=True)
            holder = self._find_input("holder", target)
            if holder and card.holder:
                self._fill(holder, card.holder, "持卡人", frame=target, secret=True)
            expiry = self._find_input("expiry", target)
            if expiry:
                self._fill_expiry(expiry, month, year, target)
            else:
                month_el = self._find_input("month", target)
                year_el = self._find_input("year", target)
                if not month_el or not year_el:
                    raise FlowError("failed", "没有找到有效期输入框")
                self._fill_part(month_el, [month, str(int(month))], target, "有效期月")
                self._fill_part(year_el, [year, year[2:]], target, "有效期年")
            cvv = self._find_input("cvv", target)
            if not cvv:
                raise FlowError("failed", "没有找到 CVV 输入框")
            self._fill(cvv, card.cvv, "CVV", frame=target, secret=True, digits=True)
            return "manual"
        finally:
            card.number = ""
            card.cvv = ""

    def _frames(self) -> List[Any]:
        try:
            return [self.page.main_frame] + [f for f in self.page.frames if f is not self.page.main_frame]
        except Exception:  # noqa
            return [self.page]

    def _find_input(self, kind: str, frame: Any = None) -> Optional[Dict[str, Any]]:
        target = frame or self.page
        override = ",".join(self.override_selectors(f"{kind}_input" if kind in ("email", "password", "quantity")
                                                    else f"card_{kind}")) or None
        try:
            found = target.evaluate(JS_FIND_INPUT, [kind, override])
        except Exception:  # noqa
            return None
        return found or None

    def _fill(self, found: Optional[Dict[str, Any]], value: str, what: str, frame: Any = None,
              secret: bool = False, digits: bool = False):
        if not found:
            raise FlowError("failed", f"没有找到「{what}」输入框")
        target = frame or self.page
        locator = target.locator(f'[data-mpx="{found["id"]}"]').first
        if secret:
            self.card_masks.append(locator)
        try:
            locator.click(timeout=5000)
        except Exception:  # noqa
            pass
        ok = False
        try:
            locator.fill(value, timeout=8000)
            current = locator.input_value(timeout=3000)
            ok = (re.sub(r"\D", "", current) == re.sub(r"\D", "", value)) if digits else (current.strip() == value.strip())
        except Exception:  # noqa
            ok = False
        if not ok:
            # 带格式化脚本的输入框：清空后逐字输入
            try:
                locator.fill("", timeout=3000)
                locator.press_sequentially(value, delay=random.randint(40, 90))
                current = locator.input_value(timeout=3000)
                ok = (re.sub(r"\D", "", current) == re.sub(r"\D", "", value)) if digits else bool(current)
            except Exception as err:
                raise FlowError("failed", f"填写「{what}」失败（{type(err).__name__}）")
        if not ok:
            raise FlowError("failed", f"填写「{what}」后校验不一致")
        self.note(f"已填写{what}" + ("" if secret else f"：{value}"))

    def _fill_expiry(self, found: Dict[str, Any], month: str, year: str, frame: Any):
        locator = frame.locator(f'[data-mpx="{found["id"]}"]').first
        self.card_masks.append(locator)
        maxlength = int(found.get("maxlength") or -1)
        candidates = [f"{month}/{year[2:]}", f"{month}{year[2:]}"] if maxlength in (-1, 5, 7) or maxlength > 5 \
            else [f"{month}{year[2:]}", f"{month}/{year[2:]}"]
        for value in candidates:
            try:
                locator.fill("", timeout=3000)
                locator.press_sequentially(value, delay=random.randint(40, 90))
                current = re.sub(r"\D", "", locator.input_value(timeout=3000))
                if current in (f"{month}{year[2:]}", f"{month}{year}"):
                    self.note("已填写有效期")
                    return
            except Exception:  # noqa
                continue
        raise FlowError("failed", "填写有效期失败")

    def _fill_part(self, found: Dict[str, Any], values: List[str], frame: Any, what: str):
        locator = frame.locator(f'[data-mpx="{found["id"]}"]').first
        if found.get("tag") == "select":
            self.card_masks.append(locator)
            options = locator.evaluate("el => Array.from(el.options).map(o => [o.value, o.text])")
            for value in values:
                for opt_value, opt_text in options:
                    if opt_value.strip() == value or opt_text.strip() == value:
                        locator.select_option(value=opt_value)
                        self.note(f"已选择{what}")
                        return
            raise FlowError("failed", f"{what}下拉框里没有 {values[0]}")
        self._fill(found, values[0] if int(found.get("maxlength") or -1) != 2 else values[0][-2:], what, frame=frame,
                   digits=True, secret=True)

    # ------------------------------------------------------------ 提交后：结果 / 3DS
    def _verify_frame_state(self, ignore: Optional[Dict[str, Any]] = None,
                            same_site_only: bool = False) -> Optional[Tuple[Any, Dict[str, Any]]]:
        """
        在所有 frame 里找验证页面（3DS / 短信确认）
        :param ignore: 点击付款前就已存在的 {frame 地址: 输入框标记}，避免把结算页上的输入框当成验证码框
        :param same_site_only: 为 True 时只检查与当前主页面严格同源的 frame（如登录验证码），忽略跨域与跨子域 iframe
        """
        otp_sel = ",".join(self.override_selectors("otp_input")) or None
        best = None
        for frame in self._frames():
            try:
                if getattr(frame, "is_detached", lambda: False)():
                    continue
                frame_url = frame.url or ""
                if same_site_only and not self.same_origin(frame_url):
                    continue
                state = frame.evaluate(JS_VERIFY_STATE, [otp_sel, not self.on_site(frame_url)])
            except Exception:  # noqa
                continue
            if not isinstance(state, dict):
                continue
            if ignore and state.get("otp") and ignore.get(frame.url) == state["otp"].get("id"):
                state["otp"] = None
            if self.card_form_in(frame):
                # 有卡号输入框的是支付页本身（可能显示了错误），不是银行验证页
                continue
            off_site = not self.on_site(frame.url or "")
            if frame is self.card_frame and not state.get("otp"):
                # 银行卡表单所在的网关页本身会提到 3D Secure，不算验证页
                off_site = off_site and not self.card_form_in(frame)
            relevant = state.get("otp") or (off_site and (state.get("verifyText") or state.get("appText")))
            if not relevant:
                continue
            rank = 0 if state.get("otp") else 1
            if best is None or rank < best[0]:
                best = (rank, frame, state)
        if not best:
            return None
        return best[1], best[2]

    def card_form_in(self, frame: Any) -> bool:
        return self._is_card_gateway_frame(frame) and bool(self._find_input("number", frame))

    def _gateway_error(self) -> str:
        """填卡的支付页上显示的错误（卡号错误、被拒等）；卡表单不在了就返回空"""
        frame = self.card_frame
        if frame is None:
            return ""
        try:
            if frame.is_detached() or not self.card_form_in(frame):
                return ""
            text = fold(self.page_text(frame).get("text"))
        except Exception:  # noqa
            return ""
        matched = re.search(r"[^.!\n]{0,40}(hatali|gecersiz|reddedildi|basarisiz|declined|invalid|incorrect|failed)"
                            r"[^.!\n]{0,40}", text)
        return matched.group(0).strip() if matched else ""

    def _outcome_hits(self, frame: Any) -> Tuple[List[Tuple[str, str]], str, List[str]]:
        """返回 frame 里命中的成功/失败文字、地址、兑换码"""
        try:
            if getattr(frame, "is_detached", lambda: False)():
                return [], "", []
            url = frame.url or ""
        except Exception:  # noqa
            return [], "", []
        data = self.page_text(frame)
        text = fold(data.get("text"))
        hits: List[Tuple[str, str]] = []
        for pattern in FAIL_TEXT:
            matched = re.search(pattern, text)
            if matched:
                hits.append((OUT_FAILED, matched.group(0)))
        for pattern in SUCCESS_TEXT:
            matched = re.search(pattern, text)
            if matched:
                hits.append((OUT_SUCCESS, matched.group(0)))
        return hits, url, extract_codes(data.get("text"), self.overrides.get("code_regex"))

    def outcome_baseline(self) -> Dict[str, Any]:
        """点击付款前页面上就有的文字/兑换码/输入框，之后不再当作结果"""
        hits, _, codes = self._outcome_hits(self.page.main_frame)
        otp = {}
        for frame in self._frames():
            try:
                if getattr(frame, "is_detached", lambda: False)():
                    continue
                state = frame.evaluate(JS_VERIFY_STATE, [None, False])
                if isinstance(state, dict) and state.get("otp"):
                    otp[frame.url] = state["otp"].get("id")
            except Exception:  # noqa
                continue
        return {"url": self.page.url, "hits": set(hits), "codes": set(codes), "otp": otp}

    def _outcome_state(self, baseline: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], str]:
        """检查是否已出现成功/失败页面"""
        baseline = baseline or {"url": "", "hits": set(), "codes": set()}
        for frame in self._frames():
            try:
                if getattr(frame, "is_detached", lambda: False)():
                    continue
                url = frame.url or ""
                if frame is not self.page.main_frame and not self.on_site(url):
                    continue
                hits, url, codes = self._outcome_hits(frame)
            except Exception:  # noqa
                continue
            same_page = frame is self.page.main_frame and url == baseline.get("url")
            # 点击付款前就出现过的文字（如页脚的「teşekkür ederiz」）在任何页面上都不算结果
            hits = [hit for hit in hits if hit not in baseline.get("hits", set())]
            codes = [code for code in codes if code not in baseline.get("codes", set())]
            for kind, detail in hits:
                if kind == OUT_FAILED:
                    return OUT_FAILED, detail
            if self.on_site(url) and not same_page and re.search(FAIL_URL, url, re.I):
                return OUT_FAILED, f"跳转到失败页：{url[:100]}"
            for kind, detail in hits:
                if kind == OUT_SUCCESS:
                    return OUT_SUCCESS, detail
            if self.on_site(url) and not same_page and re.search(SUCCESS_URL, url, re.I):
                return OUT_SUCCESS, f"跳转到成功页：{url[:100]}"
            if codes and frame is self.page.main_frame:
                return OUT_SUCCESS, "页面上出现了兑换码"
        return None, ""

    def submit_and_wait(self, frame: Any, button: Dict[str, Any], interaction: Interaction,
                        verify_timeout: int, settle_timeout: int = 90) -> Tuple[str, str, str]:
        """
        点击最终付款按钮，并等待结果；途中出现 3DS/短信验证时转给用户。
        :return: (结果, 说明, 验证方式)
        """
        start_url = self.page.url
        baseline = self.outcome_baseline()
        gateway_error_before = self._gateway_error()
        clicked_at = time.time()
        if interaction.cancelled():
            return OUT_CANCELLED, "已取消，未点击付款", ""
        if not self.click(button, frame=frame, what=f"付款（{button.get('text')}）", once=True):
            return OUT_UNKNOWN, "未能确认付款按钮的点击结果", ""
        dialog_sent = False
        verification = ""
        verify_started = None
        verify_notified_kind = ""
        attempts = 0
        last_submit = 0.0
        last_feedback = 0.0
        no_input_hint = 0.0
        pending_code = ""
        requested_code = False
        deadline = time.time() + settle_timeout
        while True:
            now = time.time()
            if verify_started is None and now > deadline:
                self.snap("timeout")
                return OUT_UNKNOWN, "提交后长时间没有出现结果页", verification
            if verify_started is not None and now - verify_started > verify_timeout:
                self.snap("verify-timeout")
                return OUT_TIMEOUT, f"{verify_timeout} 秒内没有完成验证", verification
            self.adopt_new_page()
            command = interaction.poll()
            if command == "cancel" or interaction.cancelled():
                self.snap("cancelled")
                return OUT_CANCELLED, "已按你的指令取消", verification
            if command == "resend":
                requested_code = False
            elif command and command != "ok":
                # 验证码可能比验证页先到：先存着，等出现输入框再填
                pending_code = command

            outcome, detail = self._outcome_state(baseline)
            if outcome:
                self.snap(f"result-{outcome}")
                return outcome, detail, verification
            if verify_started is None and time.time() - clicked_at > 4:
                error = self._gateway_error()
                if error and error != gateway_error_before:
                    self.snap("gateway-error")
                    return OUT_FAILED, f"支付页提示：{error}", verification

            verify = self._verify_frame_state(ignore=baseline.get("otp"))
            if verify:
                vframe, vstate = verify
                kind = "otp"
                if not vstate.get("otp") and not requested_code:
                    # 有的银行要先点「发送验证码」，输入框才出现
                    request_btn = self.find("otp_request", frame=vframe, maxLen=30, selector=BUTTON_SELECTOR)
                    if request_btn:
                        requested_code = True
                        self.click(request_btn, frame=vframe, what=f"请求验证码（{request_btn.get('text')}）")
                if verify_started is None:
                    verify_started = time.time()
                    deadline = verify_started + verify_timeout + settle_timeout
                if kind != verify_notified_kind:
                    verify_notified_kind = kind
                    verification = verification or kind
                    shot = self.snap(f"verify-{kind}")
                    self.note(f"需要验证（{kind}）")
                    snippet = mask_card_text(vstate.get("focus") or vstate.get("snippet", ""))
                    interaction.verification_needed(kind, snippet, attempts, shot)
                if pending_code:
                    if vstate.get("otp"):
                        attempts += 1
                        self._submit_otp(vframe, vstate["otp"], pending_code)
                        pending_code = ""
                        last_submit = time.time()
                        otp_masks = []
                        try:
                            otp_masks.append(vframe.locator(f'[data-mpx="{vstate["otp"]["id"]}"]').first)
                        except Exception:  # noqa
                            pass
                        self.snap(f"otp-submitted-{attempts}", html=False, extra_masks=otp_masks or None)
                        if attempts >= 5:
                            self.note("验证码已提交 5 次")
                    elif not no_input_hint:
                        # 验证码先到了、输入框还没出现：先存着，出现后自动填入
                        no_input_hint = now
                        interaction.verification_feedback("已收到验证码，验证页的输入框出现后会自动填入")
                elif command == "ok":
                    self.note("用户表示已在 App 中确认，继续等待页面跳转")
                if (vstate.get("errorText") and last_submit and time.time() - last_submit > 4
                        and last_submit > last_feedback):
                    last_feedback = time.time()
                    interaction.verification_feedback("验证页提示验证码错误或已过期，请重新发送")
            elif not dialog_sent and verify_started is None and self.on_site() and self.page.url == start_url:
                # 余额支付可能弹出确认框
                dialog = None
                try:
                    dialog = self.page.evaluate(JS_DIALOG_OPEN)
                except Exception:  # noqa
                    dialog = None
                if dialog:
                    found = self.find("confirm_dialog", maxLen=20,
                                      scope='[role=dialog],[role=alertdialog],.modal.show,.modal.in,.swal2-popup,.sweet-alert,.jconfirm-box,.popup.active,.mfp-content,.fancybox-content')
                    if found:
                        self.snap("confirm-dialog")
                        dialog_sent = True
                        if not interaction.cancelled():
                            self.click(found, what=f"确认对话框（{found.get('text')}）", once=True)
            try:
                self.page.wait_for_timeout(1000)
            except Exception:  # noqa
                time.sleep(1)

    def _submit_otp(self, frame: Any, otp: Dict[str, Any], code: str):
        locator = frame.locator(f'[data-mpx="{otp["id"]}"]').first
        if otp.get("group"):
            # 一格一位：逐格填写
            for marker, char in zip(otp["group"], code):
                box = frame.locator(f'[data-mpx="{marker}"]').first
                try:
                    box.fill(char, timeout=3000)
                except Exception:  # noqa
                    box.press_sequentially(char)
        else:
            try:
                locator.fill("", timeout=3000)
            except Exception:  # noqa
                pass
            try:
                locator.press_sequentially(code, delay=random.randint(60, 120))
            except Exception:  # noqa
                locator.fill(code)
        self.note("已填入验证码")
        self.pause(0.4, 0.9)
        found = self.find("otp_submit", frame=frame, maxLen=30,
                          selector="button,input[type=submit],input[type=button],a,[role=button]")
        if found:
            self.click(found, frame=frame, what=f"提交验证码（{found.get('text')}）", once=True)
        else:
            locator.press("Enter")
            self.note("按回车提交验证码")

    def _login_form_showing(self) -> bool:
        return bool(self._find_input("password") and self._find_input("email"))

    def wait_gateway(self, interaction: Interaction, ready: Callable[[], bool], timeout: float,
                     verify_timeout: int) -> bool:
        """
        点「进入支付页」后等 PayTR 显示银行卡（已保存的卡 / 卡表单）。这时还没有点任何付款按钮，不会扣款。
        PayTR 有时会先要求验证（例如在它不认识的浏览器上，先用短信验证保存卡时填的手机号，才显示已保存的卡）：
        页面上有「发送验证码」就点；把验证码请求推送给用户，收到后填入，再继续等银行卡出现。
        页面上只是有「doğrulama / 3D Secure」之类的字样、没有输入框时不打扰用户，先继续等（多半是加载中的提示）。
        :param ready: 银行卡出现了返回 True
        :return: 银行卡是否出现了
        """
        start = time.time()
        effective_timeout = timeout * self.wait_scale
        deadline = start + effective_timeout
        seen_at = None
        notified = False
        requested = False
        pending = ""
        last_submit = 0.0
        last_feedback = 0.0
        last_heartbeat = start
        while True:
            self.adopt_new_page()
            if ready():
                if notified:
                    self.note("验证通过，支付页显示出银行卡了")
                return True
            now = time.time()
            if now >= deadline:
                return False
            if now - last_heartbeat >= 15:
                last_heartbeat = now
                if notified:
                    self.note(f"仍在等待支付页验证完成（已等待 {now - start:.0f} 秒）")
                else:
                    self.note(f"仍在等待支付页加载银行卡表单（已等待 {now - start:.0f}/{effective_timeout:.0f} 秒）")
            command = interaction.poll()
            if command == "cancel" or interaction.cancelled():
                self.snap("cancelled")
                raise FlowError("cancelled", "已按你的指令取消（还没有付款）")
            if command == "resend":
                requested = False
            elif command and command != "ok":
                pending = command
            verify = self._verify_frame_state()
            if not verify:
                seen_at = None
            else:
                vframe, vstate = verify
                seen_at = seen_at or now
                if not requested:
                    button = self.find("otp_request", frame=vframe, maxLen=40, selector=BUTTON_SELECTOR)
                    if button:
                        requested = True
                        self.click(button, frame=vframe, what=f"请求验证码（{button.get('text')}）")
                        self.settle(5)
                        continue
                if not notified and (vstate.get("otp") or requested or now - seen_at >= GATEWAY_VERIFY_GRACE):
                    notified = True
                    deadline = max(deadline, now + verify_timeout)
                    shot = self.snap("verify-gateway")
                    snippet = mask_card_text(vstate.get("focus") or vstate.get("snippet", ""))
                    self.note(f"支付页要求先验证（还没有付款）：{snippet[:160]}")
                    interaction.verification_needed("gateway", snippet, 0, shot)
                if pending and vstate.get("otp"):
                    self._submit_otp(vframe, vstate["otp"], pending)
                    pending = ""
                    last_submit = time.time()
                    self.settle(5)
                    continue
                if (vstate.get("errorText") and last_submit and now - last_submit > 4
                        and last_submit > last_feedback):
                    last_feedback = now
                    interaction.verification_feedback("PayTR 提示验证码不对或已过期：可以点「重新发送验证码」，"
                                                      "或直接回复新的验证码")
            try:
                self.page.wait_for_timeout(500)
            except Exception:  # noqa
                time.sleep(0.5)

    def _relay_codes(self, interaction: Interaction, timeout: int, purpose: str = "login") -> bool:
        """
        登录验证码（通常发到邮箱）转发：把验证码请求推送给用户，收到后填入。
        验证码错误时提示重发，最多 3 次。返回是否已经提交过验证码。
        """
        start = time.time()
        notified = False
        attempts = 0
        pending = ""
        last_feedback = 0.0
        while time.time() - start < timeout:
            command = interaction.poll()
            if command == "cancel" or interaction.cancelled():
                return False
            if command and command not in ("ok", "resend"):
                pending = command
            if not self.on_site(self.page.url):
                return False
            verify = None if self._login_form_showing() else self._verify_frame_state(same_site_only=True)
            if not verify or not verify[1].get("otp"):
                return attempts > 0
            vframe, state = verify
            if not self.same_origin(getattr(vframe, "url", "") or ""):
                return False
            if not notified:
                shot = self.snap(f"verify-{purpose}")
                snippet = mask_card_text(state.get("focus") or state.get("snippet", ""))
                interaction.verification_needed(purpose, snippet, 0, shot)
                notified = True
            if command == "resend":
                if not self.on_site(self.page.url) or not self.same_origin(getattr(vframe, "url", "") or ""):
                    return False
                resend_btn = (self.find("otp_resend", frame=vframe, maxLen=40, selector=BUTTON_SELECTOR)
                              or self.find("otp_request", frame=vframe, maxLen=40, selector=BUTTON_SELECTOR))
                if (resend_btn and self.on_site(self.page.url) and self.same_origin(getattr(vframe, "url", "") or "")
                        and self.click(resend_btn, frame=vframe, what=f"重新发送验证码（{resend_btn.get('text')}）")):
                    interaction.verification_feedback("已点击重新发送验证码，请查收新的验证码")
                    self.settle(5)
                    continue
                interaction.verification_feedback("当前页面未找到重发按钮，请稍后再试")
            if pending:
                if not self.on_site(self.page.url) or not self.same_origin(getattr(vframe, "url", "") or ""):
                    return False
                attempts += 1
                self._submit_otp(vframe, state["otp"], pending)
                pending = ""
                self.settle()
                self.pause(1.0, 2.0)
                if not self.on_site(self.page.url):
                    return False
                if self.is_logged_in() or attempts >= 3:
                    return True
                again = self._verify_frame_state(same_site_only=True)
                if again and again[1].get("errorText") and time.time() - last_feedback > 3:
                    last_feedback = time.time()
                    interaction.verification_feedback("验证码不对或已过期，请重新发送（重新登录可能会发来新的验证码）")
            try:
                self.page.wait_for_timeout(1000)
            except Exception:  # noqa
                time.sleep(1)
        return attempts > 0

    # ------------------------------------------------------------ 币安支付
    @staticmethod
    def _is_binance_host(url: str) -> bool:
        try:
            parsed = urlparse(url or "")
            host = parsed.hostname or ""
            return (parsed.scheme in ("https", "bnc") and parsed.port in (None, 443)
                    and parsed.username is None and "\\" not in url
                    and any(host == d or host.endswith("." + d) for d in ("binance.com", "binance.me", "binance.info")))
        except ValueError:
            return False

    def _binance_state(self, ignore_links: Optional[set] = None,
                       ignore_qr: Optional[List[str]] = None) -> Optional[Tuple[Any, Dict[str, Any]]]:
        """
        在当前页面的所有 frame 里找币安付款信息（二维码 / 付款链接 / 金额 / 倒计时）
        :param ignore_links: 点击付款前页面上就有的链接（不是本次付款单）
        """
        best = None
        for frame in self._frames():
            on_binance = self._is_binance_host(frame.url or "")
            if not on_binance and not self.on_site(frame.url or ""):
                continue
            try:
                state = frame.evaluate(JS_BINANCE_STATE, [list(ignore_qr or [])])
            except Exception:  # noqa
                continue
            if not isinstance(state, dict):
                continue
            state["links"] = [link for link in state.get("links") or []
                              if link not in (ignore_links or ()) and self._is_binance_host(link)]
            for selector in self.override_selectors("binance_qr"):
                try:
                    locator = frame.locator(selector).first
                    if locator.count() and locator.is_visible():
                        marker = locator.evaluate("el => { if (!el.getAttribute('data-mpx')) "
                                                  "el.setAttribute('data-mpx', 'q' + Math.random().toString(36).slice(2, 10)); "
                                                  "return el.getAttribute('data-mpx'); }")
                        state["qr"] = {"id": marker, "score": 99}
                        break
                except Exception:  # noqa
                    continue
            has_qr = bool(state.get("qr"))
            relevant = (on_binance and (has_qr or state.get("binanceText") or state.get("links"))) or \
                       (has_qr and state.get("binanceText")) or bool(state.get("links"))
            if not relevant:
                continue
            rank = (0 if has_qr else 1, 0 if on_binance else 1)
            if best is None or rank < best[0]:
                best = (rank, frame, state)
        if not best:
            return None
        frame, state = best[1], best[2]
        links = list(state.get("links") or [])
        if self._is_binance_host(frame.url or "") and not self.on_site(frame.url or ""):
            # 币安托管的收银台页面本身就是可分享的付款链接
            if frame.url not in links:
                links.insert(0, frame.url)
        state["links"] = [urljoin(frame.url or self.base_url, link) if not link.startswith("bnc://") else link
                          for link in links]
        return frame, state

    def _snap_element(self, frame: Any, marker: Dict[str, Any], name: str) -> Optional[Path]:
        if not self.recorder.directory:
            return None
        with self.recorder._lock:
            self.recorder.index += 1
            idx = self.recorder.index
        try:
            data = frame.locator(f'[data-mpx="{marker["id"]}"]').first.screenshot(timeout=10000)
            with self.recorder._lock:
                return self.recorder.write(f"{idx:02d}-{name}.png", data)
        except Exception as err:
            self.note(f"二维码截图失败：{redact_credentials(str(err))[:120]}")
            return None

    def check_codes_in_tab(self, known: Iterable[str], quantity: int, orders_before: Any = None) -> Tuple[List[str], str]:
        """另开一个标签页去订单页查兑换码（不打扰正在显示的付款页）；当前页面在 Oyunfor 站内时先用快速 fetch"""
        if orders_before is None:
            return [], ""
        from .api import JS_FETCH, parse_order_page

        orders_path = self.overrides.get("orders_url") or OYUNFOR_ORDERS_PATH
        orders_url = self.url(orders_path)
        if not self.on_site(orders_url):
            return [], ""
        if self.on_site(self.page.url or ""):
            try:
                res = self.page.evaluate(JS_FETCH, [orders_url, "GET", "", 15000])
                if isinstance(res, dict) and res.get("status") == 200 and not res.get("mitigated"):
                    final_url = str(res.get("url") or orders_url)
                    if (self.on_site(final_url)
                            and urlparse(final_url).path.rstrip("/") == urlparse(orders_before.url).path.rstrip("/")):
                        after = parse_order_page(res.get("text") or "", final_url, self.overrides.get("code_regex"))
                        new = [p for p in after.details if p not in orders_before.details]
                        if new or after.details or orders_before.details:
                            if len(new) != 1:
                                return [], ""
                            detail_url = self.url(new[0])
                            dres = self.page.evaluate(JS_FETCH, [detail_url, "GET", "", 15000])
                            if isinstance(dres, dict) and dres.get("status") == 200 and not dres.get("mitigated"):
                                d_final = str(dres.get("url") or detail_url)
                                if (self.on_site(d_final)
                                        and urlparse(d_final).path.rstrip("/") == new[0].rstrip("/")):
                                    dpage = parse_order_page(dres.get("text") or "", d_final,
                                                             self.overrides.get("code_regex"))
                                    if dpage.reveal_count == 0:
                                        fresh = [c for c in dpage.codes if c not in known]
                                        if fresh:
                                            return (fresh if len(fresh) <= quantity else []), d_final
                                        return [], ""
                        else:
                            if orders_before.reveal_count:
                                return [], ""
                            fresh = [c for c in after.codes if c not in known]
                            if fresh:
                                return (fresh if len(fresh) <= quantity else []), final_url
                            if after.reveal_count <= orders_before.reveal_count:
                                return [], ""
            except Exception:  # noqa
                pass

        main = self.page
        tab = None
        try:
            tab = self.context.new_page()
            self.page = tab
            self.goto(orders_path, "已购商品", wait_load=False)
            if (not self.on_site() or not self._page_ok()
                    or urlparse(tab.url).path.rstrip("/") != urlparse(orders_before.url).path.rstrip("/")):
                return [], ""
            after = parse_order_page(tab.content(), tab.url, self.overrides.get("code_regex"))
            new = [p for p in after.details if p not in orders_before.details]
            if new or after.details or orders_before.details:
                if len(new) != 1:
                    return [], ""
                return self.collect_detail_codes(new[0], known, quantity)
            if orders_before.reveal_count:
                return [], ""
            fresh = [code for code in after.codes if code not in known]
            if fresh:
                return (fresh if len(fresh) <= quantity else []), tab.url
            if after.reveal_count > orders_before.reveal_count:
                return self.collect_codes(known, quantity)
            return [], ""
        except FlowError as err:
            self.note(f"查订单失败：{err.message}")
            return [], ""
        except Exception as err:  # noqa
            self.note(f"查订单失败：{type(err).__name__}: {redact_credentials(str(err))[:120]}")
            return [], ""
        finally:
            self.page = main
            if tab is not None:
                try:
                    tab.close()
                except Exception:  # noqa
                    pass

    def submit_and_wait_binance(self, frame: Any, button: Dict[str, Any], interaction: Interaction,
                                pay_timeout: int, known: Iterable[str], quantity: int,
                                appear_timeout: int = 90, orders_before: Any = None) -> Tuple[str, str, List[str], str, bool]:
        """
        点击付款，拿到币安付款二维码/链接推送给用户，然后等用户付款。
        :return: (结果, 说明, 兑换码, 订单地址, 用户是否说过已付款)
        """
        baseline = self.outcome_baseline()
        before = self._binance_state()
        ignore_links = set(before[1].get("links") or []) if before else set()
        # 付款前就在页面上的「二维码样」图片（多半是币安 Logo）不算
        ignore_qr = [before[1]["qr"]["id"]] if before and before[1].get("qr") else []
        if interaction.cancelled():
            return OUT_CANCELLED, "已取消，未创建币安付款", [], "", False
        if not self.click(button, frame=frame, what=f"创建币安付款（{button.get('text')}）", once=True):
            return OUT_UNKNOWN, "未能确认币安付款按钮的点击结果", [], "", False
        start = time.time()
        shown_at = None
        seen_at = None
        user_paid = False
        binance_paid = False
        last_check = 0.0
        last_links = ""
        known = known if known is not None else ()
        while True:
            now = time.time()
            if shown_at is None and now - start > appear_timeout:
                self.snap("binance-not-shown")
                return OUT_FAILED, "提交后没有出现币安付款二维码或链接", [], "", user_paid
            self.adopt_new_page()
            command = interaction.poll()
            if command == "cancel" or interaction.cancelled():
                self.snap("cancelled")
                if user_paid or binance_paid or command == "ok":
                    return OUT_UNKNOWN, "已报告付款后停止等待，尚未确认发货", [], "", True
                return OUT_CANCELLED, "已按你的指令取消（不付款的话，币安订单到期会自动关闭）", [], "", user_paid
            if command:
                if not user_paid:
                    self.note("用户表示已付款，去订单页确认")
                user_paid = True
                last_check = 0.0

            outcome, detail = self._outcome_state(baseline)
            if outcome == OUT_SUCCESS:
                self.snap("result-success")
                return OUT_SUCCESS, detail, [], "", user_paid
            if outcome == OUT_FAILED:
                self.snap("result-failed")
                if user_paid or binance_paid:
                    return OUT_UNKNOWN, "已报告付款，但商店返回失败", [], "", True
                return OUT_FAILED, detail, [], "", user_paid

            state = self._binance_state(ignore_links, ignore_qr)
            if state:
                bframe, info = state
                text = info.get("text") or ""
                if not binance_paid and any(re.search(p, text) for p in BINANCE_PAID_TEXT):
                    binance_paid = True
                    self.note("币安页面显示已付款，等待 Oyunfor 发货")
                    self.snap("binance-paid")
                    last_check = 0.0
                elif not binance_paid and any(re.search(p, text) for p in BINANCE_EXPIRED_TEXT) and shown_at:
                    self.snap("binance-expired")
                    if user_paid:
                        return OUT_UNKNOWN, "已报告付款，但币安付款单已过期或关闭", [], "", True
                    return OUT_TIMEOUT, "币安付款单已过期或关闭", [], "", user_paid
                links = "|".join(info.get("links") or [])
                seen_at = seen_at or now
                # 币安页面上链接先出来、二维码要再画一会儿：第一次推送等二维码（最多 BINANCE_QR_GRACE 秒），
                # 只推一条带二维码的消息；之后只有付款链接变了才重推
                first_ready = shown_at is None and (info.get("qr") or now - seen_at >= BINANCE_QR_GRACE)
                relink = shown_at is not None and links and links != last_links and not binance_paid
                if first_ready or relink:
                    last_links = links
                    shown_at = shown_at or time.time()
                    if not (user_paid or binance_paid):
                        last_check = now
                    shot = self.snap("binance-pay")
                    qr = self._snap_element(bframe, info["qr"], "binance-qr") if info.get("qr") else None
                    self.note(f"币安付款信息：金额 {info.get('amount') or '?'} {info.get('currency') or ''}，"
                              f"倒计时 {info.get('countdown') or '?'}，链接 {len(info.get('links') or [])} 个，"
                              f"二维码 {'有' if qr else '无'}")
                    interaction.payment_needed(info, qr, shot)

            if shown_at is not None:
                # 付款后 Oyunfor 页面不一定自动跳转：定期去订单页看看（币安显示已付款 / 用户说已付款后查得更勤）
                interval = 10 if (user_paid or binance_paid) else 30
                if now - last_check > interval:
                    last_check = now
                    codes, order_url = self.check_codes_in_tab(known, quantity, orders_before)
                    if codes:
                        self.note("订单页已经出现新的兑换码")
                        return OUT_SUCCESS, "订单页出现了新的兑换码", codes, order_url, user_paid
                    if user_paid and not binance_paid:
                        interaction.payment_feedback("还没在订单里查到付款，继续等待（币安确认通常需要几十秒）")
                if now - shown_at > pay_timeout:
                    codes, order_url = self.check_codes_in_tab(known, quantity, orders_before)
                    if codes:
                        return OUT_SUCCESS, "订单页出现了新的兑换码", codes, order_url, user_paid
                    self.snap("binance-timeout")
                    if user_paid or binance_paid:
                        return OUT_UNKNOWN, f"{pay_timeout // 60} 分钟内没有等到 Oyunfor 发货", [], "", True
                    return OUT_TIMEOUT, f"{pay_timeout // 60} 分钟内没有检测到付款", [], "", user_paid
            try:
                self.page.wait_for_timeout(1000)
            except Exception:  # noqa
                time.sleep(1)

    # ------------------------------------------------------------ 兑换码
    def scan_codes(self) -> List[str]:
        codes: List[str] = []
        custom = self.overrides.get("code_regex")
        for frame in self._frames():
            if frame is not self.page.main_frame and not self.on_site(frame.url or ""):
                continue
            text = self.page_text(frame).get("text") or ""
            try:
                text += "\n" + (frame.evaluate(JS_INPUT_VALUES) or "")
            except Exception:  # noqa
                pass
            for code in extract_codes(text, custom):
                if code not in codes:
                    codes.append(code)
        return codes

    def reveal_codes(self) -> int:
        clicked = 0
        for _ in range(10):
            found = self.find("reveal_code", maxLen=30, skipMarked=True)
            if not found:
                break
            try:
                self.page.locator(f'[data-mpx="{found["id"]}"]').first.evaluate(
                    "el => el.setAttribute('data-mpx-skip', '1')")
            except Exception:  # noqa
                pass
            before_codes = set(self.scan_codes())
            if not self.click(found, what=f"显示兑换码（{found.get('text')}）"):
                break
            clicked += 1
            deadline = time.time() + 3.0 * self.wait_scale
            while True:
                if set(self.scan_codes()) - before_codes:
                    break
                if time.time() >= deadline:
                    break
                try:
                    self.page.wait_for_timeout(300)
                except Exception:  # noqa
                    time.sleep(0.3)
        return clicked

    def collect_detail_codes(self, path: str, known: Iterable[str], quantity: int) -> Tuple[List[str], str]:
        """只在已核对的新增订单详情上点击显示，不去列表里猜最新一笔。"""
        from .api import ORDER_DETAIL_RE

        if not ORDER_DETAIL_RE.fullmatch(path):
            return [], ""
        self.goto(path, "新订单详情", wait_load=False)
        if not self.on_site() or urlparse(self.page.url).path.rstrip("/") != path.rstrip("/") or not self._page_ok():
            return [], ""
        codes = [code for code in self.scan_codes() if code not in known]
        if len(codes) < quantity and self.reveal_codes():
            codes = [code for code in self.scan_codes() if code not in known]
        self.snap("order-detail")
        return (codes if len(codes) <= quantity else []), self.page.url

    def collect_codes(self, known: Iterable[str], quantity: int = 1) -> Tuple[List[str], str]:
        """只有列表新增了显示按钮且无旧隐藏码时才调用。禁止在支付页或历史订单上猜测。"""
        from .api import parse_order_page

        path = self.overrides.get("orders_url") or OYUNFOR_ORDERS_PATH
        if not self.on_site() or urlparse(self.page.url).path.strip("/") != urlparse(path).path.strip("/"):
            self.goto(path, "已购商品", wait_load=False)
        if not self.on_site() or urlparse(self.page.url).path.strip("/") != urlparse(path).path.strip("/") or not self._page_ok():
            return [], ""
        page = parse_order_page(self.page.content(), self.page.url, self.overrides.get("code_regex"))
        if page.details or page.reveal_count > quantity:
            return [], ""
        codes = [code for code in self.scan_codes() if code not in known]
        if len(codes) < quantity and page.reveal_count and self.reveal_codes():
            codes = [code for code in self.scan_codes() if code not in known]
        self.snap("orders-revealed")
        return (codes if len(codes) <= quantity else []), self.page.url

    def _page_ok(self) -> bool:
        data = self.page_text()
        title = fold(data.get("title"))
        if re.search(r"(404|bulunamadi|not found|hata)", title):
            return False
        return not self.cf_error_code()


def load_overrides(raw: Optional[str]) -> Tuple[Dict[str, Any], str]:
    """解析用户填写的选择器覆盖 JSON"""
    text = (raw or "").strip()
    if not text:
        return {}, ""
    try:
        data = json.loads(text)
    except Exception as err:  # noqa
        return {}, f"选择器覆盖不是合法 JSON：{err}"
    if not isinstance(data, dict):
        return {}, "选择器覆盖必须是 JSON 对象"
    return data, ""
