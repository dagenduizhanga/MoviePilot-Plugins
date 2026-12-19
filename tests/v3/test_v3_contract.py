"""MoviePilot V3 插件的静态/离线兼容性门禁。"""

import ast
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "package.v3.json"
PLUGINS = {
    "NodeSeekCheckin": ROOT / "plugins.v3" / "nodeseekcheckin" / "__init__.py",
    "OyunforGiftCard": ROOT / "plugins.v3" / "oyunforgiftcard" / "__init__.py",
}


def _class_node(path: Path, name: str) -> ast.ClassDef:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == name:
            return node
    raise AssertionError(f"missing plugin class {name}")


def _class_attrs(node: ast.ClassDef) -> dict[str, object]:
    attrs = {}
    for statement in node.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and isinstance(statement.value, ast.Constant):
                    attrs[target.id] = statement.value.value
        elif isinstance(statement, ast.AnnAssign):
            if isinstance(statement.target, ast.Name) and isinstance(statement.value, ast.Constant):
                attrs[statement.target.id] = statement.value.value
    return attrs


def test_v3_manifest_matches_plugin_classes():
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert set(manifest) == set(PLUGINS)
    for plugin_id, path in PLUGINS.items():
        assert path.is_file()
        attrs = _class_attrs(_class_node(path, plugin_id))
        assert attrs["plugin_version"] == manifest[plugin_id]["version"]
        assert manifest[plugin_id]["system_version"] == ">=3.0.0"
        assert f"v{manifest[plugin_id]['version']}" in manifest[plugin_id]["history"]
        assert manifest[plugin_id]["icon"] == attrs["plugin_icon"]
        assert (path.parent / manifest[plugin_id]["icon"]).is_file()


def test_v3_entries_use_public_sdk_and_not_v2_internal_imports():
    forbidden = (
        "app.core.",
        "app.plugins",
        "app.log",
        "app.helper.",
        "NotificationType",
    )
    required = (
        "from app.sdk.config import settings",
        "from app.sdk.events import",
        "from app.sdk.logging import logger",
        "from app.sdk.plugin import _PluginBase",
    )
    for path in PLUGINS.values():
        source = path.read_text(encoding="utf-8")
        assert all(token not in source for token in forbidden), path
        assert all(token in source for token in required), path


def test_v3_lifecycle_methods_are_declared():
    required_methods = {"init_plugin", "get_state", "get_command", "get_api", "get_form", "get_page", "get_service", "stop_service"}
    for plugin_id, path in PLUGINS.items():
        node = _class_node(path, plugin_id)
        methods = {
            statement.name
            for statement in node.body
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert required_methods <= methods, (plugin_id, required_methods - methods)


def test_v3_secret_boundaries_and_safety_guards_remain():
    manifest_text = MANIFEST.read_text(encoding="utf-8").lower()
    for secret in ("oyunfor_secret", "session=", "cookie=valid", "password", "cvv"):
        assert secret not in manifest_text

    node_seek = (PLUGINS["NodeSeekCheckin"]).read_text(encoding="utf-8")
    oyunfor = (PLUGINS["OyunforGiftCard"]).read_text(encoding="utf-8")
    assert "add_plugin_once_job" in node_seek
    assert "remove_plugin_once_job" in node_seek
    assert "max_retries" in node_seek and "retry_note" in node_seek
    assert "_dry_run = True" in oyunfor
    assert "_consume_confirmation" in oyunfor
    assert "compare_digest" in oyunfor
    assert "add_plugin_once_job" in oyunfor
    assert "remove_plugin_once_job" in oyunfor


def test_v2_source_files_are_unchanged_by_v3_migration():
    import subprocess

    result = subprocess.run(
        ["git", "diff", "--quiet", "--", "plugins.v2", "package.v2.json"],
        cwd=ROOT,
        check=False,
    )
    assert result.returncode == 0
