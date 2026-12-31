"""
购买流程（v2）：购物车操作和用余额下单都直接调用网站接口（api.py），只有这些情况才用浏览器：
  - 直连被 Cloudflare 质询拦住 / Cookie 失效需要用账号密码登录；
  - 余额不够、要用银行卡（PayTR）或币安补差额付款；
  - 已购商品页上的兑换码要点「显示」才出来。

银行卡付款（余额不够）的完整过程：
  购物车（接口）→ 点网站自己的「Ödeme Yap」进补差额页 → 选「Kredi Kartı」→ PayTR 付差额 →
  回到购物车核对：网站已自动下单就直接取码；余额到账但还没下单，就用余额完成下单 → 取码。

本模块不依赖 MoviePilot，便于单独测试。
"""
import inspect
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

from .api import (FACE_NAME_RE, RANGE_NAME_RE, Cart, ChallengeError, HttpTransport, OyunforApi, OrderPage, OrderReply,
                  PageTransport, SiteDownError, SiteError, TransportError, clean_cookies, find_custom_item,
                  has_stock_notify_html, parse_cart_html, sanitize_page)
from .browser import clear_browser_cookie, redact_credentials
from .shop import (CATEGORY_PATH, GATEWAY_WAIT, OUT_CANCELLED, OUT_FAILED, OUT_SUCCESS, OUT_TIMEOUT, OYUNFOR_CART_PATH,
                   FlowError, Interaction, OyunforShop, Product, PurchaseRequest, PurchaseResult, StepRecorder,
                   fold, parse_catalog)

# 银行卡 / 币安补差额付款成功后，最多等多久让 Oyunfor 完成订单（秒）
FINALIZE_WAIT = 90
FINALIZE_INTERVAL = 4
# 下单后在已购商品页上找新兑换码：每次之间等几秒
CODE_POLL_DELAYS = (0, 1, 3, 6)
# 购物车总额与「单价 × 数量」允许的误差（TL）
TOTAL_TOLERANCE = 1.0
# 预热只读购物车。非空、太旧或登录状态不明的快照不能用于复用商品或清空购物车。
WARM_CART_TTL = 30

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


class _Known:
    """「已经有的兑换码」：插件记录过的 + 下单前页面上就有的"""

    def __init__(self, *sources: Iterable[str]):
        self.sources = [source for source in sources if source is not None]

    def __contains__(self, code: object) -> bool:
        return any(code in source for source in self.sources)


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
        self.stale_product_id = ""
        self.user_agent = ""
        # 上次保存的登录状态（只保存 Cookie 时用来合并 localStorage 等）
        self.previous_state: Optional[Dict[str, Any]] = None
        # 后台线程里做购物车时不能启动 / 使用浏览器（Playwright 只能在启动它的线程里用）
        self.allow_browser_fallback = True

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
            shop.goto(self.overrides.get("cart_url") or OYUNFOR_CART_PATH, "购物车", wait_load=False)
        # 当前页面在支付网关上时不动它：PageTransport 会另开一个 Oyunfor 标签页发请求
        csrf = self.api.csrf if self.api else ""
        self.api = OyunforApi(self.page_transport(shop), log=self.note, overrides=self.overrides,
                              retry_scale=self.retry_scale)
        self.api.sleep = self.retry_sleep
        self.api.csrf = csrf
        self.in_browser = True
        self.browser_owns_cookies = True
        return self.api

    def call(self, action: Callable[[OyunforApi], Any]) -> Any:
        """执行一个接口操作；直连被 Cloudflare 拦住时（请求没到网站）改用浏览器重做一次"""
        if self.api is None:
            self.connect_api()
        try:
            return action(self.api)
        except ChallengeError as err:
            if self.in_browser:
                raise FlowError("blocked", f"{err.message}，请更换网络或代理")
            if not self.allow_browser_fallback:
                raise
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

    def connect(self, login: Optional[Tuple[str, str]] = None, interaction: Optional[Interaction] = None) -> Cart:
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
            ok, reason = self.shop.login(login[0], login[1], interaction=interaction)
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


# ---------------------------------------------------------------- 一次购买
class _Run:
    def __init__(self, session: Session, request: PurchaseRequest, interaction: Interaction,
                 login: Optional[Tuple[str, str]], clear_cart: bool):
        self.session = session
        self.request = request
        self.interaction = interaction
        self.login = login
        self.clear_cart = clear_cart
        self.result = PurchaseResult(status="failed", message="")
        self.paid = False
        self.quantity = max(1, int(request.quantity or 1))
        self.item: Dict[str, Any] = {}
        self.verified_totals: Optional[Tuple[float, float]] = None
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
            raise FlowError("cancelled", "已按你的指令停止，未继续提交")

    def wait(self, seconds: float):
        """等待期间也接受取消，付款后只中止查询，不能撤销已发出的请求。"""
        deadline = time.monotonic() + seconds
        while True:
            self.check_cancelled()
            left = deadline - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.25))

    # ------------------------------------------------------------ 商品
    def resolve_item(self) -> Dict[str, Any]:
        request = self.request
        want = request.amount or request.pick_amount
        quick = request.quick_item
        if quick and quick.get("id") and not request.product_url:
            item = dict(quick)
            if item.get("custom"):
                item.update(tutar=f"{want}.0", price=float(want))
            item["face"] = want
            item["source"] = "saved"
            return item
        path = request.product_url or self.session.overrides.get("category_url") or CATEGORY_PATH
        try:
            items = self.session.call(lambda api: api.catalog(path))
        except SiteError as err:
            raise FlowError("site_error" if err.kind == "network" else "failed",
                            err.message if isinstance(err, SiteDownError) else f"打开商品页失败：{err.message}")
        self.session.catalog_seen = items
        names = "；".join(str(item.get("name") or "")[:30] for item in items[:12]) or "（没有）"
        page = self.session.api.pages.get("catalog") or ""
        # 真实网站：缺货的商品没有「SEPETE EKLE」，换成「Stok Gelince Haber Ver」(.stockNotify)
        soldout = has_stock_notify_html(page)
        if not items:
            if soldout:
                raise FlowError("out_of_stock", "商品页上的商品都缺货（Stok Gelince Haber Ver）")
            raise FlowError("failed", "商品页上没有认出可以加入购物车的商品（页面结构可能变了）")
        table = parse_catalog(items)
        if want and want in table:
            item = dict(table[want])
            item.update(face=want, source="catalog")
            return item
        if want:
            custom = find_custom_item(items, int(want))
            if custom:
                custom.update(face=want, source="catalog")
                return custom
            faces = sorted(table.keys())
            ranges = []
            for it in items:
                it_name = str(it.get("name") or "")
                if re.search(r"(app ?store|itunes|apple)", fold(it_name)):
                    m = RANGE_NAME_RE.search(it_name)
                    if m:
                        ranges.append(f"{m.group(1)}-{m.group(2)} TL")
            summary_parts = []
            if faces:
                summary_parts.append("固定面额：" + "、".join(f"{f} TL" for f in faces))
            if ranges:
                summary_parts.append("自定义范围：" + "、".join(dict.fromkeys(ranges)))
            avail = ("（" + "；".join(summary_parts) + "）") if summary_parts else ""
            if soldout:
                raise FlowError("out_of_stock", f"页面里没有可以加入购物车的 {want} TL 商品（页面上有缺货的商品，"
                                                f"可能就是它）{avail}。能买的商品：{names}")
            raise FlowError("failed", f"页面里没有 {want} TL 的商品，也没有能填这个金额的自定义金额卡{avail}。页面上的商品：{names}")
        if len(items) == 1:
            only = items[0]
            match = re.match(r"\s*(\d{2,5})\s*(tl|try|₺)", fold(only.get("name")))
            try:
                price = float(str(only.get("price") or "").replace(",", "."))
            except ValueError:
                price = None
            return {"id": str(only["id"]), "type": str(only.get("type") or "1"), "price": price,
                    "title": str(only.get("name") or ""), "face": int(match.group(1)) if match else None,
                    "source": "page"}
        raise FlowError("failed", f"这是商品列表页，请同时填写面额，插件才知道买哪一个。页面上的商品：{names}")

    def check_limits(self, product: Product):
        request = self.request
        if product.price is not None and request.max_total and product.price * self.quantity > request.max_total + 0.001:
            raise FlowError("limit", f"商品价格 {product.price:.2f} TL × {self.quantity} 超过单笔上限 {request.max_total:.2f} TL")

    # ------------------------------------------------------------ 购物车
    def clear_cart_now(self, cart: Cart, keep: str = "") -> int:
        """清空购物车并核对；删不掉就停下（不带着别的商品下单）"""
        self.check_cancelled()
        try:
            return self.session.call(lambda api: api.clear(cart, keep=keep))
        except ChallengeError:
            raise
        except SiteError as err:
            if err.kind == "clear":
                raise FlowError("failed", f"清空购物车失败：{err.message}。请先到网站上手动清空购物车")
            raise

    def fill_cart(self, cart: Cart, clear: bool) -> Cart:
        item = self.item
        session = self.session
        self.check_cancelled()
        if cart.logged_in is False or cart.mode == "guest":
            raise FlowError("login_required", "购物车显示未登录，请重新复制 Cookie")
        if not cart.items and cart.total:
            raise FlowError("failed", "购物车有金额但未能识别商品，未改动购物车，请先手动核对")
        existing = cart.find(item["id"])
        if len(cart.items) == 1 and existing and existing.qty == self.quantity and not item.get("custom"):
            # 演练后常常再次购买同一商品，直接复用本次读取的购物车，随后仍执行完整核验。
            self.note("购物车已有目标商品，直接核对面额、数量和金额")
            return cart
        if cart.items and not clear:
            if len(cart.items) == 1 and existing and not item.get("custom"):
                raise FlowError("failed", f"购物车里已有 {existing.name or existing.key}（当前数量 {existing.qty}，"
                                          f"本次需要 {self.quantity}），请先手动清空或开启「下单前清空购物车」")
            raise FlowError("failed", "购物车里还有其他商品或数量不同，请先手动清空或开启「下单前清空购物车」")
        if clear and cart.items:
            before = cart.describe()
            removed = self.clear_cart_now(cart)
            self.note(f"清空购物车：移除了 {removed} 行（{before}）")
        self.check_cancelled()
        self.note(f"加入购物车：{item.get('title')}（编号 {item['id']}）× {self.quantity}")
        try:
            session.call(lambda api: api.add(item["id"], item.get("type") or "1", self.quantity,
                                             item.get("tutar") or "0"))
        except ChallengeError:
            raise
        except TransportError:
            # 写入可能已经生效。只回读，不再次加购或清空用户的其他商品。
            self.check_cancelled()
            self.note("加入购物车时连接中断，读取购物车核对，不重复添加")
            return session.call(lambda api: api.cart())
        except SiteError as err:
            if err.kind == "out_of_stock":
                raise FlowError("out_of_stock", f"商品缺货（网站提示：{err.message}）")
            if err.kind == "limit":
                raise FlowError("limit", f"网站限购：{err.message}")
            if err.kind == "not_found" and item.get("source") == "saved":
                # 保存的商品编号失效了：重新读商品页
                self.note(f"保存的商品编号对不上（{err.message}），重新读取商品页")
                return self.refresh_and_fill(clear)
            if err.kind == "login_required":
                raise FlowError("login_required", "加入购物车时网站要求登录，请重新复制 Cookie")
            raise FlowError("failed", f"加入购物车失败：{explain(err.message)}")
        cart = session.call(lambda api: api.cart())
        self.check_cancelled()
        if cart.logged_in is False:
            raise FlowError("login_required", "加入购物车后登录已失效，请重新复制 Cookie")
        others = [other for other in cart.items if other.product_id != str(item["id"])]
        if others and clear:
            # 购物车里又出现了别的商品（比如预热之后在网站上加的）：只删别的，留下要买的
            self.note("购物车里还有其他商品：" + "、".join(o.name or o.key for o in others) + "，移出")
            self.clear_cart_now(cart, keep=str(item["id"]))
            cart = (session.api.last_cart if session.api and session.api.last_cart is not None
                    else session.call(lambda api: api.cart()))
        line = cart.find(item["id"])
        if line and line.qty > 0 and line.qty != self.quantity and len(cart.items) == 1:
            self.check_cancelled()
            self.note(f"购物车里的数量是 {line.qty}，改成 {self.quantity}")
            try:
                session.call(lambda api: api.set_quantity(line.key, line.product_type, self.quantity))
            except ChallengeError:
                raise
            except SiteError as err:
                raise FlowError("limit" if err.kind == "limit" else "failed", f"修改数量失败：{explain(err.message)}")
            cart = session.call(lambda api: api.cart())
        if not cart.find(item["id"]) and item.get("source") == "saved" and not cart.total and not cart.items:
            self.note("购物车里没有找到保存的商品编号对应的商品，重新读取商品页")
            return self.refresh_and_fill(clear)
        return cart

    def refresh_and_fill(self, clear: bool) -> Cart:
        self.request.quick_item = None
        self.item = self.resolve_item()
        product = self.result.product
        product.title = str(self.item.get("title") or "")
        product.price = self.item.get("price")
        self.check_limits(product)
        return self.fill_cart(self.session.call(lambda api: api.cart()), clear)

    def verify_cart(self, cart: Cart, product: Product):
        """下单 / 付款前核对购物车：只有这一件商品、数量对、总额 ≈ 单价 × 数量"""
        item = self.item
        if cart.logged_in is False or cart.mode == "guest":
            raise FlowError("login_required", "购物车显示未登录，请重新复制 Cookie")
        if cart.stock_problem:
            raise FlowError("out_of_stock", "购物车里有缺货商品（网站提示 Sepetinizde stoğu tükenmiş ürün bulunmaktadır）")
        if cart.needs_input:
            raise FlowError("failed", "购物车里的商品要求填写额外信息（Zorunlu alan），插件不支持这种商品")
        if cart.currency and cart.currency not in ("TL", "TRY"):
            raise FlowError("failed", f"购物车货币为 {cart.currency} 而非 TL，已停止")
        line = cart.find(item["id"])
        others = [other for other in cart.items if other.product_id != str(item["id"])]
        if others:
            raise FlowError("failed", "购物车里还有其他商品：" + "、".join(o.name or o.key for o in others)
                            + "。请打开「下单前清空购物车」，或先到网站上清空")
        if not line:
            raise FlowError("failed", f"购物车里没有找到刚加入的商品（{cart.describe()}）")
        if len(cart.items) != 1 or line.product_type != str(item.get("type") or "1"):
            raise FlowError("failed", "购物车商品类型或行数不符，已停止")
        face = FACE_NAME_RE.match(fold(line.name))
        if (not item.get("custom") and product.face_value and face
                and int(face.group(1)) != product.face_value):
            raise FlowError("failed", "购物车商品面额与所选面额不同，已停止")
        if line.name and product.face_value and not re.search(r"(app ?store|itunes|apple)", fold(line.name)):
            raise FlowError("failed", "购物车商品不是所选的 App Store 礼品卡，已停止")
        if line.qty != self.quantity:
            raise FlowError("failed", f"购物车里的数量是 {line.qty}，应为 {self.quantity}，已停止")
        if line.price is not None and (not math.isfinite(line.price) or line.price <= 0):
            raise FlowError("failed", "购物车单价无效，已停止")
        if line.price is not None and product.price is not None and abs(line.price - product.price) > 0.001:
            if item.get("source") == "saved":
                self.session.stale_product_id = str(item["id"])
                raise FlowError("failed", f"购物车单价 {line.price:.2f} TL 和上次记录的 {product.price:.2f} TL 不符。"
                                          "本次已停止，下次将重新读取商品页，请先核对售价")
            raise FlowError("failed", f"购物车单价 {line.price:.2f} TL 和商品页 {product.price:.2f} TL 不符，请核对后再买")
        if product.price is None:
            product.price = line.price
        total = cart.total
        due = cart.due
        if any(x is None or not math.isfinite(x) or x <= 0 for x in (total, due, product.price)):
            raise FlowError("failed", "无法确认购物车单价、总额或应付金额，已停止")
        if due > total + 0.001:
            raise FlowError("failed", "应付金额高于商品总额，已停止")
        if self.request.max_total and max(total, due) > self.request.max_total + 0.001:
            raise FlowError("limit", f"购物车总额 {total:.2f} TL 超过单笔上限 {self.request.max_total:.2f} TL")
        if abs(total - product.price * self.quantity) > TOTAL_TOLERANCE:
            raise FlowError("failed", f"购物车总额 {total:.2f} TL 和 {product.price:.2f} TL × {self.quantity} 对不上，已停止")
        if self.verified_totals is not None and self.verified_totals != (total, due):
            raise FlowError("failed", "购物车总额或优惠在确认后发生变化，已停止")
        self.verified_totals = (total, due)

    # ------------------------------------------------------------ 兑换码
    def code_baseline(self) -> Optional[OrderPage]:
        """在付款前记下历史码和订单详情。读取失败不能把所有历史订单当成新增。"""
        self.check_cancelled()
        try:
            return self.session.call(lambda api: api.orders())
        except (SiteError, FlowError) as err:
            if getattr(err, "kind", "") == "login_required":
                raise FlowError("login_required", "读取已购商品时登录已失效，请重新登录")
            self.note(f"未能读取历史订单（{type(err).__name__}），本次不自动推送无法核实的兑换码")
            return None

    def collect_codes(self, baseline: Optional[OrderPage], early: Iterable[str] = ()) -> Tuple[List[str], str]:
        if baseline is None:
            return [], ""
        known = _Known(set(baseline.codes), self.request.known_codes or ())
        found = list(dict.fromkeys(code for code in early if code not in known))
        url = ""
        detail = ""
        browser_needed = False

        def merge(codes: Iterable[str]):
            for code in codes:
                if code not in known and code not in found:
                    found.append(code)

        for delay in CODE_POLL_DELAYS:
            if len(found) >= self.quantity or self.interaction.cancelled():
                break
            try:
                self.wait(delay)
                page = self.session.call(lambda api: api.orders())
                url = page.url
                new = [p for p in page.details if p not in baseline.details]
                if len(new) > 1 or (new and detail and detail not in new):
                    self.note("同时出现多笔新订单，无法确认归属，请手动核对")
                    return [], url
                if new:
                    detail = new[0]
                if not detail and (baseline.details or page.details):
                    # 订单列表还没更新，切勿点开以前的第一笔订单。
                    continue
                if detail:
                    # 列表也可能显示旧订单刚补发的码。有可核对的详情时只使用这笔订单。
                    current = self.session.call(lambda api, path=detail: api.orders(path))
                    url = current.url
                    merge(current.codes)
                    browser_needed = current.reveal_count > 0
                else:
                    if baseline.reveal_count:
                        self.note(f"已购商品列表里有 {baseline.reveal_count} 个未点击显示的历史隐藏兑换码，"
                                  "无法区分新旧；请到 Oyunfor「已购商品」页把旧码点一次显示，之后新订单即可自动发码")
                        break
                    merge(page.codes)
                    browser_needed = page.reveal_count > 0
                if browser_needed or len(found) >= self.quantity:
                    break
            except (SiteError, FlowError) as err:
                if self.interaction.cancelled():
                    break
                self.note(f"暂时无法读取已购商品（{type(err).__name__}）")
                if getattr(err, "kind", "") in ("login_required", "network", "blocked"):
                    break
        if browser_needed and len(found) < self.quantity and not self.interaction.cancelled():
            # 仅在新订单明确需要点击「显示」时启用浏览器，避免等待并重复刷新已知的静态页面。
            self.note("新订单需要点击显示，改用浏览器取码")
            try:
                shop = self.session.browser()
                self.session.sync_cookies()
                self.session.browser_owns_cookies = True
                if detail:
                    codes, url = shop.collect_detail_codes(detail, known, self.quantity)
                else:
                    codes, url = shop.collect_codes(known, self.quantity)
                merge(codes)
            except Exception as err:  # noqa
                self.note(f"用浏览器查兑换码失败：{type(err).__name__}")
        if len(found) > self.quantity:
            self.note("新兑换码数量多于本次购买数量，请手动核对")
            return [], url
        self.note(f"已取到 {len(found)}/{self.quantity} 个新兑换码")
        return found, url

    # ------------------------------------------------------------ 余额下单
    def place_order(self, cart: Cart) -> OrderReply:
        """只有网站明确拒绝旧令牌，才允许重读、完整核验后再提交一次。"""
        session = self.session
        already_paid = self.paid
        for attempt in range(2):
            self.check_cancelled()
            self.verify_cart(cart, self.result.product)
            if cart.mode != "order" or not session.api.csrf:
                raise FlowError("failed", "购物车不再允许余额下单或缺少下单令牌，已停止")
            if cart.balance is not None and cart.balance + 0.001 < cart.due:
                raise FlowError("insufficient", "余额已不足，已停止")
            session.recorder.flush()
            self.check_cancelled()
            self.paid = True
            try:
                # 资金请求不走 Session.call 的自动回退。连接中断、非 JSON 或质询一律只读核对。
                reply = session.api.place_order()
            except SiteError as err:
                return OrderReply(status=None, message=err.message)
            if not reply.token_error:
                return reply
            self.paid = already_paid
            if attempt == 0:
                self.note("网站明确拒绝了旧令牌，重新读取并核对购物车")
                self.check_cancelled()
                cart = session.call(lambda api: api.cart())
        raise FlowError("failed", "下单令牌再次过期，网站未接受订单，已停止")

    def order_with_balance(self, cart: Cart, baseline: Optional[OrderPage]):
        result = self.result
        topped_up = self.paid
        self.note(f"用余额下单：{cart.describe()}")
        reply = self.place_order(cart)
        if reply.status in (0, 2):
            self.paid = topped_up
            if reply.status == 2:
                raise FlowError("login_required", f"网站要求登录（{reply.message or '没有说明'}），请重新复制 Cookie")
            raise FlowError("insufficient" if "yetersiz" in fold(reply.message) else "failed",
                            f"网站拒绝下单：{explain(reply.message or '（没有说明）')}")
        if reply.status != 1:
            self.note("下单回应不明确，只读核对购物车和已购商品，不再提交")
            for delay in (0, 1, 3, 6):
                self.wait(delay)
                try:
                    after = self.session.call(lambda api: api.cart())
                except (SiteError, FlowError):
                    continue
                if after.logged_in and not after.items and not after.total:
                    break
            else:
                result.status = "unknown"
                result.message = ("补差额已付款，" if topped_up else "") + (
                    "下单结果无法确认，已停止提交。请先到 Oyunfor「已购商品」页确认，不要重复购买")
                return
        else:
            self.note("网站确认下单成功")
        self.finish_codes(baseline, confirmed=reply.status == 1)

    def finish_codes(self, baseline: Optional[OrderPage], confirmed: bool = True, early: Iterable[str] = ()):
        result = self.result
        result.codes, result.order_url = self.collect_codes(baseline, early)
        if len(result.codes) == self.quantity:
            result.status, result.message = "success", "购买成功"
        elif result.codes or confirmed:
            result.status = "partial" if result.codes else "paid_no_code"
            result.message = (f"已付款，取到 {len(result.codes)}/{self.quantity} 个兑换码。"
                              "请到 Oyunfor「已购商品」页或邮箱核对，不要重复购买")
        else:
            result.status, result.message = "unknown", "没有找到新的兑换码，请到 Oyunfor 订单页核对，不要重复购买"

    # ------------------------------------------------------------ 银行卡 / 币安补差额
    def pay_topup(self, cart: Cart, baseline: Optional[OrderPage] = None):
        request = self.request
        result = self.result
        session = self.session
        what = "银行卡" if request.pay_mode == "card" else "币安"
        expected = cart.topup_amount()
        if expected is not None:
            self.note(f"余额 {cart.balance:.2f} TL 不够付 {cart.due:.2f} TL：用{what}补差额 {expected:.2f} TL")
        else:
            self.note(f"余额不够：用{what}补差额")
        self.check_cancelled()
        shop = session.browser()
        session.sync_cookies()
        session.browser_owns_cookies = True
        # 差额算得出来就直接打开补差额页（和网站「Ödeme Yap」按钮的脚本跳的是同一个地址），算不出来才去购物车点按钮
        amount = shop.open_topup(expected if expected and expected > 0 else None)
        result.charge = amount
        self.note(f"进入补差额付款页：要付 {amount:.2f} TL")
        if not math.isfinite(amount) or amount <= 0:
            raise FlowError("failed", "补差额金额无效，已停止")
        if expected is not None and (not math.isfinite(expected) or abs(amount - expected) > 0.001):
            raise FlowError("failed", f"付款页要付 {amount:.2f} TL，和购物车算出的差额 {expected:.2f} TL 对不上，已停止")
        if cart.due is not None and amount > cart.due + 0.001:
            raise FlowError("failed", f"付款页要付 {amount:.2f} TL，比购物车应付的 {cart.due:.2f} TL 还多，已停止")
        option, option_button = shop.select_payment(request.pay_mode)
        self.note(f"付款方式：{option}")
        shop.tick_agreements()
        pay_frame, pay_button = None, None
        if request.pay_mode == "card":
            list_cards = getattr(shop, "list_saved_cards", None)
            gateway_ready = lambda: (
                shop.card_form_visible()
                or (bool(list_cards()) if callable(list_cards) else False)
                or bool(shop.saved_card_option("")[1])
            )
            if not gateway_ready():
                frame, button = (shop.page.main_frame, option_button) if option_button else shop.find_pay_button()
                if not button:
                    shop.snap("no-pay-button")
                    raise FlowError("failed", "补差额页没有找到进入支付的按钮")
                self.check_cancelled()
                if not shop.click(button, frame=frame, what=f"进入支付页（{button.get('text')}）", once=True):
                    raise FlowError("failed", "无法确认是否已打开支付页，已停止")
                # PayTR 在新标签页打开（wait_gateway 会切过去并轮询），不在这里干等「网络空闲」
                shop.settle(5, idle_max=0.5)
                # PayTR 在新标签页打开，自己还要几秒才画出已保存的卡；有时先要验证手机号。这一步还没付款
                if not shop.wait_gateway(self.interaction, gateway_ready, GATEWAY_WAIT, request.verify_timeout):
                    self.note(f"等了 {GATEWAY_WAIT:.0f} 秒，支付页上还没有出现银行卡表单或已保存的卡")
                self.interaction.interaction_done()
                shop.tick_agreements()
            expand_cards = getattr(shop, "expand_saved_cards", None)
            if callable(expand_cards):
                expand_cards()
            shop.snap("gateway")
            saved_cards = list(list_cards()) if callable(list_cards) else []
            if saved_cards:
                saved_cards_fn = getattr(self.interaction, "saved_cards_seen", None)
                if callable(saved_cards_fn):
                    saved_cards_fn(saved_cards)
            if not shop.card_form_visible() and not saved_cards and not shop.saved_card_option("")[1]:
                raise FlowError("failed", "支付页上没有找到银行卡表单或已保存的卡")
            if request.dry_run:
                hint = f"，检测到 {len(saved_cards)} 张已保存银行卡" if saved_cards else ""
                raise FlowError("dry_run", f"演练模式：已到达银行卡页面（要付 {amount:.2f} TL{hint}），未填写卡信息、未付款")
            self.check_cancelled()
            fill_params = inspect.signature(shop.fill_card).parameters
            if "interaction" in fill_params:
                how = shop.fill_card(request.card, cards=saved_cards, interaction=self.interaction,
                                     verify_timeout=request.verify_timeout)
            else:
                how = shop.fill_card(request.card)
            self.note("使用已保存的卡" if how == "saved" else "卡信息已填写")
            shop.tick_agreements()
            pay_frame, pay_button = shop.find_pay_button(prefer=shop.card_frame)
        elif option_button:
            pay_frame, pay_button = shop.page.main_frame, option_button
        else:
            pay_frame, pay_button = shop.find_pay_button()
        if not pay_button:
            shop.snap("no-pay-button")
            raise FlowError("failed", "没有找到最终的付款按钮")
        self.note(f"找到付款按钮：{pay_button.get('text')}")
        if request.dry_run:
            shop.snap("dry-run")
            raise FlowError("dry_run", f"演练模式：已到达付款前一步（付款按钮「{pay_button.get('text')}」，"
                                       f"要付 {amount:.2f} TL），未付款")
        if request.pay_mode != "card":
            shop.snap("before-pay")
        session.recorder.flush()
        self.check_cancelled()
        self.paid = True
        early_codes: List[str] = []
        binance = request.pay_mode == "binance"
        known = _Known(set(baseline.codes) if baseline else set(), request.known_codes or ())
        if binance:
            outcome, detail, early_codes, _, _ = shop.submit_and_wait_binance(
                pay_frame, pay_button, self.interaction, request.pay_timeout, known, self.quantity,
                orders_before=baseline)
            result.verification = "binance"
        else:
            outcome, detail, verification = shop.submit_and_wait(pay_frame, pay_button, self.interaction,
                                                                 request.verify_timeout)
            result.verification = verification
        self.interaction.interaction_done()
        if outcome == OUT_SUCCESS:
            self.note(f"{what}付款成功：{detail}")
            if early_codes:
                session.use_browser()
                self.finish_codes(baseline, early=early_codes)
                return
            self.finish_after_topup(baseline)
        elif outcome == OUT_FAILED:
            self.paid = False
            result.status, result.message = "failed", f"付款失败：{detail}"
        elif outcome == OUT_CANCELLED:
            self.paid = False
            result.status = "cancelled"
            result.message = ("已停止等待。不要再扫这个付款码，若已付款请核对余额和订单" if binance
                              else "已停止等待。请勿继续确认，已提交的支付无法撤回，请核对扣款和订单")
        elif outcome == OUT_TIMEOUT:
            self.paid = False
            result.status = "timeout"
            result.message = (f"{detail}。不要再扫这个付款码，若已付款请核对余额和订单" if binance
                              else f"{detail}，已停止等待。请勿继续在银行 App 里确认，请核对扣款和订单")
        else:
            result.status, result.message = "unknown", f"{detail}，结果未知，请到 Oyunfor 订单页核对，不要重复购买"

    def finish_after_topup(self, baseline: Optional[OrderPage]):
        """只轮询到账状态。转为余额下单后必须离开循环，即使响应丢失也不能再次提交。"""
        api = self.session.use_browser()
        start = time.monotonic()
        deadline = start + FINALIZE_WAIT
        last_heartbeat = start
        interval = 1
        while True:
            self.check_cancelled()
            try:
                cart = api.cart()
            except SiteDownError as err:
                self.result.status = "unknown"
                self.result.message = f"补差额已付款。{err.message}。请核对余额和订单，不要重复付款"
                return
            except SiteError as err:
                self.note(f"付款后读取购物车失败：{err.message}")
            else:
                if cart.logged_in is False:
                    raise FlowError("login_required", "补差额后登录已失效")
                if cart.logged_in and not cart.items and not cart.total:
                    self.note("付款后购物车已清空，去已购商品页取码")
                    return self.finish_codes(baseline)
                if cart.mode == "order":
                    self.note("补差额已到账，核对购物车后用余额完成这笔订单")
                    return self.order_with_balance(cart, baseline)
            now = time.monotonic()
            left = deadline - now
            if left <= 0:
                self.result.status = "unknown"
                self.result.message = (f"付款成功，但 {FINALIZE_WAIT} 秒内没能确认 Oyunfor 订单。"
                                       "请核对余额和已购商品，不要重复付款")
                return
            if now - last_heartbeat >= 20:
                last_heartbeat = now
                self.note(f"已付款，等待 Oyunfor 确认到账或生成订单（已等待 {now - start:.0f}/{FINALIZE_WAIT} 秒）")
            self.wait(min(left, interval))
            interval = min(interval * 2, FINALIZE_INTERVAL)

    # ------------------------------------------------------------ 主流程
    def run(self, prepared: Optional[Dict[str, Any]] = None) -> PurchaseResult:
        request = self.request
        result = self.result
        session = self.session
        started = time.monotonic()
        try:
            self.check_cancelled()
            cart = prepared.get("cart") if prepared else None
            age = started - prepared.get("at", 0) if prepared else 0
            if (cart and cart.logged_in and not cart.items and not cart.total and session.api is not None
                    and 0 <= age <= WARM_CART_TTL):
                self.note(f"用预热好的连接（{age:.0f} 秒前已读好购物车）")
            else:
                cart = session.connect(self.login, self.interaction)
            self.check_cancelled()
            result.balance = cart.balance
            if cart.balance is not None:
                self.note(f"账户余额：{cart.balance:.2f} TL")
            self.item = self.resolve_item()
            product = Product(url=request.product_url or CATEGORY_PATH, title=str(self.item.get("title") or ""),
                              price=self.item.get("price") if isinstance(self.item.get("price"), (int, float)) else None,
                              face_value=self.item.get("face") or request.amount, in_stock=True)
            result.product = product
            self.check_limits(product)
            cart = self.prepare_cart(cart, product, self.clear_cart)
            self.check_cancelled()
            result.total = cart.due
            if cart.balance is not None:
                result.balance = cart.balance
            self.note(f"购物车已就绪：{cart.describe()}（{time.monotonic() - started:.1f} 秒）")
            if cart.mode not in ("order", "topup"):
                cart = self.cart_from_browser()
            baseline = None
            if not request.dry_run and (cart.mode == "order" or request.pay_mode != "balance"):
                via_browser = session.in_browser
                baseline = self.code_baseline()
                if not via_browser and session.in_browser:
                    # 读取基线时切换到了浏览器，不能沿用另一个会话里的购物车和令牌。
                    cart = session.api.cart()
                    self.verify_cart(cart, product)
            mode = cart.mode
            if mode not in ("order", "topup"):
                raise FlowError("failed", "购物车付款方式无法确认，已停止")
            if mode == "order":
                result.paid_by = "balance"
                if request.pay_mode != "balance":
                    self.note(f"余额够付这一单：直接用余额下单，不用{'银行卡' if request.pay_mode == 'card' else '币安'}")
                if request.dry_run:
                    via = "（余额够付，会直接用余额下单）" if request.pay_mode != "balance" else ""
                    raise FlowError("dry_run", f"演练模式：已到达付款前一步（{cart.describe()}），正式购买会点"
                                               f"「Alışverişi Tamamla」用余额下单{via}；未付款")
                self.order_with_balance(cart, baseline)
            else:
                if request.pay_mode == "balance":
                    due = f"{cart.due:.2f} TL" if cart.due is not None else "这一单"
                    have = f"余额 {cart.balance:.2f} TL" if cart.balance is not None else "余额"
                    raise FlowError("insufficient", f"{have}不够付 {due}。请先充值余额，或把付款方式改成银行卡 / 币安支付")
                result.paid_by = request.pay_mode
                self.pay_topup(cart, baseline)
        except FlowError as err:
            result.status = err.status
            result.message = err.message
            self.paid = self.paid or err.paid
            if self.paid and err.status not in ("success", "paid_no_code", "unknown"):
                # 已经点过付款 / 下单：之后任何中断都不能说成「失败」，否则可能重复购买
                result.status = "unknown"
                result.message = f"付款后中断：{err.message}。结果未知，请到 Oyunfor 订单页核对，不要重复购买"
            if err.status != "dry_run":
                self.snap(f"stop-{err.status}")
        except SiteError as err:
            if self.paid:
                result.status, result.message = "unknown", "付款后无法核对订单，请到已购商品页确认，不要重复购买"
            else:
                result.status = "login_required" if err.kind == "login_required" else "site_error"
                result.message = err.message
        except Exception as err:  # noqa
            result.status = "unknown" if self.paid else "error"
            result.message = (f"付款后出现异常（{type(err).__name__}），请到订单页核对，不要重复购买"
                              if self.paid else f"购买流程异常（{type(err).__name__}），请检查插件运行记录")
            self.snap("exception")
        if result.status not in ("success",):
            session.dump_pages(f"end-{result.status}")
        result.paid = self.paid and result.status in ("success", "paid_no_code", "partial", "unknown")
        result.elapsed = time.monotonic() - started
        self.note(f"用时 {result.elapsed:.1f} 秒")
        result.steps = list(session.recorder.steps)
        return result

    def prepare_cart(self, cart: Cart, product: Product, clear: bool) -> Cart:
        """准备并核对购物车。需要补差额时，后台直连，前台同时启动浏览器。"""
        request = self.request
        session = self.session

        def work() -> Cart:
            ready = self.fill_cart(cart, clear)
            self.verify_cart(ready, product)
            return ready

        price = product.price
        likely_topup = (cart.balance is None or price is None
                        or cart.balance + 0.01 < price * self.quantity)
        parallel = (request.pay_mode in ("card", "binance") and likely_topup and session.browser_factory is not None
                    and session.http is not None and not session.in_browser and not session.browser_open)
        if not parallel:
            return work()
        what = "银行卡" if request.pay_mode == "card" else "币安"
        self.note(f"余额多半不够、要用{what}补差额：一边准备购物车，一边启动浏览器")
        cookies = clean_cookies(session.http.export_cookies(), session.host)
        session.allow_browser_fallback = False
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="oyunfor-cart")
        try:
            future = pool.submit(work)
            try:
                session.browser(cookies)
            except Exception as err:  # noqa
                # 不一定用得上浏览器（可能余额其实够）：真要用时会再启动一次
                self.note(f"浏览器没启动成功（需要时再试）：{type(err).__name__}: {redact_credentials(str(err))[:120]}")
            try:
                return future.result()
            except ChallengeError as err:
                # 回到前台先读最新购物车，遵守「清空购物车」设置。
                session.allow_browser_fallback = True
                session.use_browser(f"{err.message}，改用浏览器")
                ready = self.fill_cart(session.call(lambda api: api.cart()), clear)
                self.verify_cart(ready, product)
                return ready
        finally:
            session.allow_browser_fallback = True
            pool.shutdown(wait=True)

    def cart_from_browser(self) -> Cart:
        """购物车页的接口内容里没认出下单按钮：用浏览器看一眼"""
        was_in_browser = self.session.in_browser
        shop = self.session.browser()
        self.session.use_browser("接口内容里没认出购物车按钮，用浏览器查看")
        cart_path = self.session.overrides.get("cart_url") or OYUNFOR_CART_PATH
        target_url = (cart_path if cart_path.startswith(("http://", "https://"))
                      else urljoin(self.session.base_url + "/", cart_path.lstrip("/")))
        target_path = urlparse(target_url).path.rstrip("/")
        cur_url = getattr(shop.page, "url", "") or ""
        already_on_cart = (not was_in_browser and shop.on_site(cur_url)
                           and urlparse(cur_url).path.rstrip("/") == target_path)
        if not already_on_cart:
            shop.goto(cart_path, "购物车")
        mode = shop.cart_button_mode()
        if not mode:
            shop.snap("cart")
            raise FlowError("failed", "购物车页上没认出下单按钮（Alışverişi Tamamla / Ödeme Yap）。" + shop.page_summary())
        cart = parse_cart_html(shop.page.content(), shop.page.url)
        cart.mode = mode
        self.verify_cart(cart, self.result.product)
        self.session.api.csrf = cart.csrf
        return cart


def run_purchase(session: Session, request: PurchaseRequest, interaction: Interaction,
                 login: Optional[Tuple[str, str]] = None, clear_cart: bool = True,
                 prepared: Optional[Dict[str, Any]] = None) -> PurchaseResult:
    """执行一次购买（或演练）"""
    return _Run(session, request, interaction, login, clear_cart).run(prepared)


def prepare(session: Session, login: Optional[Tuple[str, str]] = None, clear_cart: bool = True,
            open_browser: bool = False, estimated_total: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """确认前只读预热连接。购物车的任何改动和需要交互的登录都留给正式任务。"""
    try:
        session.connect_api()
        cart = session.call(lambda api: api.cart())
    except (FlowError, SiteError) as err:
        session.note(f"预热：{getattr(err, 'message', err)}，留给正式购买时处理")
        return None
    if not cart.logged_in:
        session.note("预热：未确认登录，留给正式购买时处理")
        return None
    prepared = {"cart": cart, "cleared": not cart.items, "at": time.monotonic()}
    if open_browser and (cart.balance is None or not estimated_total or cart.balance < estimated_total):
        try:
            session.browser()
        except Exception as err:  # noqa
            session.note(f"预热：浏览器没启动成功（购买时再试）：{type(err).__name__}")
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
