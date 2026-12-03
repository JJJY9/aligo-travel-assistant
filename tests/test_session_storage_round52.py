"""会话与存储链路复审回归（第 52 轮）：标题口径、归档 / 置顶脏条目、
回退幂等、导出窗口与多词搜索折叠。

运行：python tests/test_session_storage_round52.py
"""
import json
import os
import sys
import uuid
from pathlib import Path

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)
os.environ.setdefault("ALIGO_TEST_CLIENT", "1")

from fastapi.testclient import TestClient

from config_agentscope import UsageTrackingModel
from webapp.server import MEMORY_DIR, create_app

_INTENT = {
    "reasoning": "测试",
    "intents": ["greeting"],
    "key_entities": {},
    "rewritten_query": "你好",
    "agent_schedule": [],
}


class _FakeModel:
    async def __call__(self, messages, **kwargs):
        return {
            "content": [{"type": "text", "text": json.dumps(_INTENT, ensure_ascii=False)}],
            "usage": {"input_tokens": 6, "output_tokens": 4, "time": 0.05},
        }


def _client() -> TestClient:
    return TestClient(create_app(model=UsageTrackingModel(_FakeModel())))


def _unique_user(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def _cleanup(user_id: str) -> None:
    for suffix in ("", ".lock", ".import.lock"):
        path = Path(MEMORY_DIR) / f"{user_id}.json{suffix}"
        if path.exists():
            path.unlink()


def _write_user(user_id: str, payload: dict) -> Path:
    path = Path(MEMORY_DIR) / f"{user_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_session_title_skips_blank_first_user_message():
    """首条用户消息为空白：列表 / 详情 / 单会话导出标题同口径。"""
    user = _unique_user("web_test_blank_title")
    _write_user(
        user,
        {
            "chat_history": [
                {
                    "role": "user",
                    "content": "   ",
                    "session_id": "s-blank",
                    "timestamp": "2026-01-01T10:00:00",
                },
                {
                    "role": "assistant",
                    "content": "好的",
                    "session_id": "s-blank",
                    "timestamp": "2026-01-01T10:00:01",
                },
                {
                    "role": "user",
                    "content": "第二个问题",
                    "session_id": "s-blank",
                    "timestamp": "2026-01-01T10:00:02",
                },
                {
                    "role": "assistant",
                    "content": "回答",
                    "session_id": "s-blank",
                    "timestamp": "2026-01-01T10:00:03",
                },
            ]
        },
    )
    try:
        client = _client()
        listing = client.get("/api/sessions", params={"user_id": user}).json()
        assert listing["sessions"][0]["title"] == "第二个问题"
        detail = client.get(
            "/api/sessions/s-blank", params={"user_id": user}
        ).json()
        assert detail["title"] == "第二个问题"
        markdown = client.get(
            "/api/sessions/s-blank/export",
            params={"user_id": user, "format": "md"},
        )
        assert markdown.status_code == 200, markdown.text
        assert markdown.text.splitlines()[0] == "# 第二个问题"
    finally:
        _cleanup(user)
    print("✓ 空白首条用户消息下标题在各入口一致")


def test_session_list_normalizes_custom_title_to_string():
    """有脏自定义标题（对象）时列表按 str 归一，不返回 JSON 对象。"""
    user = _unique_user("web_test_title_obj")
    _write_user(
        user,
        {
            "chat_history": [
                {
                    "role": "user",
                    "content": "Q",
                    "session_id": "s1",
                    "timestamp": "2026-01-01T10:00:00",
                }
            ],
            "session_titles": {"s1": {"a": 1}},
        },
    )
    try:
        listing = _client().get("/api/sessions", params={"user_id": user}).json()
        assert listing["sessions"][0]["title"] == str({"a": 1})
    finally:
        _cleanup(user)
    print("✓ 非字符串自定义标题在列表按 str 归一")


def test_session_archive_restore_clears_whitespace_metadata():
    """归档条目带首尾空白：恢复操作真正清掉并如实回显。"""
    user = _unique_user("web_test_arch_space")
    _write_user(
        user,
        {
            "chat_history": [
                {
                    "role": "user",
                    "content": "Q",
                    "session_id": "s1",
                    "timestamp": "2026-01-01T10:00:00",
                }
            ],
            "archived_sessions": [" s1"],
            "pinned_sessions": [" s1"],
        },
    )
    try:
        client = _client()
        restored = client.put(
            "/api/sessions/s1/archive",
            json={"user_id": user, "archived": False},
        )
        assert restored.status_code == 200, restored.text
        assert restored.json()["archived"] is False
        archived = client.get(
            "/api/sessions", params={"user_id": user, "archived": True}
        ).json()
        assert archived["sessions"] == []
        unpinned = client.put(
            "/api/sessions/s1/pin", json={"user_id": user, "pinned": False}
        )
        assert unpinned.json()["pinned"] is False
    finally:
        _cleanup(user)
    print("✓ 带空白的归档 / 置顶条目可一次取消")


def test_delete_last_turn_rollback_id_replays_instead_of_double_delete():
    """同文连续两轮：同 rollback_id 的重试回放结果，不再多删上一轮。"""
    user = _unique_user("web_test_rollback_idem")
    path = _write_user(
        user,
        {
            "chat_history": [
                {
                    "role": "user",
                    "content": "同一问题",
                    "session_id": "s1",
                    "timestamp": "2026-01-01T10:00:00",
                },
                {
                    "role": "assistant",
                    "content": "第一次回答",
                    "session_id": "s1",
                    "timestamp": "2026-01-01T10:00:01",
                },
                {
                    "role": "user",
                    "content": "同一问题",
                    "session_id": "s1",
                    "timestamp": "2026-01-01T10:01:00",
                },
                {
                    "role": "assistant",
                    "content": "第二次回答",
                    "session_id": "s1",
                    "timestamp": "2026-01-01T10:01:01",
                },
            ]
        },
    )
    try:
        client = _client()
        body = {
            "user_id": user,
            "expect": "同一问题",
            "rollback_id": "rollback-1",
        }
        first = client.post("/api/sessions/s1/last-turn", json=body)
        assert first.status_code == 200, first.text
        assert first.json()["removed"] == 2
        retry = client.post("/api/sessions/s1/last-turn", json=body)
        assert retry.status_code == 200, retry.text
        assert retry.json() == first.json(), "同 rollback_id 应回放首次结果"
        saved = json.loads(path.read_text(encoding="utf-8"))
        contents = [m["content"] for m in saved["chat_history"]]
        assert contents == ["同一问题", "第一次回答"], contents
    finally:
        _cleanup(user)
    print("✓ 删除最后一轮按 rollback_id 幂等回放")


def test_user_export_markdown_recent_trips_uses_departure_order():
    """恢复旧备份后「最近行程」仍按出发日期取窗口，不被追加序挤掉。"""
    user = _unique_user("web_test_export_trips")
    trips = [
        {
            "origin": "北京",
            "destination": f"旧{i}",
            "start_date": f"20{10 + i}-03-01",
            "end_date": f"20{10 + i}-03-02",
            "purpose": "出差",
        }
        for i in range(12)
    ]
    trips.append(
        {
            "origin": "北京",
            "destination": "近期目的地",
            "start_date": "2026-11-20",
            "end_date": "2026-11-21",
            "purpose": "出差",
        }
    )
    _write_user(user, {"chat_history": [], "trip_history": trips})
    try:
        text = _client().get(
            "/api/export", params={"user_id": user, "format": "md"}
        ).text
        section = text.split("## 最近行程", 1)[1].split("## 统计", 1)[0]
        assert "近期目的地" in section, section
        assert "旧0" not in section, "最旧的恢复行程不应占「最近行程」窗口"
        # 输出方向与「最近会话」及 CSV/HTML/ICS、CLI user-export 一致：
        # 新→旧，最上面是出发日期最新的一条
        bullets = [line for line in section.splitlines() if line.startswith("- ")]
        assert "2026-11-20" in bullets[0], bullets
        dates = [line.split("（", 1)[1].split(" ~ ", 1)[0] for line in bullets]
        assert dates == sorted(dates, reverse=True), dates
    finally:
        _cleanup(user)
    print("✓ 用户数据 Markdown 最近行程按出发日期取窗口")


def test_match_snippet_folds_large_multichar_query_in_chunks():
    """多词查询的空白折叠对 >1MB 消息仍可用（分块实现语义不变）。"""
    from webapp import server as server_module

    assert server_module._match_snippet("a b c", "a   b") != ""
    sample = ("a\tb  c\n词" * 150_000) + "尾部"
    assert len(sample) > (1 << 20)
    assert server_module._match_snippet(sample, "a b c") != ""
    assert server_module._match_snippet(sample, "不存在的 词组") == ""
    print("✓ 大消息多词查询空白折叠分块实现可用")
