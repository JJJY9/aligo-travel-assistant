"""
`python cli.py kb-export / kb-import` 测试（无需 API Key、不访问网络）

覆盖：导出写文件、未初始化/写入失败；导入成功、文件缺失、格式错误、
超过批量上限与后端异常。

运行：python tests/test_cli_kb_transfer.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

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


def test_export_writes_json(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "export_documents",
        lambda: [{"content": "住宿标准", "metadata": {"category": "住宿"}}],
    )
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "sub" / "kb.json"
        code, out = _capture(cli.run_knowledge_export_standalone, str(target))
        assert code == 0
        assert "已导出 1 条知识片段" in out
        payload = json.loads(target.read_text(encoding="utf-8"))
        assert payload["version"] == 1
        assert payload["documents"][0]["content"] == "住宿标准"
    print("✓ kb-export 写入 JSON（自动创建目录）")


def test_export_empty_collection_fails(monkeypatch):
    """空集合写出的 documents:[] 备份会被导入端拒绝：导出端直接拒绝。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(knowledge_admin, "export_documents", lambda: [])
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "kb.json"
        code, out = _capture(cli.run_knowledge_export_standalone, str(target))
        assert code == 1
        assert "知识集合为空" in out
        assert not target.exists(), "空集合不能写出「成功」备份"
    print("✓ kb-export 空集合拒绝导出（与 cli kb 同口径）")


def test_export_writes_lf_newlines(monkeypatch):
    """kb-export 固定 LF：与 Web / 其它 CLI 导出的字节口径一致。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "export_documents",
        lambda: [{"content": "住宿标准", "metadata": {"category": "住宿"}}],
    )
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "kb.json"
        code, _out = _capture(cli.run_knowledge_export_standalone, str(target))
        assert code == 0
        raw = target.read_bytes()
        assert b"\r\n" not in raw, "导出文件不能使用平台 CRLF"
        expected = json.dumps(
            json.loads(raw.decode("utf-8")), ensure_ascii=False, indent=2
        ).encode("utf-8")
        assert raw == expected
        # --force 覆盖写同样保持 LF 字节口径
        code, _out = _capture(
            cli.run_knowledge_export_standalone, str(target), True
        )
        assert code == 0
        second = target.read_bytes()
        assert b"\r\n" not in second
        # 按第二次导出自身的字节做回环校验：两次导出可能跨秒（exported_at
        # 不同），不能拿第一次的 expected 逐字节比较（CI 上曾因此偶发失败）
        assert second == json.dumps(
            json.loads(second.decode("utf-8")), ensure_ascii=False, indent=2
        ).encode("utf-8")
        # exported_at 取导出时刻（秒级）：逐字段比较时剔除该时间戳，
        # 其余内容与字节口径保持一致
        first_payload = json.loads(raw.decode("utf-8"))
        second_payload = json.loads(second.decode("utf-8"))
        first_payload.pop("exported_at", None)
        second_payload.pop("exported_at", None)
        assert second_payload == first_payload
    print("✓ kb-export 固定 LF 行尾")


def test_export_strips_nul_for_round_trip(monkeypatch):
    """kb-export 与 Web 同口径剥离 NUL：导出产物可被 kb-import 完整恢复。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "export_documents",
        lambda: [{"content": "前" + chr(0) + "后", "metadata": {"title": "标"}}],
    )
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "kb.json"
        code, _out = _capture(cli.run_knowledge_export_standalone, str(target))
        assert code == 0
        payload = json.loads(target.read_text(encoding="utf-8"))
        assert payload["documents"] == [
            {"content": "前后", "metadata": {"title": "标"}}
        ], payload
    print("✓ kb-export 剥离 NUL（导出→导入不丢片段）")


def test_export_write_failure_reports(monkeypatch):
    """目标父路径是文件（不可创建目录）：写入失败明确报错并退出 1。"""
    import tempfile
    from pathlib import Path

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    # 非空片段：空集合已由导出端守卫拒绝（见 test_export_empty_collection_fails）
    monkeypatch.setattr(
        knowledge_admin,
        "export_documents",
        lambda: [{"content": "住宿标准", "metadata": {}}],
    )
    blocker = Path(tempfile.mkdtemp(prefix="chailv_kb_")) / "blocker"
    blocker.write_text("x", encoding="utf-8")
    target = blocker / "out.json"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_knowledge_export_standalone(str(target))
    assert code == 1 and "写入失败" in buf.getvalue()
    print("✓ kb-export 写入失败友好报错")


def test_export_refuses_overwrite_without_force(monkeypatch):
    """kb-export 默认不覆盖已有文件（与 trips-export / session-export 一致）。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "export_documents",
        lambda: [{"content": "住宿标准", "metadata": {"category": "住宿"}}],
    )
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "keep.json"
        target.write_text('{"keep": true}', encoding="utf-8")
        code, out = _capture(cli.run_knowledge_export_standalone, str(target))
        assert code == 1 and "文件已存在" in out
        assert json.loads(target.read_text(encoding="utf-8")) == {"keep": True}

        code, out = _capture(
            lambda path: cli.run_knowledge_export_standalone(path, force=True),
            str(target),
        )
        assert code == 0 and "已导出 1 条知识片段" in out
        assert "documents" in json.loads(target.read_text(encoding="utf-8"))
    print("✓ kb-export 默认拒绝覆盖，--force 覆盖")


def test_kb_export_dispatch_strict(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli,
        "run_knowledge_export_standalone",
        lambda target, force=False, to_stdout=False: (
            calls.append((target, force, to_stdout)) or 0
        ),
    )
    monkeypatch.setattr(sys, "argv", ["cli.py", "kb-export", "a.json", "--force"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls == [("a.json", True, False)]

    monkeypatch.setattr(sys, "argv", ["cli.py", "kb-export", "--stdout"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == (None, False, True)

    for argv in (
        ["cli.py", "kb-export", "--unknown"],
        ["cli.py", "kb-export", "a.json", "b.json"],
        ["cli.py", "kb-export", "a.json", "--stdout"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        out, err = io.StringIO(), io.StringIO()
        with (
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            pytest.raises(SystemExit) as exc,
        ):
            cli.main()
        assert exc.value.code == 2, argv
        if "--stdout" in argv:
            # --stdout 是数据通道：用法错误不能写进重定向产物
            assert out.getvalue() == "", argv
            assert "用法：python cli.py kb-export" in err.getvalue()
        else:
            assert "用法：python cli.py kb-export" in out.getvalue()
    print("✓ kb-export 严格参数解析（含 --stdout 互斥）")


def test_export_sanitizes_non_finite(monkeypatch):
    """kb-export 产物必须能被标准 JSON 解析器回读（NaN / Infinity 清洗）。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "export_documents",
        lambda: [{"content": "住宿标准", "metadata": {"score": float("inf")}}],
    )
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "kb.json"
        code, out = _capture(cli.run_knowledge_export_standalone, str(target))
        assert code == 0, out

        def _reject(value):
            raise AssertionError(f"非标准 JSON 常量: {value}")

        payload = json.loads(
            target.read_text(encoding="utf-8"), parse_constant=_reject
        )
        assert payload["documents"][0]["metadata"]["score"] is None
    print("✓ kb-export 清洗非有限数（标准 JSON 可回读）")


def test_import_dry_run_surfaces_export_limit_problem(monkeypatch):
    """--dry-run 越过全局导出上限时必须给出原因（JSON 字段 / stderr 告警），
    与真实导入的拒绝结论一致（不能 ok=true 静默放行）。"""
    problem_text = "全局知识库将达 50002 条、超过导出上限 50000 条"
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "import_documents",
        lambda documents, dry_run=False, **kwargs: {
            "imported": 0,
            "skipped": 0,
            "skipped_invalid": 0,
            "skipped_duplicate": 0,
            "skipped_conflict": 0,
            "would_import": 1,
            "export_limit_problem": problem_text,
        },
    )
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "docs.json"
        source.write_text(
            json.dumps({"documents": [{"content": "新知识", "metadata": {}}]}),
            encoding="utf-8",
        )
        code, out = _capture(
            cli.run_knowledge_import_standalone,
            str(source),
            dry_run=True,
            as_json=True,
        )
        assert code == 0, out
        payload = json.loads(out)
        assert payload["dry_run"] is True
        assert problem_text in payload.get("export_limit_problem", ""), payload

        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(
            err
        ):
            code = cli.run_knowledge_import_standalone(str(source), dry_run=True)
        assert code == 0
        assert "会被拒绝" in err.getvalue(), err.getvalue()
    print("✓ kb-import --dry-run 越限时给出原因（与真实导入同结论）")


def test_export_to_stdout_writes_no_file(monkeypatch):
    """--stdout 直接打印 JSON，不写入任何文件。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "export_documents",
        lambda: [{"content": "住宿标准", "metadata": {"category": "住宿"}}],
    )
    code, out = _capture(
        cli.run_knowledge_export_standalone,
        None,
        to_stdout=True,
    )
    assert code == 0
    payload = json.loads(out)
    # 与写盘 / Web 知识导出同形：顶层只有导出内容，没有 success 信封
    assert set(payload) == {"version", "exported_at", "documents"}
    assert payload["version"] == 1
    assert payload["documents"][0]["content"] == "住宿标准"
    print("✓ kb-export --stdout 打印 JSON 且不写文件")


def test_export_to_stdout_failure_is_json(monkeypatch):
    """--stdout 失败：stdout 保持为空，结构化错误走 stderr，不污染重定向产物。"""
    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: _status(False, "知识库未初始化"),
    )
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.run_knowledge_export_standalone(None, to_stdout=True)
    assert out.getvalue() == ""
    payload = json.loads(err.getvalue())
    assert code == 1 and payload["ok"] is False
    assert "不可用" in payload["error"]

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())

    def boom():
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "export_documents", boom)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.run_knowledge_export_standalone(None, to_stdout=True)
    assert out.getvalue() == ""
    payload = json.loads(err.getvalue())
    assert code == 1 and "Milvus" in payload["error"]
    print("✓ kb-export --stdout 失败输出 JSON 到 stderr")


def test_import_rejects_non_utf8_file(monkeypatch):
    """GBK 备份文件应给出「读取失败」而不是抛 UnicodeDecodeError。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "gbk.json"
        path.write_bytes('{"documents": [{"content": "中文"}]}'.encode("gbk"))
        code, out = _capture(cli.run_knowledge_import_standalone, str(path))
    assert code == 1
    assert "读取失败" in out and "UTF-8" in out
    print("✓ kb-import 非 UTF-8 文件给出读取失败")


def test_export_unavailable_or_failure(monkeypatch):
    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "知识库未初始化")
    )
    code, out = _capture(cli.run_knowledge_export_standalone, None)
    assert code == 1 and "不可用" in out

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())

    def boom():
        raise RuntimeError("Milvus 故障")

    monkeypatch.setattr(knowledge_admin, "export_documents", boom)
    code, out = _capture(cli.run_knowledge_export_standalone, None)
    assert code == 1 and "导出失败" in out
    print("✓ kb-export 失败时给出原因并返回 1")


def _write_json(tmp, payload):
    path = Path(tmp) / "kb.json"
    path.write_text(
        payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def test_import_success(monkeypatch):
    calls = {}

    def fake_import(documents, dry_run=False):
        calls["documents"] = documents
        return {"imported": len(documents), "skipped": 1}

    monkeypatch.setattr(knowledge_admin, "import_documents", fake_import)
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(
            tmp, {"documents": [{"content": "a"}, {"content": "b"}]}
        )
        code, out = _capture(cli.run_knowledge_import_standalone, str(path))
    assert code == 0
    assert "已导入 2 条知识片段，跳过 1 条" in out
    assert [item["content"] for item in calls["documents"]] == ["a", "b"]
    print("✓ kb-import 读取 documents 数组并导入")


def test_import_plain_array(monkeypatch):
    monkeypatch.setattr(
        knowledge_admin,
        "import_documents",
        lambda documents, dry_run=False: {"imported": len(documents), "skipped": 0},
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(tmp, [{"content": "a"}])
        code, _ = _capture(cli.run_knowledge_import_standalone, str(path))
    assert code == 0
    print("✓ kb-import 兼容纯数组格式")


def test_import_errors(monkeypatch):
    missing = Path(tempfile.gettempdir()) / "no-such-kb-file.json"
    code, out = _capture(cli.run_knowledge_import_standalone, str(missing))
    assert code == 1 and "文件不存在" in out

    with tempfile.TemporaryDirectory() as tmp:
        bad = _write_json(tmp, "{not json")
        code, out = _capture(cli.run_knowledge_import_standalone, str(bad))
        assert code == 1 and "读取失败" in out

        empty = _write_json(tmp, {"documents": []})
        code, out = _capture(cli.run_knowledge_import_standalone, str(empty))
        assert code == 1 and "没有知识片段" in out

        good = _write_json(tmp, {"documents": [{"content": "x"}]})

        def boom(documents, dry_run=False):
            raise RuntimeError("Milvus 故障")

        monkeypatch.setattr(knowledge_admin, "import_documents", boom)
        code, out = _capture(cli.run_knowledge_import_standalone, str(good))
        assert code == 1 and "导入失败" in out
    print("✓ kb-import 各类错误路径返回 1")


def test_import_large_file_not_capped(monkeypatch):
    """CLI 直接调用导入实现，不套用 HTTP 接口的单次 200 条上限（备份需可完整恢复）。"""
    calls = {}

    def fake_import(documents, dry_run=False):
        calls["count"] = len(documents)
        return {"imported": len(documents), "skipped": 0}

    monkeypatch.setattr(knowledge_admin, "import_documents", fake_import)
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(
            tmp, {"documents": [{"content": f"item-{i}"} for i in range(250)]}
        )
        code, out = _capture(cli.run_knowledge_import_standalone, str(path))
    assert code == 0
    assert calls["count"] == 250
    assert "已导入 250 条知识片段" in out
    print("✓ kb-import 不受接口 200 条上限限制")


def test_import_prechecks_file_size(monkeypatch):
    """读取前体积预检：误选多 GB 文件不能先整份读入内存（与 user-import
    50MB / trips-import 25MB 同口径；阈值 1 GiB 不拒绝合法备份）。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(tmp, {"documents": [{"content": "x"}]})
        real_getsize = os.path.getsize

        def huge_getsize(target):
            if os.fspath(target) == os.fspath(path):
                return 2 * 1024 * 1024 * 1024
            return real_getsize(target)

        monkeypatch.setattr(os.path, "getsize", huge_getsize)
        code, out = _capture(cli.run_knowledge_import_standalone, str(path))
    assert code == 1, out
    assert "文件过大" in out
    print("✓ kb-import 读取前体积预检")


def test_import_dry_run(monkeypatch):
    calls = {}

    def fake_import(documents, dry_run=False):
        calls["dry_run"] = dry_run
        return {"imported": 0, "skipped": 1, "would_import": len(documents)}

    monkeypatch.setattr(knowledge_admin, "import_documents", fake_import)
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(
            tmp, {"documents": [{"content": "a"}, {"content": "b"}]}
        )
        code, out = _capture(
            cli.run_knowledge_import_standalone, str(path), dry_run=True
        )
    assert code == 0
    assert calls["dry_run"] is True
    assert "预览：将导入 2 条知识片段，跳过 1 条（未写入）" in out
    print("✓ kb-import --dry-run 预览不写入")


def test_import_reports_skip_reasons(monkeypatch):
    """文本输出要区分「已存在」与「无效」，与面板 / Web 接口一致。"""
    monkeypatch.setattr(
        knowledge_admin,
        "import_documents",
        lambda documents, dry_run=False: {
            "imported": 2,
            "skipped": 3,
            "skipped_invalid": 2,
            "skipped_duplicate": 1,
        },
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(tmp, {"documents": [{"content": "a"}]})
        code, out = _capture(cli.run_knowledge_import_standalone, str(path))
    assert code == 0
    assert "已导入 2 条知识片段，跳过 3 条（1 条已存在 / 2 条无效）" in out
    print("✓ kb-import 文本输出区分跳过原因")


def test_import_all_invalid_or_conflict_exits_nonzero(monkeypatch):
    """全部无效 / 全部布局冲突（且无「已存在」）时备份并未恢复：退出 1。"""
    cases = [
        (
            {"imported": 0, "skipped": 1, "skipped_invalid": 1},
            "1 条无效",
        ),
        (
            {
                "imported": 0,
                "skipped": 2,
                "skipped_conflict": 2,
                "skipped_groups": [
                    {"group": "g", "reason": "布局冲突：缺失分片", "parts": 2}
                ],
            },
            "2 条布局冲突",
        ),
    ]
    for result, needle in cases:
        monkeypatch.setattr(
            knowledge_admin,
            "import_documents",
            lambda documents, dry_run=False, _r=result: _r,
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(tmp, {"documents": [{"content": "a"}]})
            code, out = _capture(
                cli.run_knowledge_import_standalone, str(path)
            )
            assert code == 1, out
            assert "没有可导入的知识片段" in out and needle in out, out

            code, out = _capture(
                cli.run_knowledge_import_standalone,
                str(path),
                as_json=True,
            )
            payload = json.loads(out)
            assert code == 1 and payload["ok"] is False, payload
            assert "没有可导入的知识片段" in payload["error"], payload
            assert payload["skipped_conflict"] == int(
                result.get("skipped_conflict", 0) or 0
            )
    print("✓ kb-import 全无效 / 全冲突以非零退出")


def test_import_all_duplicate_still_succeeds(monkeypatch):
    """全重复（幂等重导）保持成功：没有新内容但备份内容确实都已存在。"""
    monkeypatch.setattr(
        knowledge_admin,
        "import_documents",
        lambda documents, dry_run=False: {
            "imported": 0,
            "skipped": 2,
            "skipped_duplicate": 2,
        },
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(tmp, {"documents": [{"content": "a"}]})
        code, out = _capture(cli.run_knowledge_import_standalone, str(path))
    assert code == 0 and "跳过 2 条（2 条已存在）" in out, out
    print("✓ kb-import 全重复仍按成功处理")


def test_import_reports_conflict_and_groups_json(monkeypatch):
    """部分成功时 --json 带上布局冲突计数与坏组明细，文本点名冲突。"""
    result = {
        "imported": 1,
        "skipped": 3,
        "skipped_invalid": 0,
        "skipped_duplicate": 1,
        "skipped_conflict": 2,
        "skipped_groups": [
            {"group": "g1", "reason": "布局冲突：缺失分片", "parts": 2}
        ],
    }
    monkeypatch.setattr(
        knowledge_admin,
        "import_documents",
        lambda documents, dry_run=False: result,
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(tmp, {"documents": [{"content": "a"}]})
        code, out = _capture(cli.run_knowledge_import_standalone, str(path))
        assert code == 0
        assert "2 条因布局冲突未导入" in out, out

        code, out = _capture(
            cli.run_knowledge_import_standalone, str(path), as_json=True
        )
    payload = json.loads(out)
    assert code == 0 and payload["ok"] is True, payload
    assert payload["skipped_conflict"] == 2, payload
    assert payload["skipped_groups"][0]["group"] == "g1", payload
    print("✓ kb-import 布局冲突计数与坏组明细透出")


def test_import_json_output(monkeypatch):
    """--json 输出结构化结果（正常 / 预览两种形态）。"""
    results = [
        {"imported": 2, "skipped": 3, "skipped_invalid": 1, "skipped_duplicate": 2},
        {
            "imported": 0,
            "skipped": 1,
            "skipped_invalid": 1,
            "skipped_duplicate": 0,
            "would_import": 4,
        },
    ]
    calls: list[bool] = []

    def fake_import(documents, dry_run=False):
        calls.append(dry_run)
        return results[len(calls) - 1]

    monkeypatch.setattr(knowledge_admin, "import_documents", fake_import)
    with tempfile.TemporaryDirectory() as tmp:
        path = _write_json(tmp, {"documents": [{"content": "a"}]})
        code, out = _capture(
            cli.run_knowledge_import_standalone, str(path), as_json=True
        )
        payload = json.loads(out)
        assert code == 0
        assert payload == {
            "ok": True,
            "dry_run": False,
            "imported": 2,
            "skipped": 3,
            "skipped_invalid": 1,
            "skipped_duplicate": 2,
            "skipped_conflict": 0,
        }

        code, out = _capture(
            cli.run_knowledge_import_standalone,
            str(path),
            dry_run=True,
            as_json=True,
        )
        payload = json.loads(out)
        assert code == 0
        assert payload["ok"] is True and payload["dry_run"] is True
        assert payload["would_import"] == 4
    print("✓ kb-import --json 正常 / 预览输出")


def test_import_json_errors(monkeypatch):
    """--json 模式下错误也要输出结构化 JSON 并返回 1。"""
    missing = Path(tempfile.gettempdir()) / "no-such-kb-file-json.json"
    code, out = _capture(
        cli.run_knowledge_import_standalone, str(missing), as_json=True
    )
    payload = json.loads(out)
    assert code == 1 and payload["ok"] is False and "文件不存在" in payload["error"]

    with tempfile.TemporaryDirectory() as tmp:
        bad = _write_json(tmp, "{not json")
        code, out = _capture(
            cli.run_knowledge_import_standalone, str(bad), as_json=True
        )
        assert code == 1 and json.loads(out)["ok"] is False

        good = _write_json(tmp, {"documents": [{"content": "x"}]})

        def boom(documents, dry_run=False):
            raise RuntimeError("Milvus 故障")

        monkeypatch.setattr(knowledge_admin, "import_documents", boom)
        code, out = _capture(
            cli.run_knowledge_import_standalone, str(good), as_json=True
        )
        assert code == 1 and "Milvus" in json.loads(out)["error"]
    print("✓ kb-import --json 错误输出")


def test_kb_import_dispatch_flags(monkeypatch):
    """--json / --dry-run 位置不限、大小写不敏感；未知参数退出码 2。"""
    calls: list[tuple[str, bool, bool]] = []
    monkeypatch.setattr(
        cli,
        "run_knowledge_import_standalone",
        lambda source, dry_run=False, as_json=False: (
            calls.append((source, dry_run, as_json)) or 0
        ),
    )
    for argv, expected in (
        (["cli.py", "kb-import", "a.json"], ("a.json", False, False)),
        (
            ["cli.py", "kb-import", "--json", "a.json", "--dry-run"],
            ("a.json", True, True),
        ),
        (["cli.py", "kb-import", "a.json", "--JSON"], ("a.json", False, True)),
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0, argv
        assert calls[-1] == expected, argv
    for argv in (
        ["cli.py", "kb-import"],
        ["cli.py", "kb-import", "--dry-run"],
        ["cli.py", "kb-import", "a.json", "b.json"],
        ["cli.py", "kb-import", "a.json", "--bad"],
        # 显式空 / 纯空白路径（脚本变量未设置）：用法错误而不是读 CWD
        ["cli.py", "kb-import", ""],
        ["cli.py", "kb-import", " "],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2, argv
        assert "--json" in out.getvalue()
    print("✓ kb-import 参数解析（--json / --dry-run 任意顺序）")


def test_export_sanitizes_surrogate_and_write_failure_preserves_file(monkeypatch):
    """孤立代理项被转义后可正常写盘；真实写入失败不能截断旧备份。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status())
    monkeypatch.setattr(
        knowledge_admin,
        "export_documents",
        lambda: [{"content": "坏 \ud800 片段", "metadata": {}}],
    )
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "kb.json"
        code, out = _capture(cli.run_knowledge_export_standalone, str(target))
        assert code == 0, out
        # 转义后的代理项让产物仍是合法 UTF-8 JSON，标准解析器可回读
        payload = json.loads(target.read_text(encoding="utf-8"))
        assert "\\ud800" in payload["documents"][0]["content"]

        target.write_text('{"keep": true}', encoding="utf-8")

        def boom(path, text, newline=None):
            raise OSError("disk full")

        monkeypatch.setattr(cli, "write_text_atomic", boom)
        code, out = _capture(
            cli.run_knowledge_export_standalone, str(target), force=True
        )
        assert code == 1 and "写入失败" in out
        assert json.loads(target.read_text(encoding="utf-8")) == {"keep": True}
    print("✓ kb-export 转义代理项；写入失败保留旧备份")

if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    for case in (
        test_export_writes_json,
        test_export_empty_collection_fails,
        test_export_writes_lf_newlines,
        test_export_strips_nul_for_round_trip,
        test_export_sanitizes_non_finite,
        test_export_refuses_overwrite_without_force,
        test_kb_export_dispatch_strict,
        test_export_to_stdout_writes_no_file,
        test_export_to_stdout_failure_is_json,
        test_export_unavailable_or_failure,
        test_import_success,
        test_import_plain_array,
        test_import_errors,
        test_import_rejects_non_utf8_file,
        test_import_large_file_not_capped,
        test_import_prechecks_file_size,
        test_import_dry_run,
        test_import_dry_run_surfaces_export_limit_problem,
        test_import_reports_skip_reasons,
        test_import_all_invalid_or_conflict_exits_nonzero,
        test_import_all_duplicate_still_succeeds,
        test_import_reports_conflict_and_groups_json,
        test_import_json_output,
        test_import_json_errors,
        test_kb_import_dispatch_flags,
        test_export_sanitizes_surrogate_and_write_failure_preserves_file,
        test_export_write_failure_reports,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    print("\n全部通过")
