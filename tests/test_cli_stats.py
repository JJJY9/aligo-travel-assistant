"""`python cli.py stats` 测试（无需 API Key、不访问网络）。"""
import contextlib
import io
import json
import os
import sys
from datetime import date

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import cli
from context import storage


class _FakeStore:
    def __init__(self, preferences=None, trips=None, history=None, archived=None):
        self.preferences = dict(preferences or {})
        self.trips = list(trips or [])
        self.history = list(history or [])
        self.archived = list(archived or [])
        self.fail = False
        self.closed = False

    def get_preference(self):
        if self.fail:
            raise RuntimeError("db down")
        return dict(self.preferences)

    def get_trip_history(self, limit=None):
        if self.fail:
            raise RuntimeError("db down")
        return list(self.trips)

    def get_chat_history(self):
        if self.fail:
            raise RuntimeError("db down")
        return list(self.history)

    def get_archived_sessions(self):
        return list(self.archived)

    def close(self):
        self.closed = True


def _message(session_id, role="user", content="内容"):
    return {"session_id": session_id, "role": role, "content": content}


def _run(user_id, as_json=False, today=None):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_stats_standalone(user_id, as_json=as_json, today=today)
    return code, buf.getvalue()


def test_stats_corrupt_backup_without_path_is_null(monkeypatch):
    """隔离失败 / 无可用备份时 corrupt_backup 输出 null，不能是空串路径。"""

    def boom(user_id, allow_quarantined=False):
        raise cli._QuarantinedMemoryError(
            "", message="记忆文件损坏且隔离备份尚未完成，请稍后重试"
        )

    monkeypatch.setattr(cli, "_open_cli_store", boom)
    code, out = _run("u1", as_json=True)
    assert code == 1
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["corrupt_backup"] is None, payload
    assert "尚未完成" in payload["error"]
    print("✓ 无可用隔离备份时 corrupt_backup 为 null")


def test_stats_today_aligns_panel_date(monkeypatch):
    """--today 显式对齐面板浏览器日期：进行中 / 即将出行不再按进程本地日期。"""
    store = _FakeStore(
        trips=[
            {
                "destination": "北京",
                "start_date": "2026-12-01",
                "end_date": "2026-12-03",
            }
        ]
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats-today", as_json=True, today=date(2026, 12, 1))
    assert code == 0
    payload = json.loads(out)
    assert payload["travel"]["active"] == 1, payload["travel"]
    assert payload["travel"]["upcoming"] == 0, payload["travel"]


def test_stats_today_argument_parse():
    """--today 严格 ISO；非法日期按用法错误拒绝。"""
    assert cli._parse_stats_args(
        ["u-stats", "--today", "2026-12-01", "--json"]
    ) == ("u-stats", True, date(2026, 12, 1))
    assert cli._parse_stats_args(["u-stats", "--today=2026-12-01"]) == (
        "u-stats",
        False,
        date(2026, 12, 1),
    )
    assert cli._parse_stats_args(["u-stats", "--today", "2026-1-1"]) is None
    assert cli._parse_stats_args(["u-stats", "--today"]) is None


def test_stats_text_and_json(monkeypatch):
    store = _FakeStore(
        preferences={"home_location": "北京", "hotel_brands": ["汉庭"]},
        trips=[
            {"destination": "上海", "start_date": "2099-01-01", "end_date": "2099-01-03"},
            {"destination": "杭州", "start_date": "2099-02-01", "end_date": "2099-02-01"},
            {"destination": "无日期"},
        ],
        history=[
            _message("s1"),
            _message("s1", "assistant"),
            _message("s2"),
        ],
        archived=["s2"],
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats")
    assert code == 0 and store.closed
    assert "用户 u-stats 概览" in out
    assert "偏好 2 条" in out
    assert "行程 3 条（出行 4 天 / 到访 2 个城市 / 进行中 0 / 即将出行 2）" in out
    assert "会话 2 个（消息 3 条，归档 1）" in out

    code, out = _run("u-stats", as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["user_id"] == "u-stats"
    assert data["preferences"] == 2
    assert data["travel"]["total_trips"] == 3
    assert data["travel"]["total_days"] == 4
    assert data["travel"]["cities"] == 2
    assert data["sessions"] == {"total": 2, "messages": 3, "archived": 1}
    print("✓ stats 文本 / JSON 输出")


def test_stats_counts_only_visible_preferences(monkeypatch):
    """偏好条数与面板 / has_preference_value 同口径：空值不计入。"""
    store = _FakeStore(
        preferences={
            "home_location": "北京",
            "empty": "",
            "blank": "   ",
            "null_list": [None],
            "budget_level": 0,
            # PG 存量不可寻址脏键：与面板 / 导出同一可见口径，不计数
            "bad/key": "脏行",
            ".": "脏行",
            "k" * 65: "脏行",
        },
        trips=[],
        history=[],
        archived=[],
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats", as_json=True)
    assert code == 0
    assert json.loads(out)["preferences"] == 2, out
    print("✓ stats 偏好条数按可见口径")


def test_stats_archived_counts_only_live_sessions(monkeypatch):
    """幽灵归档（无消息的归档 ID）不计入统计，与面板 archived_count 一致。"""
    store = _FakeStore(
        history=[_message("s1")], archived=["ghost", "s1"]
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats", as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["sessions"]["archived"] == 1, data
    print("✓ stats 归档只统计仍有消息的会话")


def test_stats_archived_dedupes_equivalent_ids(monkeypatch):
    """整数 42 与字符串 "42" 并存只计一次（与面板 archived_count 同口径）。"""
    store = _FakeStore(
        history=[_message("42")], archived=[42, "42"]
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats", as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["sessions"]["archived"] == 1, data
    print("✓ stats 归档按字符串去重计数")


def test_stats_archived_strips_whitespace_refs(monkeypatch):
    """历史脏归档条目 " s1 " 按 strip 后计一次（与面板 / CLI sessions 同口径）。"""
    store = _FakeStore(
        history=[_message("s1")], archived=[" s1 ", "s1"]
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats", as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["sessions"]["archived"] == 1, data
    print("✓ stats 归档计数 strip 首尾空白")


def test_stats_archived_skips_none_refs(monkeypatch):
    """None 归档条目不能折成 "None" 误配真实会话（与 Web _id_set 一致）。"""
    store = _FakeStore(
        history=[_message("None")], archived=[None]
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats", as_json=True)
    assert code == 0
    data = json.loads(out)
    assert data["sessions"]["archived"] == 0, data
    print("✓ stats 归档计数跳过 None")


def test_stats_empty_and_failures(monkeypatch):
    store = _FakeStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-empty")
    assert code == 0
    assert "行程 0 条（出行 0 天 / 到访 0 个城市" in out
    assert "会话 0 个" in out

    assert cli.run_stats_standalone("-bad") == 1

    store.fail = True
    code, out = _run("u-fail")
    assert code == 1 and "读取数据失败" in out

    def boom(*args, **kwargs):
        raise RuntimeError("open down")

    monkeypatch.setattr(storage, "create_long_term_memory", boom)
    code, out = _run("u-fail")
    assert code == 1 and "打开长期记忆失败" in out
    print("✓ stats 空数据 / 非法用户 / 读取与打开失败")


def test_stats_uses_lightweight_chat_summary(monkeypatch):
    """优先用轻量会话概览：不再整表取回消息正文（大历史内存问题）。"""

    class _SummaryStore(_FakeStore):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.full_history_calls = 0

        def get_chat_summary(self):
            return {
                "messages": len(self.history),
                "sessions": {
                    m["session_id"] for m in self.history if m.get("session_id")
                },
            }

        def get_chat_history(self):
            self.full_history_calls += 1
            return super().get_chat_history()

    store = _SummaryStore(
        history=[_message("s1"), _message("s1", "assistant")], archived=["s1"]
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats", as_json=True)
    assert code == 0, out
    data = json.loads(out)
    assert data["sessions"] == {"total": 1, "messages": 2, "archived": 1}
    assert store.full_history_calls == 0, "不应回退到整表读取"
    print("✓ stats 使用轻量会话概览")


def test_stats_reports_corrupt_memory(monkeypatch):
    """记忆文件损坏被隔离后 stats 不能按空账号成功：exit 1 + 备份路径。"""
    store = _FakeStore()
    store.get_recovered_corrupt_backup = lambda: "data/memory/u1.json.corrupt-x"
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats", as_json=True)
    assert code == 1
    data = json.loads(out)
    assert data["ok"] is False
    assert "损坏" in data["error"]
    assert data["corrupt_backup"].endswith(".corrupt-x")
    code, out = _run("u-stats")
    assert code == 1 and "损坏" in out and "corrupt-x" in out
    print("✓ stats 报告损坏的记忆文件")


def test_stats_dispatch(monkeypatch):
    store = _FakeStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    monkeypatch.setattr(sys, "argv", ["cli.py", "stats", "u1", "--json"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert json.loads(buf.getvalue())["user_id"] == "u1"

    # 灵活解析：--json 位置不限、大小写不敏感、可重复
    for argv in (
        ["cli.py", "stats", "--json", "u1"],
        ["cli.py", "stats", "u1", "--json", "--json"],
        ["cli.py", "stats", "u1", "--JSON"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0, argv
        assert json.loads(buf.getvalue())["user_id"] == "u1"

    for argv in (
        ["cli.py", "stats"],
        ["cli.py", "stats", "-u1"],
        ["cli.py", "stats", "bad id"],
        ["cli.py", "stats", "u1", "--json", "x"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2, argv
        assert "用法：python cli.py stats" in buf.getvalue()
    print("✓ dispatch 层 stats 正常执行 / 严格参数")


def test_stats_skips_blank_and_reserved_session_ids(monkeypatch):
    """会话计数与 sessions 列表 / Web 同口径：空白串与保留字不算会话。"""
    store = _FakeStore(
        history=[
            _message("s1"),
            _message(""),
            _message("   "),
            _message(None),
            _message(0),
            _message("export"),
        ],
        archived=["s1", "", "   ", "export"],
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats", as_json=True)
    assert code == 0
    payload = json.loads(out)
    assert payload["sessions"] == {"total": 2, "messages": 6, "archived": 1}
    print("✓ stats 跳过空白 / 保留字会话")


def test_stats_lightweight_summary_filters_ids(monkeypatch):
    """轻量 chat_summary 返回空白 / 保留字时同样过滤（防御旧实现）。"""
    store = _FakeStore(history=[_message("s1")])
    store.get_chat_summary = lambda: {
        "messages": 4,
        "sessions": ["s1", "", "   ", "export", 0],
    }
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    code, out = _run("u-stats", as_json=True)
    assert code == 0
    payload = json.loads(out)
    assert payload["sessions"]["total"] == 2  # s1 + 整数 0
    assert payload["sessions"]["messages"] == 4
    print("✓ stats 轻量摘要过滤空白 / 保留字")


_DIRECT_RUN_SKIP: dict[str, str] = {
}

if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    mp = pytest.MonkeyPatch()
    try:
        test_stats_text_and_json(mp)
        mp.undo()
        mp = pytest.MonkeyPatch()
        test_stats_empty_and_failures(mp)
        mp.undo()
        mp = pytest.MonkeyPatch()
        test_stats_uses_lightweight_chat_summary(mp)
        mp.undo()
        mp = pytest.MonkeyPatch()
        test_stats_reports_corrupt_memory(mp)
        mp.undo()
        mp = pytest.MonkeyPatch()
        test_stats_dispatch(mp)
    finally:
        mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_stats_archived_counts_only_live_sessions(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_stats_archived_dedupes_equivalent_ids(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_stats_counts_only_visible_preferences(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_stats_skips_blank_and_reserved_session_ids(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_stats_lightweight_summary_filters_ids(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_stats_today_aligns_panel_date(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_stats_corrupt_backup_without_path_is_null(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_stats_archived_strips_whitespace_refs(_mp)
    finally:
        _mp.undo()
    _mp = pytest.MonkeyPatch()
    try:
        test_stats_archived_skips_none_refs(_mp)
    finally:
        _mp.undo()
    test_stats_today_argument_parse()
    print("\n全部通过")
