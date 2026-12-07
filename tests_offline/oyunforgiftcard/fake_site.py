"""
内存里的 Oyunfor：接口和页面结构照真实网站来（见 plugins.v2/oyunforgiftcard/api.py 顶部说明）。

- 购物车页：csrf meta、div.removeBasket.sepettenCikar[data-productID="编号-类型"]、input.adetonChange、
  .genelToplam、.alisverisTamamlaRealDiv 里的按钮（余额够 .siparisTamamla / 不够 .alisVerisiTamamlaOdemeYap）、
  脚本里的 var userPrice = parseFloat("余额")；
- csrf 每次请求都换；下单时令牌不对返回 {tokenref}；
- 补差额付款（PayTR）成功后：auto_complete=True 时网站自己下单，False 时只把钱加进余额。
"""
import html
import itertools
import secrets
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import sys

PACKAGE = "oyunforgiftcard_offline"
api_mod = sys.modules[f"{PACKAGE}.api"]
shop_mod = sys.modules[f"{PACKAGE}.shop"]
Reply = api_mod.Reply

BASE = "https://www.oyunfor.com"
CATEGORY = "/apple-store/apple-store-itunes-gift-card"
PRODUCTS = {
    "10161": {"name": "100 - 2000 TL App Store Card", "price": 250.0, "custom": True},
    "10159": {"name": "100 TL App Store Card", "price": 100.0},
    "10160": {"name": "250 TL App Store Card", "price": 250.0},
    "10433": {"name": "500 TL App Store Card", "price": 500.0},
    "11811": {"name": "1750 TL App Store Card", "price": 1750.0},
    "11812": {"name": "2000 TL App Store Card", "price": 2000.0},
}
_codes = itertools.count(1)


def new_code() -> str:
    return f"X{next(_codes):015d}".replace("0", "A")[:16]


class FakeSite:
    def __init__(self, balance: float = 5000.0, logged_in: bool = True):
        self.balance = balance
        self.logged_in = logged_in
        self.cart: List[Dict[str, Any]] = []       # {"id", "type", "qty", "price"}
        self.csrf = secrets.token_hex(8)
        self.orders: List[Dict[str, Any]] = []     # 新的在前
        self.log: List[Tuple[str, str, Dict[str, Any]]] = []
        self.stock = True
        self.order_reply: Optional[Dict[str, Any]] = None   # 下单时强制返回的内容
        self.token_errors = 0          # 前几次下单故意报令牌过期
        self.challenge_http = False    # 直连被 Cloudflare 质询
        self.challenge_orders_http = False  # 只有已购商品页直连被质询（真实网站上 /giris、首页就是这样）
        self.challenge_add_http = False     # 直连加入购物车时被质询
        self.auto_complete = True      # 补差额付款后网站自己下单
        self.hidden_codes = False      # 已购商品页上兑换码要点「显示」
        self.limit_msg = ""
        self.stale_ids = set()         # 已下架的编号
        self.paid_topups: List[float] = []
        self.server_errors: Dict[str, int] = {}   # 这个地址接下来返回几次 520
        self.remove_fail = 0           # 接下来几次删除购物车商品失败
        self.order_drop = False        # 下单处理了但回应丢了（网络中断）
        self.order_lost = False        # 下单请求根本没到网站（网络中断）

    # ------------------------------------------------------------ 状态
    def total(self) -> float:
        return round(sum(item["price"] * item["qty"] for item in self.cart), 2)

    def posts(self, path: str) -> List[Dict[str, Any]]:
        return [data for method, p, data in self.log if method == "POST" and p == path]

    def _rotate(self) -> str:
        self.csrf = secrets.token_hex(8)
        return self.csrf

    def place(self, method: str = "bakiye") -> Dict[str, Any]:
        total = self.total()
        qty = sum(item["qty"] for item in self.cart)
        order = {"total": total, "qty": qty, "codes": [new_code() for _ in range(qty)], "method": method,
                 "items": [dict(item) for item in self.cart]}
        self.balance = round(self.balance - total, 2)
        self.orders.insert(0, order)
        self.cart = []
        return order

    # ------------------------------------------------------------ 页面
    def cart_html(self) -> str:
        rows = []
        for item in self.cart:
            product = PRODUCTS[item["id"]]
            key = f"{item['id']}-{item['type']}"
            rows.append(
                f'<div class="sepetItem sepetItem{key}"> <div class="removeBasket sepettenCikar" '
                f'data-productName="{html.escape(product["name"])}" data-productPrice="{item["price"]:.2f}" '
                f'data-productID="{key}" data-productType="{item["type"]}" > '
                f'<i class="far fa-2x fa-times sepettenCikar" data-productID="{key}" data-productType="1"></i></div>'
                f'<div class="nameProd"><span class="name_spec notranslate"> {html.escape(product["name"])} </span></div>'
                f'<span class="dfiyat" data-id="{key}" data-fiyat="{item["price"]:.2f}">{item["price"]:.2f} TL</span>'
                f'<input type="text" data-productID="{key}" data-productType="{item["type"]}" '
                f'class="text-center qty adet{key} adetonChange mtadetler" value="{item["qty"]}" ></div>')
        total = self.total()
        if not self.logged_in:
            button = ('<button type="button" class="btn checkCart float-right alisVerisiTamamla" '
                      'onclick="redirectByValidate();">Alışverişi Tamamla</button>')
            header = '<a href="https://www.oyunfor.com/giris">Giriş Yap</a>'
            user_price = ""
        else:
            header = (f'<a href="https://www.oyunfor.com/profil">Hesabım</a> <span>Bakiye: {self.balance:.2f} TL</span>'
                      '<a href="https://www.oyunfor.com/cikis">Çıkış</a>')
            user_price = f"{self.balance:.2f}"
            if self.balance + 0.001 >= total:
                button = ('<button type="button" class="btn checkCart float-right siparisTamamla alisVerisiTamamla">'
                          '<i class="far fa-credit-card"></i>&nbsp;Alışverişi Tamamla</button>')
            else:
                button = ('<button type="button" class="btn checkCart float-right odmbttn alisVerisiTamamlaOdemeYap">'
                          '<i class="far fa-credit-card"></i>&nbsp;Ödeme Yap</button>')
        return (f'<!DOCTYPE html><html><head><meta name="csrf_token" content="{self.csrf}"><title>Sepetim</title></head>'
                f'<body><header>{header}</header><div class="sepetDetail">{"".join(rows)}</div>'
                f'<div class="sum"><div class="grandPrice"><div class="float-left">Tutar:</div>'
                f'<div class="float-right genelToplam ">{total:.2f} TL</div></div>'
                f'<div class="alisverisTamamlaRealDiv"> {button} </div></div>'
                f'<script>if($(\'.stokUyariVer\').length>0){{}} var userPrice = parseFloat("{user_price}");</script>'
                f'</body></html>')

    def category_html(self) -> str:
        cards = []
        for pid, product in PRODUCTS.items():
            cards.append(f"<div class='productBox'><h3 class='productText'>{html.escape(product['name'])}</h3>"
                         f"<div class='button addToCart desktop' data-id='{pid}' data-type='1' "
                         f"data-price='{product['price']:.2f}' data-options='[]' "
                         f"data-description=\"<p>Açıklama > detay</p>\" data-name='{html.escape(product['name'])}'>"
                         f"<span>SEPETE EKLE</span></div></div>")
        return "<html><body>" + "".join(cards) + "</body></html>"

    def orders_html(self) -> str:
        rows = []
        for index, order in enumerate(self.orders):
            if self.hidden_codes:
                rows.append(f"<li>Sipariş #{index} <button>Kodu Göster</button></li>")
            else:
                rows.append(f"<li>Sipariş #{index} " + " ".join(f"<b>{code}</b>" for code in order["codes"]) + "</li>")
        return "<html><body><h1>Aldıklarım</h1><ul>" + "".join(rows) + "</ul></body></html>"

    # ------------------------------------------------------------ 请求
    def handle(self, method: str, path: str, data: Optional[Dict[str, Any]], via: str) -> Reply:
        parsed = urlparse(path)
        route = "/" + parsed.path.strip("/") if parsed.path.strip("/") else "/"
        self.log.append((method, route, dict(data or {})))
        if via == "http" and (self.challenge_http or (self.challenge_orders_http and route == "/profil/aldiklarim")
                               or (self.challenge_add_http and route == "/basket/addBasket")):
            return Reply(403, BASE + route, "<html><title>Just a moment...</title><script>window._cf_chl_opt={}</script>",
                         {"cf-mitigated": "challenge"})
        if method == "GET":
            if self.server_errors.get(route):
                self.server_errors[route] -= 1
                return Reply(520, BASE + route, "<title>oyunfor.com | 520: Web server is returning an unknown error</title>")
            if route == "/sepetim":
                self._rotate()
                return Reply(200, BASE + route, self.cart_html())
            if route == CATEGORY:
                return Reply(200, BASE + route, self.category_html())
            if route == "/profil/aldiklarim":
                if not self.logged_in:
                    return Reply(200, BASE + "/giris", "<html>Giriş</html>")
                return Reply(200, BASE + route, self.orders_html())
            return Reply(404, BASE + route, "not found")
        data = data or {}
        if route == "/basket/addBasket":
            pid = str(data.get("productID"))
            if pid not in PRODUCTS or pid in self.stale_ids:
                return self._json({"msg": "Ürün bulunamadı"})
            if not self.stock:
                return self._json({"msg": "Ürün stokta bulunmamaktadır"})
            if self.limit_msg:
                return self._json({"limitmsg": self.limit_msg})
            price = PRODUCTS[pid]["price"]
            if PRODUCTS[pid].get("custom"):
                price = float(data.get("tutar") or 0)
            existing = next((item for item in self.cart if item["id"] == pid), None)
            if existing:
                existing["qty"] += int(data.get("counts") or 1)
            else:
                self.cart.append({"id": pid, "type": str(data.get("productType") or "1"),
                                  "qty": int(data.get("counts") or 1), "price": price})
            listing = [{"productID": f"{i['id']}-{i['type']}", "productName": PRODUCTS[i["id"]]["name"],
                        "countP": i["qty"], "productPrice": f"{i['price']:.2f}"} for i in self.cart]
            return self._json(listing + listing)   # 真实网站会把同一个商品列两次
        if route == "/basket/removeBasketProduct":
            if self.remove_fail > 0:
                self.remove_fail -= 1
                return self._json({"status": 0, "msg": "Ürün sepetten silinemedi"})
            key = str(data.get("productID"))
            self.cart = [item for item in self.cart if f"{item['id']}-{item['type']}" != key]
            return self._json({"status": 1, "msg": "Ürün Sepetten Silindi"})
        if route == "/basket/updateBasket":
            if data.get("csrf") != self.csrf:
                return self._json({"post": data.get("csrf"), "session": self.csrf, "tokenref": "x"})
            key = str(data.get("productID"))
            for item in self.cart:
                if f"{item['id']}-{item['type']}" == key:
                    item["qty"] = int(data.get("adet") or 1)
            return self._json({"odemeYap": 0 if self.balance >= self.total() else 1, "adet": int(data.get("adet") or 1),
                               "msg": f"{self.total():.2f}", "csrf_token": self._rotate()})
        if route == "/orders/siparisTamamla":
            if self.order_lost:
                raise api_mod.TransportError("ConnectionResetError: 连接被重置")
            if self.order_drop and data.get("csrf") == self.csrf and self.cart and self.balance >= self.total():
                self.place()
                raise api_mod.TransportError("ReadTimeout: 没有收到回应")
            if self.token_errors > 0 or data.get("csrf") != self.csrf:
                self.token_errors = max(0, self.token_errors - 1)
                return self._json({"post": data.get("csrf"), "session": self.csrf, "tokenref": "x"})
            if self.order_reply is not None:
                return self._json(self.order_reply)
            if not self.cart:
                return self._json({"status": 0, "msg": "Sepetiniz boş", "csrf_token": self._rotate()})
            if self.balance + 0.001 < self.total():
                return self._json({"status": 0, "msg": "Bakiyeniz yetersiz.", "csrf_token": self._rotate()})
            self.place()
            return self._json({"status": 1, "msg": "Siparişiniz başarıyla oluşturuldu.", "csrf_token": self._rotate()})
        return Reply(404, BASE + route, "not found")

    @staticmethod
    def _json(body: Any) -> Reply:
        import json
        return Reply(200, BASE + "/x", json.dumps(body), {"content-type": "application/json"})

    # ------------------------------------------------------------ PayTR
    def paytr_pay(self, amount: float):
        self.paid_topups.append(amount)
        self.balance = round(self.balance + amount, 2)
        if self.auto_complete and self.cart and self.balance + 0.001 >= self.total():
            self.place(method="kart")


class FakeTransport:
    def __init__(self, site: FakeSite, via: str = "http"):
        self.site = site
        self.via = via
        self.name = "直连" if via == "http" else "浏览器"
        self.engine = "fake" if via == "http" else "browser"
        self.base_url = BASE

    def request(self, method: str, path: str, data: Optional[Dict[str, Any]] = None) -> Reply:
        return self.site.handle(method, path, data, self.via)

    def export_cookies(self):
        return [{"name": "PHPSESSID", "value": "abc", "domain": ".oyunfor.com", "path": "/"}]

    def close(self):
        pass


class _Page:
    def __init__(self):
        self.url = BASE + "/sepetim"
        self.main_frame = object()

    def evaluate(self, script, *args):
        return "FakeBrowser/1.0"

    def is_closed(self):
        return False


class FakeShop:
    """浏览器那一侧：补差额付款页、PayTR、登录、点「显示」查兑换码"""

    def __init__(self, site: FakeSite, recorder: Any, outcome: str = "success"):
        self.site = site
        self.recorder = recorder
        self.page = _Page()
        self.context = object()
        self.base_url = BASE
        self.nav_timeout = 30
        self.outcome = outcome
        self.card_frame = None
        self.topup_amount: Optional[float] = None
        self.clicked_pay = False
        self.filled_card = False
        self.snaps: List[str] = []
        self.visited: List[str] = []
        self.topup_direct = None
        self.overrides: Dict[str, Any] = {}

    def note(self, text):
        self.recorder.note(text)

    def on_site(self, url):
        return "oyunfor.com" in (url or "")

    def goto(self, path, what="", wait_load=True):
        self.page.url = BASE + path if path.startswith("/") else path
        self.visited.append(path)

    def snap(self, name, html=True):
        self.snaps.append(name)

    def page_summary(self):
        return ""

    def login(self, username, password, interaction=None):
        self.site.logged_in = True
        return True, "登录成功"

    def cart_button_mode(self):
        return "order" if self.site.balance >= self.site.total() else "topup"

    def open_topup(self, amount=None):
        # 和网站脚本一样：应付 - 余额
        site_amount = round(self.site.total() - self.site.balance, 2)
        self.topup_direct = amount is not None
        if amount is not None:
            assert abs(amount - site_amount) < 0.01, (amount, site_amount)
        self.topup_amount = site_amount
        self.page.url = f"{BASE}/profil/odemeyap/{int(self.topup_amount)}/00"
        return self.topup_amount

    def select_payment(self, mode):
        return ("Kredi Kartı" if mode == "card" else "BinancePay"), {"id": "send", "text": "Ödeme Yap"}

    def tick_agreements(self):
        return 0

    def card_form_visible(self):
        return True

    def saved_card_option(self, last4=""):
        return None, None

    def find_pay_button(self, prefer=None):
        return self.page.main_frame, {"id": "pay", "text": "Ödeme Yap"}

    def click(self, found, frame=None, what=""):
        return True

    def settle(self, timeout=8.0, idle_max=3.0):
        pass

    def wait_gateway(self, interaction, ready, timeout, verify_timeout):
        return True

    def fill_card(self, card):
        self.filled_card = True
        return "manual"

    def submit_and_wait(self, frame, button, interaction, verify_timeout):
        self.clicked_pay = True
        if self.outcome == "success":
            self.site.paytr_pay(self.topup_amount or 0)
            return shop_mod.OUT_SUCCESS, "跳转到成功页", "otp"
        if self.outcome == "failed":
            return shop_mod.OUT_FAILED, "支付页提示：kart reddedildi", ""
        return shop_mod.OUT_UNKNOWN, "提交后长时间没有出现结果页", ""

    def collect_codes(self, known, quantity=1):
        # 浏览器里点「显示」后能看到
        for order in self.site.orders:
            fresh = [code for code in order["codes"] if code not in known]
            if fresh:
                return fresh[:quantity], BASE + "/profil/aldiklarim"
        return [], BASE + "/profil/aldiklarim"


def parse_form(body: str) -> Dict[str, str]:
    return {k: v[0] for k, v in parse_qs(body).items()}
