"""核对实时 App Store 商品并准备手动结算，不依赖 MoviePilot。"""
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from .api import (Cart, ChallengeError, HttpTransport, OyunforApi, PageTransport, SiteDownError, SiteError,
                  TransportError, clean_cookies, find_custom_item, parse_cart_html, sanitize_page)
from .browser import clear_browser_cookie, redact_credentials
from .shop import (CATEGORY_PATH, OYUNFOR_CART_PATH, FlowError, Interaction, OyunforShop, Product,
                   PurchaseRequest, PurchaseResult, StepRecorder, apple_card_face, fixed_candidates, fold, recorded_item)

WARM_CART_TTL = 30
PRODUCT_CHECK_TTL = 15

SITE_HINTS = (
    (r"(bakiye(niz)? yetersiz|yetersiz bakiye)", "余额不足"),
    (r"(stok|tukendi)", "商品缺货"),
    (r"(limit|en fazla|maksimum|gunluk)", "超出网站的购买限制"),
    (r"(dogrula|onay|telefon|sms|kimlik|tc ?kimlik)", "网站要求先完成账户验证（手机号 / 身份等），请先在网站上完成"),
    (r"(kargolu)", "购物车里有需要配送的商品"),
)


def explain(message: str) -> str:
    """网站原话后面附一句中文说明"""
    low = fold(message)
    for pattern, hint in SITE_HINTS:
        if re.search(pattern, low):
            return f"{message}（{hint}）"
    return message


class Session:
    """
    一次任务的连接：先直连（HttpTransport），需要时再启动浏览器（只启动一次），之后都在浏览器里发请求。
    浏览器启动时把直连拿到的 Cookie 带过去（同一个购物车）。
    """

    def __init__(self, base_url: str, recorder: StepRecorder, overrides: Optional[Dict[str, Any]] = None,
                 http_factory: Optional[Callable[[], HttpTransport]] = None,
                 browser_factory: Optional[Callable[[List[Dict[str, Any]]], Tuple[Any, Callable[[], None], OyunforShop]]] = None,
                 page_transport: Callable[[OyunforShop], Any] = PageTransport, retry_scale: float = 1.0):
        self.base_url = base_url.rstrip("/")
        self.host = urlparse(self.base_url).hostname or ""
        self.recorder = recorder
        self.overrides = overrides or {}
        self.http_factory = http_factory
        self.browser_factory = browser_factory
        self.page_transport = page_transport
        # 网站 5xx 时重试等待的倍数（测试里缩短）
        self.retry_scale = retry_scale
        self.retry_sleep = time.sleep
        # 接口请求已经改在浏览器里发
        self.in_browser = False
        self.browser_owns_cookies = False
        self.http: Optional[HttpTransport] = None
        self.api: Optional[OyunforApi] = None
        self.context: Any = None
        self.shop: Optional[OyunforShop] = None
        self._closer: Optional[Callable[[], None]] = None
        self.catalog_seen: List[Dict[str, Any]] = []
        self.user_agent = ""
        # 上次保存的登录状态（只保存 Cookie 时用来合并 localStorage 等）
        self.previous_state: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------ 基础
    def note(self, text: str):
        self.recorder.note(text)

    @property
    def browser_open(self) -> bool:
        return self.shop is not None

    def browser(self, cookies: Optional[List[Dict[str, Any]]] = None) -> OyunforShop:
        """启动浏览器（只启动一次）；直连拿到的 Cookie 一起带过去"""
        if self.shop is None:
            if not self.browser_factory:
                raise FlowError("error", "没有可用的浏览器")
            if cookies is None:
                cookies = clean_cookies(self.http.export_cookies(), self.host) if self.http else []
            self.context, self._closer, self.shop = self.browser_factory(cookies)
            if self.http is not None and not any((c.get("name") or "").lower() == "inbasket" for c in cookies):
                clear_browser_cookie(self.context, "InBasket", self.base_url)
            try:
                self.user_agent = str(self.shop.page.evaluate("() => navigator.userAgent") or "")
            except Exception:  # noqa
                pass
        return self.shop

    def sync_cookies(self):
        """把直连拿到的最新 Cookie 写进浏览器（同一个会话 / 购物车），直连已删的 InBasket 一并清除"""
        if self.browser_owns_cookies or self.context is None or self.http is None:
            return
        exported = clean_cookies(self.http.export_cookies(), self.host)
        if not any((c.get("name") or "").lower() == "inbasket" for c in exported):
            clear_browser_cookie(self.context, "InBasket", self.base_url)
        items = [{"name": c["name"], "value": c["value"], "domain": c.get("domain") or "", "path": c.get("path") or "/",
                  "secure": bool(c.get("secure"))}
                 for c in exported if c.get("name") and c.get("value") is not None and c.get("domain")]
        if not items:
            return
        try:
            self.context.add_cookies(items)
        except Exception:  # noqa
            for item in items:
                try:
                    self.context.add_cookies([item])
                except Exception:  # noqa
                    pass

    def use_browser(self, reason: str = "") -> OyunforApi:
        """之后的接口请求都在浏览器里发（浏览器还没打开过页面时先打开购物车页，顺便过 Cloudflare 质询）"""
        if self.in_browser and self.api is not None:
            return self.api
        if reason:
            self.note(reason)
        if self.browser_open:
            self.sync_cookies()
        shop = self.browser()
        url = shop.page.url or ""
        if not shop.on_site(url) and (not url or url.startswith("about:")):
            shop.goto(OYUNFOR_CART_PATH, "购物车", wait_load=False)
        csrf = self.api.csrf if self.api else ""
        self.api = OyunforApi(self.page_transport(shop), log=self.note, overrides=self.overrides,
                              retry_scale=self.retry_scale)
        self.api.sleep = self.retry_sleep
        self.api.csrf = csrf
        self.in_browser = True
        self.browser_owns_cookies = True
        return self.api

    def call(self, action: Callable[[OyunforApi], Any]) -> Any:
        """读取站点信息，直连遇到质询时允许用浏览器重新读取。"""
        if self.api is None:
            self.connect_api()
        try:
            return action(self.api)
        except ChallengeError as err:
            if self.in_browser:
                raise FlowError("blocked", f"{err.message}，请更换网络或代理")
            self.use_browser(f"{err.message}，改用浏览器")
            return action(self.api)

    def connect_api(self) -> OyunforApi:
        if self.api is None:
            if self.http_factory:
                try:
                    self.http = self.http_factory()
                    self.api = OyunforApi(self.http, log=self.note, overrides=self.overrides,
                                          retry_scale=self.retry_scale)
                    self.api.sleep = self.retry_sleep
                except Exception as err:  # noqa
                    self.note(f"直连初始化失败，改用浏览器：{type(err).__name__}: {redact_credentials(str(err))[:120]}")
                    self.http = None
            if self.api is None:
                self.use_browser()
        return self.api

    def connect(self, login: Optional[Tuple[str, str]] = None, interaction: Optional[Interaction] = None,
                *, verify_timeout: int = 300) -> Cart:
        """连上网站并确认已登录，返回购物车"""
        self.connect_api()
        try:
            cart = self.call(lambda api: api.cart())
        except SiteDownError as err:
            raise FlowError("site_error", err.message)
        except TransportError as err:
            if self.in_browser:
                raise FlowError("site_error", f"打不开 Oyunfor：{err.message}")
            self.use_browser(f"直连打不开 Oyunfor（{err.message}），改用浏览器")
            cart = self.api.cart()
        self.note(f"已连上 Oyunfor（{self.api.via}）："
                  + {True: "已登录", False: "未登录", None: "登录状态未知"}[cart.logged_in])
        if cart.logged_in is False:
            if not (login and login[0] and login[1]):
                raise FlowError("login_required", "Cookie 已失效（页面显示未登录），请重新复制 Cookie")
            self.note("未登录，用账号密码登录")
            api = self.use_browser()
            ok, reason = self.shop.login(login[0], login[1], interaction=interaction, verify_timeout=verify_timeout)
            if interaction:
                interaction.interaction_done()
            if not ok:
                raise FlowError("login_required", reason)
            self.note(reason)
            cart = api.cart()
            if cart.logged_in is False:
                raise FlowError("login_required", "登录后购物车页仍显示未登录")
        return cart

    # ------------------------------------------------------------ 诊断与收尾
    def dump_pages(self, tag: str):
        """把最近读到的页面（去掉敏感内容）存进加密的诊断记录"""
        if not self.api or not self.recorder.directory:
            return
        custom = self.overrides.get("code_regex")
        for name, html in list(self.api.pages.items()):
            if not html:
                continue
            try:
                payload = sanitize_page(html, custom).encode("utf-8")
                with self.recorder._lock:
                    self.recorder.index += 1
                    idx = self.recorder.index
                    self.recorder.write(f"{idx:02d}-{tag}-{name}.html", payload)
            except Exception:  # noqa
                pass

    def export_state(self, previous: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
        """要保存的登录状态（Playwright storage_state 格式）"""
        if self.context is not None and (self.browser_owns_cookies or self.http is None):
            try:
                state = self.context.storage_state()
                if isinstance(state, dict) and isinstance(state.get("cookies"), list):
                    state = dict(state)
                    state["cookies"] = clean_cookies(state["cookies"], self.host)
                return state
            except Exception:  # noqa
                return None
        if self.http is None:
            return None
        state = {"cookies": [], "origins": list((previous or {}).get("origins") or [])}
        merged: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
        # 上次保存的 InBasket 不再沿用，避免把直连已经删掉的购物车又带回 session 文件
        prev_cookies = [c for c in clean_cookies((previous or {}).get("cookies") or [], self.host)
                        if (c.get("name") or "").lower() != "inbasket"]
        for cookie in prev_cookies + clean_cookies(self.http.export_cookies(), self.host):
            key = (cookie.get("name"), (cookie.get("domain") or "").lower(), cookie.get("path") or "/")
            base = merged.get(key, {"httpOnly": False, "sameSite": "Lax", "secure": True, "expires": -1})
            base.update({k: v for k, v in cookie.items() if v is not None})
            merged[key] = base
        state["cookies"] = clean_cookies(merged.values(), self.host)
        return state

    def close(self):
        self.recorder.flush()
        # 直连 API.close() 已关闭自己的 HTTP 客户端
        http = self.http if getattr(self.api, "transport", None) is not self.http else None
        for closer in (getattr(self.api, "close", None), getattr(http, "close", None), self._closer):
            if closer:
                try:
                    closer()
                except Exception:  # noqa
                    pass
        self.api = None
        self.http = None
        self.shop = None
        self.context = None
        self._closer = None
        self.in_browser = False
        self.browser_owns_cookies = False


def _lira(value: Optional[float]) -> Optional[Decimal]:
    """验证金额，按里拉和库鲁什精确比较。"""
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount <= 0 or amount.as_tuple().exponent < -2:
        return None
    return amount


def _cart_contents(cart: Cart) -> tuple:
    rows = {line.key: (line.product_id, line.product_type, line.name, line.price, line.qty) for line in cart.items}
    return rows, cart.total, cart.due, cart.currency, cart.mode, cart.stock_problem, cart.needs_input


def _ensure_cart(session: Session, cart: Cart):
    if cart.logged_in is not True or cart.mode == "guest":
        raise FlowError("login_required", "无法确认购物车已登录，请在网站核对登录状态")
    actual, origin = urlparse(cart.url), urlparse(session.base_url)
    if ((actual.scheme, actual.netloc) != (origin.scheme, origin.netloc)
            or actual.path.rstrip("/") != OYUNFOR_CART_PATH or actual.params):
        raise FlowError("failed", "未能核实 Oyunfor 购物车页面，请在网站核对")
    if cart.evidence_conflict or (not cart.items and any(value not in (None, 0) for value in (cart.total, cart.due))):
        raise FlowError("failed", "购物车信息缺失或互相矛盾，请先在网站核对")
    if cart.items and (cart.total is None or cart.due is None):
        raise FlowError("failed", "无法核实购物车总额或应付金额，请在网站核对")


@dataclass(frozen=True)
class _CatalogSelection:
    amount: Optional[int]
    base_url: str
    path: str
    product_url: str
    saved_id: str
    saved_type: str
    saved_name: str


def _catalog_selection(session: Session, request: PurchaseRequest) -> _CatalogSelection:
    amount = request.amount or request.pick_amount
    saved = request.quick_item if amount else None
    if not saved or not saved.get("id") or saved.get("custom"):
        saved = (recorded_item(amount) if amount else None) or {}
    path = request.product_url or session.overrides.get("category_url") or CATEGORY_PATH
    return _CatalogSelection(amount, session.base_url, path, request.product_url, str(saved.get("id") or ""),
                             str(saved.get("type") or ""), fold(str(saved.get("title") or saved.get("name") or "")))


@dataclass(frozen=True)
class _VerifiedItem:
    selection: _CatalogSelection
    cart: Cart
    session: Session
    api: OyunforApi
    source: str = field(repr=False)
    at: float
    item: Dict[str, Any]
    price: Decimal

    def is_current(self, session: Session) -> bool:
        return (session is self.session and session.api is self.api and session.base_url == self.selection.base_url
                and self.api.pages.get("catalog") == self.source
                and 0 <= time.monotonic() - self.at <= PRODUCT_CHECK_TTL)


def _resolve_item(session: Session, selection: _CatalogSelection) -> Dict[str, Any]:
    amount = selection.amount
    if selection.saved_id:
        session.note(f"读取已记录的 {amount} TL 商品编号 {selection.saved_id}，正在核对实时商品页")
    items = session.call(lambda api: api.catalog(selection.path))
    session.catalog_seen = items
    candidates = fixed_candidates(items)
    if amount is None:
        if not selection.product_url or len(items) != 1 or len(candidates) != 1:
            raise FlowError("failed", "商品页上没有唯一可核实的固定面额，请指定面额或确认商品链接")
        amount = next(iter(candidates))
    options = candidates.get(amount, [])
    if selection.saved_id:
        matches = [item for item in options if item["id"] == selection.saved_id
                   and item["type"] == selection.saved_type and fold(item["title"]) == selection.saved_name]
        if len(matches) == 1:
            session.note(f"已在实时商品页核实编号、名称和 {amount} TL 面额")
            return dict(matches[0], face=amount)
        session.note("已记录的商品编号、名称或面额未能核实，改用实时商品解析")
    if len(options) == 1:
        session.note(f"找到可核实的实时商品编号 {options[0]['id']}（{amount} TL）")
        return dict(options[0], face=amount)
    if options:
        raise FlowError("failed", f"实时商品页有多个 {amount} TL 礼品卡，请手动确认商品链接")
    has_fixed_listing = any(apple_card_face(str(item.get("name") or "")) == amount for item in items)
    if not selection.saved_id and not has_fixed_listing:
        custom = find_custom_item(items, amount)
        if custom:
            return dict(custom, face=amount)
    page = fold(session.api.pages.get("catalog"))
    sold_out = "stocknotify" in page or "stok gelince" in page
    faces = "、".join(f"{face} TL" for face in sorted(candidates))
    available = f"。可识别的固定面额有 {faces}" if faces else ""
    message = f"实时商品页上无法核实 {amount} TL App Store 礼品卡，请手动确认{available}"
    raise FlowError("out_of_stock" if sold_out else "failed", message)


def _read_verified_item(session: Session, selection: _CatalogSelection, initial: Cart) -> _VerifiedItem:
    item = _resolve_item(session, selection)
    price = _lira(item.get("price"))
    if price is None:
        raise FlowError("failed", "实时商品页售价无法核实，请手动确认")
    api = session.api
    return _VerifiedItem(selection, initial, session, api, api.pages["catalog"], time.monotonic(), item, price)


class _Run:
    def __init__(self, session: Session, request: PurchaseRequest, interaction: Interaction,
                 login: Optional[Tuple[str, str]], clear_cart: bool):
        self.session = session
        self.request = request
        self.interaction = interaction
        self.login = login
        self.clear_cart = clear_cart
        self.result = PurchaseResult(status="failed", message="")
        self.item: Dict[str, Any] = {}
        self.quantity = request.quantity
        self.session.retry_sleep = self.wait
        if self.session.api is not None:
            self.session.api.sleep = self.wait

    def note(self, text: str):
        self.session.note(text)

    def snap(self, name: str):
        if self.session.shop is not None:
            self.session.shop.snap(name)

    def check_cancelled(self):
        if self.interaction.cancelled():
            raise FlowError("cancelled", "已按你的指令停止，请在网站查看当前购物车")

    def wait(self, seconds: float):
        deadline = time.monotonic() + seconds
        while True:
            self.check_cancelled()
            left = deadline - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.25))

    def check_limit(self, total: Decimal):
        limit = self.request.max_total
        if limit and total > Decimal(str(limit)):
            raise FlowError("limit", f"商品总额 {total:.2f} TL 超过单笔上限 {limit:.2f} TL")

    def initial_cart(self, prepared: Optional[Dict[str, Any]]) -> Cart:
        if prepared and self.session.api is not None:
            cart = prepared.get("cart")
            read_at = prepared.get("at")
            if (isinstance(cart, Cart) and cart is self.session.api.last_cart and not cart.items
                    and isinstance(read_at, (int, float)) and 0 <= time.monotonic() - read_at <= WARM_CART_TTL):
                try:
                    _ensure_cart(self.session, cart)
                except FlowError:
                    pass
                else:
                    self.note("使用预热空购物车作为比较基准，写入前会重新核对实时购物车")
                    return cart
        cart = self.session.connect(self.login, self.interaction, verify_timeout=self.request.verify_timeout)
        _ensure_cart(self.session, cart)
        return cart

    def verify_cart(self, cart: Cart, product: Product):
        _ensure_cart(self.session, cart)
        if cart.stock_problem:
            raise FlowError("out_of_stock", "购物车显示商品缺货")
        if cart.needs_input:
            raise FlowError("failed", "购物车还有必填项，请在网站填写后重新核对")
        if cart.currency != "TL":
            raise FlowError("failed", "无法确认购物车以 TL 计价")
        line = cart.find(self.item["id"])
        if not line or len(cart.items) != 1 or line.product_type != self.item["type"]:
            raise FlowError("failed", "购物车的商品编号、类型或行数与所选商品不符")
        if apple_card_face(line.name) != product.face_value:
            raise FlowError("failed", "无法从购物车商品名称核实所选 App Store 礼品卡面额")
        if not self.item.get("custom") and fold(line.name) != fold(product.title):
            raise FlowError("failed", "购物车商品名称与实时商品页不符")
        if line.qty != self.quantity:
            raise FlowError("failed", f"购物车数量为 {line.qty}，所选数量为 {self.quantity}")
        unit, price = _lira(line.price), _lira(product.price)
        if unit is None or price is None or unit != price:
            raise FlowError("failed", "购物车单价无法核实，或与实时商品售价不符")
        total, due = _lira(cart.total), _lira(cart.due)
        if total is None or total != unit * self.quantity or due is None or due > total:
            raise FlowError("failed", "购物车商品总额与单价乘数量不符，或应付金额无法核实")
        self.check_limit(total)

    def verify_checkout(self, cart: Cart, product: Product) -> Cart:
        self.verify_cart(cart, product)
        if cart.mode in ("order", "topup"):
            return cart
        if self.session.browser_factory is not None:
            self.session.use_browser("未识别结算按钮，用浏览器读取购物车")
            shop = self.session.shop
            shop.goto(OYUNFOR_CART_PATH, "购物车")
            rendered = parse_cart_html(shop.page.content(), shop.page.url)
            self.verify_cart(rendered, product)
            if (rendered.total, rendered.due) != (cart.total, cart.due):
                raise FlowError("failed", "浏览器购物车的总额或应付金额发生变化，请在网站核对")
            mode = shop.cart_button_mode()
            if mode in ("order", "topup"):
                rendered.mode = mode
                return rendered
        raise FlowError("failed", "购物车缺少可核实的结算按钮，请在网站查看")

    def check_product_verification(self, evidence: _VerifiedItem):
        self.check_cancelled()
        if not evidence.is_current(self.session):
            raise FlowError("failed", "实时商品核验已过期或连接发生变化，请重新确认商品和购物车")

    def prepare_cart(self, evidence: _VerifiedItem, product: Product) -> Cart:
        cart = self.session.call(lambda api: api.cart())
        _ensure_cart(self.session, cart)
        self.check_product_verification(evidence)
        if cart.find(self.item["id"]):
            self.note("购物车已有同编号商品，核对现有购物车")
            return self.verify_checkout(cart, product)
        if _cart_contents(cart) != _cart_contents(evidence.cart):
            raise FlowError("failed", "购物车在核对商品期间有变化，请先在 Oyunfor 核对购物车")
        if cart.items:
            if not self.clear_cart:
                raise FlowError("failed", "购物车里已有其他商品，请在网站核对购物车")
            api = evidence.api
            initial_read = api.last_cart
            removed = api.clear(cart, check_cancelled=lambda: self.check_product_verification(evidence))
            cart = api.last_cart
            if cart is None or cart is initial_read:
                cart = self.session.call(lambda api: api.cart())
            _ensure_cart(self.session, cart)
            if cart.items:
                raise FlowError("failed", "清理后购物车仍有商品，请在网站核对")
            self.note(f"已按设置清除购物车中的 {removed} 行旧商品")
        self.note(f"加入购物车：{self.item['title']}（编号 {self.item['id']}）× {self.quantity}")
        self.check_product_verification(evidence)
        add_error = None
        try:
            evidence.api.add(self.item["id"], self.item["type"], self.quantity, self.item.get("tutar") or "0")
        except SiteError as err:
            add_error = err
            self.note(f"加购响应异常：{err.message}。接下来只读取购物车核对")
        try:
            cart = self.session.call(lambda api: api.cart())
            return self.verify_checkout(cart, product)
        except (FlowError, SiteError) as err:
            if isinstance(err, FlowError) and err.status == "cancelled":
                raise
            status = err.status if isinstance(err, FlowError) else "site_error"
            detail = err.message
            if add_error:
                status = {"out_of_stock": "out_of_stock", "limit": "limit", "login_required": "login_required",
                          "blocked": "blocked"}.get(add_error.kind, status)
                detail = f"加购响应异常（{explain(add_error.message)}），回读结果：{detail}"
            raise FlowError(status, f"{detail}。已提交一次加购，请到 Oyunfor 购物车手动核对") from err

    def run(self, prepared: Optional[Dict[str, Any]] = None) -> PurchaseResult:
        result = self.result
        request = self.request
        session = self.session
        started = time.monotonic()
        try:
            self.check_cancelled()
            if not isinstance(self.quantity, int) or isinstance(self.quantity, bool) or self.quantity < 1:
                raise FlowError("failed", "购买数量必须为正整数")
            connected = self.initial_cart(prepared)
            self.check_cancelled()
            result.balance = connected.balance
            selection = _catalog_selection(session, request)
            evidence = prepared.get("product") if prepared else None
            if (isinstance(evidence, _VerifiedItem) and evidence.selection == selection and evidence.cart is connected
                    and evidence.is_current(session)):
                self.note("使用刚刚核实的固定面额商品信息，正在确认当前购物车")
            else:
                evidence = _read_verified_item(session, selection, connected)
            self.item = evidence.item
            product = Product(url=selection.path, title=self.item["title"], price=self.item["price"],
                              face_value=self.item["face"], in_stock=True)
            result.product = product
            self.check_limit(evidence.price * self.quantity)
            self.check_cancelled()
            cart = self.prepare_cart(evidence, product)
            self.check_cancelled()
            result.total = cart.total
            result.due = cart.due
            result.paid_by = "manual"
            result.checkout_url = session.base_url + OYUNFOR_CART_PATH
            if cart.balance is not None:
                result.balance = cart.balance
            result.status = "dry_run" if request.dry_run else "checkout_ready"
            if request.dry_run:
                result.message = "演练完成，购物车已核实，未付款"
            else:
                result.message = "购物车已核实，未提交订单。请在官网手动付款并完成 3DS 验证（如有）"
            self.note(f"购物车已就绪：{cart.describe()}")
        except FlowError as err:
            result.status, result.message = err.status, err.message
            self.snap(f"stop-{err.status}")
        except SiteError as err:
            result.status = {"login_required": "login_required", "blocked": "blocked"}.get(err.kind, "site_error")
            result.message = err.message
        except Exception as err:  # noqa
            result.status = "error"
            result.message = f"准备购物车时出现异常（{type(err).__name__}），请核对购物车并检查插件运行记录"
            self.snap("exception")
        if result.status not in ("checkout_ready", "dry_run"):
            session.dump_pages(f"end-{result.status}")
        result.elapsed = time.monotonic() - started
        self.note(f"用时 {result.elapsed:.1f} 秒")
        result.steps = list(session.recorder.steps)
        return result


def run_purchase(session: Session, request: PurchaseRequest, interaction: Interaction,
                 login: Optional[Tuple[str, str]] = None, clear_cart: bool = False,
                 prepared: Optional[Dict[str, Any]] = None) -> PurchaseResult:
    """核验购物车并为手动结算准备交接信息。"""
    return _Run(session, request, interaction, login, clear_cart).run(prepared)


def prepare(session: Session, login: Optional[Tuple[str, str]] = None, clear_cart: bool = False,
            open_browser: bool = False, estimated_total: Optional[float] = None,
            *, request: Optional[PurchaseRequest] = None) -> Optional[Dict[str, Any]]:
    """确认前只读取购物车以及所选固定面额的实时商品页。"""
    try:
        session.connect_api()
        cart = session.call(lambda api: api.cart())
    except (FlowError, SiteError) as err:
        session.note(f"预热：{getattr(err, 'message', err)}，留给正式购买时处理")
        return None
    if not cart.logged_in:
        session.note("预热：未确认登录，留给正式购买时处理")
        return None
    prepared: Dict[str, Any] = {"cart": cart, "at": time.monotonic()}
    if request is not None and not cart.items:
        selection = _catalog_selection(session, request)
        api = session.api
        if selection.amount and selection.saved_id:
            try:
                _ensure_cart(session, cart)
                evidence = _read_verified_item(session, selection, cart)
            except (FlowError, SiteError) as err:
                session.note(f"预热商品核对未完成：{err.message}，确认后重新读取商品页")
            else:
                if evidence.api is api and api.last_cart is cart and not evidence.item.get("custom"):
                    prepared["product"] = evidence
    session.note("预热完成：已确认登录，未修改购物车")
    return prepared


def check_account(session: Session, login: Optional[Tuple[str, str]] = None,
                  interaction: Optional[Interaction] = None) -> Dict[str, Any]:
    """检查登录状态和余额（直连；没登录且有账号密码时自动登录）"""
    message = ""
    try:
        cart = session.connect(login, interaction)
    except FlowError as err:
        if err.status == "login_required":
            return {"logged_in": False, "balance": None, "message": err.message}
        raise
    if login and session.browser_open:
        message = "已用账号密码重新登录"
    return {"logged_in": cart.logged_in, "balance": cart.balance, "message": message}


def read_catalog(session: Session) -> List[Dict[str, Any]]:
    """读 App Store 分类页上的商品编号（不需要登录）"""
    session.connect_api()
    path = session.overrides.get("category_url") or CATEGORY_PATH
    return session.call(lambda api: api.catalog(path))
