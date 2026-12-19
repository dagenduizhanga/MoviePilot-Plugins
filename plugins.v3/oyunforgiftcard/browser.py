"""
浏览器启动：优先 MoviePilot 自带的 CloakBrowser（反检测 Chromium），其次 Playwright。
"""
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

# V3 SDK 的浏览器门面负责宿主资源排队；不可用时再回退到本地兼容启动器。
try:
    from app.sdk.browser import launch_browser_context as sdk_launch_browser_context
except Exception:  # noqa
    sdk_launch_browser_context = None

# 测试或自定义部署时可指定 Chromium 可执行文件
EXECUTABLE_ENV = "OYUNFOR_BROWSER_EXECUTABLE"


# Playwright 截图前默认会等页面的网页字体全部下载完：网络慢时字体迟迟下不完，截图就一直等到超时（每次白等十几秒）。
# 这个环境变量让它不等字体直接截（要在浏览器驱动启动前设置；对截图内容没有别的影响）
NO_FONT_WAIT_ENV = "PW_TEST_SCREENSHOT_NO_FONTS_READY"
os.environ.setdefault(NO_FONT_WAIT_ENV, "1")

# 游戏点卡页里带 defer 的死链 / 国内连不上的第三方脚本与统计（会卡住 DOMContentLoaded 整整 60 秒直到超时）。
# 绝不拦截 oyunfor.com 主站脚本、Cloudflare 质询、PayTR、币安、银行 3DS 或验证码域名。
BLOCKED_REQUEST_RE = re.compile(
    r"^https?://(?:[^/?#]*\.)?(?:"
    r"polyfill\.io|translate\.google\.com|translate\.googleapis\.com|translate-pa\.googleapis\.com|"
    r"googletagmanager\.com|google-analytics\.com|analytics\.google\.com|doubleclick\.net|"
    r"googlesyndication\.com|googleadservices\.com|connect\.facebook\.net|criteo\.com|criteo\.net|"
    r"amazon-adsystem\.com|hotjar\.com|clarity\.ms|mc\.yandex\.ru|onesignal\.com|tawk\.to|jivosite\.com|crisp\.chat"
    r")(?:[:/?#]|$)|/magic-snowflakes/|/3rd/criteo/|facebook\.com/tr(?:[/?#]|$)",
    re.I,
)


_URL_CREDENTIALS_RE = re.compile(r"(://)[^/\s?#\"'<>@]+@")


def redact_credentials(text: str) -> str:
    """去掉 URL 或错误文本里的 ://user:pass@ 凭据，防止代理密码等写入日志或诊断文件"""
    if not text:
        return ""
    return _URL_CREDENTIALS_RE.sub(r"\1***@", str(text))


def should_block_request(url: str) -> bool:
    """判断这个请求是不是会卡死页面加载的无用第三方脚本 / 统计"""
    return bool(url and BLOCKED_REQUEST_RE.search(url))


def _abort_route(route: Any):
    try:
        route.abort()
    except Exception:  # noqa
        pass


def install_request_filter(context: Any) -> bool:
    """只拦截匹配 BLOCKED_REQUEST_RE 的死链 / 统计，其余请求原生放行（零额外开销，不影响支付与过盾）"""
    route_fn = getattr(context, "route", None)
    if not callable(route_fn):
        return False
    try:
        route_fn(BLOCKED_REQUEST_RE, _abort_route)
        return True
    except Exception:  # noqa
        return False


def playwright_proxy(address: Optional[str]) -> Optional[Dict[str, str]]:
    """把 http://user:pass@host:port 转换为 Playwright 的代理配置"""
    if not address:
        return None
    parsed = urlparse(address if "://" in address else f"http://{address}")
    if not parsed.hostname:
        return None
    server = f"{parsed.scheme}://{parsed.hostname}" + (f":{parsed.port}" if parsed.port else "")
    proxy = {"server": server}
    if parsed.username:
        proxy["username"] = parsed.username
    if parsed.password:
        proxy["password"] = parsed.password
    return proxy


def launch_browser(headless: bool = False, proxy: Optional[Dict[str, str]] = None,
                   storage_state: Optional[Any] = None, locale: str = "tr-TR",
                   humanize: bool = False, log: Callable[[str], None] = print,
                   browser_type: str = "chromium") -> Tuple[Any, Callable[[], None], str]:
    """
    启动浏览器上下文
    :return: (context, 关闭函数, 引擎说明)
    """
    os.environ.setdefault(NO_FONT_WAIT_ENV, "1")
    context_kwargs: Dict[str, Any] = {"viewport": {"width": 1366, "height": 900}}
    if isinstance(storage_state, dict):
        # 解密后的登录状态直接以内存对象传入，不落明文文件
        context_kwargs["storage_state"] = storage_state
    elif storage_state and Path(storage_state).exists():
        context_kwargs["storage_state"] = str(storage_state)
    if locale:
        context_kwargs["locale"] = locale
    modes = [bool(headless)]
    if not headless:
        modes.append(True)  # 没有显示设备时退回无头
    errors: List[str] = []
    for mode in modes:
        label = "无头" if mode else "有头"
        if sdk_launch_browser_context:
            try:
                context = sdk_launch_browser_context(
                    headless=mode,
                    proxy=proxy,
                    locale=locale,
                    storage_state=context_kwargs,
                )
                install_request_filter(context)
                return context, context.close, f"MoviePilot-V3/{label}"
            except Exception as err:
                errors.append(f"MoviePilot-V3/{label}: {redact_credentials(str(err))[:160]}")
        # 1. CloakBrowser
        try:
            from cloakbrowser import launch_context
        except Exception:  # noqa
            launch_context = None
        if launch_context:
            for extra in ({"humanize": humanize} if humanize else {}, {}):
                try:
                    context = launch_context(headless=mode, proxy=proxy, **extra, **context_kwargs)
                    install_request_filter(context)
                    return context, context.close, f"CloakBrowser/{label}"
                except TypeError:
                    continue
                except Exception as err:
                    errors.append(f"CloakBrowser/{label}: {redact_credentials(str(err))[:160]}")
                    break
        # 2. Playwright
        try:
            from playwright.sync_api import sync_playwright
        except Exception as err:
            errors.append(f"Playwright 不可用: {redact_credentials(str(err))[:160]}")
            continue
        playwright = None
        try:
            playwright = sync_playwright().start()
            launcher = getattr(playwright, browser_type or "chromium", playwright.chromium)
            kwargs: Dict[str, Any] = {"headless": mode}
            if proxy:
                kwargs["proxy"] = proxy
            if launcher is playwright.chromium:
                kwargs["args"] = ["--disable-blink-features=AutomationControlled", "--no-sandbox",
                                  "--disable-dev-shm-usage", "--window-size=1366,900"]
            executable = os.environ.get(EXECUTABLE_ENV)
            if executable:
                kwargs["executable_path"] = executable
            browser = launcher.launch(**kwargs)
            context = browser.new_context(**context_kwargs)
            install_request_filter(context)

            def closer(_context=context, _browser=browser, _playwright=playwright):
                for action in (_context.close, _browser.close, _playwright.stop):
                    try:
                        action()
                    except Exception:  # noqa
                        pass

            return context, closer, f"Playwright-{browser_type}/{label}"
        except Exception as err:
            errors.append(f"Playwright/{label}: {redact_credentials(str(err))[:160]}")
            if playwright:
                try:
                    playwright.stop()
                except Exception:  # noqa
                    pass
    raise RuntimeError("无法启动浏览器 - " + "；".join(errors))


def add_cookies(context: Any, cookies: Dict[str, str], base_url: str, log: Callable[[str], None] = print) -> int:
    """
    把 Cookie 写入浏览器上下文：
    Cloudflare Cookie（cf_clearance / __cf_bm 等）写主域（.oyunfor.com）；
    其余网站自己的 Cookie（PHPSESSID / InBasket / 登录态）写完整主机域（www.oyunfor.com，不带前导点），
    否则服务器发 host-only 的 Set-Cookie（如删购物车时的 InBasket=deleted）删不掉主域上的旧值。
    """
    host = urlparse(base_url).hostname or ""
    parts = host.split(".")
    root = "." + ".".join(parts[-2:]) if len(parts) >= 2 and not host.replace(".", "").isdigit() else host
    secure = base_url.startswith("https://")
    items = []
    for name, value in cookies.items():
        if not name or value is None:
            continue
        if name.startswith("__Host-"):
            items.append({"name": name, "value": value, "url": base_url.rstrip("/") + "/"})
        else:
            low = name.lower()
            dom = root if (low in ("cf_clearance", "__cf_bm", "_cfuvid") or low.startswith(("cf_", "__cf"))) else host
            items.append({"name": name, "value": value, "domain": dom, "path": "/", "secure": secure})
    added = 0
    try:
        context.add_cookies(items)
        added = len(items)
    except Exception as err:
        log(f"批量写入 Cookie 失败，改为逐个写入 - {redact_credentials(str(err))[:160]}")
        for item in items:
            try:
                context.add_cookies([item])
                added += 1
            except Exception:  # noqa
                log(f"Cookie {item['name']} 写入失败，已跳过")
    return added


def clear_browser_cookie(context: Any, name: str, base_url: str = "") -> bool:
    """从浏览器上下文里删除指定名字的 Cookie（所有域；兼容 Playwright 1.43 之前的版本，绝不清空其他 Cookie）"""
    target = (name or "").lower()
    if not target or context is None:
        return False
    names: List[str] = []
    try:
        names = sorted({str(c["name"]) for c in (context.cookies() or []) if str(c.get("name") or "").lower() == target})
    except Exception:  # noqa
        names = [name]
    if not names:
        return False
    cleared = False
    for cname in names:
        try:
            # Playwright >= 1.43 支持按 name 过滤；老版本报 TypeError，绝不调无参 clear_cookies()
            context.clear_cookies(name=cname)
            cleared = True
            continue
        except TypeError:
            pass
        except Exception:  # noqa
            continue
        host = urlparse(base_url).hostname or ""
        parts = host.split(".")
        domains = {host}
        if len(parts) >= 2 and not host.replace(".", "").isdigit():
            domains.add("." + ".".join(parts[-2:]))
        for dom in domains - {""}:
            try:
                context.add_cookies([{"name": cname, "value": "", "domain": dom, "path": "/", "expires": 1}])
                cleared = True
            except Exception:  # noqa
                pass
    return cleared
