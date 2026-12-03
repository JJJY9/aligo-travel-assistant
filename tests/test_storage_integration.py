"""
Redis / PostgreSQL 后端集成测试（需要真实服务）

本地运行（先启动服务）：
    docker compose up -d --wait
    TEST_REDIS_URL=redis://localhost:6379/0 \\
    TEST_POSTGRES_DSN=postgresql://aligo:aligo@localhost:5432/aligo \\
    pytest tests/test_storage_integration.py -q

CI 中通过 service 容器 + TEST_REDIS_URL / TEST_POSTGRES_DSN 自动启用；
未提供环境变量时相关用例自动跳过。测试只认 TEST_* 变量：不会误连
开发 / 生产环境里配置的 REDIS_URL / DATABASE_URL（用例会清空用户数据）。

运行：python tests/test_storage_integration.py
"""
import os
import sys
import threading
import uuid

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.errors import MemoryPersistenceError

TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "")
TEST_POSTGRES_DSN = os.environ.get("TEST_POSTGRES_DSN", "")


def _redis_client_or_skip():
    if not TEST_REDIS_URL:
        pytest.skip("未设置 TEST_REDIS_URL")
    import redis

    client = redis.Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    try:
        client.ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Redis 不可用: {exc}")
    return client


def test_redis_short_term_memory():
    client = _redis_client_or_skip()
    from context.short_term_memory import RedisShortTermMemory

    session_id = f"pytest-{uuid.uuid4().hex[:8]}"
    memory = RedisShortTermMemory(
        client, session_id, max_turns=2, ttl_sec=60, user_id="pytest-user"
    )
    for index in range(6):
        role = "user" if index % 2 == 0 else "assistant"
        memory.add_message(role, f"m{index}")

    assert memory.get_statistics()["total_messages"] == 4, "滑动窗口应只保留 2 轮"
    contents = [item["content"] for item in memory.get_recent_context(n_turns=2)]
    assert contents == ["m2", "m3", "m4", "m5"]
    assert client.ttl(memory.key) > 0, "应设置 TTL"

    memory.clear()
    assert memory.get_statistics()["total_messages"] == 0

    # Python strip() 与 Lua %s 的空白字符集不同：全角空格结尾的提问也必须
    # 能按「去掉首尾空白后一致」删除，否则长期记忆已删、短期记忆残留
    memory2 = RedisShortTermMemory(
        client,
        f"pytest-{uuid.uuid4().hex[:8]}",
        max_turns=2,
        ttl_sec=60,
        user_id="pytest-user",
    )
    memory2.add_message("user", "报销标准是多少　")
    memory2.add_message("assistant", "回答")
    assert memory2.truncate_last_turn(expect="报销标准是多少") == 2
    assert memory2.get_statistics()["total_messages"] == 0
    print("✓ Redis 短期记忆（滑动窗口 / TTL / 清空 / 全角空格裁剪）")


def _pg_memory_or_skip():
    if not TEST_POSTGRES_DSN:
        pytest.skip("未设置 TEST_POSTGRES_DSN")
    from context.postgres_long_term_memory import PostgresLongTermMemory

    user_id = f"pytest-{uuid.uuid4().hex[:8]}"
    try:
        return PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN), user_id
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用: {exc}")


def test_redis_truncate_replay_keeps_newer_messages():
    """故障期截断按 cutoff 重放：发起时刻之后其它实例写入的消息不能误删。"""
    client = _redis_client_or_skip()
    from context import short_term_memory as module

    session_id = f"pytest-{uuid.uuid4().hex[:8]}"
    memory = module.RedisShortTermMemory(
        client, session_id, max_turns=10, ttl_sec=60, user_id="pytest-user"
    )
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")

    real_client = memory.client

    class _Toggle:
        def __init__(self):
            self.fail = True

        def __getattr__(self, name):
            attr = getattr(real_client, name)
            if not callable(attr):
                return attr

            def wrapper(*args, **kwargs):
                if self.fail:
                    raise ConnectionError("redis down")
                return attr(*args, **kwargs)

            return wrapper

    toggle = _Toggle()
    memory.client = toggle  # type: ignore[assignment]
    assert memory.truncate_last_turn(expect="Q1") == 2, "故障期先按影子缓存即时生效"
    kinds = [kind for kind, _ in memory._pending_ops]
    # 带 expect 的截断按「删除具体消息」(remove) 登记，不带 expect 才用 cutoff
    assert kinds and kinds[0] in {"truncate", "remove"}, kinds

    import json as _json
    from datetime import datetime, timedelta

    future = (datetime.now() + timedelta(minutes=1)).isoformat()

    real_client.lpush(
        memory.key,
        _json.dumps(
            {
                "role": "user",
                "content": "C-new",
                "timestamp": future,
                "metadata": {},
            },
            ensure_ascii=False,
        ),
    )

    toggle.fail = False
    module._redis_degraded_until = 0.0
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["C-new"], contents
    assert memory.get_statistics()["total_messages"] == 1
    print("✓ Redis 截断重放保留 cutoff 之后的新消息")


def test_pg_delete_last_turn_expect_and_archived_cleanup():
    """PG delete_last_turn：expect 不匹配不删；删空会话清理标题 / 置顶 / 归档。"""
    memory, _ = _pg_memory_or_skip()
    try:
        memory.add_chat_messages(
            [
                {"role": "user", "content": "Q1", "session_id": "s-lt"},
                {"role": "assistant", "content": "A1", "session_id": "s-lt"},
            ]
        )
        memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "2026-12-02",
                "session_id": "s-lt",
            }
        )
        assert memory.set_session_archived("s-lt", True)
        assert memory.set_session_title("s-lt", "旧标题")
        assert memory.set_session_pinned("s-lt", True)
        assert memory.delete_last_turn("s-lt", expect="不匹配") == 0
        assert len(memory.get_chat_history(session_id="s-lt")) == 2
        assert "s-lt" in memory.get_archived_sessions()
        assert memory.delete_last_turn("s-lt", expect="Q1") == 2
        assert memory.get_chat_history(session_id="s-lt") == []
        assert "s-lt" not in memory.get_archived_sessions()
        # 删空会话必须同步清理标题 / 置顶，否则同 ID 重启的新会话沿用旧元数据
        assert "s-lt" not in memory.get_session_titles()
        assert "s-lt" not in memory.get_pinned_sessions()
        # 会话删空后引用它的行程链接也要清空（否则面板留下打不开的链接）
        trips = memory.get_trip_history(limit=None)
        assert trips and not trips[0].get("session_id"), trips
        print("✓ PG delete_last_turn expect 校验与标题 / 置顶 / 归档 / 行程链接清理")
    finally:
        memory.close()


def test_json_delete_last_turn_clears_trip_links_when_emptied():
    """JSON：last-turn 把会话删空时同样清空行程的会话链接。"""
    import tempfile

    from context.long_term_memory import LongTermMemory

    store = LongTermMemory("json-lt-links", tempfile.mkdtemp())
    store.add_chat_messages(
        [
            {"role": "user", "content": "Q1", "session_id": "s-lt2"},
            {"role": "assistant", "content": "A1", "session_id": "s-lt2"},
        ]
    )
    store.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
            "session_id": "s-lt2",
        }
    )
    assert store.delete_last_turn("s-lt2", expect="Q1") == 2
    trips = store.get_trip_history(limit=None)
    assert trips and not trips[0].get("session_id"), trips
    print("✓ JSON delete_last_turn 删空会话时清空行程链接")


def test_trip_cap_default_and_empty_destination_parity():
    """默认行程上限对主写入路径生效；空目的地不计入常去目的地（与 JSON 同口径）。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils import trip_import as trip_import_module

    # 空目的地口径：两后端都不把它计入常去目的地
    parity_pg, _user = _pg_memory_or_skip()
    parity_json = LongTermMemory("json-empty-dest", tempfile.mkdtemp())
    try:
        for store in (parity_pg, parity_json):
            store.save_trip_history(
                {
                    "origin": "北京",
                    "destination": "",
                    "start_date": "2026-12-01",
                }
            )
            store.save_trip_history(
                {
                    "origin": "北京",
                    "destination": "上海",
                    "start_date": "2026-12-02",
                }
            )
            counts = dict(store.get_frequent_destinations(10))
            assert "" not in counts, counts
            assert counts.get("上海") == 1, counts
    finally:
        parity_pg.close()

    # 默认上限：调用方不传 max_total 也要在存储写路径内拦截
    cap_pg, _user2 = _pg_memory_or_skip()
    cap_json = LongTermMemory("json-cap-default", tempfile.mkdtemp())
    original = trip_import_module.MAX_TOTAL_TRIPS
    trip_import_module.MAX_TOTAL_TRIPS = 2
    try:
        for store in (cap_pg, cap_json):
            store.save_trip_history(
                {"origin": "北京", "destination": "上海", "start_date": "2027-01-01"}
            )
            store.save_trip_history(
                {"origin": "北京", "destination": "杭州", "start_date": "2027-01-05"}
            )
            with pytest.raises(ValueError):
                store.save_trip_history(
                    {
                        "origin": "北京",
                        "destination": "广州",
                        "start_date": "2027-01-09",
                    }
                )
            assert len(store.get_trip_history(limit=None)) == 2
    finally:
        trip_import_module.MAX_TOTAL_TRIPS = original
        cap_pg.close()
    print("✓ 默认行程上限与空目的地口径（JSON / PG 一致）")


def test_pg_delete_chat_session_clears_trip_links():
    """PG：删除会话清空行程的会话链接（行程保留）。"""
    memory, _ = _pg_memory_or_skip()
    session_id = f"sess-{uuid.uuid4().hex[:8]}"
    try:
        memory.add_chat_messages(
            [{"role": "user", "content": "Q", "session_id": session_id}]
        )
        trip_id = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "purpose": "出差",
                "session_id": session_id,
            }
        )
        assert memory.delete_chat_session(session_id) == 1
        trips = [
            trip
            for trip in memory.get_trip_history(limit=None)
            if trip.get("trip_id") == trip_id
        ]
        assert trips and trips[0].get("session_id") is None, trips
        print("✓ PG 删除会话清空行程会话链接")
    finally:
        memory.close()


def test_pg_batch_save_matches_sequential():
    """PG 批量保存与逐条保存的最终结果一致（去重 / 未补零日期 / 缺省目的）。"""
    batch, _ = _pg_memory_or_skip()
    from context.postgres_long_term_memory import PostgresLongTermMemory

    sequential_user = f"pytest-{uuid.uuid4().hex[:8]}"
    try:
        sequential = PostgresLongTermMemory(sequential_user, TEST_POSTGRES_DSN)
    except Exception as exc:  # noqa: BLE001 - 无 PG 时跳过
        batch.close()
        pytest.skip(f"PostgreSQL 不可用: {exc}")
    rows = [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        },
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-1",
            "end_date": "2026-12-3",
            "purpose": "客户会议",
        },
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-12-10",
            "purpose": "培训",
        },
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-12-10",
            "end_date": "2026-12-10",
        },
        {
            "origin": "",
            "destination": "广州",
            "start_date": "2026-12-20",
            "end_date": "2026-12-22",
            "purpose": "会议",
            "session_id": "s-1",
        },
        {
            "origin": "",
            "destination": "广州",
            "start_date": "2026-12-20",
            "end_date": "2026-12-22",
        },
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        },
    ]
    try:
        batch_counts = batch.save_trip_histories([dict(row) for row in rows])
        sequential_counts = [0, 0]
        for row in rows:
            before = len(sequential.get_trip_history(limit=None))
            sequential.save_trip_history(dict(row))
            created = len(sequential.get_trip_history(limit=None)) > before
            sequential_counts[0 if created else 1] += 1

        keys = (
            "trip_id",
            "origin",
            "destination",
            "start_date",
            "end_date",
            "purpose",
            "session_id",
        )

        def snapshot(store):
            return [
                {key: trip.get(key) for key in keys}
                for trip in store.get_trip_history(limit=None)
            ]

        assert batch_counts == tuple(sequential_counts), (
            batch_counts,
            sequential_counts,
        )
        assert snapshot(batch) == snapshot(sequential)
        assert (
            batch.get_statistics()["total_trips"]
            == sequential.get_statistics()["total_trips"]
        )
        print("✓ PG 批量保存与逐条保存结果一致")
    finally:
        batch.close()
        sequential.close()


def test_pg_and_json_trip_saves_match():
    """同一批行程在 PostgreSQL 与 JSON 后端的批量保存结果一致。"""
    memory, _ = _pg_memory_or_skip()
    import tempfile

    from context.long_term_memory import LongTermMemory

    json_store = LongTermMemory("json-parity", tempfile.mkdtemp())
    rows = [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        },
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-1",
            "end_date": "2026-12-3",
            "purpose": "客户会议",
        },
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-12-10",
            "purpose": "培训",
        },
        {
            "origin": "",
            "destination": "广州",
            "start_date": "2026-12-20",
            "end_date": "2026-12-22",
            "purpose": "会议",
            "session_id": "s-1",
        },
        {
            "origin": "",
            "destination": "广州",
            "start_date": "2026-12-20",
            "end_date": "2026-12-22",
            "purpose": "会议",
            "session_id": "s-1",
        },
    ]
    try:
        pg_counts = memory.save_trip_histories([dict(row) for row in rows])
        json_counts = json_store.save_trip_histories([dict(row) for row in rows])
        assert pg_counts == json_counts, (pg_counts, json_counts)

        keys = (
            "trip_id",
            "origin",
            "destination",
            "start_date",
            "end_date",
            "purpose",
            "session_id",
        )

        def snapshot(store):
            return [
                {key: trip.get(key) for key in keys}
                for trip in store.get_trip_history(limit=None)
            ]

        assert snapshot(memory) == snapshot(json_store)
        assert (
            memory.get_statistics()["total_trips"]
            == json_store.get_statistics()["total_trips"]
        )
        # 同数量的城市顺序取决于数据库排序规则：按语义（城市 → 次数）比较
        assert dict(memory.get_frequent_destinations(10)) == dict(
            json_store.get_frequent_destinations(10)
        )
        # JSON 后端同数量按城市名排序（与 PostgreSQL ORDER BY 同口径）
        json_frequent = json_store.get_frequent_destinations(10)
        assert json_frequent == sorted(
            json_frequent, key=lambda item: (-item[1], item[0])
        ), json_frequent
        # uid_token 双后端一致：每条新行程都有合法 token，编辑日期后不变，
        # 导出 UID 因 token 分支保持稳定（真实 PG 列 + JSON 字段）
        from utils.trip_export import normalized_uid_token, render_trip_ics

        def uid_of(store, trip):
            text = render_trip_ics(trip, "json-parity")
            return next(line for line in text.splitlines() if line.startswith("UID:"))

        for store in (memory, json_store):
            trips = store.get_trip_history(limit=None)
            assert trips and all(
                normalized_uid_token(trip.get("uid_token")) for trip in trips
            ), [trip.get("uid_token") for trip in trips]
            target = trips[0]
            before_uid = uid_of(store, target)
            token = target["uid_token"]
            assert store.update_trip(
                target["trip_id"],
                {"start_date": "2027-01-05", "end_date": "2027-01-06"},
            )
            updated = next(
                trip
                for trip in store.get_trip_history(limit=None)
                if trip.get("trip_id") == target["trip_id"]
            )
            assert updated["uid_token"] == token, "编辑日期不得更换 token"
            assert uid_of(store, updated) == before_uid, "编辑后日历 UID 必须稳定"
        print("✓ JSON / PG 批量保存结果一致（含 uid_token 稳定性）")
    finally:
        memory.close()


def test_trip_cap_enforced_inside_write_path_and_legacy_id_repaired():
    """新增上限在存储写锁内生效（去重更新不占额度）；旧行缺 trip_id 时补发。"""
    memory, _ = _pg_memory_or_skip()
    import tempfile

    from context.long_term_memory import LongTermMemory

    json_store = LongTermMemory("json-cap", tempfile.mkdtemp())
    base = {
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-01",
        "end_date": "2026-12-03",
        "purpose": "出差",
    }
    try:
        for store in (memory, json_store):
            store.save_trip_history(dict(base), max_total=2)
            store.save_trip_history(
                {**base, "destination": "杭州", "start_date": "2026-12-10"},
                max_total=2,
            )
            # 去重命中（更新既有行程）不受上限影响
            store.save_trip_history(
                {**base, "purpose": "客户会议"}, max_total=2
            )
            # 第三条新行程在写路径内被拒（锁外预检挡不住并发创建）
            try:
                store.save_trip_history(
                    {**base, "destination": "广州", "start_date": "2026-12-20"},
                    max_total=2,
                )
            except ValueError as exc:
                assert "上限" in str(exc), exc
            else:
                raise AssertionError("超过上限的新行程必须被拒绝")
            assert len(store.get_trip_history(limit=None)) == 2

        # 旧数据缺口 trip_id：写盘后重读（save 的 _locked_mutation 会重载
        # 磁盘，只在内存里 pop 会被覆盖），去重命中时补发编号
        import json as _json
        from pathlib import Path as _Path

        data_path = _Path(json_store.db_path)
        raw = _json.loads(data_path.read_text(encoding="utf-8"))
        for trip in raw.get("trip_history", []):
            if str(trip.get("destination")) == "上海":
                trip.pop("trip_id", None)
        data_path.write_text(
            _json.dumps(raw, ensure_ascii=False), encoding="utf-8"
        )
        reopened = LongTermMemory("json-cap", str(data_path.parent))
        repaired = reopened.save_trip_history(dict(base), max_total=2)
        assert repaired, "旧行去重命中后必须返回可用的 trip_id"
        stored = reopened.get_trip_history(limit=None)
        matched = [
            trip
            for trip in stored
            if str(trip.get("trip_id")) == repaired
        ]
        assert matched, (repaired, stored)
        print("✓ 行程上限在写路径内生效且旧行补发 trip_id")
    finally:
        memory.close()


def test_pg_update_trip_normalizes_unpadded_dates():
    """update_trip 的重复检测与 save_trip_history 同一口径（未补零日期）。"""
    memory, _ = _pg_memory_or_skip()
    try:
        trip_1 = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "purpose": "出差",
            }
        )
        trip_2 = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "杭州",
                "start_date": "2026-12-05",
                "purpose": "出差",
            }
        )
        assert trip_1 and trip_2 and trip_1 != trip_2
        # 历史行可能是未补零写法：写入后用补零写法更新另一条为同一天，
        # 必须判重复（SQL 等值比较会漏掉这种写法差异）
        assert memory.update_trip(trip_2, {"start_date": "2026-12-8"}) is True
        with pytest.raises(ValueError):
            memory.update_trip(
                trip_1, {"destination": "杭州", "start_date": "2026-12-08"}
            )
        print("✓ PG update_trip 未补零日期的重复检测")
    finally:
        memory.close()


def test_pg_add_chat_turn_guard_vetoes_write():
    """PG add_chat_turn：落库守卫返回 False（会话刚被删除）时整轮不写入。"""
    memory, _ = _pg_memory_or_skip()
    try:
        assert (
            memory.add_chat_turn(
                "已删除会话的提问", "回答", "s-veto", should_commit=lambda: False
            )
            is False
        )
        assert memory.get_chat_history(session_id="s-veto") == []
        print("✓ PG add_chat_turn 落库守卫否决整轮写入")
    finally:
        memory.close()


def test_pg_add_chat_turn_writes_pair_in_one_transaction():
    """PG add_chat_turn：用户 + 助手同一事务写入，会话历史完整成对。"""
    memory, _ = _pg_memory_or_skip()
    try:
        memory.add_chat_turn("去北京出差", "已为你规划行程", "s-turn")
        history = memory.get_chat_history(session_id="s-turn")
        assert [item["role"] for item in history] == ["user", "assistant"]
        assert [item["content"] for item in history] == [
            "去北京出差",
            "已为你规划行程",
        ]
        print("✓ PG add_chat_turn 整轮事务写入")
    finally:
        memory.close()


def test_pg_add_chat_turn_waits_for_session_meta_lock():
    """并发删除持会话元数据锁时，add_chat_turn 阻塞到删除提交后才判守卫。"""
    memory_a, user_id = _pg_memory_or_skip()
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory_b = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    lock_key = f"aligo:session_meta:{user_id}"
    session_id = "s-lock-order"
    try:
        assert memory_a.add_chat_turn("旧问", "旧答", session_id) is True

        b_locked = threading.Event()
        allow_delete = threading.Event()
        a_done = threading.Event()
        state = {"deleted": False}
        result: list[bool] = []

        def delete_with_lock():
            with memory_b._conn.transaction(), memory_b._conn.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,)
                )
                b_locked.set()
                assert allow_delete.wait(10)
                cursor.execute(
                    "DELETE FROM aligo_chat_messages "
                    "WHERE user_id = %s AND session_id = %s",
                    (user_id, session_id),
                )
                state["deleted"] = True
            # 事务在此提交：会话元数据锁释放，阻塞的 add_chat_turn 才能继续

        def guard():
            return not state["deleted"]

        def write_turn():
            result.append(
                memory_a.add_chat_turn(
                    "新问", "新答", session_id, should_commit=guard
                )
            )
            a_done.set()

        delete_thread = threading.Thread(target=delete_with_lock)
        delete_thread.start()
        assert b_locked.wait(10), "删除线程未拿到会话元数据锁"
        write_thread = threading.Thread(target=write_turn)
        write_thread.start()
        # 删除事务持锁期间落库必须阻塞：守卫不能在删除提交前执行
        assert not a_done.wait(0.5), "add_chat_turn 必须在会话元数据锁上等待"
        allow_delete.set()
        write_thread.join(10)
        delete_thread.join(10)
        assert not write_thread.is_alive() and not delete_thread.is_alive()
        assert result == [False], "会话已删除，在途落库必须被否决"
        assert memory_a.get_chat_history(session_id=session_id) == []
        print("✓ PG add_chat_turn 阻塞到并发删除提交后")
    finally:
        memory_a.close()
        memory_b.close()


def test_pg_chat_turn_waits_out_long_import_lock():
    """长导入事务持 chat_messages 锁超过默认 3s lock_timeout 时，单轮
    写入按事务内放宽的等锁预算等待并成功，而不是整轮回答被丢弃。"""
    import time

    memory, user_id = _pg_memory_or_skip()
    from context.postgres_long_term_memory import PostgresLongTermMemory

    holder_memory = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    lock_key = f"aligo:chat_messages:{user_id}"
    holder_locked = threading.Event()
    allow_commit = threading.Event()

    def hold_lock():
        with holder_memory._conn.transaction(), holder_memory._conn.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,)
            )
            holder_locked.set()
            assert allow_commit.wait(15)
        # 事务在此提交：chat_messages 锁释放

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert holder_locked.wait(10), "持锁线程未拿到 chat_messages 锁"
        # 持锁 4.5s：默认连接级 lock_timeout=3s 会让旧实现在 3s 处失败
        threading.Timer(4.5, allow_commit.set).start()
        started = time.monotonic()
        assert memory.add_chat_turn("问", "答", "s-wait-lock") is True
        elapsed = time.monotonic() - started
        assert elapsed >= 4.0, f"未按放宽预算等待：{elapsed:.1f}s"
        assert len(memory.get_chat_history(session_id="s-wait-lock")) == 2
        print("✓ PG 单轮写入等待长导入锁（超过默认 3s 预算）")
    finally:
        allow_commit.set()
        holder.join(15)
        holder_memory.close()
        memory.close()


def test_pg_chat_turn_waits_out_long_session_meta_lock():
    """长删除事务持会话元数据锁超过默认 3s 时，单轮写入按事务内放宽的
    预算等待并成功：等锁预算必须在事务第一把锁之前生效。"""
    import time

    memory, user_id = _pg_memory_or_skip()
    from context.postgres_long_term_memory import PostgresLongTermMemory

    holder_memory = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    lock_key = f"aligo:session_meta:{user_id}"
    holder_locked = threading.Event()
    allow_commit = threading.Event()

    def hold_lock():
        with holder_memory._conn.transaction(), holder_memory._conn.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,)
            )
            holder_locked.set()
            assert allow_commit.wait(15)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert holder_locked.wait(10), "持锁线程未拿到 session_meta 锁"
        threading.Timer(4.5, allow_commit.set).start()
        started = time.monotonic()
        assert memory.add_chat_turn("问", "答", "s-meta-wait") is True
        elapsed = time.monotonic() - started
        assert elapsed >= 4.0, f"未按放宽预算等待：{elapsed:.1f}s"
        assert len(memory.get_chat_history(session_id="s-meta-wait")) == 2
        print("✓ PG 单轮写入等待长会话元数据锁（超过默认 3s 预算）")
    finally:
        allow_commit.set()
        holder.join(15)
        holder_memory.close()
        memory.close()


def test_pg_add_chat_messages_waits_out_long_lock():
    """批量导入与单条 / 单轮共用 30s 等锁预算：长持锁方 4.5s 时导入
    等待后成功，而不是在连接级 3s 处失败。"""
    import time

    memory, user_id = _pg_memory_or_skip()
    from context.postgres_long_term_memory import PostgresLongTermMemory

    holder_memory = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    lock_key = f"aligo:chat_messages:{user_id}"
    holder_locked = threading.Event()
    allow_commit = threading.Event()

    def hold_lock():
        with holder_memory._conn.transaction(), holder_memory._conn.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,)
            )
            holder_locked.set()
            assert allow_commit.wait(15)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    try:
        assert holder_locked.wait(10), "持锁线程未拿到 chat_messages 锁"
        threading.Timer(4.5, allow_commit.set).start()
        started = time.monotonic()
        added = memory.add_chat_messages(
            [
                {
                    "role": "user",
                    "content": "批量导入等待长锁",
                    "session_id": "s-batch-wait",
                }
            ],
            dedupe=True,
        )
        elapsed = time.monotonic() - started
        assert added == 1, added
        assert elapsed >= 4.0, f"未按放宽预算等待：{elapsed:.1f}s"
        print("✓ PG 批量导入等待长锁（超过默认 3s 预算）")
    finally:
        allow_commit.set()
        holder.join(15)
        holder_memory.close()
        memory.close()


def test_pg_session_meta_waiters_share_wait_budget():
    """同一把 session_meta 锁的所有等待方（标题 / 删除最后一轮 / 整会话
    删除）与写入共用 30s 等锁预算：持锁 4.2s 时各自等待后成功，而不是
    在连接级 3s 处 503。"""
    import time

    memory, user_id = _pg_memory_or_skip()
    from context.postgres_long_term_memory import PostgresLongTermMemory

    assert memory.add_chat_turn("问", "答", "s-meta-budget") is True
    lock_key = f"aligo:session_meta:{user_id}"

    def with_hold(call):
        holder_memory = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
        locked = threading.Event()
        release = threading.Event()

        def hold():
            with holder_memory._conn.transaction(), holder_memory._conn.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,)
                )
                locked.set()
                release.wait(15)

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            assert locked.wait(10), "持锁线程未拿到 session_meta 锁"
            threading.Timer(4.2, release.set).start()
            started = time.monotonic()
            result = call()
            elapsed = time.monotonic() - started
            assert elapsed >= 3.8, f"未按放宽预算等待：{elapsed:.1f}s"
            return result
        finally:
            release.set()
            holder.join(15)
            holder_memory.close()

    try:
        assert with_hold(
            lambda: memory.set_session_title("s-meta-budget", "标题")
        ) is True
        assert with_hold(
            lambda: memory.delete_last_turn("s-meta-budget", expect="问")
        ) == 2
        # 会话已删空：整会话删除无需再删行，但仍须等待锁而不是 3s 失败
        assert with_hold(
            lambda: memory.delete_chat_session("s-meta-budget")
        ) == 0
        print("✓ PG session_meta 等待方共享 30s 等锁预算")
    finally:
        memory.close()


def test_pg_delete_all_resets_trip_counters():
    """PG delete_all：行程编号计数器一并删除（重新从 trip_1 开始）。"""
    memory, _ = _pg_memory_or_skip()
    try:
        first = memory.save_trip_history(
            {"origin": "北京", "destination": "上海", "start_date": "2027-01-01"}
        )
        assert first, "首次保存应返回 trip_id"
        memory.delete_all()
        second = memory.save_trip_history(
            {"origin": "北京", "destination": "上海", "start_date": "2027-01-05"}
        )
        assert second == first, "delete_all 后编号计数器必须清零（与 JSON 后端一致）"
        print("✓ PG delete_all 清零行程编号计数器")
    finally:
        memory.close()


def test_json_preference_cap_covers_append_and_helpers(monkeypatch):
    """JSON 后端 append_preference / add_hotel_brand / add_airline 新建类型
    同样受上限约束（此前只有 save_preference 复核，可绕过后导出永久 413）。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils import user_import as user_import_module

    monkeypatch.setattr(user_import_module, "_MAX_PREFERENCES", 3)
    store = LongTermMemory(f"json-pref-cap-{uuid.uuid4().hex[:8]}", tempfile.mkdtemp())
    store.save_preference("p_a", "1")
    store.save_preference("p_b", "2")
    store.save_preference("p_c", "3")
    with pytest.raises(ValueError):
        store.save_preference("p_d", "4")
    with pytest.raises(ValueError):
        store.append_preference("p_e", "5")
    with pytest.raises(ValueError):
        store.add_hotel_brand("汉庭")
    with pytest.raises(ValueError):
        store.add_airline("东航")
    # 既有类型的保存 / 追加不受上限影响
    store.save_preference("p_a", "9")
    store.append_preference("p_a", "10")
    assert set(store.get_preference()) == {"p_a", "p_b", "p_c"}
    print("✓ JSON 偏好上限覆盖 append / 酒店品牌 / 航司的新建分支")


def test_json_preference_append_deduplicates_unicode_equivalents():
    """JSON 后端 append_preference / add_hotel_brand 按 Unicode 等价去重。

    全角 / 大小写 / 尾随空白 / 零宽变体不应在列表里堆出重复条目（落库
    保留首次出现的原文）。
    """
    import tempfile

    from context.long_term_memory import LongTermMemory

    store = LongTermMemory(f"json-pref-uni-{uuid.uuid4().hex[:8]}", tempfile.mkdtemp())
    store.append_preference("hotel_brands", "汉庭")
    store.append_preference("hotel_brands", "汉庭 ")
    store.append_preference("hotel_brands", "汉​庭")
    assert store.get_preference("hotel_brands") == ["汉庭"]

    store.append_preference("airlines", "Hilton")
    store.append_preference("airlines", "Ｈｉｌｔｏｎ")
    store.append_preference("airlines", "hilton")
    assert store.get_preference("airlines") == ["Hilton"]

    store.add_hotel_brand("如家")
    store.add_hotel_brand("如家 ")
    assert store.get_preference("hotel_brands") == ["汉庭", "如家"]
    print("✓ JSON 偏好追加按 Unicode 等价去重")


def test_json_add_brand_rejects_oversized_merge():
    """add_hotel_brand / add_airline 合并后同样受单值上限约束（与
    save_preference / PG 后端同口径）：超限抛 ValueError 且不落盘。"""
    import tempfile

    from context.long_term_memory import LongTermMemory

    store = LongTermMemory(f"json-pref-size-{uuid.uuid4().hex[:8]}", tempfile.mkdtemp())
    chunk = "品" * 400
    for index in range(24):
        store.add_hotel_brand(f"{chunk}{index:04d}")
    brands = store.get_preference("hotel_brands")
    assert len(brands) == 24, brands
    with pytest.raises(ValueError, match="偏好值过大"):
        store.add_hotel_brand(f"{chunk}9999")
    reloaded = store.get_preference("hotel_brands")
    assert len(reloaded) == 24 and all(
        not str(item).endswith("9999") for item in reloaded
    ), "超限追加必须整次拒绝，不能留下半写入的列表"
    print("✓ add_hotel_brand 合并后校验单值上限")


def test_json_write_entry_rejects_unmanageable_type_and_blank_value():
    """存储写入口是直连调用方的最后一道守卫：不可寻址类型 / 空值直接拒绝。

    此前 JSON 后端「写入成功」后在下次加载静默丢弃（生成迁移备份），
    PG 后端则留下永久脏键——调用方看到成功、偏好实际不存在或无法管理。
    """
    import tempfile

    from context.long_term_memory import LongTermMemory

    directory = tempfile.mkdtemp()
    user_id = f"json-pref-guard-{uuid.uuid4().hex[:8]}"
    store = LongTermMemory(user_id, directory)
    for pref_type, value in (
        ("bad/key", "x"),
        (".", "x"),
        ("k" * 65, "x"),
        ("home_location", ""),
        ("home_location", []),
        ("home_location", None),
    ):
        with pytest.raises(ValueError):
            store.save_preference(pref_type, value)
    with pytest.raises(ValueError):
        store.append_preference("bad/key", "x")
    # 空白值 append 是 no-op（与既有「空列表追加为零操作」一致），不落库
    assert store.append_preference("home_location", "   ") == []
    assert store.get_preference() == {}
    assert not os.path.exists(
        os.path.join(directory, f"{user_id}.json.migrate-backup")
    ), "拒绝的写入不能落盘触发迁移备份"
    # 向既有列表追加空值是 no-op（不抛错、不新增假值）
    store.save_preference("airlines", "东航")
    store.append_preference("airlines", "  ")
    assert store.get_preference("airlines") == ["东航"]
    # 合并入口 add_hotel_brand / add_airline 对空品牌同样 no-op：落库
    # [""] / [null] 会在下次加载被整条丢弃并把偏好「静默弄丢」
    store.add_hotel_brand("")
    store.add_hotel_brand("   ")
    store.add_hotel_brand(None)  # type: ignore[arg-type]
    store.add_airline("")
    store.add_airline(None)  # type: ignore[arg-type]
    assert store.get_preference() == {"airlines": ["东航"]}
    assert not os.path.exists(
        os.path.join(directory, f"{user_id}.json.migrate-backup")
    ), "空品牌不能落盘触发迁移备份"
    print("✓ JSON 存储写入口拒绝不可寻址类型 / 空值")


def test_json_migration_drops_blank_preference_values():
    """历史文件里的空值偏好（null / 空白串）在加载时丢弃。

    空值 = 未设置：面板 / 状态接口不可见却占用类型上限名额，面板无行可删。
    """
    import json
    import tempfile

    from context.long_term_memory import LongTermMemory

    directory = tempfile.mkdtemp()
    user_id = f"json-pref-blank-{uuid.uuid4().hex[:8]}"
    with open(
        os.path.join(directory, f"{user_id}.json"), "w", encoding="utf-8"
    ) as handle:
        json.dump(
            {
                "preferences": [
                    {"type": "home_location", "value": None},
                    {"type": "meal_preference", "value": "   "},
                    {"type": "ok", "value": "北京"},
                ]
            },
            handle,
            ensure_ascii=False,
        )
    store = LongTermMemory(user_id, directory)
    assert store.get_preference() == {"ok": "北京"}
    print("✓ 加载时丢弃空值偏好条目")


def test_json_migration_drops_unmanageable_preference_types():
    """面板 / CLI 无法寻址的偏好类型在加载时丢弃。

    空串 / 含 "/" 的键在面板路径里 404，控制字符或原始长度 >64 的键
    422：用户既改不了也删不掉，却永久占用类型上限名额（满额后新增一律
    409，只能手改数据文件）。读入时与 Web / CLI 的类型校验同口径丢弃。
    """
    import json
    import tempfile

    from context.long_term_memory import LongTermMemory

    directory = tempfile.mkdtemp()
    user_id = f"json-pref-type-{uuid.uuid4().hex[:8]}"
    with open(
        os.path.join(directory, f"{user_id}.json"), "w", encoding="utf-8"
    ) as handle:
        json.dump(
            {
                "preferences": [
                    {"type": "", "value": "空键"},
                    {"type": "   ", "value": "纯空白"},
                    {"type": "line\nbreak", "value": "控制字符"},
                    {"type": "a" * 65, "value": "超长"},
                    {"type": "slash/type", "value": "斜杠"},
                    {"type": "ok", "value": "北京"},
                ]
            },
            handle,
            ensure_ascii=False,
        )
    store = LongTermMemory(user_id, directory)
    assert store.get_preference() == {"ok": "北京"}
    print("✓ 加载时丢弃无法管理的偏好类型")


def test_pg_preference_cap_serializes_across_types(monkeypatch):
    """用户级写锁：A 持锁复核上限期间，另一个实例的新类型写入必须等待，
    不能读到「上限减一」后各自插入。"""
    import time

    memory, user_id = _pg_memory_or_skip()
    from context.postgres_long_term_memory import PostgresLongTermMemory
    from utils import user_import as user_import_module

    monkeypatch.setattr(user_import_module, "_MAX_PREFERENCES", 3)
    other = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    try:
        memory.save_preference("cap_type_a", "1")
        memory.save_preference("cap_type_b", "2")

        original = memory._enforce_preference_cap
        reached = threading.Event()
        release = threading.Event()

        def slow_cap(pref_type):
            result = original(pref_type)
            reached.set()
            release.wait(5)
            return result

        # 让 A 在「复核通过、INSERT 之前」停住：没有用户级锁时 B 会在此期间
        # 完成插入（越过上限）；有锁时 B 必须等在锁上
        monkeypatch.setattr(memory, "_enforce_preference_cap", slow_cap)
        results: list[tuple[str, object]] = []

        def worker_a():
            try:
                memory.save_preference("cap_type_c", "x")
                results.append(("a", "ok"))
            except ValueError as exc:
                results.append(("a", exc))

        def worker_b():
            reached.wait(5)
            try:
                other.save_preference("cap_type_d", "y")
                results.append(("b", "ok"))
            except (ValueError, MemoryPersistenceError) as exc:
                # 等锁超时（55P03）同样证明用户级锁生效；CI 调度慢时 B 可能
                # 等不到 A 释放就按持久化失败退出，不能当成用例失败
                results.append(("b", exc))

        thread_a = threading.Thread(target=worker_a)
        thread_b = threading.Thread(target=worker_b)
        thread_a.start()
        assert reached.wait(5), "A 未进入上限复核"
        thread_b.start()
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and not results:
            time.sleep(0.02)
        # B 在窗口内等锁超时（55P03）不构成失败（见 worker_b 注释），
        # 只禁止它成功写入；严格断言会与本用例宣称的容忍自相矛盾，
        # 主线程被调度暂停超过 lock_timeout 时假失败
        assert not any(
            name == "b" and item == "ok" for name, item in results
        ), f"A 持锁期间 B 不应完成写入：{results}"
        release.set()
        thread_a.join(10)
        thread_b.join(10)
        assert ("a", "ok") in results, results
        assert any(
            name == "b" and isinstance(item, (ValueError, MemoryPersistenceError))
            for name, item in results
        ), results
        assert len(memory.get_preference()) == 3
        print("✓ PG 偏好上限在不同类型的并发新增之间仍然成立")
    finally:
        other.close()
        memory.close()


def test_pg_batch_save_session_id_none_semantics():
    """批量恢复：session_id 键存在且为 None 时清除关联，键缺失保留原值（与 JSON 同口径）。"""
    memory, _ = _pg_memory_or_skip()
    try:
        base = {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-05",
            "session_id": "s-dead",
        }
        memory.save_trip_history(dict(base))
        created, updated = memory.save_trip_histories(
            [{**base, "session_id": None}]
        )
        assert (created, updated) == (0, 1), (created, updated)
        trips = memory.get_trip_history(limit=None)
        assert len(trips) == 1, trips
        assert trips[0]["session_id"] is None, (
            "显式 None 必须清除被删除会话的关联（COALESCE 会把它当未提供）"
        )

        keep = {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-06",
            "session_id": "s-keep",
        }
        memory.save_trip_history(dict(keep))
        without_key = {
            key: value for key, value in keep.items() if key != "session_id"
        }
        created, updated = memory.save_trip_histories([without_key])
        assert (created, updated) == (0, 1), (created, updated)
        by_date = {
            trip["start_date"]: trip for trip in memory.get_trip_history(limit=None)
        }
        assert by_date["2026-12-06"]["session_id"] == "s-keep", (
            "键缺失时必须保留原关联"
        )
        print("✓ PG 批量保存 session_id 显式 None / 缺失语义与 JSON 一致")
    finally:
        memory.close()


def test_pg_export_snapshot_matches_lists():
    """PG 导出一致性快照：统计与列表来自同一事务版本。"""
    memory, _ = _pg_memory_or_skip()
    try:
        memory.add_chat_message("user", "Q", "s-snap")
        memory.add_chat_message("assistant", "A", "s-snap")
        memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-30",
                "end_date": "2026-12-31",
            }
        )
        snapshot = memory.export_snapshot()
        assert len(snapshot["chat_history"]) == 2
        assert snapshot["statistics"]["total_messages"] == 2
        assert len(snapshot["trip_history"]) == 1
        assert snapshot["statistics"]["total_trips"] == 1
        assert snapshot["statistics"]["frequent_destinations"] == {"上海": 1}
        print("✓ PG 导出快照与列表一致")
    finally:
        memory.close()


def test_pg_batch_save_preserves_trip_id_and_timestamp():
    """PG 批量恢复沿用备份 trip_id / timestamp；编号冲突时退回新编号。"""
    memory, _ = _pg_memory_or_skip()
    try:
        base = {
            "origin": "北京",
            "destination": "济南",
            "start_date": "2026-12-11",
            "end_date": "2026-12-12",
            "purpose": "会议",
            "trip_id": "trip_7",
            "timestamp": "2025-06-01T08:30:00+08:00",
        }
        assert memory.save_trip_histories([dict(base)]) == (1, 0)
        trips = {
            trip["destination"]: trip
            for trip in memory.get_trip_history(limit=None)
        }
        assert trips["济南"]["trip_id"] == "trip_7", "未占用的备份编号要沿用"
        assert "2025-06-01" in trips["济南"]["timestamp"], "备份时间戳要保留"

        clash = {
            "origin": "北京",
            "destination": "青岛",
            "start_date": "2026-12-13",
            "end_date": "2026-12-14",
            "trip_id": "trip_7",
        }
        assert memory.save_trip_histories([clash]) == (1, 0)
        trips = {
            trip["destination"]: trip
            for trip in memory.get_trip_history(limit=None)
        }
        assert trips["青岛"]["trip_id"] != "trip_7", "冲突的备份编号不能复用"
        ids = [trip["trip_id"] for trip in memory.get_trip_history(limit=None)]
        assert len(ids) == len(set(ids)), ids

        new_id = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "银川",
                "start_date": "2026-12-20",
                "end_date": "2026-12-21",
            }
        )
        assert int(new_id.split("_")[1]) > 7, "编号水位按沿用的备份编号抬高"
        print("✓ PG 批量恢复保留 trip_id / 时间戳并拒绝编号冲突")
    finally:
        memory.close()


def test_pg_save_trip_histories_counts_mixed_batch():
    """PG 批量保存：created/updated 计数正确，批内去重且缺省目的保留原值。"""
    memory, _ = _pg_memory_or_skip()
    try:
        base = {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "purpose": "客户会议",
        }
        memory.save_trip_history(dict(base))
        without_purpose = {key: value for key, value in base.items() if key != "purpose"}
        new_trip = {
            **base,
            "destination": "杭州",
            "start_date": "2026-12-02",
            "purpose": "会议",
        }
        new_without_purpose = {
            key: value for key, value in new_trip.items() if key != "purpose"
        }
        created, updated = memory.save_trip_histories(
            [without_purpose, new_trip, new_without_purpose]
        )
        assert (created, updated) == (1, 2), (created, updated)
        trips = {
            trip["destination"]: trip for trip in memory.get_trip_history(limit=None)
        }
        assert trips["上海"]["purpose"] == "客户会议", "缺省目的不能覆盖已有目的"
        assert trips["杭州"]["purpose"] == "会议", "批内重复命中刚插入的行并保留目的"
        assert memory.get_statistics()["total_trips"] == 2
        print("✓ PG 批量保存 created/updated 计数与批内去重")
    finally:
        memory.close()


def test_pg_update_trip_concurrent_instances():
    """两个连接并发更新同一条行程的不同字段：advisory lock 下都生效。"""
    memory_a, user_id = _pg_memory_or_skip()
    from context.postgres_long_term_memory import PostgresLongTermMemory

    memory_b = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    try:
        trip_id = memory_a.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "purpose": "出差",
            }
        )
        errors = []

        def _update(memory, fields):
            try:
                memory.update_trip(trip_id, fields)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=_update, args=(memory_a, {"purpose": "会议"})),
            threading.Thread(
                target=_update, args=(memory_b, {"end_date": "2026-12-03"})
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert not errors, errors
        trip = memory_a.get_trip_history(limit=None)[0]
        assert trip["purpose"] == "会议" and trip["end_date"] == "2026-12-03"
        print("✓ PG 并发更新不同字段都生效")
    finally:
        memory_a.close()
        memory_b.close()


def test_postgres_long_term_memory():
    if not TEST_POSTGRES_DSN:
        pytest.skip("未设置 TEST_POSTGRES_DSN")
    from context.postgres_long_term_memory import PostgresLongTermMemory

    user_id = f"pytest-{uuid.uuid4().hex[:8]}"
    try:
        memory = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL 不可用: {exc}")

    try:
        memory.save_preference("hotel_brands", ["汉庭", "如家"])
        memory.save_preference("home_location", "北京")
        assert memory.get_preference() == {"hotel_brands": ["汉庭", "如家"], "home_location": "北京"}
        assert memory.get_preference("home_location") == "北京"

        assert memory.delete_preference("hotel_brands") is True
        assert memory.get_preference("hotel_brands") is None
        memory.save_preference("hotel_brands", ["汉庭", "如家"])

        # 原子追加：合并去重，且基于当前库内值
        memory.save_preference("hotel_brands", ["汉庭"])
        assert memory.append_preference("hotel_brands", "如家") == ["汉庭", "如家"]
        assert memory.append_preference("hotel_brands", "如家") == ["汉庭", "如家"]
        assert memory.get_preference("hotel_brands") == ["汉庭", "如家"]

        memory.add_chat_message("user", "你好", "s1")
        memory.add_chat_message("assistant", "您好", "s1")
        memory.add_chat_message("user", "其他会话", "s2")
        assert len(memory.get_chat_history()) == 3
        assert len(memory.get_chat_history(session_id="s1")) == 2
        assert memory.get_chat_history(limit=1)[0]["content"] == "其他会话"

        memory.set_session_title("s1", "杭州出差")
        assert memory.get_session_titles() == {"s1": "杭州出差"}

        memory.set_session_pinned("s1", True)
        assert memory.get_pinned_sessions() == ["s1"]

        memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-11-09",
                "purpose": "出差",
                "session_id": "sess-pg",
            }
        )
        memory.save_trip_history({"origin": "北京", "destination": "上海", "purpose": "出差"})
        trips = memory.get_trip_history()
        assert len(trips) == 2
        assert trips[0]["trip_id"] == "trip_1"
        assert trips[0]["session_id"] == "sess-pg"
        assert trips[1]["session_id"] is None
        # 无出发日期的行程不计入常去目的地（与 JSON 保存 / 迁移口径一致）
        assert memory.get_frequent_destinations(1) == [("上海", 1)]

        # 同路线 + 同起止日期的重复保存：更新会话关联，不新增记录
        dedup_id = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-11-09",
                "purpose": "出差",
                "session_id": "sess-pg-dup",
            }
        )
        assert dedup_id == "trip_1", "去重保存返回既有 trip_id"
        deduped = memory.get_trip_history(limit=None)
        assert len(deduped) == 2, "同一行程不应重复保存"
        assert deduped[0]["session_id"] == "sess-pg-dup"

        # 再次保存时不带 purpose / session_id：与 JSON 后端一致，保留原值
        memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-11-09",
            }
        )
        preserved = next(
            item
            for item in memory.get_trip_history(limit=None)
            if item["trip_id"] == "trip_1"
        )
        assert preserved["purpose"] == "出差", "未提供 purpose 时不能被默认值覆盖"
        assert preserved["session_id"] == "sess-pg-dup", "未提供 session_id 时不能置空"

        # 更新行程字段；改成与另一条重复时拒绝
        assert memory.update_trip("trip_2", {"purpose": "会议"}) is True
        trip_2 = next(
            item for item in memory.get_trip_history(limit=None) if item["trip_id"] == "trip_2"
        )
        assert trip_2["purpose"] == "会议"
        with pytest.raises(ValueError):
            memory.update_trip("trip_2", {"start_date": "2026-11-09"})
        assert memory.update_trip("trip_99", {"purpose": "x"}) is False

        memory.increment_query_count()
        memory.increment_query_count()
        stats = memory.get_statistics()
        assert stats["total_trips"] == 2
        assert stats["total_messages"] == 3
        assert stats["total_queries"] == 2
        assert stats["frequent_destinations"] == {"上海": 1}

        assert memory.delete_trip("trip_1") is True
        assert memory.delete_trip("trip_1") is False
        # 仅剩无日期行程：与 JSON 同口径不计入常去目的地
        assert memory.get_frequent_destinations(1) == []
        memory.save_trip_history({"origin": "上海", "destination": "杭州", "purpose": "出差"})
        newest = memory.get_trip_history(1)[0]
        assert newest["trip_id"] == "trip_3", "删除后新增按现有最大 id（trip_2）递增"
        assert memory.get_statistics()["total_trips"] == 2

        # 旧版本写入的消息 session_id 为 NULL：排除某会话时必须保留
        memory.add_chat_message("user", "无会话旧消息", None)
        excluded = memory.get_chat_history(limit=10, exclude_session_id="s1")
        assert [item["content"] for item in excluded] == ["其他会话", "无会话旧消息"], (
            "IS DISTINCT FROM 才会保留 NULL 会话旧消息（!= 会漏掉）"
        )

        assert memory.delete_chat_session("s1") == 2
        assert memory.get_chat_history(session_id="s1") == []
        assert memory.get_session_titles() == {}
        assert memory.get_pinned_sessions() == []
        assert len(memory.get_chat_history()) == 2

        memory.set_session_title("s2", "残留标题")
        memory.set_session_pinned("s2", True)
        memory.clear_history()
        cleared = memory.get_statistics()
        assert cleared["total_trips"] == 0 and cleared["total_messages"] == 0
        assert memory.get_session_titles() == {}
        assert memory.get_pinned_sessions() == []

        memory.set_session_title("s3", "标题")
        memory.set_session_pinned("s3", True)
        memory.delete_all()
        assert memory.get_preference() == {}
        assert memory.get_session_titles() == {}
        assert memory.get_pinned_sessions() == []
        print("✓ PostgreSQL 长期记忆（偏好 / 对话 / 行程 / 统计 / 清理）")
    finally:
        memory.close()


def test_postgres_trip_id_concurrent():
    """并发保存行程时 trip_id 不重复（advisory lock）。"""
    if not TEST_POSTGRES_DSN:
        pytest.skip("未设置 TEST_POSTGRES_DSN")
    from context.postgres_long_term_memory import PostgresLongTermMemory

    user_id = f"pytest-conc-{uuid.uuid4().hex[:8]}"
    try:
        probe = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
    except Exception as exc:  # noqa: BLE001 - 无 PG 时跳过
        pytest.skip(f"PostgreSQL 不可用: {exc}")
    probe.close()

    barrier = threading.Barrier(2)
    results: list[str] = []
    errors: list[Exception] = []

    def worker(destination: str) -> None:
        store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
        try:
            barrier.wait(timeout=5)
            results.append(
                store.save_trip_history(
                    {
                        "origin": "北京",
                        "destination": destination,
                        "start_date": "2026-12-05",
                        "end_date": "2026-12-07",
                        "purpose": "出差",
                    }
                )
            )
        except Exception as exc:  # noqa: BLE001 - 线程内错误收集
            errors.append(exc)
        finally:
            store.close()

    threads = [
        threading.Thread(target=worker, args=(destination,))
        for destination in ("上海", "杭州")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    try:
        assert not errors, errors
        assert len(results) == 2
        assert len(set(results)) == 2, f"trip_id 重复：{results}"
        store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
        try:
            trips = store.get_trip_history(limit=None)
            assert len(trips) == 2
            assert len({trip["trip_id"] for trip in trips}) == 2
        finally:
            store.close()
    finally:
        cleanup = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
        try:
            cleanup.delete_all()
        finally:
            cleanup.close()
    print("✓ PostgreSQL 并发保存行程 trip_id 不重复")


def test_memory_manager_uses_configured_backends(monkeypatch):
    if not TEST_REDIS_URL or not TEST_POSTGRES_DSN:
        pytest.skip("需要同时配置 TEST_REDIS_URL 与 TEST_POSTGRES_DSN")
    from config import STORAGE_CONFIG
    from context.memory_manager import MemoryManager
    from context.postgres_long_term_memory import PostgresLongTermMemory
    from context.short_term_memory import RedisShortTermMemory

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", TEST_REDIS_URL)
    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", TEST_POSTGRES_DSN)
    monkeypatch.setitem(STORAGE_CONFIG, "redis_ttl_sec", 60)

    user_id = f"pytest-mm-{uuid.uuid4().hex[:8]}"
    session_id = f"pytest-sess-{uuid.uuid4().hex[:8]}"
    manager = MemoryManager(user_id, session_id)
    assert isinstance(manager.short_term, RedisShortTermMemory)
    assert isinstance(manager.long_term, PostgresLongTermMemory)

    # PostgreSQL 无内存快照：多轮对话前不应重建连接
    live_store = manager.long_term
    manager.reload_long_term()
    assert manager.long_term is live_store

    manager.add_message("user", "hello")
    assert manager.short_term.get_statistics()["total_messages"] == 1
    assert len(manager.long_term.get_chat_history()) == 1
    assert manager.long_term.get_chat_history()[0]["content"] == "hello"
    manager.short_term.clear()
    manager.long_term.delete_all()
    print("✓ MemoryManager 按配置启用 Redis + PostgreSQL")


def test_add_script_marks_applied_only_after_successful_push():
    """RPUSH 失败时 op_id 不能先进入 applied：否则恢复重放会永久跳过该消息。"""
    client = _redis_client_or_skip()
    from context.short_term_memory import RedisShortTermMemory, applied_key

    session_id = f"pytest-{uuid.uuid4().hex[:8]}"
    memory = RedisShortTermMemory(
        client, session_id, max_turns=2, ttl_sec=60, user_id="pytest-user"
    )
    try:
        # messages 键设成字符串：脚本里的 RPUSH 报 WRONGTYPE，追加入队待重放
        client.set(memory.key, "wrong-type")
        memory.add_message("user", "pending")

        assert client.smembers(applied_key(memory.key)) == set(), (
            "RPUSH 失败时不能把 op_id 记为已追加"
        )

        # 修复键类型后再次读取：重放必须把排队消息补写进 Redis
        client.delete(memory.key)
        contents = [
            item["content"] for item in memory.get_recent_context(n_turns=5)
        ]
        assert contents == ["pending"], "恢复后重放必须补写失败时丢失的消息"
    finally:
        client.delete(memory.key, applied_key(memory.key))
    print("✓ 追加脚本先 RPUSH 后记账（失败消息可重放补写）")


if __name__ == "__main__":
    # 用例常用 tempfile.mkdtemp() 自建记忆目录：直跑没有 pytest 的
    # conftest 回收，登记后在进程退出时统一清理
    import _tmp_registry

    _tmp_registry.install()
    # 直跑模式自动发现全部用例：monkeypatch / tmp_path 自动提供，
    # 可选 caplog（默认 None，用例自带无 caplog 分支）按 None 传入；
    # 其余需 pytest 专用夹具的用例计入跳过数并明确报告
    import asyncio
    import inspect
    import sys

    # Windows 控制台 / 重定向管道默认 GBK：✓ 等字符会抛 UnicodeEncodeError
    # 把清单截断在第一个用例；先切 UTF-8（不支持时保持原状）
    try:
        for _stream in (sys.stdout, sys.stderr):
            _reconfigure = getattr(_stream, "reconfigure", None)
            if callable(_reconfigure):
                _reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass
    import pathlib
    import shutil
    import tempfile

    ran = 0
    skipped = 0
    skipped_names: list[str] = []
    for name, func in sorted(globals().items()):
        if not name.startswith("test_") or not callable(func):
            continue
        params = inspect.signature(func).parameters
        fixture = None
        caplog_shim = None
        kwargs: dict = {}
        tmp_dir_paths: list[pathlib.Path] = []
        unsupported = False
        for param, spec in params.items():
            if param == "monkeypatch":
                fixture = pytest.MonkeyPatch()
                kwargs[param] = fixture
            elif param == "tmp_path":
                _tmp_dir = pathlib.Path(tempfile.mkdtemp())
                tmp_dir_paths.append(_tmp_dir)
                kwargs[param] = _tmp_dir
            elif param == "caplog":
                # pytest 夹具只在 pytest 内注入：直跑用最小替身真正执行
                # 日志断言，不能静默跳过（否则脱敏回归在直跑清单上假绿）
                import _caplog_shim

                caplog_shim = _caplog_shim.CaplogShim()
                kwargs[param] = caplog_shim
            else:
                unsupported = True
                break
        if unsupported:
            if caplog_shim is not None:
                caplog_shim.close()
            if fixture is not None:
                fixture.undo()
            for _tmp_dir in tmp_dir_paths:
                shutil.rmtree(_tmp_dir, ignore_errors=True)
            skipped += 1
            skipped_names.append(f"{name}（需 pytest 专用夹具）")
            continue
        # helper 导入必须在兜底 try 之外：_direct_run_kb 缺失 / 隔离装配
        # 失败要显式中止，不能被「user_import 不可用」的兜底吞掉后
        # 静默跑真实知识库
        import _direct_run_kb

        kb_fixture: pytest.MonkeyPatch | None = None
        try:
            from utils import user_import as _ui_for_kb

            kb_fixture = pytest.MonkeyPatch()
            kb_fixture.setattr(
                _ui_for_kb, "_existing_knowledge_rows", lambda: []
            )
            # 预览的知识可用性探针会加载真实嵌入模型：直跑默认 no-op
            kb_fixture.setattr(
                _ui_for_kb, "_knowledge_ready_probe", lambda: None
            )
        except Exception:  # noqa: BLE001 - 模块不可用时不补丁
            if kb_fixture is not None:
                kb_fixture.undo()
            kb_fixture = None
        else:
            # 与 pytest conftest 同口径：规划 / 布局扫描也不能打开真实
            # Milvus（与 CI「无库」结论一致）
            _direct_run_kb.isolate(kb_fixture)
        storage_snapshot: dict | None = None
        try:
            from config import STORAGE_CONFIG

            storage_snapshot = dict(STORAGE_CONFIG)
        except Exception:  # noqa: BLE001 - 配置不可用时不快照
            storage_snapshot = None
        try:
            # async def 用例同样要真正执行：直接调用只创建 coroutine，
            # 断言从不运行，直跑清单会给出假绿
            if inspect.iscoroutinefunction(func):
                asyncio.run(func(**kwargs))
            else:
                func(**kwargs)
            ran += 1
        except pytest.skip.Exception as exc:
            skipped += 1
            skipped_names.append(f"{name}（条件跳过：{exc}）")
        finally:
            if caplog_shim is not None:
                caplog_shim.close()
            if storage_snapshot is not None:
                from typing import cast

                from config import STORAGE_CONFIG

                _cfg = cast(dict, STORAGE_CONFIG)
                _cfg.clear()
                _cfg.update(storage_snapshot)
            if fixture is not None:
                fixture.undo()
            if kb_fixture is not None:
                kb_fixture.undo()
            # 直跑模式自建的临时目录要自己清：否则每跑一次清单就在系统
            # 临时目录里留下一批带记忆文件的目录
            for _tmp_dir in tmp_dir_paths:
                shutil.rmtree(_tmp_dir, ignore_errors=True)
    total = sum(
        1
        for name, func in globals().items()
        if name.startswith("test_") and callable(func)
    )
    if skipped_names:
        print("直跑跳过：" + "、".join(skipped_names))
    if skipped:
        # 大量条件跳过时不宣称「全部通过」：真实服务缺失（PG / Redis）
        # 下清单只验证了可运行部分，汇总要如实区分
        print(
            f"\n执行完成（{ran} 个通过；{skipped} 个按条件跳过 / "
            "需 pytest 专用夹具）"
        )
    else:
        print(f"\n全部通过（{ran}/{total} 个用例）")
