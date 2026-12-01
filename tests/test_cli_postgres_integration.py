"""
CLI 会话 / 行程命令 + PostgreSQL 集成测试（需要 TEST_POSTGRES_DSN）

CI 中通过 service 容器自动启用；未提供 DSN 时跳过。验证 CLI 在 PostgreSQL
后端下的会话列表、归档 / 恢复、单会话导出与行程 CSV 导出。

运行：
    TEST_POSTGRES_DSN=postgresql://aligo:aligo@localhost:5432/aligo \\
        pytest tests/test_cli_postgres_integration.py -q
"""
import contextlib
import io
import os
import sys
import tempfile
import uuid

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import cli
from context import storage
from context.postgres_long_term_memory import PostgresLongTermMemory

TEST_POSTGRES_DSN = os.environ.get("TEST_POSTGRES_DSN", "")

pytestmark = pytest.mark.skipif(
    not TEST_POSTGRES_DSN, reason="未设置 TEST_POSTGRES_DSN"
)


def _capture(func, *args, **kwargs):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = func(*args, **kwargs)
    return code, buf.getvalue()


def test_cli_commands_with_postgres(monkeypatch):
    user_id = f"cli-pg-{uuid.uuid4().hex[:8]}"
    monkeypatch.setitem(storage.STORAGE_CONFIG, "postgres_dsn", TEST_POSTGRES_DSN)
    storage.reset_failure_cache()
    try:
        try:
            probe = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
        except Exception as exc:  # noqa: BLE001 - 测试环境无 PG 时跳过
            pytest.skip(f"PostgreSQL 不可用: {exc}")
        probe.close()

        store = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
        try:
            store.add_chat_message("user", "PG CLI 会话问题", "s1")
            store.add_chat_message("assistant", "回答", "s1")
            store.save_trip_history(
                {
                    "origin": "北京",
                    "destination": "上海",
                    "start_date": "2026-12-05",
                    "end_date": "2026-12-07",
                    "purpose": "出差",
                }
            )
        finally:
            store.close()

        try:
            code, out = _capture(cli.run_sessions_list_standalone, user_id)
            assert code == 0 and "s1" in out and "PG CLI 会话问题" in out

            code, out = _capture(
                cli.run_session_archive_standalone, user_id, "s1", True
            )
            assert code == 0 and "已归档会话 s1" in out
            code, out = _capture(
                cli.run_sessions_list_standalone, user_id, archived_only=True
            )
            assert code == 0 and "s1" in out and "[归档]" in out

            target = os.path.join(tempfile.mkdtemp(), "session.md")
            code, out = _capture(
                cli.run_session_export_standalone, user_id, "s1", target
            )
            assert code == 0
            with open(target, encoding="utf-8") as handle:
                assert "PG CLI 会话问题" in handle.read()

            code, out = _capture(
                cli.run_trips_export_standalone, user_id, None, True
            )
            assert code == 0 and "北京,上海" in out
            print("✓ CLI 会话 / 行程命令在 PostgreSQL 后端下正常")
        finally:
            cleanup = PostgresLongTermMemory(user_id, TEST_POSTGRES_DSN)
            try:
                cleanup.delete_all()
            finally:
                cleanup.close()
    finally:
        storage.reset_failure_cache()


def test_postgres_trip_dedupe_empty_end_date():
    """end_date 为空串与 NULL 同为「无返程」：重复保存更新而不是新增。"""
    try:
        memory = PostgresLongTermMemory(
            f"trips-empty-{uuid.uuid4().hex[:8]}", TEST_POSTGRES_DSN
        )
    except Exception as exc:  # noqa: BLE001 - 测试环境无 PG 时跳过
        pytest.skip(f"PostgreSQL 不可用: {exc}")
    try:
        first = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "",
                "purpose": "出差",
            }
        )
        second = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "",
                "purpose": "会议",
            }
        )
        assert second == first, "空串返程应同样按出发日归一后去重"
        trips = memory.get_trip_history(limit=None)
        assert len(trips) == 1 and trips[0]["purpose"] == "会议"

        other = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "杭州",
                "start_date": "2026-12-05",
                "end_date": "2026-12-06",
                "purpose": "出差",
            }
        )
        with pytest.raises(ValueError, match="已存在相同行程"):
            memory.update_trip(
                other,
                {
                    "destination": "上海",
                    "start_date": "2026-12-01",
                    "end_date": "",
                },
            )
        print("✓ PostgreSQL 空串返程按出发日归一（保存去重 / 更新冲突）")
    finally:
        memory.delete_all()
        memory.close()


def test_postgres_trip_route_identity_edge_variants():
    """PG 路线身份投影与 Python 归一完全同口径：BOM / 行政后缀前空白
    等变体都应命中同一行程（更新而非重复插入），5000 上限也按去重后计数。"""
    try:
        memory = PostgresLongTermMemory(
            f"trips-route-{uuid.uuid4().hex[:8]}", TEST_POSTGRES_DSN
        )
    except Exception as exc:  # noqa: BLE001 - 测试环境无 PG 时跳过
        pytest.skip(f"PostgreSQL 不可用: {exc}")
    try:
        first = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "杭州 市",
                "start_date": "2026-12-01",
                "end_date": "2026-12-02",
                "purpose": "初版",
            },
            max_total=1,
        )
        for destination in (
            "杭州",
            "杭州市",
            "杭州 市",
            "﻿杭州",
            "杭州\t市",
            "杭州　市",
        ):
            again = memory.save_trip_history(
                {
                    "origin": "北京",
                    "destination": destination,
                    "start_date": "2026-12-01",
                    "end_date": "2026-12-02",
                    "purpose": destination,
                },
                max_total=1,
            )
            assert again == first, (
                f"路线变体 {destination!r} 应命中同一行程而不是新建 / 撞上限"
            )
        trips = memory.get_trip_history(limit=None)
        assert len(trips) == 1, trips
        assert trips[0]["destination"] == "杭州 市", "命中更新不应改写原始路线"

        # 真正的新路线在上限 1 时仍被拒绝
        with pytest.raises(ValueError, match="行程数量已达上限"):
            memory.save_trip_history(
                {
                    "origin": "北京",
                    "destination": "上海",
                    "start_date": "2026-12-03",
                },
                max_total=1,
            )

        # update_trip 的重复检查使用同一候选查询：路线变体同样判冲突
        other = memory.save_trip_history(
            {
                "origin": "北京",
                "destination": "南京",
                "start_date": "2026-12-05",
            }
        )
        with pytest.raises(ValueError, match="已存在相同行程"):
            memory.update_trip(
                other,
                {
                    "destination": "杭州市",
                    "start_date": "2026-12-01",
                    "end_date": "2026-12-02",
                },
            )
        print("✓ PostgreSQL 路线身份变体（BOM / 后缀空白）同口径去重")
    finally:
        memory.delete_all()
        memory.close()


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    # 模块级 pytestmark=skipif(not TEST_POSTGRES_DSN) 只对 pytest 生效：
    # 直跑必须自己守卫，否则缺 DSN 时连接本机默认库 / pytest.skip 的
    # Skipped（BaseException）直接冒泡成 traceback + 退出码 1
    if not TEST_POSTGRES_DSN:
        print("未设置 TEST_POSTGRES_DSN，跳过 PostgreSQL 集成用例（请通过 pytest 运行）")
        raise SystemExit(0)
    try:
        mp = pytest.MonkeyPatch()
        try:
            test_cli_commands_with_postgres(mp)
        finally:
            mp.undo()
        test_postgres_trip_dedupe_empty_end_date()
        test_postgres_trip_route_identity_edge_variants()
    except BaseException as exc:  # noqa: BLE001 - Skipped 不是 Exception
        from _pytest.outcomes import Skipped

        if isinstance(exc, Skipped):
            print(f"PostgreSQL 不可用，跳过：{exc}")
            raise SystemExit(0) from None
        raise
    print("\n全部通过")
