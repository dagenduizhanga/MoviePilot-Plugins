"""针对 V3 安全、确认和生命周期边界的离线回归测试。"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OYUNFOR = ROOT / "plugins.v3" / "oyunforgiftcard" / "__init__.py"
NODESEEK = ROOT / "plugins.v3" / "nodeseekcheckin" / "__init__.py"
SECURE_PAGE = ROOT / "plugins.v3" / "oyunforgiftcard" / "secure_page.py"


def _source(path):
    return path.read_text(encoding="utf-8")


def _class_method(path, class_name, method_name):
    tree = ast.parse(_source(path), filename=str(path))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name)
    return next(node for node in cls.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == method_name)


def _function(path, name):
    tree = ast.parse(_source(path), filename=str(path))
    return next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)


def test_secure_api_requires_auth_and_rejects_public_http():
    source = _source(OYUNFOR)
    api = _class_method(OYUNFOR, "OyunforGiftCard", "get_api")
    secure_entries = []
    for node in ast.walk(api):
        if isinstance(node, ast.Dict):
            pairs = {key.value: value for key, value in zip(node.keys, node.values)
                     if isinstance(key, ast.Constant)}
            if isinstance(pairs.get("path"), ast.Constant) and getattr(pairs["path"], "value", None) == "/secure":
                secure_entries.append(node)
    assert len(secure_entries) == 2
    assert all(any(isinstance(v, ast.Constant) and v.value is False for v in entry.values)
               for entry in secure_entries)
    assert "_secure_transport(request, submission=True)" in source
    assert "公网 HTTP 已拒绝" in source
    assert "禁止在 HTTP 上提交" in source
    page = _source(SECURE_PAGE)
    assert "提交会被拒绝" in page
    methods = [_class_method(OYUNFOR, "OyunforGiftCard", name)
               for name in ("_client_ip", "_trusted_client", "_secure_transport")]
    for method in methods:
        method.decorator_list = []
    namespace = {"ipaddress": __import__("ipaddress"), "Optional": object, "Tuple": tuple}
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(OYUNFOR), "exec"), namespace)

    class Probe:
        _client_ip = staticmethod(namespace["_client_ip"])
        _trusted_client = classmethod(namespace["_trusted_client"])
        _secure_transport = classmethod(namespace["_secure_transport"])

    class Request:
        def __init__(self, scheme, host, forwarded=""):
            self.url = type("URL", (), {"scheme": scheme})()
            self.client = type("Client", (), {"host": host})()
            self.headers = {"x-forwarded-proto": forwarded}

    assert Probe._secure_transport(Request("http", "8.8.8.8")) == (False, False)
    assert Probe._secure_transport(Request("http", "192.168.1.20")) == (True, False)
    assert Probe._secure_transport(Request("http", "192.168.1.20"), submission=True) == (False, False)
    assert Probe._secure_transport(Request("http", "192.168.1.20", "https")) == (True, True)
    assert Probe._secure_transport(Request("https", "8.8.8.8")) == (True, True)


def test_actor_requires_exact_channel_source_userid_tuple():
    node = _class_method(OYUNFOR, "OyunforGiftCard", "_actor")
    node.decorator_list = []
    namespace = {}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(OYUNFOR), "exec"), namespace)
    actor = namespace["_actor"]
    assert actor({"channel": "telegram", "source": "chat-1", "userid": "u1"}) == (
        "telegram", "chat-1", "u1"
    )
    assert actor({"channel": "telegram", "source": "chat-2", "userid": "u1"}) != actor(
        {"channel": "telegram", "source": "chat-1", "userid": "u1"}
    )
    assert actor({"channel": "telegram", "userid": "u1"}) is None
    assert actor({"channel": None, "source": None, "userid": None}) is None
    source = _source(OYUNFOR)
    assert "self._actor(incoming) is None or self._actor(reply) is None" in source


def test_real_commands_and_automatic_runs_have_confirmation_or_dry_run_guard():
    source = _source(OYUNFOR)
    command = _class_method(OYUNFOR, "OyunforGiftCard", "handle_command")
    calls = [node for node in ast.walk(command) if isinstance(node, ast.Call)]
    names = [node.func.attr for node in calls if isinstance(node.func, ast.Attribute)]
    assert "send_buy_confirm" in names
    assert "start_purchase" in names
    assert "if amount is not None and not url" in source
    assert "if url and not self._dry_run" in source
    assert "start_purchase(trigger=\"立即演练\", force_dry=True)" in source
    assert "start_purchase(trigger=\"定时演练\", force_dry=True)" in source
    assert "真实模式不会由定时任务自动下单" in source


def test_proxy_credentials_are_redacted_before_result_history_or_notification():
    node = _function(NODESEEK, "redact_proxy_credentials")
    namespace = {"re": re}
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(NODESEEK), "exec"), namespace)
    redact = namespace["redact_proxy_credentials"]
    text = redact("http://alice:s3cr3t@proxy.local:8080; https://u:p@x; socks5://bob:pw@host:1080")
    assert "s3cr3t" not in text and "bob:pw" not in text
    assert text.count("***@") == 3
    source = _source(NODESEEK)
    assert "result.message = redact_proxy_credentials(result.message)" in source
    assert "result.trace = [redact_proxy_credentials(item)" in source
    assert "Cookie：{', '.join(sorted(cookies.keys()))" in source
    assert "Cookie：{', '.join(sorted(cookies.values()))" not in source


def test_stop_service_cancels_and_joins_browser_and_oyunfor_workers():
    node_seek = _source(NODESEEK)
    oyunfor = _source(OYUNFOR)
    assert "cancel.set()" in node_seek
    assert "self.__wait_challenge(page, self._browser_timeout, cancel)" in node_seek
    assert "thread.join(timeout=3.0)" in node_seek
    assert "self._browser_closer" in node_seek
    assert "job.cancel.set()" in oyunfor
    assert "job.inbox.put_nowait(\"cancel\")" in oyunfor
    assert "worker.join(timeout=3.0)" in oyunfor
    assert "warm.inbox.put_nowait(None)" in oyunfor


def test_dry_command_is_carried_into_confirmation_and_forced_purchase():
    source = _source(OYUNFOR)
    command = _class_method(OYUNFOR, "OyunforGiftCard", "handle_command")
    calls = [node for node in ast.walk(command) if isinstance(node, ast.Call)]
    confirm_calls = [node for node in calls if isinstance(node.func, ast.Attribute)
                     and node.func.attr == "send_buy_confirm"]
    assert any(any(keyword.arg == "force_dry" for keyword in call.keywords)
               for call in confirm_calls)
    assert "force_dry=action == \"dry\"" in source
    assert "self._issue_confirmation(reply, amount, quantity, force_dry=force_dry)" in source
    assert "(action == \"buy\" and (self._dry_run or item[6]))" in source


def test_browser_sdk_receives_in_memory_storage_state():
    source = _source(ROOT / "plugins.v3" / "oyunforgiftcard" / "browser.py")
    tree = ast.parse(source)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "sdk_launch_browser_context"]
    assert calls
    assert any(any(keyword.arg == "storage_state"
                   and isinstance(keyword.value, ast.Name)
                   and keyword.value.id == "context_kwargs" for keyword in call.keywords)
               for call in calls)


def test_nodeseek_waits_are_cancelable_and_init_stops_previous_generation():
    source = _source(NODESEEK)
    assert "_stop_event.wait(seconds)" in source
    assert "self._stop_event.wait(delay)" in source
    assert "self._stop_event.set()" in source
    assert "self.stop_service()\n        self._stop_event = threading.Event()" in source
    assert "return None\n        if self._lock.acquire" not in source


def test_oyunfor_reload_stops_old_worker_before_new_configuration():
    source = _source(OYUNFOR)
    assert "def init_plugin(self, config: dict = None):\n        self.stop_service()" in source
    assert "if self._warm is args[0]:" in source
    assert "if self._job is args[0].job:" in source
