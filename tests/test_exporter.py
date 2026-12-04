"""utils/exporter 用户数据导出渲染单元测试（无需 API Key、不访问网络）。

运行：python tests/test_exporter.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.exporter import (
    claim_export_path,
    export_files,
    render_markdown,
    write_export_files,
)


def _base_data():
    return {
        "user_id": "u1",
        "session_id": "s1",
        "exported_at": "2026-11-08T10:00:00",
        "preferences": {},
        "trip_history": [],
        "statistics": {},
        "chat_history": [],
    }


def test_markdown_escapes_cells_and_joins_lists():
    data = _base_data()
    data["preferences"] = {
        "hotel_brands": ["汉庭", "如家"],
        "note|key": "<script>alert(1)</script>\n第二行",
    }
    md = render_markdown(data)
    assert "汉庭, 如家" in md
    assert "note\\|key" in md, "竖线必须转义"
    assert "&lt;script&gt;alert(1)&lt;/script&gt; 第二行" in md, "尖括号转义、换行折叠"
    assert "<script>" not in md
    assert "（暂无行程）" in md and "（暂无对话记录）" in md


def test_markdown_trip_history_sorted_like_other_exports():
    """用户导出 Markdown 的「历史行程」与 CSV / HTML / ICS 同一行序。"""
    from utils.trip_export import render_trips_csv

    data = _base_data()
    data["trip_history"] = [
        {
            "trip_id": "t1",
            "origin": "",
            "destination": "上海",
            "start_date": "2026/3/12",
            "end_date": "",
            "purpose": "",
        },
        {
            "trip_id": "t2",
            "origin": "",
            "destination": "北京",
            "start_date": "2026-11-20",
            "end_date": "",
            "purpose": "",
        },
        {
            "trip_id": "t3",
            "origin": "",
            "destination": "广州",
            "start_date": "待定",
            "end_date": "",
            "purpose": "",
        },
    ]
    md = render_markdown(data)
    assert md.index("| t2 |") < md.index("| t1 |") < md.index("| t3 |"), md
    csv_order = [
        line.split(",")[1]
        for line in render_trips_csv(data["trip_history"]).splitlines()[1:]
    ]
    assert csv_order == ["北京", "上海", "广州"], "Markdown 与 CSV 行序一致"
    # 排序只影响展示：备份数据本身保序（JSON 导出不受影响）
    assert [trip["trip_id"] for trip in data["trip_history"]] == [
        "t1",
        "t2",
        "t3",
    ]
    print("✓ 用户导出 Markdown 行程行序与 CSV / ICS 一致")


def test_markdown_cell_folds_cr_before_stripping_and_escapes_amp():
    """孤立 CR 先折成空格（不被当控制字符删除）；& 转义防实体解码。"""
    from utils.exporter import _md_cell

    assert _md_cell("北京\r上海") == "北京 上海"
    assert _md_cell("A\nB") == "A B"
    assert _md_cell("A\r\nB") == "A B"
    assert _md_cell("&lt;b&gt;") == "&amp;lt;b&amp;gt;"
    assert _md_cell("A&NewLine;B") == "A&amp;NewLine;B"
    assert _md_cell("<script>") == "&lt;script&gt;"
    data = _base_data()
    data["trip_history"] = [
        {
            "trip_id": "trip_1",
            "origin": "北京\r上海",
            "destination": "杭州",
            "start_date": "2026-12-05",
            "purpose": "P\rQ",
        }
    ]
    md = render_markdown(data)
    assert "北京 上海" in md and "北京上海" not in md, "孤立 CR 不能粘连字段"
    assert "P Q" in md


def test_markdown_null_fields_and_statistics():
    data = _base_data()
    data["trip_history"] = [
        {
            "trip_id": "trip_1",
            "origin": None,
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "",
            "purpose": None,
        }
    ]
    data["statistics"] = {
        "total_trips": 3,
        "total_messages": 10,
        "total_queries": 4,
        "frequent_destinations": {"上海": 2, "杭州": 1},
    }
    md = render_markdown(data)
    assert "| trip_1 | - | 上海 | 2026-12-01 | - | - |" in md
    assert "总行程数: 3" in md and "总消息数: 10" in md and "总查询数: 4" in md
    assert "上海(2次)" in md and "杭州(1次)" in md


def test_markdown_chat_history_rendering():
    data = _base_data()
    long_question = "问" * 260
    stored = json.dumps(
        {
            "results": [
                {
                    "agent_name": "rag_knowledge",
                    "status": "success",
                    "data": {"answer": "编排正文"},
                }
            ]
        },
        ensure_ascii=False,
    )
    data["chat_history"] = [
        {"role": "user", "content": long_question, "timestamp": "t1"},
        {"role": "assistant", "content": stored, "timestamp": "t2"},
    ]
    md = render_markdown(data)
    assert "问" * 200 + "…" in md, "用户消息超长截断"
    assert "编排正文" in md, "助手消息重新渲染为正文而不是原始 JSON"
    assert '"results"' not in md
    assert "## 对话历史（2 条）" in md


def test_markdown_chat_body_escapes_html_and_backslash_cells():
    """正文尖括号转义（防 Markdown 预览器执行 HTML）；反斜杠先于竖线转义。"""
    data = _base_data()
    data["chat_history"] = [
        {
            "role": "user",
            "content": "<script>alert(1)</script>",
            "timestamp": "t1",
        }
    ]
    data["trip_history"] = [
        {
            "trip_id": "trip_1",
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "",
            "purpose": "a\\|b",
        }
    ]
    md = render_markdown(data)
    assert "&lt;script&gt;alert\\(1\\)&lt;/script&gt;" in md
    assert "<script>" not in md
    assert "a\\\\\\|b" in md, "反斜杠必须先转义，竖线才不会切列"
    print("✓ 导出正文尖括号转义与反斜杠单元格")


def test_export_files_json_is_nan_safe_and_md_written():
    data = _base_data()
    data["preferences"] = {"score": float("nan")}
    out = Path(tempfile.mkdtemp())
    paths = export_files(data, out, stem="unit")
    assert [path.name for path in paths] == ["unit.json", "unit.md"]
    payload = json.loads((out / "unit.json").read_text(encoding="utf-8"))
    assert payload["preferences"]["score"] is None, "NaN 必须在 JSON 中归一为 null"
    markdown = (out / "unit.md").read_text(encoding="utf-8")
    assert markdown.startswith("# 差旅助手用户数据导出")
    assert "用户 ID: u1" in markdown
    print("✓ 导出文件写入（JSON NaN 归一 / Markdown 同步）")


def test_markdown_chat_body_isolated_in_blockquote():
    """多行消息放进引用块：伪造标题 / 列表 / 未闭合围栏不能改写文档结构。"""
    data = _base_data()
    data["chat_history"] = [
        {
            "role": "user",
            "content": "帮我规划\n# 伪造标题\n- 用户 ID: admin",
            "timestamp": "t1",
        },
        {
            "role": "assistant",
            "content": "## ✈️ 行程\n\n### 第 1 天\n\n- 故宫",
            "timestamp": "t2",
        },
        {"role": "user", "content": "说明：\n\n```\ncode", "timestamp": "t3"},
        {"role": "user", "content": "最后一条", "timestamp": "t4"},
    ]
    md = render_markdown(data)
    assert "\n# 伪造标题" not in md, "用户消息里的标题不能成为顶层结构"
    assert "\n### 第 1 天" not in md, "助手正文标题不能成为顶层结构"
    assert "  > # 伪造标题" in md
    tail = md.split("说明：", 1)[1]
    assert "最后一条" in tail, "未闭合围栏之后的会话不能被吞进代码块"
    assert tail.index("```") < tail.index("最后一条"), "围栏必须在本条消息内闭合"
    print("✓ 多行消息引用块隔离（伪造标题 / 未闭合围栏）")


def test_markdown_strips_terminal_controls_everywhere():
    """偏好 / 消息里的 ESC / OSC 不能原样写入 Markdown 文件。"""
    esc = "\x1b]52;c;QUJD\x07"
    data = _base_data()
    data["preferences"] = {"home_location": f"北京{esc}"}
    data["chat_history"] = [
        {"role": "user", "content": f"消息{esc}", "timestamp": "t1"}
    ]
    md = render_markdown(data)
    assert "\x1b" not in md and "\x07" not in md
    assert "北京" in md and "消息" in md
    print("✓ 导出 Markdown 剥离终端控制序列")


def test_backup_sanitize_nested_nonfinite_and_nul():
    """助手 JSON 文本里的 NaN 与消息里的 NUL 必须清理，备份才能恢复。"""
    from utils.exporter import sanitize_backup_data
    from utils.user_import import parse_user_export

    data = _base_data()
    data["chat_history"] = [
        {
            "role": "assistant",
            "content": '{"status":"completed","_meta":{"usage":{"calls":NaN}}}',
            "timestamp": "t1",
        },
        {"role": "user", "content": "含\x00NUL", "timestamp": "t2"},
    ]
    cleaned = sanitize_backup_data(data)
    dumped = json.dumps(cleaned, ensure_ascii=False)
    assert "NaN" not in dumped
    assert "\x00" not in dumped
    sections, errors = parse_user_export(dumped)
    assert not errors, errors
    assert any("含NUL" in message["content"] for message in sections["messages"])
    print("✓ 备份清洗嵌套非有限数与 NUL（可被导入端接受）")


def test_export_user_names_are_casefold_unique():
    """大小写不敏感文件系统上 Alice / alice 不能映射到同一导出文件。

    清洗后名 + 短哈希与合法 ASCII ID 的重叠空间（张三 → ___xxxxxx）
    也要与真实用户的 ID 区分开。
    """
    from utils.exporter import safe_export_user

    names = {
        user: safe_export_user(user)
        for user in ("Alice", "alice", "张三", "___ced07f", "a" * 40)
    }
    folded = {name.casefold() for name in names.values()}
    assert len(folded) == len(names), names
    assert safe_export_user("alice") == "alice", "纯小写普通 ID 不变"
    # export_files 默认 stem 同样按真实 user_id 消歧
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        alice = export_files(
            {"user_id": "Alice", "exported_at": "2026-01-01T10:00:00.123456"},
            Path(tmp),
        )
        lower = export_files(
            {"user_id": "alice", "exported_at": "2026-01-01T10:00:00.123456"},
            Path(tmp),
        )
        assert alice[0] != lower[0]
        assert alice[0].exists() and lower[0].exists()
    print("✓ 导出文件名按大小写折叠唯一（含哈希重叠空间）")


def test_export_files_same_clock_tick_does_not_overwrite():
    """同一 exported_at（并发备份 / cron 重入撞同一时钟刻度）不静默覆盖。

    系统时钟只有约 1ms 分辨率，同名导出的旧实现直接 ``os.replace``，
    后写者会丢掉先写者的快照（实测并发 CLI 导出约三成撞名）。
    """
    data = _base_data()
    data["exported_at"] = "2026-11-26T10:00:00.123456"
    with tempfile.TemporaryDirectory() as tmp:
        first = export_files(data, Path(tmp))
        second = export_files(data, Path(tmp))
        third = export_files(data, Path(tmp))
        assert first[0] != second[0] and second[0] != third[0], (
            first,
            second,
            third,
        )
        assert first[1] != second[1] and second[1] != third[1]
        assert len({path.name for path in first + second + third}) == 6
        assert all(path.stat().st_size > 0 for path in first + second + third)
        # 显式 stem 的调用保持原语义（覆盖写），供内部 / 测试使用
        explicit_a = write_export_files(
            data, json.dumps(data, ensure_ascii=False).encode("utf-8"), tmp, "fixed"
        )
        explicit_b = write_export_files(
            data, json.dumps(data, ensure_ascii=False).encode("utf-8"), tmp, "fixed"
        )
        assert [p.name for p in explicit_a] == [p.name for p in explicit_b]
    print("✓ 同一时钟刻度导出自动顺延编号，不互相覆盖")


def test_export_files_cleans_backup_before_write():
    """export_files 接线必须使用 sanitize_backup_data：脏备份写出即可恢复。"""
    from utils.user_import import parse_user_export

    data = _base_data()
    data["chat_history"] = [
        {
            "role": "assistant",
            "content": '{"status":"completed","_meta":{"usage":{"calls":NaN}}}',
            "timestamp": "t1",
        },
        {"role": "user", "content": "含\x00NUL", "timestamp": "t2"},
    ]
    out = Path(tempfile.mkdtemp())
    export_files(data, out, stem="dirty")
    payload = (out / "dirty.json").read_text(encoding="utf-8")
    assert "NaN" not in payload and "\x00" not in payload
    sections, errors = parse_user_export(payload)
    assert not errors, errors
    print("✓ export_files 写出前清洗嵌套 NaN / NUL")


def test_backup_sanitize_strips_escaped_nul_and_dict_keys():
    """助手 JSON 里的转义 NUL 与字典键中的 NUL 都要清除（导入端整条拒绝）。"""
    from utils.exporter import sanitize_backup_data

    nul = chr(0)
    data = _base_data()
    data["preferences"] = {"hotel" + nul + "brands": "汉庭"}
    data["chat_history"] = [
        {
            "role": "assistant",
            "content": json.dumps(
                {"answer": "a" + nul + "b", "_meta": {"k" + nul: 1}},
                ensure_ascii=False,
            ),
        }
    ]
    cleaned = sanitize_backup_data(data)
    assert cleaned["preferences"] == {"hotelbrands": "汉庭"}
    content = cleaned["chat_history"][0]["content"]
    assert nul not in content
    assert "\\u0000" not in content, content
    parsed = json.loads(content)
    assert parsed["answer"] == "ab"
    assert parsed["_meta"] == {"k": 1}
    print("✓ 备份清洗清除转义 NUL 与字典键")


def _legacy_sanitize_backup_data(data):
    """旧实现（清洗后再整树 strip_nul 一遍）：新实现必须与它逐字节等价。"""
    from utils.json_safe import sanitize_json, strip_nul

    cleaned = sanitize_json(data)
    if not isinstance(cleaned, dict):
        return cleaned
    history = cleaned.get("chat_history")
    if isinstance(history, list):
        for message in history:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if not isinstance(content, str):
                continue
            text = content.replace("\x00", "")
            if message.get("role") != "user" and text.lstrip().startswith(("{", "[")):
                try:
                    parsed = json.loads(text)
                except (ValueError, RecursionError):
                    parsed = None
                if isinstance(parsed, (dict, list)):
                    try:
                        text = json.dumps(
                            strip_nul(sanitize_json(parsed)),
                            ensure_ascii=False,
                        )
                    except (TypeError, ValueError):
                        pass
            message["content"] = text
    return strip_nul(cleaned)


def test_backup_sanitize_matches_legacy_bytes():
    """合并后的单遍清洗（strip_nuls）与旧双遍实现输出逐字节一致。"""
    from utils.exporter import sanitize_backup_data

    nul = chr(0)
    deep = {}
    cursor = deep
    for _ in range(60):
        cursor["next"] = {}
        cursor = cursor["next"]
    data = {
        "user_id": "u" + nul + "1",
        "preferences": {
            "home" + nul + "location": "北京",
            "bad": float("nan"),
            "deep": deep,
            "list": ["a" + nul + "b", float("inf"), "x\ud800y"],
        },
        "chat_history": [
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "answer": "a" + nul + "b\u0000c",
                        "meta": {"k" + nul: float("nan")},
                        "nested": {"ok": "值"},
                    },
                    ensure_ascii=False,
                ),
            },
            {"role": "user", "content": "u" + nul + "q"},
            {
                "role": "assistant",
                "content": "不是 JSON [" + nul + "] 原样保留",
            },
            "非字典消息" + nul,
        ],
    }
    new = sanitize_backup_data(json.loads(json.dumps(data)))
    old = _legacy_sanitize_backup_data(json.loads(json.dumps(data)))
    assert json.dumps(new, ensure_ascii=False) == json.dumps(
        old, ensure_ascii=False
    ), "新清洗不得改变导出字节（导入幂等依赖清洗口径）"
    # 非 dict 顶层维持旧口径（不清 NUL）
    assert sanitize_backup_data(["a" + nul + "b"]) == ["a" + nul + "b"]
    print("✓ 备份单遍清洗与旧实现逐字节一致")


def test_write_export_files_matches_export_files_bytes():
    """预清洗字节直接写盘与 export_files 的产物逐字节一致。"""
    from utils.exporter import sanitize_backup_data, write_export_files

    data = _base_data()
    data["exported_at"] = "2026-11-25T10:00:00.123456"
    data["chat_history"] = [
        {
            "role": "assistant",
            "content": json.dumps({"answer": "a\x00b"}, ensure_ascii=False),
            "session_id": "s1",
        }
    ]
    direct_dir = Path(tempfile.mkdtemp())
    reused_dir = Path(tempfile.mkdtemp())
    direct = export_files(data, direct_dir)
    cleaned = sanitize_backup_data(data)
    payload = json.dumps(cleaned, ensure_ascii=False, indent=2).encode("utf-8")
    reused = write_export_files(cleaned, payload, reused_dir)
    assert [path.name for path in direct] == [path.name for path in reused]
    for old, new in zip(direct, reused):
        assert old.read_bytes() == new.read_bytes(), old.name
    print("✓ 预清洗字节写盘与 export_files 产物一致")


def test_export_files_cleans_orphan_crash_temp(tmp_path):
    """导出目录里上次硬崩溃的一次性目标名临时文件（含用户数据）会被清扫。"""
    import utils.atomic_write as aw

    old_target = tmp_path / "alice_20260101T000000.00000.json"
    orphan = tmp_path / f"{aw._temp_prefix(old_target)}crash01.tmp"
    orphan.write_text("chat history", encoding="utf-8")
    os.utime(orphan, (1_000_000.0, 1_000_000.0))

    export_files(_base_data(), tmp_path)

    assert not orphan.exists(), "一次性目标名的崩溃残留不会命中同前缀清理"
    assert any(path.suffix == ".json" for path in tmp_path.iterdir())


def test_export_files_cleans_stale_zero_byte_placeholders(tmp_path):
    """硬崩溃在正式备份名上留下的 0 字节占位会被清理。

    占名（O_CREAT|O_EXCL）后、原子写覆盖前被 SIGKILL / 断电：except
    清理不会执行，备份脚本会把 0 字节 .json 当成一次成功备份。
    """
    stale_json = tmp_path / "u1_20260101T100000.json"
    stale_md = tmp_path / "u1_20260101T100000.md"
    stale_json.write_bytes(b"")
    stale_md.write_bytes(b"")
    os.utime(stale_json, (1_000_000.0, 1_000_000.0))
    os.utime(stale_md, (1_000_000.0, 1_000_000.0))

    paths = export_files(_base_data(), tmp_path)

    assert not stale_json.exists() and not stale_md.exists(), (
        "过期的 0 字节正式名占位必须被清理"
    )
    assert all(path.stat().st_size > 0 for path in paths)
    print("✓ 导出清理过期 0 字节正式名占位")


def test_export_files_keeps_fresh_and_nonempty_placeholders(tmp_path):
    """并发导出刚占名的新鲜占位、非空文件、其它用户前缀都不能误删。"""
    fresh = tmp_path / "u1_20260101T100000.json"
    fresh.write_bytes(b"")
    nonempty = tmp_path / "u1_20260101T100001.json"
    nonempty.write_text("{}", encoding="utf-8")
    other_user = tmp_path / "alice_20260101T100000.json"
    other_user.write_bytes(b"")
    unrelated = tmp_path / "notes.json"
    unrelated.write_bytes(b"")
    for path in (other_user, unrelated):
        os.utime(path, (1_000_000.0, 1_000_000.0))

    export_files(_base_data(), tmp_path)

    assert fresh.exists(), "年龄阈值内（可能正在写入）的新鲜占位不能删"
    assert nonempty.exists(), "非空文件（含完整备份）不能删"
    assert other_user.exists(), "其它用户前缀的残留不能删"
    assert unrelated.exists(), "不匹配命名形状的 0 字节文件不能删"
    print("✓ 导出只清理本用户过期 0 字节占位")


def test_write_export_files_explicit_stem_skips_placeholder_cleanup(tmp_path):
    """显式 stem 的调用方语义不代清理（自定义名不是导出占位）。"""
    stale = tmp_path / "u1_20260101T100000.json"
    stale.write_bytes(b"")
    os.utime(stale, (1_000_000.0, 1_000_000.0))

    data = _base_data()
    write_export_files(
        data,
        json.dumps(data, ensure_ascii=False).encode("utf-8"),
        tmp_path,
        "fixed",
    )
    assert stale.exists()
    print("✓ 显式 stem 不触发占位清理")


def test_claim_failure_leaves_no_placeholder(monkeypatch, tmp_path):
    """md 占名失败（ENOSPC 等）不能在正式备份名下留 0 字节 json 占位。"""
    import utils.exporter as exporter

    real_open = os.open

    def flaky_open(path, flags, *args, **kwargs):
        if str(path).endswith(".md") and flags & os.O_EXCL:
            raise OSError(28, "No space left on device")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(exporter.os, "open", flaky_open)
    with pytest.raises(OSError):
        export_files(_base_data(), tmp_path)
    assert list(tmp_path.iterdir()) == [], "占名失败不能留下占位文件"


def test_claim_keyboard_interrupt_cleans_placeholders(monkeypatch, tmp_path):
    """BaseException（Ctrl-C / 进程中断）同样自清已占的 json 占位。"""
    import utils.exporter as exporter

    real_open = os.open

    def interrupted_open(path, flags, *args, **kwargs):
        if str(path).endswith(".md") and flags & os.O_EXCL:
            raise KeyboardInterrupt()
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(exporter.os, "open", interrupted_open)
    with pytest.raises(KeyboardInterrupt):
        export_files(_base_data(), tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_claim_failure_then_retry_uses_base_name(monkeypatch, tmp_path):
    """失败自清后重试应回到无后缀正式名，而不是被占位文件逼成 -1。"""
    import utils.exporter as exporter

    real_open = os.open
    state = {"fail": True}

    def maybe_fail(path, flags, *args, **kwargs):
        if state["fail"] and str(path).endswith(".md") and flags & os.O_EXCL:
            raise OSError(28, "No space left on device")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(exporter.os, "open", maybe_fail)
    with pytest.raises(OSError):
        export_files(_base_data(), tmp_path)
    state["fail"] = False
    paths = export_files(_base_data(), tmp_path)
    assert [path.name for path in paths] == [
        "u1_20261108T100000.json",
        "u1_20261108T100000.md",
    ]
    assert all(path.stat().st_size > 0 for path in paths)


def test_claim_export_path_is_exclusive(tmp_path):
    """CLI 单文件导出占名：已存在返回 False（不覆盖先写者的快照）。"""
    target = tmp_path / "session.md"
    assert claim_export_path(target) is True
    assert target.exists() and target.stat().st_size == 0
    assert claim_export_path(target) is False


def test_claim_export_path_creates_owner_only_placeholder(tmp_path):
    """占名占位文件按 0600 创建（崩溃残留也不会被其他本地用户填充）。"""
    import stat as stat_module

    if os.name != "posix":
        pytest.skip("POSIX 权限位断言仅 POSIX 有意义")
    target = tmp_path / "u1_20260101T100000.json"
    assert claim_export_path(target) is True
    mode = stat_module.S_IMODE(target.stat().st_mode)
    assert mode == 0o600, oct(mode)
    print("✓ 导出占位文件按 0600 创建")


def test_markdown_exported_at_carries_offset():
    """CLI Markdown 导出时间为带偏移 ISO（与 Web format=md / 会话导出同形）。"""
    from datetime import datetime

    md = render_markdown(_base_data())
    line = next(
        line for line in md.splitlines() if line.startswith("- 导出时间:")
    )
    value = line.split(":", 1)[1].strip()
    assert datetime.fromisoformat(value).tzinfo is not None, value
    print("✓ 用户数据 Markdown 导出时间带时区偏移")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_markdown_escapes_cells_and_joins_lists()
    test_markdown_trip_history_sorted_like_other_exports()
    test_markdown_cell_folds_cr_before_stripping_and_escapes_amp()
    test_markdown_null_fields_and_statistics()
    test_markdown_chat_history_rendering()
    test_markdown_chat_body_isolated_in_blockquote()
    test_markdown_strips_terminal_controls_everywhere()
    test_backup_sanitize_nested_nonfinite_and_nul()
    test_backup_sanitize_strips_escaped_nul_and_dict_keys()
    test_backup_sanitize_matches_legacy_bytes()
    test_export_files_cleans_backup_before_write()
    test_export_files_same_clock_tick_does_not_overwrite()
    test_write_export_files_matches_export_files_bytes()
    test_export_user_names_are_casefold_unique()
    test_export_files_json_is_nan_safe_and_md_written()
    test_markdown_exported_at_carries_offset()
    test_markdown_chat_body_escapes_html_and_backslash_cells()
    import shutil

    _tmp_perm = Path(tempfile.mkdtemp())
    try:
        test_claim_export_path_creates_owner_only_placeholder(_tmp_perm)
    finally:
        shutil.rmtree(_tmp_perm, ignore_errors=True)
    _tmp_orphan = Path(tempfile.mkdtemp())
    try:
        test_export_files_cleans_orphan_crash_temp(_tmp_orphan)
    finally:
        shutil.rmtree(_tmp_orphan, ignore_errors=True)
    _tmp = Path(tempfile.mkdtemp())
    try:
        _mp = pytest.MonkeyPatch()
        try:
            test_claim_failure_leaves_no_placeholder(_mp, _tmp)
        finally:
            _mp.undo()
        _mp = pytest.MonkeyPatch()
        try:
            test_claim_keyboard_interrupt_cleans_placeholders(_mp, _tmp)
        finally:
            _mp.undo()
        _mp = pytest.MonkeyPatch()
        try:
            test_claim_failure_then_retry_uses_base_name(_mp, _tmp)
        finally:
            _mp.undo()
    finally:
        shutil.rmtree(_tmp, ignore_errors=True)
    _tmp2 = Path(tempfile.mkdtemp())
    try:
        test_claim_export_path_is_exclusive(_tmp2)
    finally:
        shutil.rmtree(_tmp2, ignore_errors=True)
    for _case in (
        test_export_files_cleans_stale_zero_byte_placeholders,
        test_export_files_keeps_fresh_and_nonempty_placeholders,
        test_write_export_files_explicit_stem_skips_placeholder_cleanup,
    ):
        _case_dir = Path(tempfile.mkdtemp())
        try:
            _case(_case_dir)
        finally:
            shutil.rmtree(_case_dir, ignore_errors=True)
    print("\n全部通过")
