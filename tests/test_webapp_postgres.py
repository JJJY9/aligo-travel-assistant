"""
Web API + PostgreSQL 后端集成测试（需要真实 PostgreSQL）

CI 中通过 `TEST_POSTGRES_DSN` 自动启用；未提供时跳过。验证 Web 端在
PostgreSQL 长期记忆下的完整读写路径（偏好 / 行程 / 会话元数据 / 状态 / 导出 / 删除），
并确认配置 DSN 后不会静默回退到本地 JSON。

运行：
    TEST_POSTGRES_DSN=postgresql://aligo:aligo@localhost:5432/aligo \\
        pytest tests/test_webapp_postgres.py -q
"""
import json
import os
import sys
import uuid

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)
# 生产默认不信任测试客户端的 Host: testserver（见 _host_allowed）；
# 测试显式启用测试缝
os.environ.setdefault("ALIGO_TEST_CLIENT", "1")

from fastapi.testclient import TestClient

from config_agentscope import UsageTrackingModel
from context import storage
from context.postgres_long_term_memory import PostgresLongTermMemory
from webapp.server import create_app

TEST_POSTGRES_DSN = os.environ.get("TEST_POSTGRES_DSN", "")

pytestmark = pytest.mark.skipif(
    not TEST_POSTGRES_DSN, reason="未设置 TEST_POSTGRES_DSN"
)


def test_postgres_preference_expect_ignores_blank_list_items(monkeypatch):
    """PG 后端 expect 比对与面板可见投影同口径：列表空项不触发 409。"""
    user_id = f"webpg-pref-{uuid.uuid4().hex[:8]}"
    monkeypatch.setitem(storage.STORAGE_CONFIG, "postgres_dsn", TEST_POSTGRES_DSN)
    storage.reset_failure_cache()
    try:
        store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    except Exception as exc:  # noqa: BLE001 - 测试环境无 PG 时跳过
        pytest.skip(f"PostgreSQL 不可用: {exc}")
    try:
        store.save_preference("hotel_brands", ["东航", None])
        store.save_preference(
            "hotel_brands",
            ["东航", "国航"],
            expected_value=["东航"],
        )
        assert store.get_preference("hotel_brands") == ["东航", "国航"]
        with pytest.raises(ValueError):
            store.save_preference(
                "hotel_brands",
                ["南航"],
                expected_value=["别的航司"],
            )
    finally:
        try:
            store.delete_preference("hotel_brands")
        finally:
            store.close()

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
            "content": [
                {"type": "text", "text": json.dumps(_INTENT, ensure_ascii=False)}
            ],
            "usage": {"input_tokens": 6, "output_tokens": 4, "time": 0.05},
        }


def test_webapp_with_postgres_backend(monkeypatch, tmp_path):
    user_id = f"webpg-{uuid.uuid4().hex[:8]}"
    monkeypatch.setitem(storage.STORAGE_CONFIG, "postgres_dsn", TEST_POSTGRES_DSN)
    storage.reset_failure_cache()

    # 先确认 PostgreSQL 可用（不可用时按集成测试惯例跳过）
    try:
        direct = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
        direct.close()
    except Exception as exc:  # noqa: BLE001 - 测试环境无 PG 时跳过
        pytest.skip(f"PostgreSQL 不可用: {exc}")

    # 确认工厂确实返回 PostgreSQL 实现（而不是连接失败后回退 JSON）
    # 回退路径会按 storage_path 落盘：用 tmp_path 而不是相对的 data/memory，
    # 避免失败时把测试数据写进仓库数据根
    probe = storage.create_long_term_memory(user_id, str(tmp_path))
    try:
        assert isinstance(
            probe, PostgresLongTermMemory
        ), "配置 DSN 后应使用 PostgreSQL 后端"
    finally:
        close = getattr(probe, "close", None)
        if callable(close):
            close()

    app = create_app(model=UsageTrackingModel(_FakeModel()))
    client = TestClient(app)
    try:
        # 偏好
        preference = client.put(
            "/api/preferences/home_location",
            json={"user_id": user_id, "value": "北京"},
        )
        assert preference.status_code == 200

        # 行程（手动添加，写入 PG）
        trip = client.post(
            "/api/trips",
            json={
                "user_id": user_id,
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-11-20",
                "end_date": "2026-11-22",
                "purpose": "出差",
            },
        )
        assert trip.status_code == 201
        trip_id = trip.json()["trip_id"]

        # 对话（写入 PG 聊天记录与执行元数据）
        chat = client.post(
            "/api/chat",
            json={"message": "你好", "user_id": user_id, "session_id": "sess-pg-web"},
        )
        assert chat.status_code == 200

        # 会话重命名 / 置顶（PG 元数据表）
        assert (
            client.put(
                "/api/sessions/sess-pg-web/title",
                json={"user_id": user_id, "title": "PG 对话"},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/sessions/sess-pg-web/pin",
                json={"user_id": user_id, "pinned": True},
            ).status_code
            == 200
        )
        # 重复置顶必须幂等：ON CONFLICT DO NOTHING 不返回行，不能误判 404
        assert (
            client.put(
                "/api/sessions/sess-pg-web/pin",
                json={"user_id": user_id, "pinned": True},
            ).status_code
            == 200
        )

        # 归档 / 恢复（PG 归档表）
        assert (
            client.put(
                "/api/sessions/sess-pg-web/archive",
                json={"user_id": user_id, "archived": True},
            ).status_code
            == 200
        )
        # 重复归档同样幂等
        assert (
            client.put(
                "/api/sessions/sess-pg-web/archive",
                json={"user_id": user_id, "archived": True},
            ).status_code
            == 200
        )
        archived_list = client.get(
            "/api/sessions", params={"user_id": user_id, "archived": True}
        ).json()
        assert [item["session_id"] for item in archived_list["sessions"]] == [
            "sess-pg-web"
        ]
        assert archived_list["sessions"][0]["archived"] is True
        active_list = client.get("/api/sessions", params={"user_id": user_id}).json()
        assert active_list["sessions"] == []
        assert active_list["archived_count"] == 1
        assert (
            client.put(
                "/api/sessions/sess-pg-web/archive",
                json={"user_id": user_id, "archived": False},
            ).status_code
            == 200
        )

        status = client.get("/api/status", params={"user_id": user_id}).json()
        assert status["storage"]["long_term"] == "postgres"
        assert status["preferences"]["home_location"] == "北京"
        assert status["trip_count"] == 1
        assert status["trips"][0]["destination"] == "上海"

        sessions = client.get(
            "/api/sessions", params={"user_id": user_id}
        ).json()["sessions"]
        assert sessions
        assert sessions[0]["session_id"] == "sess-pg-web"
        assert sessions[0]["title"] == "PG 对话"
        assert sessions[0]["pinned"] is True

        # 导出与删除
        exported = client.get(
            "/api/sessions/sess-pg-web/export", params={"user_id": user_id}
        )
        assert exported.status_code == 200
        assert "PG 对话" in exported.text
        assert (
            client.delete(f"/api/trips/{trip_id}", params={"user_id": user_id}).status_code
            == 200
        )
        assert (
            client.get("/api/status", params={"user_id": user_id}).json()["trip_count"]
            == 0
        )

        # 删除最后一轮对话（按 id 倒序识别用户 + 助手两条消息）
        turn = client.delete(
            "/api/sessions/sess-pg-web/last-turn", params={"user_id": user_id}
        )
        assert turn.status_code == 200
        assert turn.json()["removed"] == 2
        remaining = client.get(
            "/api/sessions/sess-pg-web", params={"user_id": user_id}
        ).json()["messages"]
        assert remaining == []

        # 删除会话时同步清理归档表
        cleanup_store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
        try:
            cleanup_store.add_chat_message("user", "临时", "sess-arch-cleanup")
            cleanup_store.set_session_archived("sess-arch-cleanup", True)
            assert "sess-arch-cleanup" in cleanup_store.get_archived_sessions()
            cleanup_store.delete_chat_session("sess-arch-cleanup")
            assert "sess-arch-cleanup" not in cleanup_store.get_archived_sessions()
            # clear_history / delete_all 同样清理归档标记
            cleanup_store.add_chat_message("user", "临时2", "sess-arch-clear")
            cleanup_store.set_session_archived("sess-arch-clear", True)
            cleanup_store.clear_history()
            assert cleanup_store.get_archived_sessions() == []
            cleanup_store.add_chat_message("user", "临时3", "sess-arch-delete")
            cleanup_store.set_session_archived("sess-arch-delete", True)
            cleanup_store.delete_all()
            assert cleanup_store.get_archived_sessions() == []
        finally:
            cleanup_store.close()
        print("✓ Web API 在 PostgreSQL 后端下的读写路径")
    finally:
        try:
            cleanup = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
            try:
                cleanup.delete_all()
            finally:
                cleanup.close()
        except Exception:  # noqa: BLE001 - 清理失败不影响测试结论
            pass
        storage.reset_failure_cache()


def test_advisory_lock_reacquired_after_reconnect():
    """连接中断重连后，进程内持有中的 advisory lock 必须在新连接上重新获取。

    会话级锁随旧连接由服务端释放；若重连后不重新获取，重试的读改写会在
    没有互斥保护的情况下执行（并发重复生成 trip_N / 覆盖偏好）。
    """
    user_id = f"pglock-{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)

    def held_lock_count() -> int:
        row = store._fetchone(
            "SELECT count(*) FROM pg_locks "
            "WHERE locktype = 'advisory' AND pid = pg_backend_pid()"
        )
        return int(row[0]) if row else 0

    try:
        with store._advisory_lock(f"aligo-test-{user_id}"):
            assert held_lock_count() >= 1
            # 模拟连接被服务端终止：下一次操作会触发重连与重试
            store._conn.close()
            store.get_preference("home_location")
            assert held_lock_count() >= 1, "重连后未重新获取 advisory lock"
        # 释放后不再持有
        assert held_lock_count() == 0
        print("✓ advisory lock 在重连后重新获取")
    finally:
        store.close()


def test_advisory_lock_reentrant_reacquire_after_reconnect():
    """嵌套持有同一把 advisory lock 时，重连必须按重入计数恢复服务端持有。

    会话级 advisory lock 可重入：重连后只恢复一次时，内层解锁会把整把锁
    释放，外层临界区失去互斥。用另一条连接尝试加锁来验证（持有时拿不到）。
    """
    import psycopg

    user_id = f"pglock-nested-{uuid.uuid4().hex[:8]}"
    lock_name = f"aligo-test-nested-{user_id}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    other = psycopg.connect(TEST_POSTGRES_DSN, autocommit=True, connect_timeout=3)

    def other_can_acquire() -> bool:
        with other.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))", (lock_name,)
            )
            acquired = bool(cursor.fetchone()[0])
            if acquired:
                cursor.execute(
                    "SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (lock_name,)
                )
            return acquired

    try:
        with store._advisory_lock(lock_name):
            with store._advisory_lock(lock_name):
                assert not other_can_acquire()
                store._conn.close()
                store.get_preference("home_location")  # 触发重连 + 按计数重取
                assert not other_can_acquire(), "重连后锁应仍然持有"
            assert not other_can_acquire(), "内层解锁不能把整把锁释放"
        assert other_can_acquire(), "外层解锁后应可被其它连接获取"
        print("✓ advisory lock 重连后按重入计数恢复")
    finally:
        other.close()
        store.close()


def test_update_trip_dedupe_normalizes_single_day_end_date():
    """update_trip 的重复检查与 save_trip_history 同口径（缺返程按出发日）。"""
    user_id = f"pgtrip-{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    try:
        first = store.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-02",
                "end_date": "2026-12-02",
                "purpose": "出差",
            }
        )
        second = store.save_trip_history(
            {
                "origin": "北京",
                "destination": "杭州",
                "start_date": "2026-12-02",
                "purpose": "出差",
            }
        )
        # 无返程日期的行程改成与第一条同路线同日期：应视为重复（与保存同口径）
        with pytest.raises(ValueError, match="已存在相同行程"):
            store.update_trip(second, {"destination": "上海"})
        assert store.update_trip(first, {"purpose": "会议"}) is True
        print("✓ update_trip 单日行程去重口径与保存一致")
    finally:
        store.delete_all()
        store.close()


def test_pg_import_preserves_timestamp_instant():
    """备份恢复：naive 本地时间戳写入 TIMESTAMPTZ 后不能发生时区偏移。

    固定 TZ=Asia/Shanghai 并断言字面量 UTC 时刻：此前期望值用同一
    astimezone 规则现算，UTC 的 CI 上删掉本地化转换仍然通过。"""
    import os
    import time as time_module
    from datetime import datetime, timezone

    from utils.user_import import import_user_data, parse_user_export

    if not hasattr(time_module, "tzset"):
        pytest.skip("当前平台不支持动态时区（time.tzset）")
    previous_tz = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Shanghai"
    time_module.tzset()
    user_id = f"pg_import_{uuid.uuid4().hex[:8]}"
    try:
        store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    except BaseException:
        # 构造失败同样必须恢复进程级 TZ（否则 pytest 进程永久留在东八区）
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        time_module.tzset()
        raise
    try:
        payload = {
            "chat_history": [
                {
                    "role": "user",
                    "content": "历史消息",
                    "session_id": "sess-pg-import",
                    "timestamp": "2026-11-02T08:30:00",
                }
            ]
        }
        sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
        assert errors == []
        counts = import_user_data(store, sections)
        assert counts["messages_added"] == 1

        messages = store.get_chat_history(limit=None, session_id="sess-pg-import")
        assert len(messages) == 1
        parsed = datetime.fromisoformat(messages[0]["timestamp"])
        assert parsed.tzinfo is not None
        # 东八区 08:30 的同一时刻：删掉 naive → 本机时区的本地化会写成
        # 08:30+00:00（UTC 08:30），此处字面量断言即失败
        assert (
            parsed.astimezone(timezone.utc).isoformat()
            == "2026-11-02T00:30:00+00:00"
        )

        # 重复导入幂等
        again = import_user_data(store, sections)
        assert again["messages_added"] == 0 and again["messages_skipped"] == 1
        assert len(store.get_chat_history(limit=None, session_id="sess-pg-import")) == 1
        print("✓ PostgreSQL 备份恢复时间戳保真且幂等")
    finally:
        try:
            store.delete_chat_session("sess-pg-import")
            store.close()
        finally:
            # 清理抛错也不能把进程级 TZ 留在东八区
            if previous_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous_tz
            time_module.tzset()


def test_pg_import_skips_orphan_answer_and_orders_by_timestamp():
    """旧备份恢复：提问命中去重后旧回答不追加；旧消息按时间回到历史位置。"""
    from utils.user_import import import_user_data, parse_user_export

    user_id = f"pg_import_order_{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    session_id = "sess-pg-order"
    try:
        store.add_chat_messages(
            [
                {
                    "role": "user",
                    "content": "帮我规划行程",
                    "session_id": session_id,
                    "timestamp": "2026-11-10T09:00:00+08:00",
                },
                {
                    "role": "assistant",
                    "content": "新回答",
                    "session_id": session_id,
                    "timestamp": "2026-11-10T09:00:05+08:00",
                },
            ],
            dedupe=True,
        )
        payload = {
            "chat_history": [
                {
                    "role": "user",
                    "content": "帮我规划行程",
                    "session_id": session_id,
                    "timestamp": "2026-01-01T09:00:00",
                },
                {
                    "role": "assistant",
                    "content": "旧回答",
                    "session_id": session_id,
                    "timestamp": "2026-01-01T09:00:05",
                },
                {
                    "role": "user",
                    "content": "更早的提问",
                    "session_id": session_id,
                    "timestamp": "2025-12-01T09:00:00",
                },
                {
                    "role": "assistant",
                    "content": "更早的回答",
                    "session_id": session_id,
                    "timestamp": "2025-12-01T09:00:05",
                },
            ]
        }
        sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
        assert errors == []
        counts = import_user_data(store, sections)
        assert counts["messages_added"] == 2, counts
        assert counts["messages_skipped"] == 2, counts
        history = store.get_chat_history(limit=None, session_id=session_id)
        assert [message["content"] for message in history] == [
            "更早的提问",
            "更早的回答",
            "帮我规划行程",
            "新回答",
        ], history
        print("✓ PostgreSQL 恢复跳过旧回答并按时间归位")
    finally:
        store.delete_chat_session(session_id)
        store.close()


def test_pg_import_skips_alternative_answer_local_wins():
    """同一提问的备选回答按本地优先跳过，不产生尾部孤儿回答。"""
    from utils.user_import import import_user_data, parse_user_export

    user_id = f"pg_import_newer_{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    session_id = "sess-pg-newer"
    try:
        store.add_chat_messages(
            [
                {
                    "role": "user",
                    "content": "同一个问题",
                    "session_id": session_id,
                    "timestamp": "2026-01-01T09:00:00+08:00",
                },
                {
                    "role": "assistant",
                    "content": "旧回答",
                    "session_id": session_id,
                    "timestamp": "2026-01-01T09:00:05+08:00",
                },
            ],
            dedupe=True,
        )
        payload = {
            "chat_history": [
                {
                    "role": "user",
                    "content": "同一个问题",
                    "session_id": session_id,
                    "timestamp": "2026-11-02T09:00:00",
                },
                {
                    "role": "assistant",
                    "content": "新回答",
                    "session_id": session_id,
                    "timestamp": "2026-11-02T09:00:05",
                },
            ]
        }
        sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
        assert errors == []
        counts = import_user_data(store, sections)
        assert counts["messages_added"] == 0, counts
        assert counts["messages_skipped"] == 2, counts
        history = store.get_chat_history(limit=None, session_id=session_id)
        assert [message["content"] for message in history] == [
            "同一个问题",
            "旧回答",
        ], history
        print("✓ PostgreSQL 同一提问的备选回答按本地优先跳过")
    finally:
        store.delete_chat_session(session_id)
        store.close()


def test_pg_delete_last_turn_uses_read_order_after_import():
    """恢复更早备份后「最后一轮」按 created_at 认定：编辑/重新生成不误删。"""
    from utils.user_import import import_user_data, parse_user_export

    user_id = f"pg_last_turn_{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    session_id = "sess-pg-last-turn"
    try:
        store.add_chat_messages(
            [
                {
                    "role": "user",
                    "content": "最新提问",
                    "session_id": session_id,
                    "timestamp": "2026-11-10T09:00:00+08:00",
                },
                {
                    "role": "assistant",
                    "content": "最新回答",
                    "session_id": session_id,
                    "timestamp": "2026-11-10T09:00:05+08:00",
                },
            ],
            dedupe=True,
        )
        payload = {
            "chat_history": [
                {
                    "role": "user",
                    "content": "更早的提问",
                    "session_id": session_id,
                    "timestamp": "2026-01-01T09:00:00",
                },
                {
                    "role": "assistant",
                    "content": "更早的回答",
                    "session_id": session_id,
                    "timestamp": "2026-01-01T09:00:05",
                },
            ]
        }
        sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
        assert errors == []
        counts = import_user_data(store, sections)
        assert counts["messages_added"] == 2, counts

        # expect 指向界面上的最后一轮（最新）：必须删除它而不是恢复的旧轮
        assert store.delete_last_turn(session_id, expect="最新提问") == 2
        remaining = store.get_chat_history(limit=None, session_id=session_id)
        assert [message["content"] for message in remaining] == [
            "更早的提问",
            "更早的回答",
        ], remaining
        # 恢复的旧轮此时是界面最后一轮；不传 expect 也删它
        assert store.delete_last_turn(session_id) == 2
        assert store.get_chat_history(limit=None, session_id=session_id) == []
        print("✓ PG 恢复旧备份后 delete_last_turn 与读取顺序一致")
    finally:
        store.delete_chat_session(session_id)
        store.close()


def test_pg_import_inherits_missing_timestamp_from_neighbor():
    """无时间戳的旧备份消息沿用相邻消息时间：回答不会排到提问之前。"""
    from utils.user_import import import_user_data, parse_user_export

    user_id = f"pg_import_naive_{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    session_id = "sess-pg-no-ts"
    try:
        payload = {
            "chat_history": [
                {"role": "user", "content": "无时间戳提问", "session_id": session_id},
                {
                    "role": "assistant",
                    "content": "有时间戳回答",
                    "session_id": session_id,
                    "timestamp": "2020-06-01T10:00:00",
                },
            ]
        }
        sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
        assert errors == []
        counts = import_user_data(store, sections)
        assert counts["messages_added"] == 2, counts
        history = store.get_chat_history(limit=None, session_id=session_id)
        assert [message["role"] for message in history] == [
            "user",
            "assistant",
        ], history
        print("✓ PostgreSQL 无时间戳消息沿用相邻消息时间")
    finally:
        store.delete_chat_session(session_id)
        store.close()


def test_webapp_trips_dedupe_postgres(monkeypatch):
    """真实 PG：去重接口清理历史重复行、只保留最早一条。"""
    import psycopg

    user_id = f"webpg-dedupe-{uuid.uuid4().hex[:8]}"
    monkeypatch.setitem(storage.STORAGE_CONFIG, "postgres_dsn", TEST_POSTGRES_DSN)
    storage.reset_failure_cache()
    try:
        with psycopg.connect(TEST_POSTGRES_DSN) as conn:
            conn.execute("SELECT 1")
    except Exception as exc:  # noqa: BLE001 - 测试环境无 PG 时跳过
        pytest.skip(f"PostgreSQL 不可用: {exc}")

    # save_trip_history 自身按路线 + 日期去重，历史重复只能来自旧版本 /
    # 直接写入的库：这里直接插两行同路线 + 同起止日期模拟历史数据
    with psycopg.connect(TEST_POSTGRES_DSN) as conn:
        for trip_id in ("dup-a", "dup-b"):
            conn.execute(
                "INSERT INTO aligo_trips "
                "(user_id, trip_id, origin, destination, start_date, end_date, purpose) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (
                    user_id,
                    trip_id,
                    "北京",
                    "上海",
                    "2026-01-05",
                    "2026-01-06",
                    "出差",
                ),
            )
    try:
        app = create_app(model=UsageTrackingModel(_FakeModel()))
        client = TestClient(app)

        preview = client.post(
            "/api/trips/dedupe",
            json={"user_id": user_id, "dry_run": True},
        )
        assert preview.status_code == 200, preview.text
        data = preview.json()
        assert data["would_remove"] == 1, data
        assert [entry["trip_id"] for entry in data["duplicates"]] == ["dup-b"]

        applied = client.post(
            "/api/trips/dedupe",
            json={"user_id": user_id, "dry_run": False},
        )
        assert applied.status_code == 200, applied.text
        assert applied.json()["removed"] == 1

        with psycopg.connect(TEST_POSTGRES_DSN) as conn:
            rows = conn.execute(
                "SELECT trip_id FROM aligo_trips WHERE user_id = %s ORDER BY id",
                (user_id,),
            ).fetchall()
        assert [row[0] for row in rows] == ["dup-a"], "只保留最早插入的一条"
        print("✓ PostgreSQL 行程去重（保留最早、只删重复行）")
    finally:
        with psycopg.connect(TEST_POSTGRES_DSN) as conn:
            conn.execute(
                "DELETE FROM aligo_trips WHERE user_id = %s", (user_id,)
            )
            conn.execute(
                "DELETE FROM aligo_trip_counters WHERE user_id = %s", (user_id,)
            )


def test_update_trip_dedupe_normalizes_crlf_and_propagates_purpose():
    """update_trip 的路线比较与 save 同口径（CRLF 归一）；新建行程不写默认目的。"""
    user_id = f"pgtrip-{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    try:
        first = store.save_trip_history(
            {
                "origin": "北京",
                "destination": "A\r\nB",
                "start_date": "2026-12-03",
                "end_date": "2026-12-04",
            }
        )
        second = store.save_trip_history(
            {
                "origin": "北京",
                "destination": "C",
                "start_date": "2026-12-03",
                "end_date": "2026-12-04",
            }
        )
        # 不同换行写法的同一目的地应判重（与 save_trip_history 同口径）
        with pytest.raises(ValueError, match="已存在相同行程"):
            store.update_trip(second, {"destination": "A\nB"})

        trips = {trip["trip_id"]: trip for trip in store.get_trip_history(limit=None)}
        assert trips[first]["purpose"] is None, "未提供目的时不能写默认「旅游」"
        before = trips[second]["timestamp"]
        # 同一行程再次保存（保存路径命中既有行）：timestamp 按保存时刻刷新，
        # 与 JSON _apply_trip_locked 的更新分支一致
        assert (
            store.save_trip_history(
                {
                    "origin": "北京",
                    "destination": "C",
                    "start_date": "2026-12-03",
                    "end_date": "2026-12-04",
                    "purpose": "会议",
                }
            )
            == second
        )
        after = {
            trip["trip_id"]: trip for trip in store.get_trip_history(limit=None)
        }[second]["timestamp"]
        assert after != before, "保存命中既有行时刷新 timestamp（与 JSON 一致）"
        print("✓ PG update_trip CRLF 归一 / 无默认目的 / 时间戳刷新")
    finally:
        store.delete_all()
        store.close()


def test_add_chat_messages_dedupe_normalizes_integer_session_id():
    """批量去重的 session_id 与 JSON 同口径（整数与字符串视为同一会话）。"""
    user_id = f"pgmsg-{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    try:
        first = store.add_chat_messages(
            [{"role": "user", "content": "同一句话", "session_id": 123}],
            dedupe=True,
        )
        second = store.add_chat_messages(
            [{"role": "user", "content": "同一句话", "session_id": "123"}],
            dedupe=True,
        )
        assert first == 1 and second == 0, (first, second)
        print("✓ PG 批量消息去重归一整数 session_id")
    finally:
        store.delete_all()
        store.close()

def test_advisory_lock_serializes_threads_on_same_instance():
    """同一实例多线程共用连接：会话级 advisory lock 之外要有实例锁。"""
    import threading

    user_id = f"pglock-{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    try:
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                barrier.wait(timeout=5)
                store.save_trip_history(
                    {
                        "origin": "北京",
                        "destination": "上海",
                        "start_date": "2026-07-01",
                        "end_date": "2026-07-02",
                    }
                )
            except BaseException as exc:  # noqa: BLE001 - 线程内异常带回主线程
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        assert not errors, errors
        trips = store.get_trip_history(limit=None)
        assert len(trips) == 1, f"同实例并发保存不能插出重复行程: {trips}"
        print("✓ 同实例多线程的行程读改写被实例锁串行化")
    finally:
        store.delete_all()
        store.close()


def test_export_snapshot_retries_after_connection_rebuild(monkeypatch):
    """快照中途连接重建：整体重试而不是返回旧新混合的备份。"""
    from utils.errors import MemoryPersistenceError

    user_id = f"pgexport-{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    try:
        calls = {"n": 0}
        original = store._export_snapshot_queries

        def flaky(start_conn=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise MemoryPersistenceError("连接已重建")
            return original(start_conn)

        monkeypatch.setattr(store, "_export_snapshot_queries", flaky)
        snapshot = store.export_snapshot()
        assert calls["n"] == 2, calls
        assert snapshot["statistics"]["total_messages"] == 0
        print("✓ 导出快照连接重建后整体重试")
    finally:
        store.delete_all()
        store.close()


def test_pg_indexes_point_lookups_and_rollback_predicate():
    """真实 PG：索引覆盖到位、会话点查与导入回滚（含 NULL 会话）语义正确。

    覆盖本轮新增的 (user_id, session_id, id) / INCLUDE 覆盖索引、跨会话
    总结窗口 CTE、单会话标题 / 置顶 / 归档点查与可索引的空安全谓词。
    """
    user_id = f"webpg-index-{uuid.uuid4().hex[:8]}"
    store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    try:
        rows = store._fetchall(
            "SELECT c.relname, i.indisvalid FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = ANY(%s)",
            (
                [
                    "idx_aligo_chat_user_session_id",
                    "idx_aligo_chat_user_created_session",
                    "idx_aligo_pinned_user_time",
                    "idx_aligo_archived_user_time",
                ],
            ),
        )
        valid = {name: ok for name, ok in rows}
        for name in (
            "idx_aligo_chat_user_session_id",
            "idx_aligo_chat_user_created_session",
            "idx_aligo_pinned_user_time",
            "idx_aligo_archived_user_time",
        ):
            assert valid.get(name) is True, rows
        route_rows = store._fetchall(
            "SELECT i.indisvalid FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname = %s",
            ("idx_aligo_trips_user_route",),
        )
        assert route_rows and route_rows[0][0] is True, (
            "路线表达式索引必须创建成功且有效（去重候选查询依赖它）",
            route_rows,
        )
        # 无重复 trip_id 的正常库：唯一索引存在（有重复时退化为 lookup 索引）
        trip_rows = store._fetchall(
            "SELECT c.relname FROM pg_index i "
            "JOIN pg_class c ON c.oid = i.indexrelid "
            "WHERE c.relname IN (%s, %s)",
            ("idx_aligo_trips_user_trip", "idx_aligo_trips_user_trip_lookup"),
        )
        assert trip_rows, "trip_id 唯一索引或退化覆盖索引必须存在"

        store.add_chat_message("user", "会话一", "s1")
        store.add_chat_message("user", "会话二", "s2")
        store.add_chat_message("user", "旧无会话", None)
        window = store.get_chat_history(limit=10, exclude_session_id="s1")
        assert [m["content"] for m in window] == ["旧无会话", "会话二"], window

        assert store.delete_imported_messages(
            [{"session_id": None, "role": "user", "content": "旧无会话"}]
        ) == 1
        assert all(
            m["content"] != "旧无会话" for m in store.get_chat_history()
        ), "NULL 会话的导入回滚必须精确命中所属行"

        store.set_session_title("s1", "自定义标题")
        store.set_session_pinned("s1", True)
        store.set_session_archived("s1", True)
        assert store.get_session_title("s1") == "自定义标题"
        assert store.get_session_title("s2") == ""
        assert store.is_session_pinned("s1") is True
        assert store.is_session_pinned("s2") is False
        assert store.is_session_archived("s1") is True
        assert store.is_session_archived("s2") is False
        print("✓ PG 索引覆盖、会话点查与导入回滚空安全谓词")
    finally:
        try:
            store.delete_all()
        finally:
            store.close()


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_webapp_with_postgres_backend": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_advisory_lock_reacquired_after_reconnect": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_advisory_lock_reentrant_reacquire_after_reconnect": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_update_trip_dedupe_normalizes_single_day_end_date": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_pg_import_preserves_timestamp_instant": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_pg_import_skips_orphan_answer_and_orders_by_timestamp": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_pg_import_skips_alternative_answer_local_wins": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_pg_delete_last_turn_uses_read_order_after_import": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_pg_import_inherits_missing_timestamp_from_neighbor": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_webapp_trips_dedupe_postgres": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_update_trip_dedupe_normalizes_crlf_and_propagates_purpose": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_add_chat_messages_dedupe_normalizes_integer_session_id": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_advisory_lock_serializes_threads_on_same_instance": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_export_snapshot_retries_after_connection_rebuild": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_postgres_preference_expect_ignores_blank_list_items": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
    "test_pg_indexes_point_lookups_and_rollback_predicate": "需要真实 PostgreSQL（TEST_POSTGRES_DSN）",
}

if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    print("该测试需要 TEST_POSTGRES_DSN，请通过 pytest 运行")
    if _DIRECT_RUN_SKIP:
        print(f"直跑未纳入 {len(_DIRECT_RUN_SKIP)} 个用例（需 pytest 专用夹具或真实服务）")
