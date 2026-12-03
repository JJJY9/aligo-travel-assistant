"""
`python cli.py kb-list / kb-delete` 测试（无需 API Key、不访问网络）

运行：python tests/test_cli_kb_manage.py
"""
import contextlib
import io
import json
import os
import sys

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import cli
from utils import knowledge_admin, knowledge_stats


def _status(available=True, reason=None):
    data = {"available": available, "collection": "business_travel_knowledge"}
    if reason:
        data["reason"] = reason
    return data


def _capture(func, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = func(*args, **kwargs)
    return code, buf.getvalue()


def test_list_unavailable(monkeypatch):
    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "知识库未初始化")
    )
    code, out = _capture(cli.run_knowledge_list_standalone)
    assert code == 1 and "不可用" in out
    print("✓ kb-list 知识库不可用时返回 1")


def test_list_prints_items(monkeypatch):
    calls = {}

    def fake_list(limit, offset, query):
        calls.update(limit=limit, offset=offset, query=query)
        return {
            "total": 3,
            "items": [
                {"id": 7, "content": "住宿标准：一线城市 500 元/晚", "metadata": {"category": "住宿"}},
                {"id": 6, "content": "交通标准", "metadata": {}},
                {
                    "id": 5,
                    "content": "第二段",
                    "metadata": {"category": "住宿", "part": "2", "parts": "3"},
                },
            ],
        }

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(knowledge_admin, "list_documents", fake_list)
    code, out = _capture(cli.run_knowledge_list_standalone, "住宿")
    assert code == 0
    assert calls == {"limit": 50, "offset": 0, "query": "住宿"}
    assert "共 3 条（关键词：住宿）" in out
    assert "#7 · 住宿" in out
    assert "住宿标准" in out
    assert "#5 · 住宿 · 分片 2/3" in out, "多分片记录应显示分片序号"
    print("✓ kb-list 输出总数、分类、分片序号与预览")


def test_list_folds_newlines_in_metadata(monkeypatch):
    """元数据 category 含换行 / 控制符时按单行展示，不能伪造列表行。"""

    def fake_list(limit, offset, query):
        return {
            "total": 1,
            "items": [
                {
                    "id": 9,
                    "content": "正文",
                    "metadata": {
                        "category": "住宿\n  #999 · 伪分类\x1b]0;t\x07"
                    },
                }
            ],
        }

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(knowledge_admin, "list_documents", fake_list)
    code, out = _capture(cli.run_knowledge_list_standalone, "")
    assert code == 0
    assert "\x1b" not in out and "伪分类" in out
    assert not any(
        line.strip().startswith("#999") for line in out.splitlines()
    ), "换行不能拆出伪造的条目行"
    print("✓ kb-list 元数据换行折叠为单行")


def test_list_tolerates_non_finite_parts(monkeypatch):
    """损坏行 metadata parts=Infinity 不能让 kb-list 崩（OverflowError 兜底）。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "list_documents",
        lambda limit, offset, query: {
            "total": 3,
            "items": [
                {"id": 9, "content": "损坏行", "metadata": {"parts": float("inf")}},
                {"id": 8, "content": "负无穷", "metadata": {"parts": float("-inf")}},
                {"id": 7, "content": "字符串", "metadata": {"parts": "inf"}},
            ],
        },
    )
    code, out = _capture(cli.run_knowledge_list_standalone)
    assert code == 0, out
    assert "#9" in out and "#8" in out and "#7" in out, out
    print("✓ kb-list 对损坏的 parts（Infinity）不崩溃")


def test_add_update_precheck_file_size_before_read(monkeypatch):
    """超大文件在读取前按体积拒绝，不整份读入内存（与 kb-import 同口径）。"""
    import pathlib
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        doc = pathlib.Path(tmp) / "big.txt"
        doc.write_text("x", encoding="utf-8")
        monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
        monkeypatch.setattr(cli, "_KB_FILE_MAX_BYTES", 0)

        def _boom(self, *args, **kwargs):
            raise AssertionError("超大文件不应被整份读取")

        monkeypatch.setattr(pathlib.Path, "read_text", _boom)
        code, out = _capture(cli.run_knowledge_add_standalone, str(doc))
        assert code == 1 and "文件过大" in out, out
        code, out = _capture(
            cli.run_knowledge_update_standalone, 7, str(doc)
        )
        assert code == 1 and "文件过大" in out, out
    print("✓ kb-add / kb-update 读取前按体积拒绝超大文件")


def test_list_json_output(monkeypatch):
    import json as _json

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "list_documents",
        lambda limit, offset, query: {
            "total": 2,
            "items": [
                {"id": 7, "content": "住宿标准", "metadata": {"category": "住宿"}},
                {"id": 6, "content": "交通标准", "metadata": {}},
            ],
        },
    )
    code, out = _capture(cli.run_knowledge_list_standalone, "住宿", as_json=True)
    data = _json.loads(out)
    assert code == 0 and data["query"] == "住宿"
    assert data["total"] == 2 and data["count"] == 2
    assert data["items"][0]["id"] == 7

    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "知识库未初始化")
    )
    code, out = _capture(cli.run_knowledge_list_standalone, as_json=True)
    data = _json.loads(out)
    assert code == 1 and data["ok"] is False and "不可用" in data["error"]

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())

    def boom(**kwargs):
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "list_documents", boom)
    code, out = _capture(cli.run_knowledge_list_standalone, as_json=True)
    data = _json.loads(out)
    assert code == 1 and "读取失败" in data["error"]
    print("✓ kb-list --json 正常 / 不可用 / 读取失败")


def test_list_dispatch_json(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli,
        "run_knowledge_list_standalone",
        lambda query="", as_json=False: calls.append((query, as_json)) or 0,
    )
    for argv, expected in (
        (["cli.py", "kb-list"], ("", False)),
        (["cli.py", "kb-list", "住宿"], ("住宿", False)),
        (["cli.py", "kb-list", "--json", "住宿"], ("住宿", True)),
        (["cli.py", "kb-list", "住宿", "--JSON"], ("住宿", True)),
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0, argv
        assert calls[-1] == expected, argv
    print("✓ kb-list dispatch --json")


def test_list_error(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())

    def boom(**kwargs):
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "list_documents", boom)
    code, out = _capture(cli.run_knowledge_list_standalone)
    assert code == 1 and "读取失败" in out
    print("✓ kb-list 读取失败返回 1")


def test_categories_unavailable(monkeypatch):
    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "知识库未初始化")
    )
    code, out = _capture(cli.run_knowledge_categories_standalone)
    assert code == 1 and "不可用" in out
    code, out = _capture(cli.run_knowledge_categories_standalone, as_json=True)
    data = json.loads(out)
    assert code == 1 and data["ok"] is False
    print("✓ kb-categories 知识库不可用时返回 1（文本 / JSON）")


def test_categories_prints(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "list_categories",
        lambda: [{"category": "住宿", "count": 3}, {"category": "交通", "count": 1}],
    )
    code, out = _capture(cli.run_knowledge_categories_standalone)
    assert code == 0
    assert "知识分类：2 个分类，共 4 片" in out
    assert "· 住宿  3 片" in out and "· 交通  1 片" in out
    print("✓ kb-categories 输出分类分布")


def test_categories_json_and_empty(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "list_categories",
        lambda: [{"category": "住宿", "count": 2}],
    )
    code, out = _capture(cli.run_knowledge_categories_standalone, as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["categories"] == [{"category": "住宿", "count": 2}]
    assert data["total"] == 2

    monkeypatch.setattr(knowledge_admin, "list_categories", lambda: [])
    code, out = _capture(cli.run_knowledge_categories_standalone)
    assert code == 0 and "暂无分类信息" in out

    assert cli._parse_json_flag(["--JSON"], "x") is True, "大小写不敏感"
    assert cli._parse_json_flag(["--json", "--json"], "x") is True, "可重复"
    assert cli._parse_json_flag(["--json", "x"], "x") is None
    print("✓ kb-categories JSON 输出与空分类 / --json 大小写与重复")


def test_categories_error(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())

    def boom():
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "list_categories", boom)
    code, out = _capture(cli.run_knowledge_categories_standalone)
    assert code == 1 and "读取失败" in out
    print("✓ kb-categories 读取失败返回 1")


def test_categories_and_duplicates_strip_terminal_controls(monkeypatch):
    """分类名与重复预览来自知识正文：ESC / OSC 不能直达终端（--json 保留原文）。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    evil = "分类\x1b[31m红\x1b]8;;http://evil\x1b\\链接\x1b]8;;\x1b\\"
    monkeypatch.setattr(
        knowledge_admin, "list_categories", lambda: [{"category": evil, "count": 1}]
    )
    code, out = _capture(cli.run_knowledge_categories_standalone)
    assert code == 0
    assert "\x1b" not in out, out
    assert "分类" in out

    monkeypatch.setattr(
        knowledge_admin,
        "find_duplicate_contents",
        lambda: [("重复\x1b[2J内容", [1, 2])],
    )
    monkeypatch.setattr(
        knowledge_admin,
        "cleanup_duplicate_contents",
        lambda dry_run=True: {
            "dry_run": bool(dry_run),
            "groups": 1,
            "planned": 1,
            "removed": 0 if dry_run else 1,
            "skipped": [],
            "failed": [],
            "plan": [
                {
                    "content": "重复\x1b[2J内容",
                    "preview": "重复\x1b[2J内容",
                    "keep": 1,
                    "remove": [2],
                }
            ],
        },
    )
    code, out = _capture(cli.run_knowledge_duplicates_standalone)
    assert code == 0
    assert "\x1b" not in out, out
    code, out = _capture(cli.run_knowledge_duplicates_standalone, as_json=True)
    assert "u001b" in out, "--json 供脚本消费，以 JSON 转义保留原始内容"
    code, out = _capture(cli.run_knowledge_dedupe_standalone, dry_run=True)
    assert code == 0
    assert "\x1b" not in out, out
    print("✓ kb-categories / kb-duplicates / kb-dedupe 终控序列净化")


def test_search_unavailable(monkeypatch):
    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "知识库未初始化")
    )
    code, out = _capture(cli.run_knowledge_search_standalone, "住宿")
    assert code == 1 and "不可用" in out
    code, out = _capture(
        cli.run_knowledge_search_standalone, "住宿", as_json=True
    )
    data = json.loads(out)
    assert code == 1 and data["ok"] is False and "不可用" in data["error"]
    print("✓ kb-search 知识库不可用时返回 1（文本 / JSON）")


def test_search_success_and_json(monkeypatch):
    calls = {}

    def fake_search(query, top_k=5):
        calls.update(query=query, top_k=top_k)
        return [
            {
                "id": 7,
                "content": "一线城市住宿不超过 500 元/晚",
                "metadata": {"category": "住宿"},
                "distance": 0.1234,
            },
            {"id": 3, "content": "交通标准", "metadata": {}},
        ]

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(knowledge_admin, "search_documents", fake_search)
    code, out = _capture(cli.run_knowledge_search_standalone, "住宿标准", top_k=3)
    assert code == 0
    assert calls == {"query": "住宿标准", "top_k": 3}
    assert "语义检索「住宿标准」：2 条结果" in out
    assert "#7 · 住宿 · 相似度 0.123" in out
    assert "一线城市住宿不超过" in out
    assert "#3" in out and "交通标准" in out

    code, out = _capture(
        cli.run_knowledge_search_standalone, "住宿", as_json=True
    )
    assert code == 0
    data = json.loads(out)
    assert data["query"] == "住宿" and data["top_k"] == 5
    assert len(data["results"]) == 2
    print("✓ kb-search 文本 / JSON 输出")


def test_search_empty_and_error(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(knowledge_admin, "search_documents", lambda q, top_k=5: [])
    code, out = _capture(cli.run_knowledge_search_standalone, "不存在的内容")
    assert code == 0 and "没有与「不存在的内容」相关的内容" in out

    def boom(q, top_k=5):
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "search_documents", boom)
    code, out = _capture(cli.run_knowledge_search_standalone, "住宿")
    assert code == 1 and "检索失败" in out
    print("✓ kb-search 无结果 / 检索失败")


def test_list_and_search_strip_terminal_controls(monkeypatch):
    """列表预览与检索结果里的 ESC / OSC 不能原样送达终端。"""
    evil = "内容\x1b]52;c;QUJD\x07尾巴"
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "list_documents",
        lambda limit, offset, query: {
            "total": 1,
            "items": [
                {"id": 9, "content": evil, "metadata": {"category": evil}}
            ],
        },
    )
    code, out = _capture(cli.run_knowledge_list_standalone, "")
    assert code == 0 and "\x1b" not in out and "\x07" not in out

    monkeypatch.setattr(
        knowledge_admin,
        "search_documents",
        lambda query, top_k=5: [
            {"id": 9, "content": evil, "metadata": {"category": evil}}
        ],
    )
    code, out = _capture(cli.run_knowledge_search_standalone, evil)
    assert code == 0 and "\x1b" not in out and "\x07" not in out
    assert "内容" in out and "尾巴" in out
    print("✓ kb-list / kb-search 剥离终端控制序列")


def test_kb_search_args(monkeypatch):
    assert cli._parse_kb_search_args(["住宿"]) == ("住宿", 5, False)
    assert cli._parse_kb_search_args(["住宿", "标准", "--top-k", "3"]) == (
        "住宿 标准",
        3,
        False,
    )
    assert cli._parse_kb_search_args(["--top-k=10", "住宿", "--json"]) == (
        "住宿",
        10,
        True,
    )
    assert cli._parse_kb_search_args(["--top-k"]) is None
    assert cli._parse_kb_search_args(["--top-k", "0", "x"]) is None
    assert cli._parse_kb_search_args(["--top-k", "61", "x"]) is None
    assert cli._parse_kb_search_args(["--json"]) is None, "缺关键词"
    assert cli._parse_kb_search_args(["x", "-y"]) is None, "未知参数"
    print("✓ kb-search 参数解析")


def test_kb_search_dispatch(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "search_documents",
        lambda q, top_k=5: [{"id": 1, "content": "内容", "metadata": {}}],
    )
    monkeypatch.setattr(
        sys, "argv", ["cli.py", "kb-search", "住宿", "--top-k", "2"]
    )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert "语义检索「住宿」" in buf.getvalue()
    print("✓ dispatch 层 kb-search 正常执行")


def test_show_unavailable(monkeypatch):
    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "知识库未初始化")
    )
    code, out = _capture(cli.run_knowledge_show_standalone, 7)
    assert code == 1 and "不可用" in out
    code, out = _capture(cli.run_knowledge_show_standalone, 7, as_json=True)
    data = json.loads(out)
    assert code == 1 and data["ok"] is False
    print("✓ kb-show 知识库不可用时返回 1（文本 / JSON）")


def test_show_success_and_json(monkeypatch):
    document = {
        "id": 7,
        "group": "g-abc",
        "parts": 3,
        "size": 1200,
        "content": "第一段\n第二段\n第三段",
    }
    calls = {}

    def fake_group(doc_id):
        calls["doc_id"] = doc_id
        return document

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(knowledge_admin, "get_document_group", fake_group)
    code, out = _capture(cli.run_knowledge_show_standalone, 7)
    assert code == 0
    assert calls["doc_id"] == 7
    assert "#7 · 整篇 3 片 · group g-abc · 1200 字" in out
    assert "第二段" in out

    code, out = _capture(cli.run_knowledge_show_standalone, 7, as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["group"] == "g-abc" and data["parts"] == 3
    print("✓ kb-show 文本 / JSON 输出（整篇拼接）")


def test_show_strips_terminal_controls(monkeypatch):
    """知识内容里的 ESC / OSC 不能原样送达终端（kb-show）。"""
    document = {
        "id": 8,
        "group": "g-evil",
        "parts": 1,
        "size": 30,
        "content": "正常知识\x1b]52;c;QUJD\x07后续",
    }
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin, "get_document_group", lambda doc_id: document
    )
    code, out = _capture(cli.run_knowledge_show_standalone, 8)
    assert code == 0
    assert "\x1b" not in out and "\x07" not in out
    assert "正常知识" in out and "后续" in out
    print("✓ kb-show 剥离终端控制序列")


def test_show_missing_and_error(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(knowledge_admin, "get_document_group", lambda doc_id: None)
    code, out = _capture(cli.run_knowledge_show_standalone, 9)
    assert code == 1 and "#9 不存在" in out

    def boom(doc_id):
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "get_document_group", boom)
    code, out = _capture(cli.run_knowledge_show_standalone, 9)
    assert code == 1 and "读取失败" in out
    print("✓ kb-show 不存在 / 读取失败")


def test_show_marks_legacy_and_missing_parts(monkeypatch):
    """旧版无 group 分片与缺片组不能显示成「整篇」。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "get_document_group",
        lambda doc_id: {
            "id": doc_id,
            "group": "",
            "parts": 3,
            "part": 2,
            "partial": True,
            "size": 2,
            "content": "旧片",
        },
    )
    code, out = _capture(cli.run_knowledge_show_standalone, 4)
    assert code == 0
    assert "分片 2/3（旧数据无 group，无法拼接整篇）" in out, out
    assert "整篇 3 片" not in out

    monkeypatch.setattr(
        knowledge_admin,
        "get_document_group",
        lambda doc_id: {
            "id": doc_id,
            "group": "gx",
            "parts": 3,
            "missing_parts": 1,
            "partial": True,
            "size": 4,
            "content": "首段尾段",
        },
    )
    code, out = _capture(cli.run_knowledge_show_standalone, 10)
    assert code == 0
    assert "整篇 3 片 · 缺少 1 片" in out, out


def test_delete_legacy_multi_part_message(monkeypatch):
    """旧版无 group 多分片：--group 明确失败，单条删除可清理。"""

    def fake_delete(doc_id, whole_group=False):
        if whole_group:
            raise ValueError("该片段属于旧版多分片记录（共 3 片，无 group 标识）")
        return 1

    monkeypatch.setattr(knowledge_admin, "delete_document", fake_delete)
    code, out = _capture(cli.run_knowledge_delete_standalone, 4, whole_group=True)
    assert code == 1 and "旧版多分片记录" in out, out
    code, out = _capture(cli.run_knowledge_delete_standalone, 4)
    assert code == 0 and "已删除知识片段 #4" in out, out


def test_kb_show_dispatch(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "get_document_group",
        lambda doc_id: {"id": doc_id, "group": "", "parts": 1, "size": 2, "content": "内容"},
    )
    monkeypatch.setattr(sys, "argv", ["cli.py", "kb-show", "7"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert "#7" in buf.getvalue()

    monkeypatch.setattr(sys, "argv", ["cli.py", "kb-show", "7", "8"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2 and "用法" in buf.getvalue()
    print("✓ dispatch 层 kb-show 正常执行 / 多余参数拒绝")


def test_add_from_file(monkeypatch):
    import tempfile
    from pathlib import Path

    calls = {}

    def fake_add(content, metadata=None):
        calls.update(content=content, metadata=metadata)
        return {"status": "success", "id": 42, "total_count": 3, "parts": 2}

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(knowledge_admin, "add_document", fake_add)
    path = Path(tempfile.mkdtemp()) / "doc.txt"
    path.write_text("\ufeff新的知识内容", encoding="utf-8")
    code, out = _capture(
        cli.run_knowledge_add_standalone,
        str(path),
        {"category": "住宿"},
    )
    assert code == 0
    assert calls["content"] == "新的知识内容", "应容忍 UTF-8 BOM"
    assert calls["metadata"] == {"category": "住宿"}
    assert "已添加知识片段 #42（共 3 条，拆分为 2 片）" in out
    print("✓ kb-add 从文件新增（BOM / 元数据 / 分片提示）")


def test_add_and_update_failures(monkeypatch):
    import tempfile
    from pathlib import Path

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    missing = str(Path(tempfile.mkdtemp()) / "missing.txt")
    code, out = _capture(cli.run_knowledge_add_standalone, missing)
    assert code == 1 and "读取文件失败" in out

    empty = Path(tempfile.mkdtemp()) / "empty.txt"
    empty.write_text("   ", encoding="utf-8")
    code, out = _capture(cli.run_knowledge_add_standalone, str(empty))
    assert code == 1 and "不能为空" in out

    def boom(content, metadata=None):
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "add_document", boom)
    doc = Path(tempfile.mkdtemp()) / "doc.txt"
    doc.write_text("内容", encoding="utf-8")
    code, out = _capture(cli.run_knowledge_add_standalone, str(doc))
    assert code == 1 and "添加失败" in out

    # kb-update 会先读取现有片段合并 metadata：测试环境不依赖真实知识库
    monkeypatch.setattr(
        knowledge_admin,
        "get_document",
        lambda doc_id: {"id": doc_id, "content": "旧", "metadata": {}},
    )
    monkeypatch.setattr(
        knowledge_admin,
        "update_document",
        lambda doc_id, content, metadata=None: (_ for _ in ()).throw(
            ValueError("旧数据没有 group")
        ),
    )
    code, out = _capture(cli.run_knowledge_update_standalone, 7, str(doc))
    assert code == 1 and "旧数据没有 group" in out

    monkeypatch.setattr(
        knowledge_admin,
        "update_document",
        lambda doc_id, content, metadata=None: {"status": "success", "id": doc_id},
    )
    code, out = _capture(
        cli.run_knowledge_update_standalone, 7, str(doc), {"title": "标题"}
    )
    assert code == 0 and "已更新知识片段 #7" in out
    print("✓ kb-add / kb-update 失败路径与更新成功")


def test_update_missing_or_unreadable_document(monkeypatch):
    """kb-update 对不存在的 id / 读取异常给出明确消息并退出 1。"""
    import tempfile
    from pathlib import Path

    doc = Path(tempfile.mkdtemp(prefix="chailv_kb_")) / "doc.txt"
    doc.write_text("新内容", encoding="utf-8")
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())

    monkeypatch.setattr(knowledge_admin, "get_document", lambda doc_id: None)
    code, out = _capture(cli.run_knowledge_update_standalone, 404, str(doc))
    assert code == 1 and "不存在" in out

    def _raise_file_not_found(doc_id):
        raise FileNotFoundError("milvus_lite.db")

    monkeypatch.setattr(knowledge_admin, "get_document", _raise_file_not_found)
    code, out = _capture(cli.run_knowledge_update_standalone, 1, str(doc))
    assert code == 1 and "知识库未初始化" in out

    def _raise_boom(doc_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(knowledge_admin, "get_document", _raise_boom)
    code, out = _capture(cli.run_knowledge_update_standalone, 1, str(doc))
    assert code == 1 and "读取片段失败" in out
    print("✓ kb-update 不存在 / 读取异常分支")


def test_update_merges_existing_metadata(monkeypatch):
    """kb-update 只传 --title 时保留库中 category/source 等既有元数据。"""
    import tempfile
    from pathlib import Path

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "get_document",
        lambda doc_id: {
            "id": doc_id,
            "content": "旧内容",
            "metadata": {"category": "住宿", "title": "旧标题", "source": "policy.md"},
        },
    )
    captured = {}

    def fake_update(doc_id, content, metadata=None):
        captured["metadata"] = metadata
        return {"status": "success", "id": doc_id}

    monkeypatch.setattr(knowledge_admin, "update_document", fake_update)
    doc = Path(tempfile.mkdtemp()) / "doc.txt"
    doc.write_text("新内容", encoding="utf-8")
    code, out = _capture(
        cli.run_knowledge_update_standalone, 7, str(doc), {"title": "新标题"}
    )
    assert code == 0
    assert captured["metadata"] == {
        "category": "住宿",
        "title": "新标题",
        "source": "policy.md",
    }, "既有元数据必须保留，显式字段覆盖"
    print("✓ kb-update 合并既有元数据（不整体重建）")


def test_kb_add_and_update_empty_metadata_values(monkeypatch):
    """显式空元数据：kb-update 删除该键、kb-add 按省略处理。"""
    import tempfile
    from pathlib import Path

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    doc = Path(tempfile.mkdtemp()) / "doc.txt"
    doc.write_text("新内容", encoding="utf-8")

    added = {}
    monkeypatch.setattr(
        knowledge_admin,
        "add_document",
        lambda text, metadata=None: added.update(metadata=metadata)
        or {"status": "success", "id": 9},
    )
    code, _ = _capture(
        cli.run_knowledge_add_standalone,
        str(doc),
        {"category": "", "title": "标题"},
    )
    assert code == 0
    assert added["metadata"] == {"title": "标题"}, added

    monkeypatch.setattr(
        knowledge_admin,
        "get_document",
        lambda doc_id: {
            "id": doc_id,
            "content": "旧内容",
            "metadata": {
                "category": "住宿",
                "title": "旧标题",
                "source": "policy.md",
            },
        },
    )
    updated = {}
    monkeypatch.setattr(
        knowledge_admin,
        "update_document",
        lambda doc_id, content, metadata=None: updated.update(metadata=metadata)
        or {"status": "success", "id": doc_id},
    )
    code, _ = _capture(
        cli.run_knowledge_update_standalone, 7, str(doc), {"category": ""}
    )
    assert code == 0
    assert updated["metadata"] == {
        "title": "旧标题",
        "source": "policy.md",
    }, "空值分类必须被真正删除，其余元数据保留"
    print("✓ kb-add 过滤空元数据 / kb-update 用空值清除键")


def test_update_passes_legacy_long_metadata_untruncated(monkeypatch):
    """库中旧超长元数据不得被静默截断：原样传给 update_document 由其拒绝。"""
    import tempfile
    from pathlib import Path

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    long_value = "长" * 240
    monkeypatch.setattr(
        knowledge_admin,
        "get_document",
        lambda doc_id: {
            "id": doc_id,
            "content": "旧",
            "metadata": {"category": long_value},
        },
    )
    captured = {}

    def fake_update(doc_id, content, metadata=None):
        captured["metadata"] = metadata
        raise ValueError("元数据值不能超过 200 字（键 category）")

    monkeypatch.setattr(knowledge_admin, "update_document", fake_update)
    doc = Path(tempfile.mkdtemp()) / "doc.txt"
    doc.write_text("新内容", encoding="utf-8")
    code, out = _capture(cli.run_knowledge_update_standalone, 7, str(doc))
    assert code == 1
    assert "元数据值不能超过 200 字" in out
    assert captured["metadata"]["category"] == long_value, "不能被截断后写回"
    print("✓ kb-update 不再静默截断旧超长元数据")


def test_duplicates_json_output(monkeypatch):
    """kb-duplicates --json：结构化分组（含 preview / ids）与错误输出。"""
    import json as _json

    monkeypatch.setattr(
        knowledge_admin,
        "find_duplicate_contents",
        lambda: [("重复内容甲", [3, 9]), ("重复内容乙", [5, 6, 7])],
    )
    code, out = _capture(cli.run_knowledge_duplicates_standalone, 1, as_json=True)
    payload = _json.loads(out)
    assert code == 0 and payload["ok"] is True
    assert payload["total_groups"] == 2
    assert payload["total_fragments"] == 5
    assert payload["shown"] == 1
    assert payload["groups"][0]["ids"] == [3, 9]
    assert payload["groups"][0]["content"] == "重复内容甲"

    monkeypatch.setattr(knowledge_admin, "find_duplicate_contents", lambda: [])
    code, out = _capture(cli.run_knowledge_duplicates_standalone, as_json=True)
    payload = _json.loads(out)
    assert code == 0 and payload["groups"] == [] and payload["total_groups"] == 0

    def boom():
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "find_duplicate_contents", boom)
    code, out = _capture(cli.run_knowledge_duplicates_standalone, as_json=True)
    payload = _json.loads(out)
    assert code == 1 and payload["ok"] is False and "Milvus" in payload["error"]
    print("✓ kb-duplicates --json 分组 / 空结果 / 错误")


def test_duplicates_dispatch_json_flag(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli,
        "run_knowledge_duplicates_standalone",
        lambda limit=20, as_json=False: calls.append((limit, as_json)) or 0,
    )
    for argv, expected in (
        (["cli.py", "kb-duplicates"], (20, False)),
        (["cli.py", "kb-duplicates", "--json"], (20, True)),
        (["cli.py", "kb-duplicates", "0", "--json"], (0, True)),
        (["cli.py", "kb-duplicates", "--JSON", "5"], (5, True)),
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0, argv
        assert calls[-1] == expected, argv
    print("✓ kb-duplicates dispatch --json 任意位置")


def test_update_reports_leftover_parts(monkeypatch):
    """整组替换有旧分片没删掉时，CLI 要把残留 id 提示出来。"""
    import tempfile
    from pathlib import Path

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "get_document",
        lambda doc_id: {"id": doc_id, "content": "旧", "metadata": {}},
    )
    monkeypatch.setattr(
        knowledge_admin,
        "update_document",
        lambda doc_id, content, metadata=None: {
            "status": "success",
            "id": doc_id,
            "leftover_ids": [8, 9],
        },
    )
    doc = Path(tempfile.mkdtemp()) / "doc.txt"
    doc.write_text("新内容", encoding="utf-8")
    code, out = _capture(cli.run_knowledge_update_standalone, 7, str(doc))
    assert code == 0 and "已更新知识片段 #7" in out
    assert "2 个旧分片删除失败" in out and "8, 9" in out


def test_kb_write_args_and_dispatch(monkeypatch):
    assert cli._parse_kb_write_args(["a.txt"]) == (["a.txt"], {})
    assert cli._parse_kb_write_args(
        ["a.txt", "--category", "住宿", "--title=标题"]
    ) == (["a.txt"], {"category": "住宿", "title": "标题"})
    assert cli._parse_kb_write_args(["a.txt", "--category"]) is None
    assert cli._parse_kb_write_args(["--bad", "a.txt"]) is None
    # 显式空值是「清除该元数据键」的指令（与 trip-update --end "" 同口径）
    assert cli._parse_kb_write_args(["a.txt", "--category", ""]) == (
        ["a.txt"],
        {"category": ""},
    )
    assert cli._parse_kb_write_args(["a.txt", "--title=   "]) == (
        ["a.txt"],
        {"title": ""},
    )
    # 显式空 / 纯空白文件路径（脚本变量未设置）：用法错误而不是读 CWD
    assert cli._parse_kb_write_args([""]) is None
    assert cli._parse_kb_write_args([" "]) is None
    assert cli._parse_kb_write_args(["", "--title", "T"]) is None

    calls = {}
    monkeypatch.setattr(
        cli,
        "run_knowledge_add_standalone",
        lambda path, meta=None: calls.update(path=path, meta=meta) or 0,
    )
    monkeypatch.setattr(
        sys, "argv", ["cli.py", "kb-add", "a.txt", "--title", "标题"]
    )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls == {"path": "a.txt", "meta": {"title": "标题"}}

    monkeypatch.setattr(sys, "argv", ["cli.py", "kb-update", "7"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2 and "用法" in buf.getvalue()

    # kb-add / kb-update 的空 / 纯空白路径同样在 dispatch 层拒绝
    monkeypatch.setattr(
        cli,
        "run_knowledge_update_standalone",
        lambda doc_id, path, meta=None: calls.update(
            update=(doc_id, path)
        )
        or 0,
    )
    calls.clear()
    for argv in (
        ["cli.py", "kb-add", ""],
        ["cli.py", "kb-add", " "],
        ["cli.py", "kb-update", "7", ""],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2, argv
        assert "用法" in buf.getvalue(), argv
    assert calls == {}, "空白路径不能被当作合法文件传给 run_*"
    print("✓ kb-add / kb-update 参数解析与 dispatch")


def test_delete_success(monkeypatch):
    calls = []

    def fake_delete(doc_id, whole_group=False):
        calls.append((doc_id, whole_group))
        return 3 if whole_group else 1

    monkeypatch.setattr(knowledge_admin, "delete_document", fake_delete)
    code, out = _capture(cli.run_knowledge_delete_standalone, 7)
    assert code == 0 and "已删除知识片段 #7" in out
    assert calls[-1] == (7, False)
    gcode, gout = _capture(cli.run_knowledge_delete_standalone, 7, whole_group=True)
    assert gcode == 0 and "已删除整组分片 #7（共 3 片）" in gout
    assert calls[-1] == (7, True)

    # 单片记录加 --group：不能声称删掉了整组
    monkeypatch.setattr(
        knowledge_admin, "delete_document", lambda doc_id, whole_group=False: 1
    )
    fcode, fout = _capture(cli.run_knowledge_delete_standalone, 7, whole_group=True)
    assert fcode == 0 and "该片段不是多分片记录" in fout
    print("✓ kb-delete 删除成功（单条 / 整组 / 单片夹 --group）")


def test_delete_not_found(monkeypatch):
    monkeypatch.setattr(
        knowledge_admin, "delete_document", lambda doc_id, whole_group=False: 0
    )
    code, out = _capture(cli.run_knowledge_delete_standalone, 99)
    assert code == 1 and "片段不存在" in out
    print("✓ kb-delete 片段不存在返回 1")


def test_delete_error(monkeypatch):
    def boom(doc_id, whole_group=False):
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "delete_document", boom)
    code, out = _capture(cli.run_knowledge_delete_standalone, 1)
    assert code == 1 and "删除失败" in out
    print("✓ kb-delete 删除失败返回 1")


def test_knowledge_dispatch_rejects_unicode_digits(monkeypatch):
    """kb-delete / kb-duplicates 的 id / limit 必须是 ASCII 十进制整数。"""
    import contextlib
    import io

    calls = []
    monkeypatch.setattr(
        cli,
        "run_knowledge_delete_standalone",
        lambda doc_id, whole_group=False: calls.append((doc_id, whole_group)) or 0,
    )
    monkeypatch.setattr(
        cli,
        "run_knowledge_duplicates_standalone",
        lambda limit=20, as_json=False: calls.append(("dup", limit, as_json)) or 0,
    )
    for argv in (
        ["cli.py", "kb-delete", "²"],
        ["cli.py", "kb-delete", "1" * 5000],
        ["cli.py", "kb-delete"],
        ["cli.py", "kb-duplicates", "²"],
        ["cli.py", "kb-duplicates", "1", "2"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2, argv
        assert "用法：" in out.getvalue(), argv

    monkeypatch.setattr(sys, "argv", ["cli.py", "kb-delete", "7", "--group"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0 and calls[-1] == (7, True)
    monkeypatch.setattr(sys, "argv", ["cli.py", "kb-duplicates", "0"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0 and calls[-1] == ("dup", 0, False)
    print("✓ kb-delete / kb-duplicates 拒绝 Unicode 数字与超长参数")


def test_duplicates_reports_groups(monkeypatch):
    monkeypatch.setattr(
        knowledge_admin,
        "find_duplicate_contents",
        lambda: [
            ("重复内容甲", [3, 9]),
            ("重复内容乙", [5, 6, 7]),
        ],
    )
    code, out = _capture(cli.run_knowledge_duplicates_standalone)
    assert code == 0
    assert "发现 2 组重复内容（共 5 条片段）" in out
    assert "#3、#9" in out
    assert "重复内容甲" in out

    # limit 限制显示组数并给出提示；limit=0 显示全部
    limited_code, limited = _capture(cli.run_knowledge_duplicates_standalone, 1)
    assert limited_code == 0 and "其余 1 组未显示" in limited
    assert "重复内容乙" not in limited
    full_code, full = _capture(cli.run_knowledge_duplicates_standalone, 0)
    assert full_code == 0 and "重复内容乙" in full and "未显示" not in full
    print("✓ kb-duplicates 列出重复组（limit）")


def test_duplicates_none_and_error(monkeypatch):
    monkeypatch.setattr(knowledge_admin, "find_duplicate_contents", lambda: [])
    code, out = _capture(cli.run_knowledge_duplicates_standalone)
    assert code == 0 and "没有重复内容的独立知识片段" in out

    def boom():
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "find_duplicate_contents", boom)
    code, out = _capture(cli.run_knowledge_duplicates_standalone)
    assert code == 1 and "读取失败" in out
    print("✓ kb-duplicates 无重复 / 读取失败")


def test_kb_dedupe_dry_run_and_delete(monkeypatch):
    """dry-run 走同一清理实现的预览；执行沿用 Web 的写锁内复核结果。"""
    plan = [
        {"content": "重复甲", "preview": "重复甲", "keep": 3, "remove": [7, 9]},
        {"content": "重复乙", "preview": "重复乙", "keep": 5, "remove": [6]},
    ]
    calls = []

    def fake_cleanup(dry_run=True):
        calls.append(bool(dry_run))
        return {
            "dry_run": bool(dry_run),
            "groups": len(plan),
            "planned": 3,
            "removed": 0 if dry_run else 3,
            "skipped": [],
            "failed": [],
            "plan": plan,
        }

    monkeypatch.setattr(
        knowledge_admin, "cleanup_duplicate_contents", fake_cleanup
    )

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_knowledge_dedupe_standalone(dry_run=True)
    text = out.getvalue()
    assert code == 0
    assert "将删除 3 条" in text and "保留 #3，删除 #7、#9" in text
    assert "保留 #5，删除 #6" in text

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_knowledge_dedupe_standalone()
    assert code == 0 and calls == [True, False]
    assert "已删除 3 条重复知识片段" in out.getvalue()
    print("✓ kb-dedupe 预览 / 按最小 id 保留并删除（复用 Web 清理实现）")


def test_kb_dedupe_json_and_empty(monkeypatch):
    import json as _json

    monkeypatch.setattr(
        knowledge_admin,
        "cleanup_duplicate_contents",
        lambda dry_run=True: {
            "dry_run": bool(dry_run),
            "groups": 0,
            "planned": 0,
            "removed": 0,
            "skipped": [],
            "failed": [],
            "plan": [],
        },
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_knowledge_dedupe_standalone(as_json=True)
    data = _json.loads(out.getvalue())
    assert code == 0 and data["groups"] == [] and data["would_remove"] == 0
    assert data["planned"] == 0

    monkeypatch.setattr(
        knowledge_admin,
        "cleanup_duplicate_contents",
        lambda dry_run=True: {
            "dry_run": bool(dry_run),
            "groups": 1,
            "planned": 1,
            "removed": 0,
            "skipped": [],
            "failed": [],
            "plan": [
                {"content": "甲", "preview": "甲", "keep": 1, "remove": [2]}
            ],
        },
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_knowledge_dedupe_standalone(dry_run=True, as_json=True)
    data = _json.loads(out.getvalue())
    assert data["dry_run"] is True and data["would_remove"] == 1
    assert data["planned"] == data["would_remove"]
    assert data["groups"][0]["keep"] == 1
    assert data["groups"][0]["remove"] == [2]
    print("✓ kb-dedupe --json 空结果 / 预览")


def test_kb_dedupe_failures(monkeypatch):
    def boom(dry_run=True):
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "cleanup_duplicate_contents", boom)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_knowledge_dedupe_standalone()
    assert code == 1 and "读取知识库失败" in out.getvalue()

    # 写锁内复核：部分删除失败 / 并发修改跳过都要如实报告
    monkeypatch.setattr(
        knowledge_admin,
        "cleanup_duplicate_contents",
        lambda dry_run=True: {
            "dry_run": False,
            "groups": 1,
            "planned": 3,
            "removed": 1,
            "skipped": [{"id": 2, "reason": "内容已被修改，已跳过"}],
            "failed": [{"id": 3, "error": "delete boom"}],
            "plan": [
                {"content": "甲", "preview": "甲", "keep": 1, "remove": [2, 3]}
            ],
        },
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_knowledge_dedupe_standalone()
    text = out.getvalue()
    assert code == 1
    assert "删除 #3 失败：delete boom" in text and "已删除 1 条" in text
    assert "跳过 #2" in text and "内容已被修改" in text
    print("✓ kb-dedupe 读取 / 部分删除失败 / 并发复核跳过")


def test_kb_dedupe_dispatch(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli,
        "run_knowledge_dedupe_standalone",
        lambda dry_run=False, as_json=False: calls.append((dry_run, as_json)) or 0,
    )
    for argv, expected in (
        (["cli.py", "kb-dedupe"], (False, False)),
        (["cli.py", "kb-dedupe", "--dry-run"], (True, False)),
        (["cli.py", "kb-dedupe", "--JSON"], (False, True)),
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0, argv
        assert calls[-1] == expected, argv
    for argv in (
        ["cli.py", "kb-dedupe", "--bad"],
        ["cli.py", "kb-dedupe", "extra"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2, argv
        assert "kb-dedupe" in out.getvalue()
    print("✓ kb-dedupe dispatch 参数")


def test_kb_add_gbk_file_friendly_error(monkeypatch):
    """非 UTF-8 文件：友好报错并提示编码，不能抛 traceback。"""
    import tempfile
    from pathlib import Path

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    gbk = Path(tempfile.mkdtemp()) / "gbk.txt"
    gbk.write_bytes("住宿标准：一线城市 500 元/晚".encode("gbk"))
    code, out = _capture(cli.run_knowledge_add_standalone, str(gbk))
    assert code == 1
    assert "读取文件失败" in out and "UTF-8" in out
    assert "Traceback" not in out
    code, out = _capture(cli.run_knowledge_update_standalone, 7, str(gbk))
    assert code == 1 and "读取文件失败" in out
    print("✓ kb-add / kb-update 非 UTF-8 文件友好报错")


def test_kb_show_json_missing_document(monkeypatch):
    """--json 模式下不存在的片段也输出 JSON 而不是纯文本。"""
    import json as json_module

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(knowledge_admin, "get_document_group", lambda doc_id: None)
    code, out = _capture(cli.run_knowledge_show_standalone, 99, True)
    payload = json_module.loads(out)
    assert code == 1 and payload["ok"] is False and "不存在" in payload["error"]
    print("✓ kb-show --json 缺失片段输出 JSON 错误")

def test_search_and_show_json_sanitize_non_finite(monkeypatch):
    """脏元数据（inf / nan）经 kb-search / kb-show --json 输出仍是合法 JSON。"""

    def reject(value):
        raise ValueError(f"非有限常量：{value}")

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "search_documents",
        lambda q, top_k=5: [
            {
                "id": 1,
                "content": "x",
                "metadata": {"score": float("inf")},
                "distance": float("nan"),
            }
        ],
    )
    code, out = _capture(cli.run_knowledge_search_standalone, "住宿", as_json=True)
    assert code == 0
    data = json.loads(out, parse_constant=reject)
    assert data["results"][0]["metadata"]["score"] is None
    assert data["results"][0]["distance"] is None

    monkeypatch.setattr(
        knowledge_admin,
        "get_document_group",
        lambda doc_id: {
            "id": doc_id,
            "content": "x",
            "metadata": {"score": float("inf")},
        },
    )
    code, out = _capture(cli.run_knowledge_show_standalone, 1, as_json=True)
    assert code == 0
    data = json.loads(out, parse_constant=reject)
    assert data["metadata"]["score"] is None
    print("✓ kb-search / kb-show --json 清洗非有限数")


def test_kb_delete_group_flag_case_insensitive(monkeypatch):
    """--GROUP 与其它选项一致：大小写不敏感。"""
    calls = []
    monkeypatch.setattr(
        cli,
        "run_knowledge_delete_standalone",
        lambda doc_id, whole_group=False: (
            calls.append((doc_id, whole_group)) or 0
        ),
    )
    monkeypatch.setattr(sys, "argv", ["cli.py", "kb-delete", "5", "--GROUP"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == (5, True)
    print("✓ kb-delete --GROUP 大小写不敏感")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    for case in (
        test_list_unavailable,
        test_list_prints_items,
        test_list_folds_newlines_in_metadata,
        test_list_tolerates_non_finite_parts,
        test_list_json_output,
        test_list_dispatch_json,
        test_list_error,
        test_delete_success,
        test_delete_not_found,
        test_delete_error,
        test_knowledge_dispatch_rejects_unicode_digits,
        test_duplicates_reports_groups,
        test_duplicates_none_and_error,
        test_duplicates_json_output,
        test_duplicates_dispatch_json_flag,
        test_kb_dedupe_dry_run_and_delete,
        test_kb_dedupe_json_and_empty,
        test_kb_dedupe_failures,
        test_kb_dedupe_dispatch,
        test_categories_unavailable,
        test_categories_prints,
        test_categories_json_and_empty,
        test_categories_error,
        test_categories_and_duplicates_strip_terminal_controls,
        test_search_unavailable,
        test_search_success_and_json,
        test_search_empty_and_error,
        test_kb_search_args,
        test_kb_search_dispatch,
        test_show_unavailable,
        test_show_success_and_json,
        test_show_strips_terminal_controls,
        test_list_and_search_strip_terminal_controls,
        test_show_missing_and_error,
        test_show_marks_legacy_and_missing_parts,
        test_delete_legacy_multi_part_message,
        test_kb_show_dispatch,
        test_add_from_file,
        test_add_update_precheck_file_size_before_read,
        test_add_and_update_failures,
        test_update_merges_existing_metadata,
        test_kb_add_and_update_empty_metadata_values,
        test_update_passes_legacy_long_metadata_untruncated,
        test_update_reports_leftover_parts,
        test_kb_write_args_and_dispatch,
        test_update_missing_or_unreadable_document,
        test_kb_add_gbk_file_friendly_error,
        test_kb_show_json_missing_document,
        test_search_and_show_json_sanitize_non_finite,
        test_kb_delete_group_flag_case_insensitive,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    print("\n全部通过")
