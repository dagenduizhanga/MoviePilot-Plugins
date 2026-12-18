"""
离线测试：覆盖 vault.py、secure_page.py 以及 __init__.py v2.2.0 辅助逻辑与稳定性优化。
不依赖 MoviePilot 宿主与真实浏览器。
"""
import base64
import importlib.util
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "plugins.v2" / "oyunforgiftcard"
PKG = "oyunforgiftcard_offline"


def _load_submodule(name: str):
    full = f"{PKG}.{name}"
    if full in sys.modules:
        return sys.modules[full]
    if PKG not in sys.modules:
        package = types.ModuleType(PKG)
        package.__path__ = [str(PLUGIN_DIR)]
        sys.modules[PKG] = package
    spec = importlib.util.spec_from_file_location(full, PLUGIN_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full] = module
    spec.loader.exec_module(module)
    return module


vault_mod = _load_submodule("vault")
secure_mod = _load_submodule("secure_page")

Vault = vault_mod.Vault
VaultError = vault_mod.VaultError
ENV_NAME = vault_mod.ENV_NAME

TEST_SECRET = "offline-test-secret-8f4K-2Qp9-Lm3x"


def _make_vault(directory: Path, secret: str = TEST_SECRET, aad: str = "OyunforGiftCard") -> Vault:
    env = {ENV_NAME: secret} if secret is not None else {}
    return Vault(directory, aad=aad, env=env)


# ------------------------------------------------------------------ Vault 测试
def test_vault_roundtrip_aad_purpose_and_tampering(tmp_path):
    v = _make_vault(tmp_path)
    payload = {"username": "user@example.com", "password": "pw-test-value-99"}
    blob = v.encrypt(payload, purpose="secrets")
    assert v.decrypt(blob, purpose="secrets") == payload

    # AAD / purpose 绑定
    with pytest.raises(VaultError):
        v.decrypt(blob, purpose="codes")
    other = _make_vault(tmp_path, aad="OtherPlugin")
    with pytest.raises(VaultError):
        other.decrypt(blob, purpose="secrets")

    # 密文篡改检测
    raw_ct = bytearray(base64.b64decode(blob["ct"]))
    raw_ct[0] ^= 0x01
    tampered = dict(blob, ct=base64.b64encode(bytes(raw_ct)).decode("ascii"))
    with pytest.raises(VaultError):
        v.decrypt(tampered, purpose="secrets")

    # 二进制文件加密与篡改检测
    enc_file = tmp_path / "sample.bin.enc"
    v.write_file(enc_file, b"hello-bytes", purpose="run")
    assert v.read_file(enc_file, purpose="run") == b"hello-bytes"
    bad_bytes = enc_file.read_bytes()[:-1] + bytes([enc_file.read_bytes()[-1] ^ 0xFF])
    with pytest.raises(VaultError):
        v.decrypt_bytes(bad_bytes, purpose="run")


def test_vault_missing_or_weak_secret_refused(tmp_path):
    for secret, expected in ((None, "missing"), ("", "missing"), ("too-short", "weak")):
        v = _make_vault(tmp_path, secret=secret)
        assert v.status == expected
        assert not v.ready
        with pytest.raises(VaultError):
            v.encrypt({"a": 1})


def test_vault_wrong_secret_still_runs_scrypt(tmp_path):
    v = _make_vault(tmp_path)
    blob = v.encrypt({"secret": "val"}, purpose="secrets")
    guesses = [f"wrong-guess-{i:04d}-0000" for i in range(6)]
    t0 = time.perf_counter()
    for g in guesses:
        with pytest.raises(VaultError):
            _make_vault(tmp_path, secret=g).decrypt(blob, purpose="secrets")
    per_guess = (time.perf_counter() - t0) / len(guesses)
    assert per_guess > 0.02


def test_vault_salt_and_subkey_caching(tmp_path, monkeypatch):
    v = _make_vault(tmp_path)
    salt1 = v._salt()
    assert v._cached_salt == salt1

    # 盐值缓存命中：删除磁盘盐值后仍可使用实例缓存的盐（不重复读盘）
    (tmp_path / vault_mod.SALT_FILE).unlink()
    assert v._salt() == salt1

    # HKDF 子密钥缓存命中：第二次调用 _subkey 不应再次触发 HKDF.derive
    v._subkey(salt1, "enc")
    v._subkey(salt1, "fingerprint")

    calls = []
    orig_hkdf = vault_mod.HKDF

    def spy_hkdf(*args, **kwargs):
        calls.append(kwargs.get("info"))
        return orig_hkdf(*args, **kwargs)

    monkeypatch.setattr(vault_mod, "HKDF", spy_hkdf)
    for _ in range(5):
        blob = v.encrypt({"k": "v"}, purpose="secrets")
        assert v.decrypt(blob, purpose="secrets") == {"k": "v"}
        _ = v.fingerprint("X01001QZ1ABCDEFG")
    assert calls == []

    # 不同的 purpose 仍会派生新的子密钥并缓存
    v._subkey(salt1, "extra_purpose")
    assert len(calls) == 1
    v._subkey(salt1, "extra_purpose")
    assert len(calls) == 1


def test_vault_concurrent_salt_init_from_8_threads(tmp_path):
    barrier = threading.Barrier(8)
    results = []

    def worker(idx: int):
        v = _make_vault(tmp_path)
        barrier.wait(timeout=5)
        salt = v._salt()
        fp = v.fingerprint("X01001QZ1ABCDEFG")
        return salt, fp

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    salts = {s for s, _ in results}
    fps = {f for _, f in results}
    assert len(salts) == 1
    assert len(fps) == 1
    disk_salt = (tmp_path / vault_mod.SALT_FILE).read_bytes()
    assert len(disk_salt) == 16
    assert disk_salt == next(iter(salts))


def test_vault_salt_file_exists_race_re_reads_instead_of_overwriting(tmp_path, monkeypatch):
    v = _make_vault(tmp_path)
    existing_salt = b"0123456789abcdef"
    salt_path = tmp_path / vault_mod.SALT_FILE

    # 模拟：exists() 检查时文件还未出现，但 os.open(O_EXCL) 时已被另一进程写入
    orig_exists = Path.exists
    state = {"faked": False}

    def fake_exists(self):
        if self == salt_path and not state["faked"]:
            state["faked"] = True
            salt_path.write_bytes(existing_salt)
            return False
        return orig_exists(self)

    monkeypatch.setattr(Path, "exists", fake_exists)
    got = v._salt()
    assert got == existing_salt
    assert salt_path.read_bytes() == existing_salt
    assert list(tmp_path.glob("*.tmp")) == []


def test_vault_salt_atomic_publish_no_tmp_files_left(tmp_path, monkeypatch):
    v = _make_vault(tmp_path)
    link_calls = []
    orig_link = vault_mod.os.link

    def spy_link(src, dst):
        link_calls.append((src, dst))
        return orig_link(src, dst)

    monkeypatch.setattr(vault_mod.os, "link", spy_link)
    salt = v._salt()
    assert len(salt) == 16
    assert len(link_calls) == 1
    assert (tmp_path / vault_mod.SALT_FILE).read_bytes() == salt
    assert list(tmp_path.glob("*.tmp")) == []

    # 模拟 os.link 遇到 FileExistsError（另一进程刚完成原子发布）：读取已有盐值且不留 .tmp
    v2 = _make_vault(tmp_path)
    salt_path = tmp_path / vault_mod.SALT_FILE
    existing_salt = b"fedcba9876543210"
    salt_path.unlink()

    def race_link(src, dst):
        salt_path.write_bytes(existing_salt)
        raise FileExistsError("already published")

    monkeypatch.setattr(vault_mod.os, "link", race_link)
    got = v2._salt()
    assert got == existing_salt
    assert salt_path.read_bytes() == existing_salt
    assert list(tmp_path.glob("*.tmp")) == []


# ------------------------------------------------------------------ secure_page 测试
def test_secure_validate_luhn_expiry_and_lengths():
    assert secure_mod.luhn_ok("4242424242424242") is True
    assert secure_mod.luhn_ok("4242424242424241") is False

    val, err = secure_mod.validate("card_number", "4242 4242 4242 4242")
    assert err == "" and val == "4242424242424242"
    val, err = secure_mod.validate("card_number", "4242 4242 4242 4241")
    assert val is None and "校验位" in err

    # 过期卡检查（指定 now）
    fixed_now = datetime(2026, 6, 15, tzinfo=timezone.utc)
    assert secure_mod.validate("card_expiry", "05/26", now=fixed_now)[0] is None
    assert secure_mod.validate("card_expiry", "06/26", now=fixed_now) == ("06/26", "")
    assert secure_mod.validate("card_expiry", "12/30", now=fixed_now) == ("12/30", "")

    # 不传 now 时（UTC / Asia-Shanghai 容错，不因时区漂移失败）
    assert secure_mod.validate("card_expiry", "01/20")[0] is None
    assert secure_mod.validate("card_expiry", "12/99") == ("12/99", "")

    # 密码长度限制（<= 256）
    assert secure_mod.validate("password", "")[0] is None
    assert secure_mod.validate("password", "p" * 256) == ("p" * 256, "")
    assert secure_mod.validate("password", "p" * 257)[0] is None

    # Cookie 长度限制（<= 16384）
    ok_cookie = "oyf_session=" + ("a" * 100)
    assert secure_mod.validate("cookie", ok_cookie) == (ok_cookie, "")
    too_long = "oyf_session=" + ("a" * 16385)
    assert secure_mod.validate("cookie", too_long)[0] is None


def test_secure_validate_strips_inbasket_and_rejects_inbasket_only():
    cleaned, err = secure_mod.validate("cookie", "Cookie: oyf_session=ABC; InBasket=999; trk=xyz; inbasket=1")
    assert err == ""
    assert cleaned == "oyf_session=ABC; trk=xyz"
    assert "inbasket" not in cleaned.lower()

    # 只有 InBasket 时拒绝
    val, err = secure_mod.validate("cookie", "InBasket=12345")
    assert val is None and "Cookie" in err

    val2, err2 = secure_mod.validate("cookie", "InBasket=12345; inbasket=abc")
    assert val2 is None and "Cookie" in err2


def test_secure_render_and_mask_value():
    html_form = secure_mod.render_form(
        'tok"<script>',
        {"username": "us***@e***", "card_number": "•••• 4242"},
        [("err", "<img src=x onerror=alert(1)>")],
        http_warning=True,
    )
    assert 'action=""' in html_form
    assert 'action="secure"' not in html_form
    assert "<script>" not in html_form
    assert "<img src=x" not in html_form
    assert "&lt;script&gt;" in html_form
    assert "&lt;img src=x onerror=alert(1)&gt;" in html_form

    res_html = secure_mod.render_result({"card_number": "•••• 4242"}, [("ok", "<b>saved</b>")])
    assert "<b>saved</b>" not in res_html
    assert "&lt;b&gt;saved&lt;/b&gt;" in res_html

    err_html = secure_mod.render_error("<script>bad</script>")
    assert "<script>bad</script>" not in err_html
    assert "&lt;script&gt;bad&lt;/script&gt;" in err_html

    assert secure_mod.mask_value("username", "alice@example.com") == "al***@e***"
    assert secure_mod.mask_value("card_number", "4242 4242 4242 4242") == "•••• 4242"
    assert secure_mod.mask_value("cookie", "a=1; b=2") == "2 项"
    assert secure_mod.mask_value("card_holder", "ALICE") == "A***"
    assert secure_mod.mask_value("password", "secret") == "已保存"


# ------------------------------------------------------------------ __init__.py 辅助与边界测试（带隔离 stub）
@pytest.fixture()
def plugin_cls(monkeypatch):
    """使用隔离的 app.* 替身导入 __init__.py，测试后自动恢复 sys.modules。"""
    app_mod = types.ModuleType("app")
    app_core = types.ModuleType("app.core")
    app_config = types.ModuleType("app.core.config")
    app_config.settings = SimpleNamespace(TZ="Asia/Shanghai", PROXY=None, PORT=3001, CLOAKBROWSER_HUMANIZE=False,
                                         PLAYWRIGHT_BROWSER_TYPE="chromium")
    app_event = types.ModuleType("app.core.event")

    class _EventManager:
        @staticmethod
        def register(_evt):
            return lambda fn: fn

    app_event.eventmanager = _EventManager()
    app_event.Event = SimpleNamespace
    app_log = types.ModuleType("app.log")
    app_log.logger = SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None,
                                     error=lambda *a, **k: None, debug=lambda *a, **k: None)
    app_plugins = types.ModuleType("app.plugins")

    class _PluginBase:
        def __init__(self):
            self._data = {}
            self._cfg = {}

        def get_data_path(self):
            return self._data_path

        def get_data(self, key):
            return self._data.get(key)

        def save_data(self, key, val):
            self._data[key] = val

        def del_data(self, key):
            self._data.pop(key, None)

        def update_config(self, cfg):
            self._cfg = cfg

        def post_message(self, **kwargs):
            pass

    app_plugins._PluginBase = _PluginBase
    app_schemas = types.ModuleType("app.schemas")
    app_schemas.NotificationType = SimpleNamespace(Plugin="Plugin")
    app_types = types.ModuleType("app.schemas.types")
    app_types.EventType = SimpleNamespace(PluginAction="PluginAction", MessageAction="MessageAction",
                                          UserMessage="UserMessage")

    for k, v in {
        "app": app_mod, "app.core": app_core, "app.core.config": app_config,
        "app.core.event": app_event, "app.log": app_log, "app.plugins": app_plugins,
        "app.schemas": app_schemas, "app.schemas.types": app_types,
    }.items():
        monkeypatch.setitem(sys.modules, k, v)

    # 确保先加载兄弟模块
    for sub in ("browser", "shop", "api", "flow", "secure_page", "vault"):
        _load_submodule(sub)
    mod_name = f"{PKG}.__init__"
    if mod_name in sys.modules:
        monkeypatch.delitem(sys.modules, mod_name, raising=False)
    spec = importlib.util.spec_from_file_location(PKG, PLUGIN_DIR / "__init__.py",
                                                  submodule_search_locations=[str(PLUGIN_DIR)])
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = PKG
    monkeypatch.setitem(sys.modules, mod_name, mod)
    spec.loader.exec_module(mod)
    return mod


def _make_plugin(plugin_mod, tmp_path, monkeypatch, secret=TEST_SECRET):
    if secret is not None:
        monkeypatch.setenv(ENV_NAME, secret)
    else:
        monkeypatch.delenv(ENV_NAME, raising=False)
    inst = plugin_mod.OyunforGiftCard()
    inst._data_path = tmp_path
    inst.messages = []
    inst.post_message = lambda **kw: inst.messages.append(kw)
    inst.init_plugin({"enabled": True, "dry_run": True, "amount": "250", "daily_limit": 3})
    if inst._vault.ready:
        inst.store_secrets({"cookie": "oyf_session=VALID"})
    return inst


def test_plugin_code_extraction_and_proxy_redaction(plugin_cls, tmp_path, monkeypatch):
    inst = _make_plugin(plugin_cls, tmp_path, monkeypatch)

    # 代理凭据脱敏
    redacted = inst._redact_proxy_creds("ProxyError: http://alice:s3cr3t@1.2.3.4:8080 failed -> socks5://u:p@host:1080")
    assert "alice" not in redacted and "s3cr3t" not in redacted and "u:p" not in redacted
    assert "http://***@1.2.3.4:8080" in redacted and "socks5://***@host:1080" in redacted

    # 验证码提取
    assert inst._extract_verification_code("123456") == "123456"
    assert inst._extract_verification_code("123") == "123"
    assert inst._extract_verification_code("123 456") == "123456"
    assert inst._extract_verification_code("验证码 123456") == "123456"
    assert inst._extract_verification_code("验证码：123456") == "123456"
    assert inst._extract_verification_code("code 123") == "123"
    assert inst._extract_verification_code("code 123456") == "123456"
    assert inst._extract_verification_code("code: 654321") == "654321"
    assert inst._extract_verification_code("OTP 654321") == "654321"
    assert inst._extract_verification_code("AB1") == "AB1"
    assert inst._extract_verification_code("AB12CD") == "AB12CD"
    assert inst._extract_verification_code("123456789") == "123456789"
    assert inst._extract_verification_code("123456789012") == "123456789012"
    assert inst._extract_verification_code("code 123456789012") == "123456789012"
    assert inst._extract_verification_code("1234567890123") is None
    assert inst._extract_verification_code("你的验证码是 123456 有效期5分钟") == "123456"
    assert inst._extract_verification_code("您的验证码是987654，请5分钟内使用") == "987654"
    assert inst._extract_verification_code("订单1234验证码5678") is None
    assert inst._extract_verification_code("1234 和 5678") is None
    assert inst._extract_verification_code("没有数字") is None
    assert inst._extract_verification_code("ok") is None
    assert inst._extract_verification_code("resend") is None
    assert inst._extract_verification_code("cancel") is None

    job = plugin_cls._Job("purchase", "命令", {})
    job.waiting = "otp"
    inst._job = job
    ok, _ = inst.submit_code("验证码 456789")
    assert ok and job.inbox.get_nowait() == "456789"
    for sample, expected in (("123", "123"), ("code 123456", "123456"), ("OTP 654321", "654321")):
        ok_s, _ = inst.submit_code(sample)
        assert ok_s and job.inbox.get_nowait() == expected
    ok2, _ = inst.submit_code("code 1111 or 2222")
    assert not ok2
    ok3, _ = inst.submit_code("没有数字")
    assert not ok3


def test_plugin_token_cap_rate_limit_and_secret_mismatch_warning(plugin_cls, tmp_path, monkeypatch):
    inst = _make_plugin(plugin_cls, tmp_path, monkeypatch)

    # 令牌上限提高到 15
    issued = [inst._issue_secure_token() for _ in range(20)]
    assert len(inst._secure_tokens) == 15
    assert all(inst._check_secure_token(t, consume=False) for t in issued[-15:])
    assert not inst._check_secure_token(issued[0], consume=False)

    # 限流：30 次/60s，缺少 request.client 时不崩溃
    req_no_client = SimpleNamespace(client=None, url=SimpleNamespace(scheme="https"))
    for _ in range(30):
        resp = inst.api_secure_form(req_no_client, t=issued[-1])
        assert resp.status_code == 200
    resp_429 = inst.api_secure_form(req_no_client, t=issued[-1])
    assert resp_429.status_code == 429

    # 更换 OYUNFOR_SECRET 后 _security_block 显示明确告警而不是误导性的「已保存」
    monkeypatch.setenv(ENV_NAME, "another-different-secret-9999")
    inst._vault = Vault(tmp_path, aad=inst.__class__.__name__)
    block_text = str(inst._security_block())
    assert "warning" in block_text and "无法解密" in block_text
    assert "已保存：" not in block_text


def test_plugin_warmup_closed_handoff_fallback_and_ux(plugin_cls, tmp_path, monkeypatch):
    inst = _make_plugin(plugin_cls, tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(inst, "_start_worker", lambda target, *args, **kw: started.append((target, args)) or True)

    # 模拟预热刚刚超时关闭但尚未完全退出（_lock 持有中，0.15s 后释放）
    warm = plugin_cls._WarmSession(plugin_cls._Job("purchase", "按钮", {}))
    warm.state = "closed"
    inst._warm = warm
    inst._lock.acquire()

    def delayed_release():
        time.sleep(0.15)
        inst._warm = None
        inst._lock.release()
        warm.done.set()

    t = threading.Thread(target=delayed_release, daemon=True)
    t.start()
    ok, msg = inst.start_purchase(amount=250, quantity=1)
    assert ok, msg
    assert len(started) == 1
    inst._job = None
    inst._lock.release()

    # 若 warm.state == "used"，必须立即返回 False
    warm_used = plugin_cls._WarmSession(plugin_cls._Job("purchase", "按钮", {}))
    warm_used.state = "used"
    inst._warm = warm_used
    ok_used, _ = inst.start_purchase(amount=250, quantity=1)
    assert not ok_used
    inst._warm = None

    # send_buy_confirm 包含 1/2/3/5 张
    inst.send_buy_confirm({"channel": "Telegram", "userid": "u1"}, 250, 1)
    btn_texts = [b["text"] for row in inst.messages[-1]["buttons"] for b in row]
    assert any("5 张" in t for t in btn_texts)
    if inst._warm is not None:
        inst._warm = None
    if inst._lock.locked():
        inst._lock.release()

    # notify_verification: login 含重发；app 含「付款验证」标题及「✅ 已在 App 确认」
    job = plugin_cls._Job("purchase", "命令", {"channel": "Telegram", "userid": "u1"})
    inst.notify_verification(job, "login", "detail")
    assert any("重新发送验证码" in b["text"] for row in inst.messages[-1]["buttons"] for b in row)
    inst.notify_verification(job, "app", "detail")
    app_msg = inst.messages[-1]
    assert "付款验证" in app_msg["title"] and "App" in app_msg["text"]
    assert any(b["text"] == "✅ 已在 App 确认" for row in app_msg["buttons"] for b in row)

    # start_check 空闲时包含本地缓存摘要
    inst.save_data("account", {"logged_in": True, "balance": 888.5, "time": "2026-12-18 10:00:00"})
    ok_chk, chk_msg = inst.start_check({"channel": "Telegram", "userid": "u1"})
    assert ok_chk and "888.50 TL" in chk_msg and "今日已下单" in chk_msg
    inst._job = None
    inst._lock.release()

    # get_page 顶部统计栏 + 仅解密最新 30 条 codes_enc
    decrypt_calls = []
    orig_decrypt = inst._vault.decrypt

    def spy_decrypt(blob, purpose="data"):
        if purpose == "codes":
            decrypt_calls.append(1)
        return orig_decrypt(blob, purpose=purpose)

    monkeypatch.setattr(inst._vault, "decrypt", spy_decrypt)
    now_month = inst._now().strftime("%Y-%m")
    enc = inst._vault.encrypt(["X01001QZ1ABCDEFG"], purpose="codes")
    hist = [
        {"date": f"{now_month}-01 00:{i:02d}:00", "code": "success", "status": "购买成功",
         "total": 100.0, "dry_run": False, "codes_enc": enc, "codes_masked": ["X010********DEFG"]}
        for i in range(40)
    ]
    inst.save_data("history", hist)
    page_text = str(inst.get_page())
    assert len(decrypt_calls) == 30
    assert "本月成功：40 笔（4000.00 TL）" in page_text
    assert "最近余额：888.50 TL" in page_text

    # _retry_keepalive 定时器追踪与 stop_service 取消
    inst._retry_keepalive(1, 60, "test")
    assert inst._keepalive_timer is not None
    timer = inst._keepalive_timer
    inst.stop_service()
    assert inst._keepalive_timer is None
    assert timer.finished.is_set()


def test_concurrent_start_purchase_allows_exactly_one(plugin_cls, tmp_path, monkeypatch):
    inst = _make_plugin(plugin_cls, tmp_path, monkeypatch)
    workers_started = []
    worker_release = threading.Event()

    def slow_worker(job, request, handover=None):
        workers_started.append(job.id)
        worker_release.wait(timeout=2.0)

    monkeypatch.setattr(inst, "_purchase_worker", slow_worker)

    # 1) 无预热时：8 个线程同时调用 start_purchase()，必须只有 1 个成功
    barrier1 = threading.Barrier(8)

    def attempt_buy(_):
        barrier1.wait(timeout=5)
        return inst.start_purchase(amount=250, quantity=1)[0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results1 = list(pool.map(attempt_buy, range(8)))

    assert sum(1 for r in results1 if r) == 1
    assert len(workers_started) == 1
    worker_release.set()
    deadline = time.monotonic() + 2.0
    while (inst._job is not None or inst._lock.locked()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert inst._job is None and not inst._lock.locked()

    # 2) 预热正在关闭（state == "closed"，_lock 尚未释放）时：8 个线程同时调用 start_purchase()，必须只有 1 个成功
    workers_started.clear()
    worker_release.clear()
    warm = plugin_cls._WarmSession(plugin_cls._Job("purchase", "按钮", {}))
    warm.state = "closed"
    inst._warm = warm
    inst._lock.acquire()

    def close_warm_soon():
        time.sleep(0.05)
        inst._warm = None
        inst._lock.release()
        warm.done.set()

    threading.Thread(target=close_warm_soon, daemon=True).start()
    barrier2 = threading.Barrier(8)

    def attempt_after_warm(_):
        barrier2.wait(timeout=5)
        return inst.start_purchase(amount=250, quantity=1)[0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results2 = list(pool.map(attempt_after_warm, range(8)))

    assert sum(1 for r in results2 if r) == 1
    assert len(workers_started) == 1
    worker_release.set()
    deadline = time.monotonic() + 2.0
    while (inst._job is not None or inst._lock.locked()) and time.monotonic() < deadline:
        time.sleep(0.01)


def test_closed_warmup_fast_completion_race_single_winner(plugin_cls, tmp_path, monkeypatch):
    """复现快速完成竞态：8 个并发请求命中已关闭的 _WarmSession，胜出者在 <1ms 内释放 _lock，另一等待者延迟 150ms，只能有 1 个成功"""
    inst = _make_plugin(plugin_cls, tmp_path, monkeypatch)
    workers_started = []

    def fast_worker(job, request, handover=None):
        workers_started.append(job.id)

    monkeypatch.setattr(inst, "_purchase_worker", fast_worker)

    warm = plugin_cls._WarmSession(plugin_cls._Job("purchase", "按钮", {}))
    warm.state = "closed"
    inst._warm = warm
    inst._lock.acquire()

    orig_wait = warm.done.wait
    wait_calls = []
    wait_lock = threading.Lock()

    def delayed_wait(timeout=None):
        with wait_lock:
            idx = len(wait_calls)
            wait_calls.append(idx)
        res = orig_wait(timeout=timeout)
        if idx >= 1:
            time.sleep(0.15)
        return res

    monkeypatch.setattr(warm.done, "wait", delayed_wait)

    def close_warm_soon():
        time.sleep(0.08)
        inst._warm = None
        inst._lock.release()
        warm.done.set()

    threading.Thread(target=close_warm_soon, daemon=True).start()
    barrier = threading.Barrier(8)

    def attempt_buy(idx):
        barrier.wait(timeout=5)
        # 错开 2ms 让多个线程依次进入 warm.lock 竞争闭环，模拟并发到达而非同一纳秒被 try-lock 挡掉
        time.sleep(idx * 0.002)
        return inst.start_purchase(amount=250, quantity=1)[0]

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt_buy, range(8)))

    assert sum(1 for r in results if r) == 1
    assert len(workers_started) == 1
    assert len(wait_calls) == 1
    deadline = time.monotonic() + 2.0
    while (inst._job is not None or inst._lock.locked()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert inst._job is None and not inst._lock.locked()
