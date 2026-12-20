"""
Oyunfor 网站接口：和网站自己页面上的脚本发的请求一模一样（从 oyunfor.com 的 custom.js / orders.js / 购物车页脚本确认）。

    GET  /sepetim                     购物车页：csrf_token、商品行、总额、余额（userPrice）、下单按钮状态
    GET  <分类页>                      每张卡片的 .addToCart[data-id][data-type][data-price][data-name]
    POST /basket/addBasket            productID / productType / secenekler / counts / tutar / optionsc / sideProductId
                                      成功返回购物车商品列表；失败返回 {msg} 或 {limitmsg}
    POST /basket/removeBasketProduct  productID(=编号-类型) / productType → {status, msg}

网站每次请求都会换新的 csrf_token，这里每次都用最新的。
两种发请求的方式，接口完全一样：
  - HttpTransport：优先用 curl_cffi 直接发 HTTP，无需启动浏览器。
  - PageTransport：使用浏览器会话。查询在页面中执行，购物车写入通过共享 Cookie 的请求上下文发送一次。

本模块不依赖 MoviePilot，便于单独测试。
"""
import json
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlparse
from uuid import uuid4

from .browser import redact_credentials
from .shop import (APPLE_CODE_GROUPED_RE, APPLE_CODE_RE, CATEGORY_PATH, OYUNFOR_CART_PATH, OYUNFOR_ORDERS_PATH,
                   apple_card_range, catalog_groups, extract_codes, fold, lira_price, parse_number,
                   valid_catalog_item)

# 没有记录到浏览器 UA 时用的 UA（requests 后备时用；curl_cffi 用它自己模拟的 Chrome UA）
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/140.0.0.0 Safari/537.36")
LOGIN_PATH_RE = re.compile(r"/(giris|login|uye-girisi)(/|$|\?)", re.I)
CART_OR_ACCOUNT_PATH_RE = re.compile(
    r"^/(?:sepetim?|cart|basket|orders?|profil|hesabim|account|odeme[^/]*|pay(?:ment)?|checkout)(?:/|$)", re.I
)
# 「100 - 2000 TL App Store Card」这种自定义金额卡
RANGE_NAME_RE = re.compile(r"(\d{2,6})\s*(?:-|–|~)\s*(\d{2,6})\s*(?:tl|try|₺)", re.I)
FACE_NAME_RE = re.compile(r"^\s*(\d{2,5})\s*(?:tl|try|₺)\b", re.I)
CHALLENGE_MARKERS = ("_cf_chl_opt", "challenge-platform", "cf-challenge", "<title>just a moment",
                     "<title>bir dakika", "cf_chl_")


# Cloudflare 的 Cookie 域是主域（.oyunfor.com）；网站自己发的（PHPSESSID / InBasket / __ga_sc）都是主机域（www.oyunfor.com）。
# 如果把 InBasket 错存到 .oyunfor.com，删购物车时服务器发「InBasket=deleted; path=/」（主机域）删不掉它，旧商品永远清不掉。
WILDCARD_COOKIES = frozenset({"cf_clearance", "__cf_bm", "_cfuvid"})
HOST_ONLY_COOKIES = frozenset({"inbasket", "phpsessid", "__ga_sc"})
ALLOWED_POST_PATHS = frozenset({"/basket/addBasket", "/basket/removeBasketProduct"})
FRESH_READ_PARAM = "_oyunfor_check"


def _is_fresh_read(url: str) -> bool:
    return any(key == FRESH_READ_PARAM for key, _ in parse_qsl(urlparse(url).query))


def _post_headers(base_url: str) -> Dict[str, str]:
    return {"X-Requested-With": "XMLHttpRequest", "Origin": base_url,
            "Referer": base_url + OYUNFOR_CART_PATH,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}


def cookie_domain(host: str) -> str:
    """站点主域（.oyunfor.com），IP / localhost 返回本身"""
    host = host or ""
    if not host or "." not in host or host.replace(".", "").isdigit():
        return host
    return "." + ".".join(host.split(".")[-2:])


def cookie_domain_for(name: str, host: str) -> str:
    """单个 Cookie 的默认域：Cloudflare Cookie 写主域（.oyunfor.com），其余写完整主机名（www.oyunfor.com）"""
    low = (name or "").lower()
    if low in WILDCARD_COOKIES or low.startswith(("cf_", "__cf")):
        return cookie_domain(host)
    return host or cookie_domain(host)


def clean_cookies(cookies: Iterable[Dict[str, Any]], host: str) -> List[Dict[str, Any]]:
    """
    清理旧版本错存到主域（.oyunfor.com）的 Cookie：
      - 主域上的 InBasket 一律丢弃（网站只在 www.oyunfor.com 写它，主域上的一定是旧版残留，会挡住删购物车）；
      - PHPSESSID 等主机域 Cookie 同时存在于主域和主机域时去掉主域重复份，只有主域时迁到主机域；
      - 其他非 Cloudflare Cookie 若主机域已有同名份，也去掉主域重复份。
    """
    items = [dict(c) for c in cookies or [] if isinstance(c, dict) and c.get("name") and c.get("value") is not None]
    root = cookie_domain(host)
    if not host or root == host:
        return items
    host_low = host.lower()
    root_low = root.lower()
    host_names = {str(c["name"]).lower() for c in items if str(c.get("domain") or "").lower() == host_low}
    cleaned: List[Dict[str, Any]] = []
    seen: Dict[Tuple[str, str, str], int] = {}
    for c in items:
        name = str(c["name"])
        low = name.lower()
        dom = str(c.get("domain") or "")
        if dom.lower() == root_low:
            if low == "inbasket":
                continue
            if low in HOST_ONLY_COOKIES:
                if low in host_names:
                    continue
                c["domain"] = host
                dom = host
            elif low not in WILDCARD_COOKIES and not low.startswith(("cf_", "__cf")) and low in host_names:
                continue
        key = (name, dom.lower(), str(c.get("path") or "/"))
        if key in seen:
            cleaned[seen[key]] = c
        else:
            seen[key] = len(cleaned)
            cleaned.append(c)
    return cleaned


# ---------------------------------------------------------------- 错误
class SiteError(Exception):
    """网站拒绝了这次操作（message 是网站给的原话或说明）"""

    def __init__(self, message: str, kind: str = "failed"):
        super().__init__(message)
        self.message = message
        self.kind = kind


class ChallengeError(SiteError):
    """被 Cloudflare 质询拦住了（直连时会出现，改用浏览器）"""

    def __init__(self, message: str = "被 Cloudflare 质询拦截"):
        super().__init__(message, "blocked")


class TransportError(SiteError):
    """网络错误：请求可能没发出去，也可能发出去了没收到回应"""

    def __init__(self, message: str):
        super().__init__(message, "network")


class SiteDownError(TransportError):
    """网站一直返回 5xx（Cloudflare 520 之类，源服务器出错）"""


# ---------------------------------------------------------------- 数据
@dataclass
class Reply:
    status: int
    url: str
    text: str
    headers: Dict[str, str] = field(default_factory=dict)


@dataclass
class CartItem:
    key: str                # 购物车里的编号：「商品编号-类型」，如 11811-1
    product_id: str
    product_type: str
    name: str = ""
    price: Optional[float] = None   # 单价
    # 购物车页面缺少有效数量时不能猜成 1 张
    qty: int = 0


@dataclass
class Cart:
    logged_in: Optional[bool] = None
    csrf: str = ""
    items: List[CartItem] = field(default_factory=list)
    total: Optional[float] = None       # 商品总额（.genelToplam）
    pay_total: Optional[float] = None   # 有优惠时的应付（.indirimgenelToplam），没有时同 total
    balance: Optional[float] = None     # 账户余额（页面脚本里的 userPrice）
    # 下单按钮：order = 「Alışverişi Tamamla」(.siparisTamamla，余额够，点了直接用余额下单)
    #          topup = 「Ödeme Yap」(.alisVerisiTamamlaOdemeYap，余额不够，先去补差额)
    #          guest = 没登录（redirectByValidate）
    mode: Optional[str] = None
    stock_problem: bool = False         # 购物车里有缺货商品（.stokUyariVer）
    needs_input: bool = False           # 有必须填写的项目（.giftInput）
    url: str = ""
    currency: str = ""                  # 显式识别到的货币单位（TL / USD / EUR / GBP 等，未标明时为空串）
    evidence_conflict: bool = False

    def find(self, product_id: str) -> Optional[CartItem]:
        for item in self.items:
            if item.product_id == str(product_id):
                return item
        return None

    @property
    def due(self) -> Optional[float]:
        return self.pay_total if self.pay_total is not None else self.total

    def topup_amount(self) -> Optional[float]:
        """余额不够时要补的差额（和网站脚本的算法一样：应付 - 余额）"""
        if self.due is None or self.balance is None:
            return None
        return round(max(0.0, self.due - self.balance), 2)

    def describe(self) -> str:
        parts = [f"{item.name or item.key} × {item.qty}" for item in self.items] or ["（空）"]
        text = "；".join(parts)
        if self.total is not None:
            text += f"；总额 {self.total:.2f} TL"
        if self.balance is not None:
            text += f"；余额 {self.balance:.2f} TL"
        return text


@dataclass
class OrderReply:
    status: Optional[int]
    message: str = ""
    token_error: bool = False
    raw: Any = None


@dataclass
class OrderPage:
    """单次读取的已购商品。下单前后的快照只在本次任务内存中存在。"""
    url: str
    codes: List[str]
    details: List[str] = field(default_factory=list)
    reveal_count: int = 0
    csrf: str = ""


# ---------------------------------------------------------------- HTML 解析
class _Collector(HTMLParser):
    """
    收集解析购物车 / 分类页需要的元素（按属性解析，不怕属性值里带 > 之类的字符）。
    只读起始标签的属性；class 命中 capture 的元素顺带收集里面的文字。
    """

    _VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
                       "source", "track", "wbr"})
    _BLOCK = frozenset({"div", "p", "li", "tr", "br", "h1", "h2", "h3", "h4", "td"})

    def __init__(self, capture: Iterable[str] = (), scoped: bool = False):
        super().__init__(convert_charrefs=True)
        self.tags: List[Tuple[str, Dict[str, str]]] = []
        self.capture = set(capture)
        self.captured: Dict[str, List[Tuple[Dict[str, str], str]]] = {}
        self.ancestors: Dict[int, Tuple[Dict[str, str], ...]] = {}
        self.conflicting_attrs: set = set()
        self.scoped = scoped
        self._stack: List[Tuple[str, Dict[str, str]]] = []
        self._open: List[Tuple[int, str, Dict[str, str], List[str]]] = []
        self.text_parts: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "template"):
            self._skip += 1
        if self._skip:
            return
        if tag in self._BLOCK:
            self.text_parts.append("\n")
        data: Dict[str, str] = {}
        for key, raw in attrs:
            value = raw if raw is not None else ""
            if key in data and data[key] != value:
                self.conflicting_attrs.add(id(data))
            data.setdefault(key, value)
        self.tags.append((tag, data))
        if self.scoped:
            self.ancestors[id(data)] = tuple(parent for _, parent in self._stack)
        if (self.scoped or self.capture) and tag not in self._VOID:
            self._stack.append((tag, data))
            for name in self.capture & (_classes(data) | {f"@{tag}"}):
                self._open.append((len(self._stack), name, data, []))

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template") and self._skip:
            self._skip -= 1
            return
        if self._skip:
            return
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == tag:
                while self._open and self._open[-1][0] > idx:
                    _, name, attrs, parts = self._open.pop()
                    self.captured.setdefault(name, []).append((attrs, " ".join(parts).strip()))
                del self._stack[idx:]
                break
        if tag in self._BLOCK:
            self.text_parts.append("\n")
        elif tag == "span":
            self.text_parts.append(" ")

    def handle_data(self, data):
        if self._skip:
            return
        self.text_parts.append(data)
        for _, _, _, parts in self._open:
            parts.append(data)

    def text(self) -> str:
        raw = "".join(self.text_parts)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw.split("\n")]
        return "\n".join(line for line in lines if line)


def _classes(attrs: Dict[str, str]) -> set:
    return set((attrs.get("class") or "").split())


def _attr(attrs: Dict[str, str], *names: str) -> str:
    for name in names:
        value = attrs.get(name.lower())
        if value:
            return value.strip()
    return ""


def html_to_text(html: str) -> str:
    collector = _Collector()
    try:
        collector.feed(html or "")
        collector.close()
    except Exception:  # noqa
        pass
    return collector.text()


def is_challenge(status: int, text: str, headers: Optional[Dict[str, str]] = None) -> bool:
    if (headers or {}).get("cf-mitigated", "").lower() == "challenge":
        return True
    if status in (403, 429, 503):
        low = (text or "")[:6000].lower()
        return any(marker in low for marker in CHALLENGE_MARKERS)
    return False


def _detect_currency(texts: Iterable[str]) -> str:
    combined = " ".join(texts or ())
    if not combined.strip():
        return ""
    if re.search(r"\$|(?<![a-z])usd(?![a-z])", combined, re.I):
        return "USD"
    if re.search(r"€|(?<![a-z])eur(?![a-z])", combined, re.I):
        return "EUR"
    if re.search(r"£|(?<![a-z])gbp(?![a-z])", combined, re.I):
        return "GBP"
    if re.search(r"₺|(?<![a-z])(?:tl|try)(?![a-z])", combined, re.I):
        return "TL"
    return ""


_CART_KEY = re.compile(r"(?P<id>[1-9][0-9]{0,19})-(?P<type>[1-9][0-9]{0,3})")
_EMPTY_CART_TEXT = re.compile(r"\bsepetinizde urun bulunmamaktadir\b|\bsepetiniz bos\b")


def _hidden(attrs: Dict[str, str]) -> bool:
    return ("hidden" in attrs or fold(attrs.get("aria-hidden")) == "true"
            or bool(re.search(r"(?i)(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
                              attrs.get("style") or "")))


def _disabled(attrs: Dict[str, str]) -> bool:
    return ("disabled" in attrs or fold(attrs.get("aria-disabled")) == "true"
            or bool({"disabled", "is-disabled", "btn-disabled"} & _classes(attrs)))


def parse_cart_html(html: str, url: str = "") -> Cart:
    """解析购物车页（/sepetim）"""
    cart = Cart(url=url)
    source = html or ""
    collector = _Collector(capture=("genelToplam", "indirimgenelToplam", "dfiyat", "name_spec"), scoped=True)
    try:
        collector.feed(source)
        collector.close()
    except Exception:  # noqa
        cart.evidence_conflict = True
        return cart
    rows: Dict[str, CartItem] = {}
    row_keys: Dict[int, str] = {}
    mini: set = set()
    qty: Dict[str, set] = {}
    modes = set()
    disabled_checkout = False
    for tag, attrs in collector.tags:
        classes = _classes(attrs)
        if tag == "meta" and attrs.get("name") == "csrf_token":
            cart.csrf = attrs.get("content") or ""
        key = _attr(attrs, "data-productid")
        ancestors = collector.ancestors[id(attrs)]
        scope = next((parent for parent in reversed(ancestors) if "sepetItem" in _classes(parent)), None)
        if "sepettenCikar" in classes and tag != "i":
            match = _CART_KEY.fullmatch(key)
            ptype = _attr(attrs, "data-producttype")
            if not match or ptype != match.group("type") or id(attrs) in collector.conflicting_attrs:
                cart.evidence_conflict = True
                continue
            if "removeBasket" in classes:
                if key in rows or (scope is not None and id(scope) in row_keys):
                    cart.evidence_conflict = True
                    continue
                name = _attr(attrs, "data-productname")
                price = lira_price(_attr(attrs, "data-productprice"))
                rows[key] = CartItem(key, match.group("id"), ptype, name, price)
                if scope is not None:
                    row_keys[id(scope)] = key
                if not name or (attrs.get("data-productprice") and price is None):
                    cart.evidence_conflict = True
            else:
                mini.add(key)
        if tag == "input" and ({"adetonChange", "adetonChange2"} & classes or ("qty" in classes and key)):
            raw = (attrs.get("value") or "").strip()
            match = _CART_KEY.fullmatch(key)
            ptype = _attr(attrs, "data-producttype")
            if (not match or ptype != match.group("type") or id(attrs) in collector.conflicting_attrs
                    or not re.fullmatch(r"[1-9][0-9]{0,5}", raw)
                    or (scope is not None and row_keys.get(id(scope), key) != key)):
                cart.evidence_conflict = True
            else:
                qty.setdefault(key, set()).add(int(raw))
        if (tag == "button" and any("alisverisTamamlaRealDiv" in _classes(parent) for parent in ancestors)
                and not any(_hidden(node) for node in (*ancestors, attrs))):
            checkout_modes = set()
            if "siparisTamamla" in classes:
                checkout_modes.add("order")
            if {"alisVerisiTamamlaOdemeYap", "odmbttn"} & classes:
                checkout_modes.add("topup")
            if "redirectByValidate" in (attrs.get("onclick") or ""):
                checkout_modes.add("guest")
            if checkout_modes and (_disabled(attrs) or id(attrs) in collector.conflicting_attrs):
                disabled_checkout = True
            else:
                modes.update(checkout_modes)
        if "stokUyariVer" in classes:
            cart.stock_problem = True
        if "giftInput" in classes:
            cart.needs_input = True
    if mini.difference(rows) or qty.keys() != rows.keys():
        cart.evidence_conflict = True
    if any("sepetItem" in _classes(attrs) and id(attrs) not in row_keys for _, attrs in collector.tags):
        cart.evidence_conflict = True
    for attrs, name in collector.captured.get("name_spec", []):
        scope = next((parent for parent in reversed(collector.ancestors[id(attrs)])
                      if id(parent) in row_keys), None)
        if scope is not None and fold(name) != fold(rows[row_keys[id(scope)]].name):
            cart.evidence_conflict = True
    for attrs, text in collector.captured.get("dfiyat", []):
        item = rows.get(_attr(attrs, "data-id"))
        marked_price = lira_price(_attr(attrs, "data-fiyat"))
        visible_price = lira_price(text, require_currency=True)
        if (item is None or marked_price is None or visible_price != marked_price
                or (item.price is not None and item.price != marked_price)):
            cart.evidence_conflict = True
        else:
            item.price = marked_price
    for key, item in rows.items():
        quantities = qty.get(key, set())
        if len(quantities) == 1:
            item.qty = next(iter(quantities))
        else:
            cart.evidence_conflict = True
        cart.items.append(item)
    total_texts = [text for _, text in collector.captured.get("genelToplam", [])]
    discounted_texts = [text for _, text in collector.captured.get("indirimgenelToplam", [])]

    def cart_total(texts: List[str]) -> Optional[float]:
        if not texts:
            return None
        prices = {lira_price(text, require_currency=True) for text in texts}
        if len(prices) == 1 and None not in prices:
            return next(iter(prices))
        cart.evidence_conflict = True
        return None

    cart.total = cart_total(total_texts)
    cart.pay_total = cart_total(discounted_texts) if discounted_texts else cart.total
    cart.currency = _detect_currency(total_texts + discounted_texts)
    # 余额：购物车页脚本里的 var/let/const userPrice = parseFloat("1650.00")（没登录时是空串）
    match = re.search(r"(?:var|let|const)\s+userPrice\s*=\s*parseFloat\(\s*[\"']?([\d.,]+)[\"']?\s*\)", source)
    if match:
        cart.balance = parse_number(match.group(1))
    if len(modes) == 1:
        cart.mode = next(iter(modes))
    elif modes or (disabled_checkout and cart.items):
        cart.evidence_conflict = True
    # 登录状态：下单按钮最可靠；其次看页头的「Çıkış」/「Giriş Yap」链接
    hrefs = [attrs.get("href") or "" for tag, attrs in collector.tags if tag == "a"]
    if cart.mode in ("order", "topup"):
        cart.logged_in = True
    elif any(re.search(r"/(cikis|logout)(/|$|\?)", href, re.I) for href in hrefs):
        cart.logged_in = True
    elif cart.mode == "guest" or any(re.search(r"/giris/?$", href, re.I) for href in hrefs):
        cart.logged_in = False
    if cart.balance is None and cart.logged_in:
        cart.balance = _balance_from_text(collector.text())
    return cart


def _balance_from_text(text: str) -> Optional[float]:
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        low = fold(line)
        if re.search(r"\bbakiye", low):
            for candidate in (line, lines[i + 1] if i + 1 < len(lines) else ""):
                match = re.search(r"(\d[\d.,]*)\s*(?:tl|₺|try)\b", candidate, re.I)
                if match:
                    return parse_number(match.group(1))
    return None


def parse_catalog_html(html: str, *, detail: bool = False) -> List[Dict[str, Any]]:
    """保留实时加购按钮的字段以及同一编号上的分歧，供购前核对。"""
    collector = _Collector(capture=("productText", "addToCart", "notranslate", "@title", "@h1"), scoped=True)
    try:
        collector.feed(html or "")
        collector.close()
    except Exception:  # noqa
        return []
    def error_heading(text: str) -> bool:
        value = fold(text).strip()
        if re.match(r"^(?:giris(?: yap)?|uye girisi|login|sign in|just a moment|access denied|sayfa bulunamadi)\b",
                    value):
            return True
        if re.match(r"^(?:404|403|500)\s*[:.-]", value):
            return True
        return bool(re.fullmatch(
            r"(?:404|403|500)(?:\s+(?:error|not found|forbidden|internal server error|service unavailable))?",
            value))

    if any(error_heading(text) for key in ("@title", "@h1")
           for _, text in collector.captured.get(key, [])):
        return []
    has_product_grid = any("products" in _classes(attrs) for _, attrs in collector.tags)
    displayed_names: Dict[int, set] = {}
    for attrs, text in collector.captured.get("productText", []):
        for parent in reversed(collector.ancestors[id(attrs)]):
            if "productBox" in _classes(parent):
                displayed_names.setdefault(id(parent), set()).add(fold(text))
                break
    displayed_prices: Dict[int, set] = {}
    for attrs, text in collector.captured.get("notranslate", []):
        if not re.fullmatch(r"(?:[0-9][0-9\s.,]*(?:TL|TRY|USD|EUR|GBP|[₺$€£])|"
                            r"(?:TL|TRY|USD|EUR|GBP|[₺$€£])\s*[0-9][0-9\s.,]*)", text, re.I):
            continue
        for parent in reversed(collector.ancestors[id(attrs)]):
            if "productBox" in _classes(parent):
                displayed_prices.setdefault(id(parent), set()).add(lira_price(text, require_currency=True))
                break
    page_titles = {fold(text) for _, text in collector.captured.get("@h1", []) if text}
    out: List[Dict[str, Any]] = []
    seen = set()
    for attrs, label in collector.captured.get("addToCart", []):
        ancestors = collector.ancestors[id(attrs)]
        if any(_hidden(node) for node in (*ancestors, attrs)) or any(
                name in _classes(node) for node in ancestors for name in
                ("recommendedProducts", "relatedProducts", "recommendations", "upsell")):
            continue
        product_box = next((parent for parent in reversed(ancestors) if "productBox" in _classes(parent)), None)
        if has_product_grid and not detail and not any("products" in _classes(parent) for parent in ancestors):
            continue
        pid = _attr(attrs, "data-id")
        if not re.fullmatch(r"[1-9][0-9]{0,19}", pid):
            continue
        name = _attr(attrs, "data-name")
        if detail and product_box is not None and fold(name) not in page_titles:
            continue
        titles = displayed_names.get(id(product_box))
        price = _attr(attrs, "data-price")
        prices = displayed_prices.get(id(product_box))
        disabled = _disabled(attrs) or "stockNotify" in _classes(attrs)
        available = (not disabled and id(attrs) not in collector.conflicting_attrs
                     and fold(label) in ("sepete ekle", "add to cart", "add to basket")
                     and (not titles or titles == {fold(name)})
                     and (not prices or (None not in prices and prices == {lira_price(price)}))
                     and (not detail or page_titles == {fold(name)}))
        item = {"id": pid, "type": _attr(attrs, "data-type"), "price": price,
                "name": name, "options": _attr(attrs, "data-options") or "[]",
                "currency": _attr(attrs, "data-currency", "data-price-currency"), "available": available}
        signature = tuple(item.values())
        if signature in seen:
            continue
        seen.add(signature)
        out.append(item)
    return out


def find_custom_item(items: Iterable[Dict[str, Any]], amount: int) -> Optional[Dict[str, Any]]:
    """查找能够填写指定金额的唯一 Apple 礼品卡。"""
    matching = []
    for rows in catalog_groups(items).values():
        ranges = [apple_card_range(row["title"]) for row in rows]
        if not any(limits and limits[0] <= amount <= limits[1] for limits in ranges):
            continue
        if len(rows) != 1:
            return None
        item = rows[0]
        if valid_catalog_item(item):
            matching.append({"id": item["id"], "type": item["type"], "price": float(amount),
                             "title": f"{amount} TL（{item['title']}）", "tutar": f"{amount}.0", "custom": True})
    if len(matching) == 1:
        return matching[0]
    return None


ORDER_DETAIL_RE = re.compile(r"/(?:hesabim/siparis|profil/(?:aldiklarim|siparis-detay)|orders)/[0-9]{1,20}/?")


def parse_order_page(html: str, url: str, custom: Optional[str] = None) -> OrderPage:
    """一次解析兑换码、显示按钮、订单详情及轮换后的令牌，不执行页面脚本。"""
    collector = _Collector()
    collector.feed(html or "")
    collector.close()
    source = urlparse(url)
    text = collector.text()
    values = []
    details = []
    csrf = ""
    for tag, attrs in collector.tags:
        if tag == "meta" and attrs.get("name") == "csrf_token":
            csrf = attrs.get("content") or ""
        if tag == "input" and attrs.get("type", "").lower() not in ("password", "hidden"):
            value = attrs.get("value", "")
            if 8 <= len(value) <= 80:
                values.append(value)
        if tag != "a" or not attrs.get("href"):
            continue
        try:
            link = urlparse(urljoin(url, attrs["href"]))
        except ValueError:
            continue
        # 只接受同源、已知详情路径和纯数字订单号，绝不把页面上任意链接变成请求。
        if ((source.scheme, source.netloc) != (link.scheme, link.netloc)
                or link.query or link.params or not ORDER_DETAIL_RE.fullmatch(link.path)):
            continue
        path = link.path.rstrip("/")
        if path not in details:
            details.append(path)
    codes = extract_codes(text + "\n" + "\n".join(values), custom)
    reveal_count = len(re.findall(r"\b(?:kod(?:u|lari)? (?:goster|gor)|epin(?:i)? goster|show (?:pin|code)|reveal)\b",
                                  fold(text)))
    return OrderPage(url, codes, details, reveal_count, csrf)


def page_codes(html: str, custom: Optional[str] = None) -> List[str]:
    return parse_order_page(html, "", custom).codes


def sanitize_page(html: str, custom_regex: Optional[str] = None) -> str:
    """存诊断文件前去掉兑换码、像卡号的长数字、凭据 URL 和输入框里的值"""
    text = re.sub(r'(<input\b[^>]*?\bvalue=")([^"]*)(")', r"\1***\3", html or "", flags=re.I)
    text = re.sub(r"(<input\b[^>]*?\bvalue=')([^']*)(')", r"\1***\3", text, flags=re.I)
    text = re.sub(r"(<input\b[^>]*?\bvalue=)([^\s\"'>][^\s>]*)", r"\1***", text, flags=re.I)
    text = re.sub(r"(<textarea\b[^>]*>)(.*?)(</textarea>)", r"\1***\3", text, flags=re.I | re.S)
    text = redact_credentials(text)
    if isinstance(custom_regex, str) and custom_regex and len(custom_regex) <= 512:
        try:
            compiled = re.compile(custom_regex)
            text = compiled.sub("[code]", text)
        except (re.error, OverflowError, RecursionError, TypeError, ValueError):
            pass
    text = APPLE_CODE_RE.sub("[code]", text)
    text = APPLE_CODE_GROUPED_RE.sub("[code]", text)
    return re.sub(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)", "[redacted]", text)


# ---------------------------------------------------------------- 发请求的两种方式
class HttpTransport:
    """直接发 HTTP。优先 curl_cffi（TLS 指纹和 Chrome 一样，不容易被 Cloudflare 拦），没有就用 requests"""

    name = "直连"

    def __init__(self, base_url: str, cookies: Iterable[Dict[str, Any]] = (), user_agent: str = "",
                 proxy: Optional[str] = None, timeout: float = 25.0):
        self.base_url = base_url.rstrip("/")
        self.host = urlparse(self.base_url).hostname or ""
        self.timeout = timeout
        self.engine = "requests"
        session = None
        try:
            from curl_cffi import CurlOpt  # type: ignore
            from curl_cffi import requests as curl_requests  # type: ignore
            session = curl_requests.Session(impersonate="chrome")
            self._fresh_connect = CurlOpt.FRESH_CONNECT
            self.engine = "curl_cffi"
        except Exception:  # noqa
            import requests  # type: ignore
            session = requests.Session()
        self.session = session
        headers = {"Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7"}
        if user_agent or self.engine == "requests":
            headers["User-Agent"] = user_agent or DEFAULT_UA
        self.session.headers.update(headers)
        if proxy:
            self.session.proxies = {"http": proxy, "https": proxy}
        for cookie in clean_cookies(cookies or [], self.host):
            name, value = cookie.get("name"), cookie.get("value")
            if not name or value is None:
                continue
            domain = cookie.get("domain") or cookie_domain_for(name, self.host)
            try:
                self.session.cookies.set(name, value, domain=domain, path=cookie.get("path") or "/")
            except Exception:  # noqa
                self.session.cookies.set(name, value)

    def request(self, method: str, path: str, data: Optional[Dict[str, Any]] = None) -> Reply:
        # 重试统一由 OyunforApi._send() 管理，避免直连层和接口层叠加重试预算。
        # 提交类请求不能重发；读请求的等待也必须经过统一的可取消/可缩放逻辑。
        return self._request(method, path, data)

    def _request(self, method: str, path: str, data: Optional[Dict[str, Any]] = None) -> Reply:
        url = path if path.startswith("http") else urljoin(self.base_url + "/", path.lstrip("/"))
        headers = _post_headers(self.base_url) if method == "POST" else {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
        try:
            if method == "POST":
                # 在重用连接上收不到任何响应时，libcurl 可能在应用层返回错误前自行重发 POST。
                # 购物车写入使用新连接并共享 Cookie，提交不跟随 307/308。
                fresh = self.engine == "curl_cffi" and urlparse(url).path in ALLOWED_POST_PATHS
                if fresh:
                    previous = self.session.curl_options
                    self.session.curl_options = {**(previous or {}), self._fresh_connect: 1}
                try:
                    resp = self.session.post(url, data=urlencode(data or {}), headers=headers,
                                             timeout=self.timeout, allow_redirects=False)
                finally:
                    if fresh:
                        self.session.curl_options = previous
            else:
                fresh = _is_fresh_read(url)
                if fresh:
                    headers.update({"Cache-Control": "no-cache, no-store, max-age=0", "Pragma": "no-cache"})
                resp = self.session.get(url, headers=headers, timeout=self.timeout, allow_redirects=not fresh)
        except Exception as err:  # noqa
            # 连接异常原文可能包含代理凭据或带令牌的 URL。
            raise TransportError(f"网络连接异常（{type(err).__name__}）") from err
        return Reply(status=int(resp.status_code), url=str(resp.url), text=resp.text or "",
                     headers={k.lower(): v for k, v in resp.headers.items()})

    def export_cookies(self) -> List[Dict[str, Any]]:
        out = []
        jar = getattr(self.session.cookies, "jar", self.session.cookies)
        try:
            for cookie in jar:
                out.append({"name": cookie.name, "value": cookie.value,
                            "domain": cookie.domain or cookie_domain_for(cookie.name, self.host),
                            "path": cookie.path or "/", "secure": bool(cookie.secure),
                            "expires": float(cookie.expires) if cookie.expires else -1})
        except Exception:  # noqa
            pass
        return out

    def drop_cookie(self, name: str) -> bool:
        """从 Cookie Jar 里删掉所有域下的同名 Cookie（清理错存在主域的 InBasket 用）"""
        jar = getattr(self.session.cookies, "jar", self.session.cookies)
        target = (name or "").lower()
        hits = []
        try:
            for cookie in list(jar):
                if (cookie.name or "").lower() == target:
                    hits.append((cookie.domain, cookie.path, cookie.name))
        except Exception:  # noqa
            return False
        removed = False
        for domain, path, cname in hits:
            try:
                jar.clear(domain, path, cname)
                removed = True
            except Exception:  # noqa
                pass
        return removed

    def close(self):
        try:
            self.session.close()
        except Exception:  # noqa
            pass


JS_FETCH = r"""
async ([url, method, body, timeout, fresh]) => {
    // 网站给 /sepetim 和 /profil/aldiklarim 返回了 Cache-Control: public, max-age=60，
    // 必须用 cache: 'no-store'，否则删/加购物车或查新兑换码后会一直读到浏览器 60 秒内的旧缓存。
    const controller = new AbortController();
    const opts = {method, credentials: 'same-origin', redirect: method === 'POST' ? 'error' : fresh ? 'manual' : 'follow',
                  cache: 'no-store', headers: {}, signal: controller.signal};
    if (method === 'POST') {
        opts.headers['X-Requested-With'] = 'XMLHttpRequest';
        opts.headers['Content-Type'] = 'application/x-www-form-urlencoded; charset=UTF-8';
        opts.body = body || '';
    }
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
        const r = await fetch(url, opts);
        if (r.type === 'opaqueredirect') return {status: 302, url, text: ''};
        const text = await r.text();
        return {status: r.status, url: r.url, text, mitigated: r.headers.get('cf-mitigated') || '',
                retry: r.headers.get('retry-after') || '', age: r.headers.get('age') || '',
                cacheStatus: r.headers.get('cf-cache-status') || ''};
    } catch (e) {
        return {status: 0, url, text: '', error: e.name === 'AbortError' ? '浏览器请求超时' : '浏览器请求失败'};
    } finally {
        clearTimeout(timer);
    }
}
"""


class PageTransport:
    """查询和提交共享浏览器的 Cookie，购物车写入禁止自动重发。"""

    name = "浏览器"
    engine = "browser"

    def __init__(self, shop: Any):
        self.shop = shop
        self.base_url = shop.base_url
        self._tab = None

    def _page(self) -> Any:
        page = self.shop.page
        try:
            if page is not None and not page.is_closed() and self.shop.on_site(page.url or ""):
                return page
        except Exception:  # noqa
            pass
        # 当前页面在支付网关（外站）上：另开一个 Oyunfor 的标签页发请求，不打扰支付页
        if self._tab is None or self._tab.is_closed():
            self._tab = self.shop.context.new_page()
            self._tab.goto(self.base_url + OYUNFOR_CART_PATH, wait_until="domcontentloaded",
                           timeout=self.shop.nav_timeout * 1000)
        return self._tab

    def request(self, method: str, path: str, data: Optional[Dict[str, Any]] = None) -> Reply:
        url = path if path.startswith("http") else urljoin(self.base_url + "/", path.lstrip("/"))
        try:
            timeout_ms = int(min(self.shop.nav_timeout, 30) * 1000)
            if method == "POST" and urlparse(url).path in ALLOWED_POST_PATHS:
                # Chromium fetch 可能在已复用的连接无响应关闭时自动补发一次，即使 JS 只调用了一次。
                # BrowserContext.request 共享该会话 Cookie，可对本次请求明确禁用重发和跳转。
                response = self.shop.context.request.post(
                    url, data=urlencode(data or {}), headers=_post_headers(self.base_url),
                    timeout=timeout_ms, max_redirects=0, max_retries=0, fail_on_status_code=False)
                try:
                    return Reply(status=response.status, url=response.url, text=response.text(), headers=response.headers)
                finally:
                    response.dispose()
            try:
                result = self._page().evaluate(JS_FETCH, [url, method, urlencode(data or {}), timeout_ms,
                                                         _is_fresh_read(url)])
            except Exception:
                if self._tab is not None:
                    try:
                        self._tab.close()
                    except Exception:  # noqa
                        pass
                    self._tab = None
                raise
        except Exception as err:  # noqa
            raise TransportError(f"浏览器请求中断（{type(err).__name__}）") from err
        if not isinstance(result, dict) or not result.get("status"):
            raise TransportError(redact_credentials(str((result or {}).get("error") or "浏览器里的请求失败")))
        headers = {"cf-mitigated": result.get("mitigated") or "", "retry-after": result.get("retry") or "",
                   "age": result.get("age") or "", "cf-cache-status": result.get("cacheStatus") or ""}
        return Reply(status=int(result["status"]), url=str(result.get("url") or url), text=result.get("text") or "",
                     headers=headers)

    def drop_cookie(self, name: str) -> bool:
        from .browser import clear_browser_cookie
        return clear_browser_cookie(self.shop.context, name, self.base_url)

    def close(self):
        if self._tab is not None:
            try:
                self._tab.close()
            except Exception:  # noqa
                pass
            self._tab = None


# ---------------------------------------------------------------- 接口
class OyunforApi:
    # 打开页面时网站返回 5xx（Cloudflare 520 等，源服务器出错）：等这么久再试（秒）
    RETRY_WAITS = (1, 3, 6)
    # 读请求断线时短暂重试；直连和浏览器共用同一预算，提交请求仍然绝不重放。
    READ_RETRY_WAITS = (0.5, 1.5, 3.0)

    def __init__(self, transport: Any, log: Callable[[str], None] = print, overrides: Optional[Dict[str, Any]] = None,
                 retry_scale: float = 1.0):
        self.transport = transport
        self.log = log
        self.overrides = overrides or {}
        self.csrf = ""
        self.retry_scale = retry_scale
        self.sleep = time.sleep
        # 最近一次读到的页面（出错时存进诊断记录）
        self.pages: Dict[str, str] = {}
        self.last_cart: Optional[Cart] = None

    @property
    def via(self) -> str:
        engine = getattr(self.transport, "engine", "")
        return f"{self.transport.name}（{engine}）" if engine and engine != "browser" else self.transport.name

    def _path(self, key: str, default: str) -> str:
        value = self.overrides.get(key)
        return str(value) if isinstance(value, str) and value else default

    def _send(self, method: str, path: str, data: Optional[Dict[str, Any]] = None, *, fresh: bool = False) -> Reply:
        origin = urlparse(self.transport.base_url)
        try:
            target = urlparse(urljoin(self.transport.base_url + "/", path))
        except ValueError as err:
            raise SiteError("无法识别 Oyunfor 链接") from err
        if (target.scheme, target.netloc) != (origin.scheme, origin.netloc) or "\\" in path:
            raise SiteError("只支持当前 Oyunfor 站点的链接")
        if method != "GET" and (method != "POST" or target.path not in ALLOWED_POST_PATHS
                                or target.query or target.params or target.fragment):
            raise SiteError("仅允许写入 Oyunfor 购物车")
        waits = self.RETRY_WAITS if method == "GET" else ()
        for attempt in range(len(waits) + 1):
            request_path = path
            if fresh:
                parts = urlparse(path)
                query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                         if key != FRESH_READ_PARAM]
                query.append((FRESH_READ_PARAM, uuid4().hex))
                request_path = parts._replace(query=urlencode(query), fragment="").geturl()
            try:
                reply = self.transport.request(method, request_path, data)
            except TransportError:
                if method != "GET" or attempt >= len(waits):
                    raise
                wait = self.READ_RETRY_WAITS[min(attempt, len(self.READ_RETRY_WAITS) - 1)]
                self.log(f"读取 {target.path} 时连接中断，{wait:g} 秒后重试")
                self.sleep(wait * min(1.0, max(self.retry_scale, 0.02)))
                continue
            final = urlparse(reply.url)
            if (final.scheme, final.netloc) != (origin.scheme, origin.netloc):
                raise SiteError("Oyunfor 页面跳转到了站外，已停止")
            if is_challenge(reply.status, reply.text, reply.headers):
                raise ChallengeError(f"{self.transport.name}请求 {target.path} 被 Cloudflare 质询拦截（HTTP {reply.status}）")
            if method != "GET":
                return reply
            if reply.status == 429:
                raise SiteDownError("Oyunfor 请求过于频繁（HTTP 429），请稍后再试")
            if reply.status < 500:
                age = reply.headers.get("age", "").strip()
                cache_status = reply.headers.get("cf-cache-status", "").strip().upper()
                if fresh and reply.status == 200 and (cache_status in {"HIT", "STALE", "UPDATING"}
                                                       or (age.isdigit() and age.strip("0"))):
                    raise SiteError("网站返回了缓存页面，无法核实实时信息")
                return reply
            if attempt < len(waits):
                wait = waits[attempt]
                retry_after = reply.headers.get("retry-after", "").strip()
                if retry_after:
                    if not re.fullmatch(r"[0-9]{1,2}", retry_after) or int(retry_after) > 10:
                        raise SiteDownError(f"Oyunfor 暂时不可用（HTTP {reply.status}），请稍后再试")
                    wait = max(wait, int(retry_after))
                self.log(f"打开 {target.path} 时 Oyunfor 网站返回错误 {reply.status}（网站暂时出错），{wait} 秒后重试")
                self.sleep(wait * min(1.0, max(self.retry_scale, 0.02)))
        raise SiteDownError(f"Oyunfor 网站暂时出错（错误 {reply.status}，打开 {target.path} 时出现），重试 {len(waits)} 次仍不行。"
                            "这是网站那边的问题，稍后再试即可")

    def _json(self, path: str, data: Dict[str, Any]) -> Any:
        reply = self._send("POST", path, data)
        if not 200 <= reply.status < 300:
            raise TransportError(f"网站提交未得到正常响应（HTTP {reply.status}）")
        if LOGIN_PATH_RE.search(urlparse(reply.url).path or ""):
            raise SiteError("需要登录", "login_required")
        try:
            body = json.loads(reply.text)
        except ValueError:
            raise SiteError(f"网站返回的不是 JSON（HTTP {reply.status}）")
        if isinstance(body, dict) and body.get("csrf_token"):
            self.csrf = str(body["csrf_token"])
        return body

    # ------------------------------------------------------------ 读
    def cart(self) -> Cart:
        path = OYUNFOR_CART_PATH
        reply = self._send("GET", path, fresh=True)
        self.pages["cart"] = reply.text
        final = urlparse(reply.url)
        location = urlparse(urljoin(reply.url, reply.headers.get("location", "")))
        if (LOGIN_PATH_RE.search(final.path) or (300 <= reply.status < 400
                and (location.scheme, location.netloc) == (final.scheme, final.netloc)
                and LOGIN_PATH_RE.search(location.path))):
            self.csrf = ""
            cart = Cart(logged_in=False, url=reply.url)
            self.last_cart = cart
            return cart
        if reply.status != 200:
            raise SiteError(f"打开购物车失败（HTTP {reply.status}）")
        if final.path.rstrip("/") != path:
            raise SiteError("购物车页发生跳转，无法核对商品")
        cart = parse_cart_html(reply.text, reply.url)
        lacks_rows_or_summary = not cart.items and cart.total is None
        if (not cart.csrf or (lacks_rows_or_summary and
                             not _EMPTY_CART_TEXT.search(fold(html_to_text(reply.text))))):
            cart.evidence_conflict = True
        self.csrf = cart.csrf
        self.last_cart = cart
        return cart

    def catalog(self, path: str = "") -> List[Dict[str, Any]]:
        target = path or self._path("category_url", CATEGORY_PATH)
        try:
            target_path = unquote(urlparse(urljoin(self.transport.base_url + "/", target)).path).rstrip("/")
        except ValueError as err:
            raise SiteError("无法识别 Oyunfor 商品链接") from err
        if (not target_path or LOGIN_PATH_RE.search(target_path) or CART_OR_ACCOUNT_PATH_RE.match(target_path)
                or "\\" in target_path or any(part in (".", "..") for part in target_path.split("/"))):
            raise SiteError("请填写 Oyunfor 商品页或分类页链接")
        reply = self._send("GET", target, fresh=True)
        self.pages["catalog"] = reply.text
        final = unquote(urlparse(reply.url).path).rstrip("/")
        if LOGIN_PATH_RE.search(final):
            raise SiteError("需要登录", "login_required")
        if reply.status != 200:
            raise SiteError(f"打开商品页失败（HTTP {reply.status}）")
        if final != target_path:
            raise SiteError("商品页发生跳转，无法核对商品")
        return parse_catalog_html(reply.text, detail=target_path.startswith(CATEGORY_PATH + "/"))

    def orders(self, detail: str = "") -> OrderPage:
        """只读取本次订单列表，或从列表里识别出的本站订单详情。"""
        if detail and not ORDER_DETAIL_RE.fullmatch(detail):
            raise SiteError("订单详情地址无效")
        path = detail or self._path("orders_url", OYUNFOR_ORDERS_PATH)
        reply = self._send("GET", path)
        target = urlparse(reply.url)
        if LOGIN_PATH_RE.search(target.path or ""):
            raise SiteError("需要登录", "login_required")
        if target.path.strip("/") != urlparse(path).path.strip("/"):
            raise SiteError("已购商品页发生跳转，无法核对订单")
        if reply.status != 200 or not reply.text.strip():
            raise SiteError(f"打开已购商品页失败（HTTP {reply.status}）")
        self.pages["detail" if detail else "orders"] = reply.text
        page = parse_order_page(reply.text, reply.url, self.overrides.get("code_regex"))
        if page.csrf:
            self.csrf = page.csrf
        return page

    def purchased(self) -> Tuple[List[str], str]:
        page = self.orders()
        return page.codes, page.url

    # ------------------------------------------------------------ 购物车
    def add(self, product_id: str, product_type: str = "1", count: int = 1, tutar: str = "0") -> List[Dict[str, Any]]:
        body = self._json("basket/addBasket", {
            "productID": str(product_id), "productType": str(product_type or "1"), "secenekler": "",
            "counts": str(max(1, int(count))), "tutar": str(tutar or "0"), "optionsc": "", "sideProductId": "0"})
        if isinstance(body, dict):
            if body.get("tokenref"):
                raise SiteError("网站要求刷新页面（令牌过期）", "token")
            message = str(body.get("limitmsg") or body.get("msg") or body.get("error_msg") or "").strip()
            if message:
                raise SiteError(message, "limit" if body.get("limitmsg") else _kind_of(message))
            if body.get("status") in (0, "0"):
                raise SiteError("网站没有把商品加入购物车")
            return []
        if not isinstance(body, list):
            raise SiteError("加购接口返回了无法识别的内容")
        return [item for item in body if isinstance(item, dict)]

    def remove(self, key: str, product_type: str = "") -> Tuple[bool, str]:
        """移出购物车的一行：返回 (是否成功, 网站的回复)"""
        match = _CART_KEY.fullmatch(key)
        if not match or (product_type and product_type != match.group("type")):
            raise SiteError("无法核实要移出的购物车商品", "clear")
        ptype = match.group("type")
        data = {"productID": key, "productType": ptype}
        if self.csrf:
            data["csrf"] = self.csrf
        body = self._json("basket/removeBasketProduct", data)
        if not isinstance(body, dict):
            return False, "网站返回了看不懂的内容"
        if body.get("tokenref"):
            return False, "令牌过期"
        return str(body.get("status")) == "1", str(body.get("msg") or "").strip()

    def set_quantity(self, key: str, product_type: str, quantity: int) -> Dict[str, Any]:
        raise SiteError("请在 Oyunfor 购物车中手动修改数量")

    def clear(self, cart: Optional[Cart] = None, keep: str = "",
              *, check_cancelled: Optional[Callable[[], None]] = None) -> int:
        """仅移出已核实的旧商品，每次移出后重新核对其余行。"""
        cart = cart or self.cart()

        def rows_by_key(state: Cart) -> Dict[str, Tuple[str, str, str, Optional[float], int]]:
            return {item.key: (item.product_id, item.product_type, item.name, item.price, item.qty)
                    for item in state.items}

        remaining = rows_by_key(cart)
        if (cart.logged_in is not True or cart.evidence_conflict or len(remaining) != len(cart.items)
                or any(not item.name or item.price is None or item.qty < 1 for item in cart.items)
                or (not cart.items and cart.total not in (None, 0))):
            raise SiteError("未能核实要清理的购物车，请手动确认", "clear")
        self.last_cart = cart
        items = [item for item in cart.items if item.product_id != str(keep)]
        for item in items:
            if check_cancelled is not None:
                check_cancelled()
            try:
                ok, message = self.remove(item.key, item.product_type)
            finally:
                # 连接中断时，移出也可能已生效。回读一次后停止，让用户核对。
                current = self.cart()
            if not ok:
                detail = f"（网站回复：{message}）" if message else ""
                raise SiteError(f"网站未确认移出购物车商品 {item.name or item.key}{detail}，请手动核对", "clear")
            del remaining[item.key]
            if (current.logged_in is not True or current.evidence_conflict
                    or len(current.items) != len(remaining) or rows_by_key(current) != remaining
                    or (not current.items and current.total not in (None, 0))):
                raise SiteError("移出商品后购物车内容与预期不符，请在网站手动核对", "clear")
        return len(items)

    def place_order(self) -> OrderReply:
        raise SiteError("请在 Oyunfor 购物车中手动结算")

    def close(self):
        try:
            self.transport.close()
        except Exception:  # noqa
            pass


def _kind_of(message: str) -> str:
    low = fold(message)
    if re.search(r"(stok|tukendi|temin edilemiyor)", low):
        return "out_of_stock"
    if re.search(r"(limit|en fazla|maksimum|gunluk)", low):
        return "limit"
    if re.search(r"(bulunamadi|bulunmamaktadir)", low):
        return "not_found"
    return "failed"


def wait_for(check: Callable[[], Any], timeout: float, interval: float = 2.0,
             sleep: Callable[[float], None] = time.sleep) -> Any:
    """反复调用 check() 直到返回真值或超时（返回最后一次的值）"""
    deadline = time.time() + timeout
    value = check()
    while not value and time.time() < deadline:
        sleep(interval)
        value = check()
    return value
