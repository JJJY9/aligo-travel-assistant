"""
打包清单测试（不实际构建，秒级）

确保 MANIFEST.in 不会把运行时数据（本地 Milvus 知识库 / 模型 / 记忆）打进 sdist，
同时收全脚本式测试依赖的非 .py 夹具。
"""
import ast
import os
import re
import sys

import pytest

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 没有 tomllib
    tomllib = None  # type: ignore[assignment]

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)


def test_manifest_prunes_runtime_data():
    text = open(os.path.join(project_root, "MANIFEST.in"), encoding="utf-8").read()
    assert "prune .claude/skills/ask-question/data/rag_knowledge" in text, (
        "本地知识库（含业务文档内容）绝不能进入 sdist"
    )
    assert "prune data/models" in text
    assert "prune data/memory" in text
    assert "prune exports" in text
    print("✓ MANIFEST.in 排除知识库 / 模型 / 记忆 / 导出")


def test_manifest_includes_js_harness():
    text = open(os.path.join(project_root, "MANIFEST.in"), encoding="utf-8").read()
    # tests/test_app_js_behaviors.py 用 node 执行该夹具：sdist 漏打包会让
    # 解包后跑 pytest 在装有 node 的机器上确定性失败（无 node 时才 skip）
    assert re.search(
        r"(?m)^\s*(?:recursive-include\s+tests\b[^\n]*\*\.js|include\s+tests/app_js_harness\.js)\s*$",
        text,
    ), "MANIFEST.in 必须收录 tests/app_js_harness.js"
    print("✓ MANIFEST.in 收录 node 测试夹具")


def test_manifest_includes_files_read_by_deploy_tests():
    """tests/test_deploy_configs.py 从仓库根读取的部署文件必须进 sdist。"""
    text = open(os.path.join(project_root, "MANIFEST.in"), encoding="utf-8").read()
    assert re.search(r"(?m)^include docker-compose\.yml$", text), text
    assert re.search(r"(?m)^recursive-include \.github/workflows \*\.yml$", text), text
    assert re.search(r"(?m)^include requirements-ci\.txt$", text), text
    assert re.search(r"(?m)^include \.env\.example$", text), text
    print("✓ MANIFEST 收录部署 / CI 配置（sdist 解包后可跑部署回归）")


def test_package_data_static_glob_is_recursive():
    """webapp 静态资源必须用递归 glob：setuptools 的 "*" 不跨子目录。"""
    if tomllib is None:
        pytest.skip("Python 3.10 无 tomllib；打包清单在 Python 3.12 CI 校验")
    with open(os.path.join(project_root, "pyproject.toml"), "rb") as handle:
        data = tomllib.load(handle)
    globs = data["tool"]["setuptools"]["package-data"]["webapp"]
    assert any("**" in pattern for pattern in globs), globs
    print("✓ package-data 静态资源 glob 递归子目录")


def test_release_workflow_validates_all_version_sources():
    """发布门禁必须同时校验 pyproject / APP_VERSION / index.html ?v=。"""
    text = open(
        os.path.join(project_root, ".github", "workflows", "release.yml"),
        encoding="utf-8",
    ).read()
    assert "from utils.version import APP_VERSION" in text, text
    assert r"\?v=" in text, "release.yml 未校验 index.html 的 ?v= 版本"
    assert 'if tag.lstrip("v") != version:' in text, text
    print("✓ Release 门禁校验三处版本源")


def test_cli_path_anchor_is_source_checkout_only():
    """cli.py 的 sys.path 锚点只能在源码 checkout 生效（wheel 安装不重排 site-packages）。"""
    source = open(os.path.join(project_root, "cli.py"), encoding="utf-8").read()
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            func = node.value.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "insert"
                and isinstance(func.value, ast.Attribute)
                and func.value.attr == "path"
            ):
                raise AssertionError("cli.py 存在顶层无条件 sys.path.insert")
    guarded = False
    for node in tree.body:
        if isinstance(node, ast.If):
            test_src = ast.get_source_segment(source, node.test) or ""
            if "pyproject.toml" not in test_src:
                continue
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "insert"
                ):
                    guarded = True
    assert guarded, (
        "cli.py 的 sys.path 锚点必须仅在含 pyproject.toml 的源码 checkout 生效"
    )
    print("✓ cli.py 路径锚点仅源码 checkout 生效")


def test_main_version_is_dev_while_unreleased():
    """CHANGELOG 的 [Unreleased] 非空时，main 版本必须带 .devN 开发后缀。"""
    sys.path.insert(0, project_root)
    from utils.version import APP_VERSION

    changelog = open(os.path.join(project_root, "CHANGELOG.md"), encoding="utf-8").read()
    match = re.search(r"## \[Unreleased\](.*?)(?=\n## |\Z)", changelog, re.S)
    assert match, "CHANGELOG.md 缺少 [Unreleased] 段"
    if re.search(r"(?m)^\s*[-*] ", match.group(1)):
        assert re.search(r"\.dev\d+", APP_VERSION), (
            f"Unreleased 非空时 main 版本应带 .devN 开发后缀，当前为 {APP_VERSION}"
        )
    print("✓ main 版本与 CHANGELOG [Unreleased] 状态一致")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_manifest_prunes_runtime_data()
    test_manifest_includes_js_harness()
    test_manifest_includes_files_read_by_deploy_tests()
    test_release_workflow_validates_all_version_sources()
    test_cli_path_anchor_is_source_checkout_only()
    test_main_version_is_dev_while_unreleased()
    try:
        test_package_data_static_glob_is_recursive()
    except pytest.skip.Exception as exc:
        print(f"直跑跳过 test_package_data_static_glob_is_recursive（{exc}）")
    print("\n全部通过")
