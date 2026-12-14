"""
离线测试装配：不需要 MoviePilot、浏览器和网络。
直接加载插件里不依赖 MoviePilot 的模块（shop / api / flow），站点用 fake_site 里的内存模拟。
"""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parents[1] / "plugins.v2" / "oyunforgiftcard"
PACKAGE = "oyunforgiftcard_offline"

if PACKAGE not in sys.modules:
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(PLUGIN)]
    sys.modules[PACKAGE] = package
    for name in ("browser", "shop", "api", "flow"):
        spec = importlib.util.spec_from_file_location(f"{PACKAGE}.{name}", PLUGIN / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[f"{PACKAGE}.{name}"] = module
        spec.loader.exec_module(module)
sys.path.insert(0, str(HERE))

FIXTURES = HERE / "fixtures"


@pytest.fixture()
def fixture_text():
    def read(name: str) -> str:
        return (FIXTURES / name).read_text(encoding="utf-8")
    return read


class FakeClock:
    """假时钟：sleep 只把时间往前拨，不真的等"""

    def __init__(self):
        self.now = 1_000_000.0
        self.slept = 0.0

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float):
        self.now += seconds
        self.slept += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """流程里的等待（找兑换码、等订单完成）用假时钟"""
    fake = FakeClock()
    monkeypatch.setattr(sys.modules[f"{PACKAGE}.flow"], "time", fake)
    monkeypatch.setattr(sys.modules[f"{PACKAGE}.api"], "time", fake)
    return fake
