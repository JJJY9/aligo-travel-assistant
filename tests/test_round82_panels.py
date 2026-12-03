"""第 82 轮（行程 / 记忆 / 偏好面板）复审回归测试。

覆盖：行程日期排序与状态口径统一、CLI 会话标题派生、CLI 偏好文本 /
JSON 行序一致、sessions --json 的 message_count 别名、pref-delete 对
带首尾空白类型的可操作提示。
"""
import io
import json
import os
import sys
from contextlib import redirect_stdout

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import cli
from context import storage
from utils.result_formatter import preference_label
from utils.trip_sort import normalized_date_key, trip_sort_key


class _CliStore:
    def __init__(self, preferences=None, messages=None, titles=None):
        self.preferences = dict(preferences or {})
        self.messages = list(messages or [])
        self.titles = dict(titles or {})
        self.closed = False

    def get_preference(self, pref_type=None):
        if pref_type is None:
            return dict(self.preferences)
        return self.preferences.get(pref_type)

    def get_chat_history(self, session_id=None):
        if session_id is None:
            return list(self.messages)
        return [
            message
            for message in self.messages
            if message.get("session_id") == session_id
        ]

    def get_session_titles(self):
        return dict(self.titles)

    def get_pinned_sessions(self):
        return []

    def get_archived_sessions(self):
        return []

    def delete_preference(self, pref_type):
        if pref_type in self.preferences:
            del self.preferences[pref_type]
            return True
        return False

    def close(self):
        self.closed = True


def _run_stdout(func, *args, **kwargs):
    out = io.StringIO()
    with redirect_stdout(out):
        code = func(*args, **kwargs)
    return code, out.getvalue()


def test_trip_sort_uses_identity_date_shape():
    """排序键与状态 / 导出的身份日期同口径：点号 / 中文 / 日号照常归一，
    带时间后缀一律按无日期（后端 trip_interval 同样解析失败）。"""
    assert normalized_date_key("2026.12.1") == "2026-12-01"
    assert normalized_date_key("2026年12月10日") == "2026-12-10"
    assert normalized_date_key("2026年12月10号") == "2026-12-10"
    assert normalized_date_key("2026/3/12") == "2026-03-12"
    assert normalized_date_key("2026-03-12T10:00:00") == ""
    assert normalized_date_key("2026-03-12 10:00:00") == ""
    # 含控制符的日期经身份投影后仍是有效日期：排序不能与状态 / 统计分叉
    assert normalized_date_key("2026-03-12\x07") == "2026-03-12"
    assert normalized_date_key("2026\x07-03-12") == "2026-03-12"
    assert normalized_date_key("2026-03-12\x7f") == "2026-03-12"
    assert normalized_date_key("2026-02-31") == ""
    assert normalized_date_key("20260312") == ""

    timed = {"trip_id": "trip_1", "start_date": "2026-03-12T10:00:00"}
    dated = {"trip_id": "trip_2", "start_date": "2026-01-01"}
    # 无日期排最前：带时间后缀的行程不能挤进「最近 5 条」尾部/desc 首位，
    # 否则列表排序与状态筛选 / 统计对同一批数据给出互相矛盾的结果
    assert trip_sort_key(timed) < trip_sort_key(dated)


def test_cli_session_show_derives_auto_title(monkeypatch):
    """无自定义标题时与 sessions / Web 详情同口径用首条提问派生。"""
    store = _CliStore(
        messages=[
            {
                "role": "user",
                "content": "零号会话",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": "好的",
                "timestamp": "2026-11-01T09:00:10",
                "session_id": "s1",
            },
        ]
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )

    code, text = _run_stdout(cli.run_session_show_standalone, "u1", "s1")
    assert code == 0
    assert "会话 s1：零号会话" in text, text

    code, text = _run_stdout(
        cli.run_session_show_standalone, "u1", "s1", as_json=True
    )
    data = json.loads(text)
    assert code == 0
    assert data["title"] == "零号会话", data
    assert data["title_source"] == "auto", data

    store.titles["s1"] = "自定义标题"
    code, text = _run_stdout(
        cli.run_session_show_standalone, "u1", "s1", as_json=True
    )
    data = json.loads(text)
    assert data["title"] == "自定义标题"
    assert data["title_source"] == "custom"

    # 空白 / 仅助手消息的会话：派生标题为空时回退「新对话」，与
    # sessions 列表 / session-export / Web 详情同一口径
    blank_store = _CliStore(
        messages=[
            {
                "role": "user",
                "content": "   ",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": "好的",
                "timestamp": "2026-11-01T09:00:10",
                "session_id": "s1",
            },
        ]
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: blank_store
    )
    code, text = _run_stdout(
        cli.run_session_show_standalone, "u1", "s1", as_json=True
    )
    data = json.loads(text)
    assert code == 0
    assert data["title"] == "新对话", data
    assert data["title_source"] == "auto", data
    code, text = _run_stdout(cli.run_session_show_standalone, "u1", "s1")
    assert code == 0
    assert "（自动标题）" not in text, text


def test_cli_preferences_text_order_matches_json(monkeypatch):
    """文本模式与 --json / Web 面板同按类型键排序。"""
    store = _CliStore(
        preferences={
            "budget_note": "控制预算",
            "hotel_brands": ["汉庭"],
            "notify_departure": True,
        }
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )

    code, text = _run_stdout(cli.run_preferences_list_standalone, "u1")
    assert code == 0
    rows = [line for line in text.splitlines() if line.startswith("  ")]
    labels = [row.split("：", 1)[0].strip() for row in rows]
    expected = [
        preference_label("budget_note"),
        preference_label("hotel_brands"),
        preference_label("notify_departure"),
    ]
    assert labels == expected, (labels, text)

    code, payload = _run_stdout(
        cli.run_preferences_list_standalone, "u1", as_json=True
    )
    data = json.loads(payload)
    assert code == 0
    assert list(data["preferences"]) == [
        "budget_note",
        "hotel_brands",
        "notify_departure",
    ], data


def test_cli_sessions_json_message_count_alias(monkeypatch):
    """sessions --json 同时提供 message_count（Web 字段名）与历史 messages。"""
    store = _CliStore(
        messages=[
            {
                "role": "user",
                "content": "问题",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": "回答",
                "timestamp": "2026-11-01T09:00:10",
                "session_id": "s1",
            },
        ]
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )

    code, payload = _run_stdout(
        cli.run_sessions_list_standalone, "u1", as_json=True
    )
    data = json.loads(payload)
    assert code == 0
    entry = data["sessions"][0]
    assert entry["messages"] == 2, entry
    assert entry["message_count"] == 2, entry


def test_cli_pref_delete_padded_type_hints_whitespace(monkeypatch):
    """带首尾空白的类型只做精确删除（与 Web 同口径），失败提示可操作。"""
    store = _CliStore(preferences={"home_location": "北京"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )

    code, text = _run_stdout(
        cli.run_preference_delete_standalone, "u1", "home_location "
    )
    assert code == 1
    assert "首尾空白" in text, text
    assert store.preferences == {"home_location": "北京"}
