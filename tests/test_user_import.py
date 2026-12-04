"""user-import（user-export JSON 的逆操作）测试（无需 API Key、不访问网络）。

运行：python tests/test_user_import.py
"""
import contextlib
import io
import json
import os
import sys
import tempfile

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import cli
from context.long_term_memory import LongTermMemory
from utils.user_import import (
    _existing_knowledge_rows as _real_existing_knowledge_rows,
)
from utils.user_import import (
    _knowledge_ready_probe as _real_knowledge_ready_probe,
)
from utils.user_import import import_user_data, parse_user_export


def _export_payload():
    return {
        "user_id": "u-src",
        "exported_at": "2026-11-01T10:00:00",
        "preferences": {"home_location": "北京", "hotel_brands": ["汉庭", "如家"]},
        "trip_history": [
            {
                "trip_id": "trip_1",
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "2026-12-03",
                "purpose": "客户会议",
                "session_id": "s1",
            },
            {
                "trip_id": "trip_2",
                "origin": "杭州",
                "destination": "成都",
                "start_date": "2026-12-10",
                "end_date": "",
                "purpose": "培训",
                "session_id": None,
            },
        ],
        "chat_history": [
            {
                "role": "user",
                "content": "帮我规划北京到上海的行程",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": '{"results": [], "reply": "好的"}',
                "timestamp": "2026-11-01T09:00:05",
                "session_id": "s1",
            },
        ],
        "session_titles": {"s1": "上海出差", "s-missing": "悬空标题"},
        "pinned_sessions": ["s1", "s-missing"],
        "archived_sessions": ["s-missing"],
        "statistics": {"total_messages": 2},
    }


def _write_json(payload) -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="chailv_uimport_"), "backup.json")
    io.open(path, "w", encoding="utf-8").write(json.dumps(payload, ensure_ascii=False))
    return path


def _real_store(user_id="u-dst") -> LongTermMemory:
    return LongTermMemory(user_id, tempfile.mkdtemp(prefix="chailv_uimport_store_"))


def test_parse_export_sections():
    sections, errors = parse_user_export(json.dumps(_export_payload(), ensure_ascii=False))
    assert errors == []
    assert sections["preferences"] == {"home_location": "北京", "hotel_brands": ["汉庭", "如家"]}
    assert len(sections["trips"]) == 2
    assert sections["trips"][0]["purpose"] == "客户会议"
    assert sections["trips"][1]["end_date"] == ""
    assert len(sections["messages"]) == 2
    # 悬空的会话元数据被静默忽略，不阻断恢复
    assert sections["titles"] == {"s1": "上海出差"}
    assert sections["pinned"] == ["s1"]
    assert sections["archived"] == []
    print("✓ 解析备份：偏好 / 行程 / 消息 / 会话元数据")


def test_parse_drops_trip_links_to_sessions_with_no_surviving_messages():
    payload = {
        "user_id": "u-src",
        "trip_history": [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "2026-12-03",
                "session_id": "s-lost",
            },
            {
                "origin": "北京",
                "destination": "广州",
                "start_date": "2026-12-10",
                "end_date": "2026-12-11",
                "session_id": "s-keep",
            },
        ],
        "chat_history": [
            {"role": "system", "content": "非法角色", "session_id": "s-lost"},
        ],
    }
    sections, errors = parse_user_export(
        json.dumps(payload, ensure_ascii=False)
    )
    trips = {trip["destination"]: trip for trip in sections["trips"]}
    # 备份里确有消息、但全部被解析层丢弃的会话：恢复后不存在，行程不再
    # 带指向它的死链
    assert "session_id" not in trips["上海"], trips["上海"]
    # 仅行程引用、备份里本无消息的会话保留关联（同账号重导不误清）
    assert trips["广州"]["session_id"] == "s-keep"
    assert any("会话关联" in error for error in errors), errors
    print("✓ 解析备份：只清「有消息但零存活」会话的行程关联")


def test_backup_limit_problem_checks_counts_and_size(monkeypatch):
    """导出上限检查：条数与体积超出导入侧上限时给出具体原因。"""
    from utils import user_import as module

    assert module.backup_limit_problem({"chat_history": []}) is None
    monkeypatch.setattr(module, "_MAX_TRIPS", 1)
    assert "行程" in module.backup_limit_problem({"trip_history": [1, 2]})
    monkeypatch.setattr(module, "_MAX_MESSAGES", 1)
    assert "消息" in module.backup_limit_problem({"chat_history": [1, 2]})
    monkeypatch.setattr(module, "_MAX_PREFERENCES", 1)
    assert "偏好" in module.backup_limit_problem({"preferences": {"a": 1, "b": 2}})
    monkeypatch.setattr(module, "_MAX_KNOWLEDGE", 1)
    assert "知识片段" in module.backup_limit_problem({"knowledge": [1, 2]})
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 10)
    assert "MB" in module.backup_limit_problem({"preferences": {"a": "x" * 100}})
    print("✓ backup_limit_problem 条数与体积上限")



def test_backup_limit_problem_matches_export_indent_and_surrogates(monkeypatch):
    """体积按导出实际写出的 indent=2 估算；孤立代理项不再让检查崩溃。"""
    import json as json_module

    from utils import user_import as module

    messages = [
        {"role": "user", "content": "x" * 50, "session_id": "s"} for _ in range(50)
    ]
    backup = {"chat_history": messages}
    compact = len(
        json_module.dumps(backup, ensure_ascii=False).encode("utf-8")
    )
    indented = len(
        json_module.dumps(backup, ensure_ascii=False, indent=2).encode("utf-8")
    )
    assert indented > compact
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", compact + 1)
    assert module.backup_limit_problem(backup) is not None, "缩进后体积超限必须判出"

    # 孤立代理项（旧数据）：先转义再估算，不能抛 UnicodeEncodeError
    surrogate = "bad " + chr(0xD800)
    assert (
        module.backup_limit_problem(
            {"chat_history": [{"role": "assistant", "content": surrogate}]}
        )
        is None
    )
    print("✓ backup_limit_problem 与导出体积口径一致且耐受孤立代理项")


def test_precomputed_size_matches_recomputed_and_idempotent_sanitize(monkeypatch):
    """导出端复用的字节数与自检口径一致；清洗对已清洗数据幂等。"""
    import json as json_module

    from utils import user_import as module
    from utils.exporter import sanitize_backup_data

    # 含 NaN / 孤立代理项 / NUL 的脏备份：清洗一次后按导出格式序列化
    dirty = {
        "user_id": "u",
        "chat_history": [
            {
                "role": "assistant",
                "content": json_module.dumps(
                    {"value": float("nan"), "text": "a\x00b"}
                )
                + chr(0xD800),
                "session_id": "s",
            }
        ],
    }
    cleaned = sanitize_backup_data(dirty)
    once = json_module.dumps(cleaned, ensure_ascii=False, indent=2)
    twice = json_module.dumps(
        sanitize_backup_data(cleaned), ensure_ascii=False, indent=2
    )
    assert once == twice, "sanitize_backup_data 对已清洗数据必须幂等"
    expected = len(once.encode("utf-8"))
    assert module._backup_payload_size(dirty, crlf=False) == expected, (
        "precomputed_size 口径必须与 _backup_payload_size(crlf=False) 相同"
    )

    precomputed = module.backup_limit_problem(
        dirty, crlf=False, precomputed_size=expected
    )
    assert precomputed == module.backup_limit_problem(dirty, crlf=False)
    assert precomputed is None

    # 收紧上限后两条路径给出一致的问题文案（体积数值相同）
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", expected - 1)
    via_precomputed = module.backup_limit_problem(
        dirty, crlf=False, precomputed_size=expected
    )
    via_recomputed = module.backup_limit_problem(dirty, crlf=False)
    assert via_precomputed == via_recomputed and via_precomputed is not None
    print("✓ precomputed_size 与重算口径一致且清洗幂等")


def test_prepared_out_binds_cleaned_bytes_for_export(monkeypatch):
    """prepared_out 回填「体积预检所用字节」：pre_sanitized 时不再清洗。"""
    import json as json_module

    from utils import exporter
    from utils import user_import as module

    dirty = {
        "chat_history": [
            {"role": "user", "content": "a\x00b", "session_id": "s"}
        ]
    }
    prepared: dict[str, object] = {}
    assert module.export_backup_limit_problem(dirty, prepared_out=prepared) is None
    cleaned = exporter.sanitize_backup_data(dirty)
    assert prepared["cleaned"] == cleaned
    assert prepared["json_bytes"] == json_module.dumps(
        cleaned, ensure_ascii=False, indent=2
    ).encode("utf-8")

    # 已清洗数据显式 pre_sanitized：体积轴不再整份深拷贝清洗
    calls: list[int] = []
    real = exporter.sanitize_backup_data

    def _spy(value):
        calls.append(1)
        return real(value)

    monkeypatch.setattr(exporter, "sanitize_backup_data", _spy)
    prepared2: dict[str, object] = {}
    assert (
        module.export_backup_limit_problem(
            cleaned, pre_sanitized=True, prepared_out=prepared2
        )
        is None
    )
    assert calls == [], "pre_sanitized=True 时不应再整份清洗"
    assert prepared2["json_bytes"] == prepared["json_bytes"]

    # 知识分片计划轴与原始备份字节不同：不得覆盖 prepared 里的写盘字节
    monkeypatch.setattr(
        module,
        "knowledge_rows_for_volume_check",
        lambda rows, skip_out=None: list(rows),
    )
    with_knowledge = {**dirty, "knowledge": ["片段一"]}
    prepared3: dict[str, object] = {}
    assert (
        module.export_backup_limit_problem(
            with_knowledge, prepared_out=prepared3
        )
        is None
    )
    raw_cleaned = exporter.sanitize_backup_data(with_knowledge)
    assert prepared3["json_bytes"] == json_module.dumps(
        raw_cleaned, ensure_ascii=False, indent=2
    ).encode("utf-8"), "prepared 必须绑定原始备份（写盘）字节"
    print("✓ prepared_out 与写盘字节同源（分片轴不覆盖）")


def test_parse_session_metadata_string_identity_and_bad_shapes():
    """置顶/归档里的整数 0 是合法会话；坏段与非字符串标题计入 errors。"""
    from utils.user_import import parse_user_export_data

    backup = {
        "chat_history": [
            {
                "role": "user",
                "content": "Q",
                "session_id": 0,
                "timestamp": "2026-01-01T00:00:00",
            }
        ],
        "pinned_sessions": [0, None, "", {"x": 1}],
        "archived_sessions": [0],
        "session_titles": {"0": {"nested": 1}},
    }
    sections, errors = parse_user_export_data(backup)
    assert sections["pinned"] == ["0"], "整数 0 的置顶条目不能被当成空值丢弃"
    assert sections["archived"] == ["0"]
    assert sections["titles"] == {}, "非字符串标题不能 repr 成用户可见标题"
    assert any("不是字符串" in error for error in errors), errors

    bad = {
        "chat_history": {"not": "list"},
        "trip_history": "nope",
        "session_titles": ["x"],
        "pinned_sessions": "p",
        "archived_sessions": {"a": 1},
        "preferences": {"home_location": "上海"},
    }
    sections, errors = parse_user_export_data(bad)
    joined = "\n".join(errors)
    for name in (
        "chat_history",
        "trip_history",
        "session_titles",
        "pinned_sessions",
        "archived_sessions",
    ):
        assert name in joined, f"坏段 {name} 必须计入 errors：{errors}"
    assert sections["preferences"]["home_location"] == "上海", (
        "坏段不影响其它段恢复"
    )
    print("✓ 会话元数据 0 值保留 / 坏段与非字符串标题计入 errors")

def test_parse_export_rejects_invalid():
    sections, errors = parse_user_export("not json")
    assert sections == {} and "JSON 解析失败" in errors[0]

    sections, errors = parse_user_export("[]")
    assert sections == {} and "不是 JSON 对象" in errors[0]

    sections, errors = parse_user_export("{}")
    assert sections == {} and "没有可恢复的数据" in errors[-1]
    print("✓ 非 JSON / 非对象 / 空备份报错")


def test_parse_export_skips_blank_preference_values():
    """空值偏好（null / 空白串 / 全空列表）= 未设置：导入拒绝并计入 errors。

    空值偏好在面板 / 状态接口不可见，却会占用类型上限名额（面板无行可删）。
    """
    payload = {
        "preferences": {
            "home_location": None,
            "meal_preference": "   ",
            "hotel_brands": [None, "  "],
            "ok": "北京",
            "flag": False,  # 0 / False 是合法偏好
        }
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert sections["preferences"] == {"ok": "北京", "flag": False}, sections
    assert any("值为空" in item for item in errors), errors
    print("✓ 导入跳过空值偏好")


def test_parse_export_skips_invalid_rows():
    payload = {
        "preferences": {"": "x", "home_location": "北京"},
        "trip_history": [
            {"destination": "", "start_date": "2026-12-01"},
            {"destination": "上海", "start_date": "2026-1-1"},
            {"destination": "上海", "start_date": "2026-12-05", "end_date": "2026-12-01"},
            {"destination": "上海", "start_date": "2026-12-01"},
        ],
        "chat_history": [
            {"role": "system", "content": "x", "session_id": "s1"},
            {"role": "user", "content": 42, "session_id": "s1"},
            {"role": "user", "content": "合法消息", "session_id": "s1"},
        ],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert sections["preferences"] == {"home_location": "北京"}
    # 升级前备份（无 uid_token）的日期保留原文：恢复后旧日历 UID 仍按原文
    # 计算，改写补零会让同一行程的日历事件身份漂移；倒置区间同样按原样
    # 保留（整条丢弃会让备份静默丢行程），错误列表给出提示
    assert [t["start_date"] for t in sections["trips"]] == [
        "2026-1-1",
        "2026-12-05",
        "2026-12-01",
    ]
    # 校验链路仍按归一后的日期工作：倒置区间以归一值比较
    inverted = [
        t for t in sections["trips"] if t["start_date"] == "2026-12-05"
    ]
    assert inverted and inverted[0]["end_date"] == "2026-12-01"
    assert len(sections["messages"]) == 1
    assert any("目的地为空" in e for e in errors)
    assert any("结束日期早于出发日期" in e and "保留" in e for e in errors)
    assert sum("角色或内容非法" in e for e in errors) == 2
    print("✓ 非法偏好 / 行程 / 消息逐条处理（脏日期保真、倒置保留）")


def test_parse_export_truncates_oversize_trip_fields():
    """备份恢复的超长行程字段按 100 字截断并提示：恢复后仍可在面板 / CLI 编辑。

    整条跳过会让备份静默丢行程（#581 的保真约定），但原样恢复的 300 字
    字段在面板 PUT / CLI 编辑时必然 422。
    """
    long_text = "长" * 130
    payload = {
        "trip_history": [
            {
                "origin": long_text,
                "destination": "上海",
                "purpose": long_text,
                "start_date": "2026-12-01",
            }
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    trip = sections["trips"][0]
    assert len(trip["origin"]) == 100, trip
    assert len(trip["purpose"]) == 100, trip
    assert trip["destination"] == "上海", trip
    assert any("出发地、目的超过 100 字，已截断" in item for item in errors), errors
    # 同一备份重复恢复：截断结果一致，不会因身份漂移新增重复行程
    again, _ = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert again["trips"] == sections["trips"]
    print("✓ 超长行程字段按 100 字截断并提示")


def test_import_keeps_inverted_date_trip():
    """倒置日期（结束早于出发）的行程随备份恢复，不再整条丢弃。"""
    payload = {
        "trip_history": [
            {
                "destination": "上海",
                "start_date": "2026-12-05",
                "end_date": "2026-12-01",
            }
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert any("按原样保留" in error for error in errors), errors
    store = _real_store("u-inverted")
    try:
        counts = import_user_data(store, sections)
        assert counts["trips_created"] == 1, counts
        trips = store.get_trip_history(limit=None)
        assert trips and trips[0]["end_date"] == "2026-12-01", trips
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ 倒置日期行程随备份恢复")


def test_import_preserves_trip_text_whitespace():
    """备份恢复保留行程文本首尾空白：与导出 / 去重身份口径一致（不 strip）。"""
    payload = {
        "trip_history": [
            {
                "origin": " 北京 ",
                "destination": " 上海 ",
                "start_date": "2026-12-05",
                "end_date": "2026-12-06",
                "purpose": " 会议 ",
            }
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert not any("跳过第 1 条行程" in error for error in errors), errors
    store = _real_store("u-ws-trip")
    try:
        import_user_data(store, sections)
        trips = store.get_trip_history(limit=None)
        assert trips[0]["origin"] == " 北京 ", trips
        assert trips[0]["destination"] == " 上海 ", trips
        assert trips[0]["purpose"] == " 会议 ", trips
        # 同一备份再次恢复按身份去重：不能因 strip 而重复新增
        counts = import_user_data(store, sections)
        assert counts["trips_created"] == 0 and counts["trips_updated"] == 1, counts
        assert len(store.get_trip_history(limit=None)) == 1
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ 行程文本空白保真且重复恢复不新增")


def test_merged_trip_rows_reserve_uid_token_for_size_estimate():
    """恢复体积预演计入写入层补发的 uid_token（避免恢复后永久 413）。"""
    from utils.user_import import _merged_trip_rows

    rows = _merged_trip_rows(
        [], [{"destination": "上海", "start_date": "2026-12-05"}]
    )
    assert rows[0].get("uid_token") == "0" * 16, "缺 token 的新行要预留 16 位"
    keep = _merged_trip_rows(
        [],
        [
            {
                "destination": "杭州",
                "start_date": "2026-12-06",
                "uid_token": "0123456789abcdef",
            }
        ],
    )
    assert keep[0]["uid_token"] == "0123456789abcdef"
    # 更新分支：既有行缺失 token 时继承备份值（与存储层一致）
    merged = _merged_trip_rows(
        [{"trip_id": "trip_1", "destination": "上海", "start_date": "2026-12-05"}],
        [
            {
                "destination": "上海",
                "start_date": "2026-12-05",
                "uid_token": "0123456789abcdef",
            }
        ],
    )
    assert merged[0]["uid_token"] == "0123456789abcdef"
    print("✓ 恢复体积预演预留 / 继承 uid_token")


def test_parse_preserves_trip_uid_token():
    """备份恢复保留合法 uid_token（日历 UID 不因换机而变），非法值丢弃。"""
    from utils.trip_export import normalized_uid_token

    payload = {
        "trip_history": [
            {
                "destination": "上海",
                "start_date": "2026-12-05",
                "uid_token": "0123456789abcdef",
            },
            {
                "destination": "杭州",
                "start_date": "2026-12-06",
                "uid_token": "BAD-TOKEN",
            },
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert sections["trips"][0]["uid_token"] == "0123456789abcdef"
    assert "uid_token" not in sections["trips"][1], "非法 token 必须丢弃"
    store = _real_store("u-trip-token")
    try:
        import_user_data(store, sections)
        by_destination = {
            trip["destination"]: trip for trip in store.get_trip_history(limit=None)
        }
        assert by_destination["上海"]["uid_token"] == "0123456789abcdef"
        issued = by_destination["杭州"].get("uid_token")
        assert issued and normalized_uid_token(issued) == issued, (
            "非法 / 缺失 token 由写入层补发"
        )
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ 备份恢复保留合法 uid_token、非法值由写入层补发")


def test_merged_trip_rows_skips_token_for_legacy_marked_rows():
    """升级前备份标记的行：体积预演不再预留 16 位 token。"""
    from utils.trip_export import LEGACY_UID_KEY
    from utils.user_import import _merged_trip_rows

    rows = _merged_trip_rows(
        [],
        [
            {
                "destination": "上海",
                "start_date": "2026-12-05",
                LEGACY_UID_KEY: True,
            }
        ],
    )
    assert "uid_token" not in rows[0]
    assert LEGACY_UID_KEY not in rows[0], "私有标记不能进入预演结果"
    print("✓ 恢复体积预演对升级前备份行不再预留 token")


def test_restore_pre_upgrade_backup_keeps_legacy_uid():
    """升级前备份（无 uid_token 键）恢复不补发 token：日历 UID 保持不变。

    恢复备份不是日期 / 路线改写：补发随机 token 会让整库 UID 一次性
    切换、日历客户端把全部行程当新事件追加。只有真正改动日期 / 路线
    才一次性补发。
    """
    from utils.trip_export import render_trip_ics

    def _uid_of(text):
        for line in text.replace("\r\n ", "").split("\r\n"):
            if line.startswith("UID:"):
                return line[4:]
        raise AssertionError("缺少 UID 行")

    payload = {
        "trip_history": [
            {
                "trip_id": "trip_1",
                "destination": "上海",
                "start_date": "2026-12-05",
                "end_date": "2026-12-06",
            }
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == []
    assert "uid_token" not in sections["trips"][0]
    store = _real_store("u-legacy-uid")
    try:
        import_user_data(store, sections)
        trips = store.get_trip_history(limit=None)
        assert len(trips) == 1
        assert "uid_token" not in trips[0], "恢复升级前备份不得补发 token"
        uid_before = _uid_of(render_trip_ics(trips[0], "u-legacy-uid"))
        # 真正改动日期后才一次性补发并切换 UID
        store.update_trip(
            "trip_1", {"start_date": "2026-12-08", "end_date": "2026-12-09"}
        )
        trips2 = store.get_trip_history(limit=None)
        assert trips2[0].get("uid_token"), "改动日期后应补发 token"
        uid_after = _uid_of(render_trip_ics(trips2[0], "u-legacy-uid"))
        assert uid_after != uid_before
        # 之后只改目的不再换 UID
        store.update_trip("trip_1", {"purpose": "休假"})
        trips3 = store.get_trip_history(limit=None)
        assert _uid_of(render_trip_ics(trips3[0], "u-legacy-uid")) == uid_after
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ 恢复升级前备份保持旧公式，改动日期后一次性切换")


def test_restore_pre_upgrade_unpadded_dates_keep_legacy_uid():
    """升级前备份的未补零 / 全角日期恢复后保留原文：旧公式 UID 不漂移。

    旧版导出会把存储原文写进 ICS 的 UID 摘要；恢复端若把「2026-1-5」
    改写为「2026-01-05」，同一行程换机后日历 UID 变化、客户端把整趟
    行程当新事件重复追加。
    """
    from utils.trip_export import render_trip_ics

    def _uid_of(text):
        for line in text.replace("\r\n ", "").split("\r\n"):
            if line.startswith("UID:"):
                return line[4:]
        raise AssertionError("缺少 UID 行")

    for index, start in enumerate(["2026-1-5", "２０２６-１-５"]):
        user_id = f"u-legacy-unpadded-{index}"
        payload = {
            "trip_history": [
                {
                    "trip_id": "trip_1",
                    "destination": "上海",
                    "start_date": start,
                    "end_date": "",
                }
            ]
        }
        sections, errors = parse_user_export(
            json.dumps(payload, ensure_ascii=False)
        )
        assert errors == [], errors
        assert sections["trips"][0]["start_date"] == start, (
            "升级前备份的日期原文必须保真"
        )
        uid_before = _uid_of(
            render_trip_ics(
                {
                    "trip_id": "trip_1",
                    "destination": "上海",
                    "start_date": start,
                    "end_date": "",
                },
                user_id,
            )
        )
        store = _real_store(user_id)
        try:
            import_user_data(store, sections)
            trips = store.get_trip_history(limit=None)
            assert trips[0]["start_date"] == start
            assert "uid_token" not in trips[0]
            assert _uid_of(render_trip_ics(trips[0], user_id)) == uid_before
        finally:
            store._close() if hasattr(store, "_close") else None
    print("✓ 升级前备份的未补零 / 全角日期恢复后日历 UID 不变")


def test_import_roundtrip_and_idempotent():
    sections, errors = parse_user_export(json.dumps(_export_payload(), ensure_ascii=False))
    store = _real_store()
    try:
        counts = import_user_data(store, sections)
        assert counts["preferences"] == 2
        assert counts["trips_created"] == 2 and counts["trips_updated"] == 0
        assert counts["messages_added"] == 2 and counts["messages_skipped"] == 0
        assert counts["titles"] == 1 and counts["pinned"] == 1 and counts["archived"] == 0

        assert store.get_preference()["home_location"] == "北京"
        trips = store.get_trip_history(limit=None)
        assert len(trips) == 2 and trips[0]["destination"] == "上海"
        messages = store.get_chat_history(limit=None)
        assert len(messages) == 2
        # 时间戳保真：归一成带时区的 ISO，墙钟时间与备份一致
        from datetime import datetime

        normalized = datetime.fromisoformat(messages[0]["timestamp"])
        assert normalized.tzinfo is not None
        assert normalized.replace(tzinfo=None).isoformat() == "2026-11-01T09:00:00"
        assert messages[0]["session_id"] == "s1"
        assert store.get_session_titles() == {"s1": "上海出差"}
        assert store.get_pinned_sessions() == ["s1"]
        assert store.get_archived_sessions() == []

        # 重复导入：行程全部命中更新、消息全部按内容去重，不产生重复数据
        counts2 = import_user_data(store, sections)
        assert counts2["trips_created"] == 0 and counts2["trips_updated"] == 2
        assert counts2["messages_added"] == 0 and counts2["messages_skipped"] == 2
        assert len(store.get_trip_history(limit=None)) == 2
        assert len(store.get_chat_history(limit=None)) == 2
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ 恢复往返保真且重复导入幂等")


def test_parse_validates_session_ids_and_usage():
    payload = {
        "preferences": ["不是对象"],  # 整段类型错误：记错误、按空处理
        "chat_history": [
            {"role": "user", "content": "合法", "session_id": "s1"},
            {"role": "user", "content": "坏会话", "session_id": "s 1\n注入"},
            {"role": "assistant", "content": '{"reply": "x", "_meta": {"usage": {"calls": "很多"}}}', "session_id": "s1"},
            {"role": "assistant", "content": '{"reply": "y", "_meta": "bad"}', "session_id": "s1"},
            {
                "role": "assistant",
                "content": '{"reply": "z", "_meta": {"usage": {"calls": 1, "input_tokens": NaN}}}',
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": '{"reply": "w", "_meta": {"usage": {"output_tokens": Infinity}}}',
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": '{"reply": "v", "_meta": {"agents": 5}}',
                "session_id": "s1",
            },
            {"role": "assistant", "content": "纯文本回答", "session_id": "s1"},
        ],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert sections["preferences"] == {}
    assert any("preferences 段不是对象" in e for e in errors)
    assert [m["content"] for m in sections["messages"]] == ["合法", "纯文本回答"]
    joined = "；".join(errors)
    assert "会话 ID 非法" in joined
    assert "消息用量字段不是数字" in joined
    assert "消息用量字段不是有限数" in joined, errors
    assert "消息智能体列表不是数组" in joined, errors
    assert "消息元数据不是对象" in joined
    print("✓ 会话 ID / 用量类型校验，偏好类型错误显式报告")


def test_session_id_matches_web_word_semantics():
    """导入的会话 ID 校验与 Web 路径参数（pydantic-core 的 Rust \\w）逐字符一致。"""
    from typing import Annotated

    from pydantic import Field, TypeAdapter, ValidationError
    from utils.identifiers import is_valid_web_id

    adapter = TypeAdapter(Annotated[str, Field(pattern=r"^[\w-]{1,64}$")])
    samples = [
        "s1",
        "用户-1",
        "αβγ",
        "١٢٣",
        "a_b",
        "-lead",
        "a b",
        "a\nb",
        "é",
        "e" + chr(0x301),
        "a" + chr(0x200D) + "b",
        "a" + chr(0x200C) + "b",
        "a" + chr(0xB2),
        "a" * 64,
        "a" * 65,
        "",
        "..",
        "/x",
    ]
    for sample in samples:
        try:
            adapter.validate_python(sample)
            web_ok = True
        except ValidationError:
            web_ok = False
        assert is_valid_web_id(sample) == web_ok, repr(sample)
    print("✓ 导入的会话 ID 校验与 Web 路径一致")


def test_import_session_id_roundtrip_with_web_charset():
    """Web 可创建的零宽连接符会话能恢复；上标数字这类 Web 422 的 ID 被拒绝。"""
    join_id = "a" + chr(0x200D) + "b"
    sections, errors = parse_user_export(
        json.dumps(
            {
                "chat_history": [
                    {"role": "user", "content": "连接符会话", "session_id": join_id}
                ]
            }
        )
    )
    assert errors == [], errors
    assert [m["content"] for m in sections["messages"]] == ["连接符会话"]

    superscript = "a" + chr(0xB2)
    sections, errors = parse_user_export(
        json.dumps(
            {
                "chat_history": [
                    {"role": "user", "content": "上标会话", "session_id": superscript}
                ]
            }
        )
    )
    assert not sections.get("messages"), sections
    assert any("会话 ID 非法" in error for error in errors), errors
    print("✓ 会话 ID 往返字符集与 Web 一致")


def test_import_preserves_message_order():
    """恢复保持备份里的消息顺序：无时间戳旧消息不再被排到回答之后。"""
    payload = {
        "chat_history": [
            {"role": "user", "content": "无时间戳提问", "session_id": "s1"},
            {
                "role": "assistant",
                "content": "有时间戳回答",
                "session_id": "s1",
                "timestamp": "2020-06-01T10:00:00",
            },
            {"role": "user", "content": "较晚", "session_id": "s2", "timestamp": "2026-11-02T10:00:00"},
            {"role": "user", "content": "较早", "session_id": "s2", "timestamp": "2026-11-02T08:00:00"},
        ]
    }
    sections, _ = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert [m["content"] for m in sections["messages"]] == [
        "无时间戳提问",
        "有时间戳回答",
        "较晚",
        "较早",
    ], "全局排序会打乱会话内提问 / 回答顺序"
    store = _real_store("u-order")
    import_user_data(store, sections)
    s1 = store.get_chat_history(session_id="s1")
    assert [m["role"] for m in s1] == ["user", "assistant"], s1
    assert [m["content"] for m in s1] == ["无时间戳提问", "有时间戳回答"]
    print("✓ 恢复保持备份消息顺序")


def test_import_preserves_trip_id_and_timestamp():
    """备份里的 trip_id / timestamp 原样保留，新行程编号从水位继续。"""
    payload = {
        "trip_history": [
            {
                "trip_id": "trip_37",
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "2026-12-02",
                "purpose": "出差",
                "timestamp": "2020-06-01T10:00:00",
            }
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == [], errors
    trip = sections["trips"][0]
    assert trip["trip_id"] == "trip_37"
    assert trip["timestamp"].startswith("2020-06-01"), trip["timestamp"]
    store = _real_store("u-trip-id")
    import_user_data(store, sections)
    restored = store.get_trip_history(limit=None)[0]
    assert restored["trip_id"] == "trip_37", restored
    assert str(restored["timestamp"]).startswith("2020-06-01"), restored
    next_id = store.save_trip_history(
        {
            "origin": "北京",
            "destination": "杭州",
            "start_date": "2026-12-03",
            "purpose": "出差",
        }
    )
    assert next_id == "trip_38", "编号水位要按还原的旧编号抬高"
    print("✓ 恢复保留 trip_id / timestamp 且编号水位继续")


def test_import_drop_sessions_clears_trip_link():
    """drop_sessions 显式清除的会话关联在恢复时写回（不复活死链接）。"""
    from utils.user_import import drop_sessions

    store = _real_store("u-drop-link")
    store.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-02",
            "purpose": "出差",
            "session_id": "s-gone",
        }
    )
    payload = {
        "trip_history": [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "2026-12-02",
                "purpose": "出差",
                "session_id": "s-gone",
            }
        ]
    }
    sections, _ = parse_user_export(json.dumps(payload, ensure_ascii=False))
    drop_sessions(sections, {"s-gone"})
    import_user_data(store, sections)
    restored = store.get_trip_history(limit=None)
    assert len(restored) == 1, restored
    assert restored[0].get("session_id") is None, restored
    print("✓ drop_sessions 的会话关联清除在恢复时生效")


def test_import_accepts_z_suffix_timestamps():
    """备份里的 ...Z（合法 UTC 写法，Python 3.10 的 fromisoformat 不支持）不能丢时间。"""
    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "UTC 时间",
                "session_id": "s-z",
                "timestamp": "2026-11-02T08:00:00Z",
            },
            {
                "role": "user",
                "content": "偏移时间",
                "session_id": "s-z",
                "timestamp": "2026-11-02T09:00:00+00:00",
            },
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == []
    timestamps = [m["timestamp"] for m in sections["messages"]]
    assert timestamps == [
        "2026-11-02T08:00:00+00:00",
        "2026-11-02T09:00:00+00:00",
    ], timestamps
    assert [m["content"] for m in sections["messages"]] == ["UTC 时间", "偏移时间"]
    print("✓ 导入接受 Z 后缀时间戳并按真实时刻排序")


def test_runner_skip_knowledge_only_backup_fails(monkeypatch):
    """只含 knowledge 段的备份在 --skip-knowledge 后没有可恢复数据：退出 1。"""
    payload = {"knowledge": [{"content": "面板片段"}]}
    path = _write_json(payload)
    store = _real_store("u-skip-kb")
    code, out = _run_import(
        monkeypatch, "u-skip-kb", path, store, skip_knowledge=True
    )
    assert code == 1
    assert "没有可恢复的数据" in out and "只含知识片段" in out
    print("✓ --skip-knowledge 只含知识段的备份不再误报成功")


def test_runner_text_summary_and_knowledge_error(monkeypatch):
    """非 --json 摘要含各计数；知识片段失败时打印 ❌ 并退出 1（用户数据已恢复）。"""
    from utils import user_import as import_module

    counts = {
        "preferences": 2,
        "trips_created": 1,
        "trips_updated": 0,
        "messages_added": 3,
        "messages_skipped": 1,
        "titles": 1,
        "pinned": 0,
        "archived": 0,
        "knowledge_imported": 4,
        "knowledge_skipped": 0,
    }
    monkeypatch.setattr(
        import_module, "import_user_data", lambda store, sections, **kwargs: dict(counts)
    )
    path = _write_json(_export_payload())
    store = _real_store("u-text-summary")
    code, out = _run_import(monkeypatch, "u-text-summary", path, store)
    assert code == 0
    assert "已恢复：偏好 2 项" in out
    assert "知识片段新增 4 条（跳过 0 条）" in out

    counts_err = dict(counts, knowledge_error="知识库未初始化")
    monkeypatch.setattr(
        import_module, "import_user_data", lambda store, sections, **kwargs: dict(counts_err)
    )
    code, out = _run_import(monkeypatch, "u-text-summary", path, store)
    assert code == 1
    assert "❌ 知识库未初始化" in out and "用户数据已恢复" in out
    print("✓ user-import 文本摘要与知识片段失败提示")


def test_runner_rejects_gbk_backup_and_directory(monkeypatch):
    """非 UTF-8 备份与目录路径分别命中解码 / IO 错误分支。"""
    store = _real_store("u-badfile")
    gbk_path = os.path.join(
        tempfile.mkdtemp(prefix="chailv_import_"), "gbk.json"
    )
    with io.open(gbk_path, "wb") as handle:
        handle.write("{\"a\": \"中文\"}".encode("gbk"))
    code, out = _run_import(monkeypatch, "u-badfile", gbk_path, store)
    assert code == 1 and "UTF-8" in out

    code, out = _run_import(monkeypatch, "u-badfile", tempfile.mkdtemp(), store)
    assert code == 1 and "读取备份失败" in out
    print("✓ user-import GBK 备份与目录路径友好报错")


def test_preview_does_not_write_and_matches_import():
    from utils.user_import import preview_user_import

    sections, errors = parse_user_export(json.dumps(_export_payload(), ensure_ascii=False))
    assert errors == []
    store = _real_store("u-preview")
    preview = preview_user_import(store, sections)
    assert preview["preferences"] == 2
    assert preview["trips_created"] == 2 and preview["trips_updated"] == 0
    assert preview["messages_added"] == 2 and preview["messages_skipped"] == 0
    assert preview["titles"] == 1 and preview["pinned"] == 1
    # 预览不写库
    assert store.get_preference() == {}
    assert store.get_trip_history(limit=None) == []
    assert store.get_chat_history(limit=None) == []

    counts = import_user_data(store, sections)
    for key in (
        "preferences",
        "trips_created",
        "trips_updated",
        "messages_added",
        "messages_skipped",
        "titles",
        "pinned",
        "archived",
    ):
        assert counts[key] == preview[key], key
    again = preview_user_import(store, sections)
    assert again["trips_created"] == 0 and again["trips_updated"] == 2
    assert again["messages_added"] == 0 and again["messages_skipped"] == 2
    print("✓ 预览只读且计数与真实恢复一致")


def test_import_discards_tombstones_for_restored_messages(monkeypatch):
    """备份恢复后解除恢复消息的删除墓碑，否则短期回填永远看不到恢复轮次。"""
    from config import STORAGE_CONFIG

    from context import storage as storage_module
    from context.short_term_memory import _canonical_timestamp, message_content_id
    from utils.user_import import import_user_data

    calls: list[tuple[str, str, set[str]]] = []
    monkeypatch.setitem(
        STORAGE_CONFIG, "redis_url", "redis://example.invalid:6379/0"
    )
    monkeypatch.setattr(
        storage_module,
        "discard_short_term_tombstones",
        lambda session_id, user_id, content_ids: calls.append(
            (str(session_id), str(user_id), set(content_ids))
        ),
    )
    sections, errors = parse_user_export(
        json.dumps(_export_payload(), ensure_ascii=False)
    )
    assert errors == []
    store = _real_store("u-tomb-restore")
    counts = import_user_data(store, sections)
    assert counts["messages_added"] == 2
    assert len(calls) == 1, calls
    session_id, user_id, fingerprints = calls[0]
    assert user_id == "u-tomb-restore"
    expected = {
        message_content_id(
            {
                "role": message["role"],
                "content": message["content"],
                "timestamp": _canonical_timestamp(message.get("timestamp"))
                or "",
            }
        )
        for message in sections["messages"]
        if str(message.get("session_id")) == session_id
    }
    assert fingerprints == expected and fingerprints
    # 幂等重导（0 新增但全部命中已有库内容）再次解禁：首次解禁若因
    # Redis 抖动失败或进程被中断，重跑必须重试，否则墓碑要等 TTL 才失效
    calls.clear()
    again = import_user_data(store, sections)
    assert again["messages_added"] == 0
    assert len(calls) == 1 and calls[0][2] == expected, calls
    print("✓ 备份恢复解除已恢复消息的删除墓碑（幂等重导重试解禁）")


def test_import_tombstone_discard_skips_deduped_answers(monkeypatch):
    """被去重跳过的回答并未落库，其墓碑不能被解禁。

    恢复备份时旧提问命中去重、随后的旧回答被连带跳过：若按备份全量
    解禁，迟到的跨进程重放会把用户已删除的回答写回短期上下文。
    """
    from config import STORAGE_CONFIG

    from context import storage as storage_module
    from context.short_term_memory import _canonical_timestamp, message_content_id
    from utils.user_import import import_user_data

    calls: list[set[str]] = []
    monkeypatch.setitem(
        STORAGE_CONFIG, "redis_url", "redis://example.invalid:6379/0"
    )
    monkeypatch.setattr(
        storage_module,
        "discard_short_term_tombstones",
        lambda session_id, user_id, content_ids: calls.append(
            set(content_ids)
        ),
    )
    store = _real_store("u-tomb-skip")
    # 库中已有同内容提问（时间戳不同，内容级去重命中）：备份里的旧回答
    # 会被 filter_import_messages 连带跳过，不会落库
    store.add_chat_message(
        "user", "重复问题", "s-skip", timestamp="2026-12-01T10:00:00"
    )
    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "重复问题",
                "session_id": "s-skip",
                "timestamp": "2026-11-01T09:00:00",
            },
            {
                "role": "assistant",
                "content": "旧回答",
                "session_id": "s-skip",
                "timestamp": "2026-11-01T09:00:05",
            },
        ]
    }
    sections, errors = parse_user_export(
        json.dumps(payload, ensure_ascii=False)
    )
    assert errors == []
    counts = import_user_data(store, sections)
    assert counts["messages_added"] == 0
    assert counts["messages_skipped"] == 2
    discarded = set().union(*calls) if calls else set()
    skipped_answer = message_content_id(
        {
            "role": "assistant",
            "content": "旧回答",
            "timestamp": _canonical_timestamp("2026-11-01T09:00:05") or "",
        }
    )
    assert skipped_answer not in discarded, (
        "去重跳过、未落库的回答墓碑必须保留"
    )
    print("✓ 未恢复（去重跳过）的消息不解禁墓碑")


def test_tombstone_discard_skips_history_reads_when_all_messages_added(monkeypatch):
    """首次导入（全部消息新增）不应按会话重读既有历史。

    大账号（2000 会话 / 12 万条）逐会话读取在 JSON 后端要全表过滤
    2000 次、PG 后端 2000 次往返，而 added_keys 已覆盖全部恢复消息时
    这份 existing_by_session 一次都不会被使用。
    """
    from config import STORAGE_CONFIG

    from context import storage as storage_module
    from utils.user_import import _discard_restored_message_tombstones

    monkeypatch.setitem(
        STORAGE_CONFIG, "redis_url", "redis://example.invalid:6379/0"
    )
    discarded: list[str] = []
    monkeypatch.setattr(
        storage_module,
        "discard_short_term_tombstones",
        lambda session_id, user_id, content_ids: discarded.append(
            str(session_id)
        ),
    )
    calls: list[dict] = []

    class _Store:
        user_id = "u-perf"

        def get_chat_history(self, **kwargs):
            calls.append(kwargs)
            return []

    messages = [
        {
            "role": "user",
            "content": f"问题 {index}",
            "session_id": f"s{index}",
            "timestamp": f"2026-11-0{index + 1}T09:00:00",
        }
        for index in range(3)
    ]
    added = [
        {
            "session_id": message["session_id"],
            "role": message["role"],
            "content": message["content"],
        }
        for message in messages
    ]
    _discard_restored_message_tombstones(
        _Store(), messages, added_messages=added
    )
    assert calls == [], "全部消息已新增时不应读取既有历史"
    assert discarded == []
    print("✓ 首次导入的墓碑解禁不读取既有历史")


def test_tombstone_discard_reads_history_once_for_pending_sessions(monkeypatch):
    """幂等重导只为「本次未新增」的会话判定库内身份，且只整表读取一次。"""
    from config import STORAGE_CONFIG

    from context import storage as storage_module
    from utils.user_import import _discard_restored_message_tombstones

    monkeypatch.setitem(
        STORAGE_CONFIG, "redis_url", "redis://example.invalid:6379/0"
    )
    discarded: list[tuple[str, set[str]]] = []
    monkeypatch.setattr(
        storage_module,
        "discard_short_term_tombstones",
        lambda session_id, user_id, content_ids: discarded.append(
            (str(session_id), set(content_ids))
        ),
    )
    calls: list[dict] = []

    class _Store:
        user_id = "u-perf"

        def get_chat_history(self, **kwargs):
            calls.append(kwargs)
            return [
                {
                    "role": "user",
                    "content": "问题 0",
                    "session_id": "s0",
                    "timestamp": "2026-11-01T09:00:00",
                },
                {
                    "role": "user",
                    "content": "问题 1",
                    "session_id": "s1",
                    "timestamp": "2026-11-02T09:00:00",
                },
                # 不在待解禁集合里的会话：不参与判定
                {
                    "role": "user",
                    "content": "别的",
                    "session_id": "s9",
                    "timestamp": "2026-11-03T09:00:00",
                },
            ]

    messages = [
        {
            "role": "user",
            "content": f"问题 {index}",
            "session_id": f"s{index}",
            "timestamp": f"2026-11-0{index + 1}T09:00:00",
        }
        for index in range(2)
    ]
    _discard_restored_message_tombstones(_Store(), messages, added_messages=[])
    assert calls == [{}], "多个会话只需一次整表读取"
    assert {session_id for session_id, _ in discarded} == {"s0", "s1"}
    assert all(fingerprints for _, fingerprints in discarded)
    print("✓ 幂等重导的墓碑解禁只整表读取一次")


def test_import_clears_timestamp_memo_after_finish():
    """导入结束释放导入链路的排序键缓存（大备份最多 20 万条时间戳）。"""
    from utils.timestamps import (
        _cached_import_chronological_key,
        clear_import_chronological_cache,
    )

    clear_import_chronological_cache()
    sections, errors = parse_user_export(
        json.dumps(_export_payload(), ensure_ascii=False)
    )
    assert errors == []
    store = _real_store("u-perf-cache")
    import_user_data(store, sections)
    assert _cached_import_chronological_key.cache_info().currsize == 0, (
        "导入结束后排序键缓存必须清空，避免 Web 进程长期持有"
    )
    print("✓ 导入结束后清空排序键缓存")


def test_import_prepare_and_merge_reuse_cached_sort_keys():
    """导入的预检 / 写入 prepare 与合并排序共用一次时间戳解析。"""
    from context.long_term_memory import _merge_messages_chronologically
    from utils.timestamps import chronological_key, import_chronological_key

    for value in (
        "2026-11-01T09:00:00",
        "2026-11-01T10:00:00+08:00",
        "",
        None,
        "not-a-date",
    ):
        assert import_chronological_key(value) == chronological_key(value)
    history = [
        {"role": "user", "content": "Q1", "timestamp": "2026-11-01T09:00:00"},
        {"role": "assistant", "content": "A1", "timestamp": "2026-11-01T09:00:05"},
    ]
    incoming = [
        {"role": "user", "content": "Q2", "timestamp": "2026-11-02T09:00:00"}
    ]
    assert _merge_messages_chronologically(history, incoming) is True
    assert [row["content"] for row in history] == ["Q1", "A1", "Q2"]
    # 入站为空且历史已有序：不重排、不报告变化
    assert _merge_messages_chronologically(history, []) is False
    # 乱序历史（旧版本追加在末尾）：仍要归位并报告变化
    unsorted = [
        {"role": "user", "content": "新", "timestamp": "2026-11-03T09:00:00"},
        {"role": "user", "content": "旧", "timestamp": "2026-11-01T09:00:00"},
    ]
    assert _merge_messages_chronologically(unsorted, []) is True
    assert [row["content"] for row in unsorted] == ["旧", "新"]
    print("✓ 导入排序键记忆化且合并快路径与稳定排序等价")


def test_import_tombstone_fingerprint_matches_prepared_timestamp(monkeypatch):
    """缺时间戳恢复消息的墓碑指纹必须按落库补齐后的时间戳计算。

    落库前 prepare_import_messages 会给缺失时间戳补锚点；解禁若按备份
    原始时间戳（None→""）计算，指纹与墓碑里记录的落库指纹不同，无时间
    戳的恢复轮次永远解不了禁。
    """
    from config import STORAGE_CONFIG

    from context import storage as storage_module
    from context.short_term_memory import _canonical_timestamp, message_content_id
    from utils.chat_import import prepare_import_messages
    from utils.user_import import import_user_data

    calls: list[set[str]] = []
    monkeypatch.setitem(
        STORAGE_CONFIG, "redis_url", "redis://example.invalid:6379/0"
    )
    monkeypatch.setattr(
        storage_module,
        "discard_short_term_tombstones",
        lambda session_id, user_id, content_ids: calls.append(
            set(content_ids)
        ),
    )
    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "Q1",
                "session_id": "s-miss",
                "timestamp": "2026-11-01T09:00:00",
            },
            {
                "role": "assistant",
                "content": "A1",
                "session_id": "s-miss",
                "timestamp": "2026-11-01T09:00:01",
            },
            {
                "role": "user",
                "content": "Q2",
                "session_id": "s-miss",
                "timestamp": "",
            },
            {
                "role": "assistant",
                "content": "A2",
                "session_id": "s-miss",
                "timestamp": "",
            },
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == []
    store = _real_store("u-tomb-missing-ts")
    import_user_data(store, sections)
    assert len(calls) == 1, calls
    prepared = prepare_import_messages(sections["messages"])
    expected = {
        message_content_id(
            {
                "role": message["role"],
                "content": message["content"],
                "timestamp": _canonical_timestamp(message["timestamp"]) or "",
            }
        )
        for message in prepared
    }
    assert calls[0] == expected, calls[0] ^ expected
    empty_fingerprint = message_content_id(
        {"role": "user", "content": "Q2", "timestamp": ""}
    )
    assert empty_fingerprint not in calls[0], (
        "缺时间戳消息不能按原始空时间戳计算指纹"
    )
    print("✓ 缺时间戳恢复消息的墓碑指纹与落库口径一致")


def test_preview_matches_import_on_global_knowledge_limit(monkeypatch):
    """恢复前知识库已越限（合并复核按基线豁免）：预览与真实导入同结论。

    真实导入的知识段会被全局上限拒绝并记 knowledge_error——预览不能报
    「将新增 N 条」（--dry-run ok=true、真跑 ok=false 会让脚本误判），
    用户数据两侧照常恢复。
    """
    from pathlib import Path

    from utils import knowledge_admin
    from utils.user_import import import_user_data, preview_user_import
    from utils import user_import as module

    class _FakeAgent:
        def __init__(self):
            self.calls = []

        def add_documents(self, documents):
            self.calls.append(documents)
            return {"status": "success", "ids": [1], "total_count": 1}

    agent = _FakeAgent()
    monkeypatch.setattr(knowledge_admin, "_get_agent", lambda: agent)
    monkeypatch.setattr(
        knowledge_admin,
        "_existing_contents",
        lambda: [f"旧-{i}" for i in range(50001)],
    )
    monkeypatch.setattr(knowledge_admin, "_existing_group_layout", lambda: {})
    monkeypatch.setattr(knowledge_admin, "knowledge_db_path", lambda: Path(__file__))
    # 合并体积复核按「导入前基线已越限、知识轴豁免」放行（既有行为）
    monkeypatch.setattr(
        module, "merged_backup_limit_problem", lambda *args, **kwargs: None
    )
    # 模型探测不在本用例范围（越限在写入前拒绝，不依赖模型）
    monkeypatch.setattr(module, "_knowledge_ready_probe", lambda: None)

    sections = {
        "preferences": {"home_location": "北京"},
        "trips": [],
        "messages": [],
        "titles": {},
        "pinned": [],
        "archived": [],
        "knowledge": [{"content": "全新知识", "metadata": {}}],
    }
    store = _real_store("u-preview-kb-limit")
    preview = preview_user_import(store, sections)
    assert "超过导出上限" in preview.get("knowledge_error", ""), preview
    assert not preview.get("knowledge_imported"), preview

    counts = import_user_data(store, sections)
    assert "超过导出上限" in counts.get("knowledge_error", ""), counts
    assert not counts.get("knowledge_imported"), counts
    assert counts["preferences"] == preview["preferences"] == 1
    assert agent.calls == [], "越限知识段不得写入"
    print("✓ 恢复预览与真实导入在知识库越限时同结论")


def test_exporter_json_is_importable():
    """user-export 实际写出的 JSON 必须能被 user-import 解析（防 schema 漂移）。"""
    from utils.exporter import export_files

    payload = _export_payload()
    with tempfile.TemporaryDirectory(prefix="chailv_uimport_export_") as tmp:
        paths = export_files(payload, tmp)
        json_path = next(p for p in paths if str(p).endswith(".json"))
        sections, errors = parse_user_export(json_path.read_text(encoding="utf-8"))
    assert errors == [], errors
    assert sections["preferences"] == {"home_location": "北京", "hotel_brands": ["汉庭", "如家"]}
    assert len(sections["trips"]) == 2 and len(sections["messages"]) == 2
    assert sections["titles"] == {"s1": "上海出差"}
    assert sections["pinned"] == ["s1"]
    print("✓ user-export 实际输出可直接被 user-import 解析")


def test_import_batches_preference_writes(monkeypatch):
    """偏好恢复在同一次 write_batch 内完成（JSON 后端只重载 + 写盘一次）。"""
    from utils.user_import import import_user_data

    sections, errors = parse_user_export(
        json.dumps(
            {
                "preferences": {
                    "home_location": "北京",
                    "hotel_brands": ["汉庭", "如家"],
                    "airlines": ["东航"],
                }
            },
            ensure_ascii=False,
        )
    )
    assert errors == [], errors
    store = _real_store("u-pref-batch")
    batches = []
    original = store.write_batch

    @contextlib.contextmanager
    def tracked_batch():
        batches.append(True)
        with original() as batched:
            yield batched

    monkeypatch.setattr(store, "write_batch", tracked_batch)
    counts = import_user_data(store, sections)
    assert counts["preferences"] == 3
    assert batches == [True], batches
    assert store.get_preference("home_location") == "北京"
    print("✓ 偏好恢复合并为一次批量写入")


def test_import_batches_session_metadata_writes(monkeypatch):
    """标题 / 置顶 / 归档三段恢复合并为一次 write_batch（JSON 后端只写盘一次）。"""
    from utils.user_import import import_user_data

    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "你好",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "s1",
            }
        ],
        "session_titles": {"s1": "上海出差"},
        "pinned_sessions": ["s1"],
        "archived_sessions": ["s1"],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == [], errors
    store = _real_store("u-meta-batch")
    batches: list[bool] = []
    saves: list[bool] = []
    original_batch = store.write_batch
    original_save = store._save

    @contextlib.contextmanager
    def tracked_batch():
        batches.append(True)
        with original_batch() as batched:
            yield batched

    def tracked_save():
        saves.append(True)
        return original_save()

    monkeypatch.setattr(store, "write_batch", tracked_batch)
    monkeypatch.setattr(store, "_save", tracked_save)
    counts = import_user_data(store, sections)
    assert counts["titles"] == 1 and counts["pinned"] == 1 and counts["archived"] == 1
    assert batches == [True], batches
    # 消息段一次 + 元数据批一次；三段不再各自整份写回
    assert len(saves) == 2, saves
    assert store.get_session_titles() == {"s1": "上海出差"}
    print("✓ 会话元数据恢复合并为一次批量写入")


def test_import_batch_metadata_rollback_zeroes_counts(monkeypatch):
    """元数据批内失败整体回滚：三段计数清零，只报告真正提交的前段。"""
    from utils.user_import import PartialImportError, import_user_data

    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "你好",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "s1",
            }
        ],
        "session_titles": {"s1": "上海出差"},
        "pinned_sessions": ["s1"],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == [], errors
    store = _real_store("u-meta-rollback")

    def boom(*args, **kwargs):
        raise RuntimeError("模拟置顶写入失败")

    monkeypatch.setattr(store, "set_sessions_pinned", boom)
    with pytest.raises(PartialImportError) as captured:
        import_user_data(store, sections)
    # 批内失败整体回滚：标题也不能被报成已提交，只剩消息段
    assert captured.value.created == 1
    assert store.get_session_titles() == {}
    print("✓ 元数据批失败回滚后计数不虚报")


def test_partial_import_still_discards_restored_tombstones(monkeypatch):
    """元数据段失败（消息已提交）也要解除恢复消息的墓碑。

    否则用户按提示重跑时消息已去重（新增 0），墓碑永远不解禁——恢复的
    轮次只存在于面板 / 长期记忆，模型上下文永远缺这一轮。
    """
    from config import STORAGE_CONFIG

    from context import storage as storage_module
    from utils.user_import import PartialImportError, import_user_data

    calls: list[tuple[str, str, set[str]]] = []
    monkeypatch.setitem(
        STORAGE_CONFIG, "redis_url", "redis://example.invalid:6379/0"
    )
    monkeypatch.setattr(
        storage_module,
        "discard_short_term_tombstones",
        lambda session_id, user_id, content_ids: calls.append(
            (str(session_id), str(user_id), set(content_ids))
        ),
    )
    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "要去上海",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": "好的",
                "timestamp": "2026-11-01T09:00:01",
                "session_id": "s1",
            },
        ],
        "session_titles": {"s1": "上海出差"},
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == []
    store = _real_store("u-partial-tomb")
    original_titles = store.set_session_titles

    def boom(*args, **kwargs):
        raise RuntimeError("模拟标题写入失败")

    monkeypatch.setattr(store, "set_session_titles", boom)
    with pytest.raises(PartialImportError):
        import_user_data(store, sections)
    assert len(store.get_chat_history(session_id="s1")) == 2, (
        "消息段已提交，部分成功状态成立"
    )
    assert len(calls) == 1 and calls[0][0] == "s1" and calls[0][2], (
        "消息落库成功即应解除墓碑，不能等整次导入成功"
    )
    # 修复元数据写入后重跑：消息去重为 0 新增，但本次全部命中已有库
    # 内容，仍要重试解禁（首次解禁可能因 Redis 抖动失败）
    monkeypatch.setattr(store, "set_session_titles", original_titles)
    counts = import_user_data(store, sections)
    assert counts["messages_added"] == 0
    assert len(calls) == 2, "0 新增但命中已有内容的幂等重导要重试解禁"
    assert calls[1][2] == calls[0][2]
    print("✓ 部分成功的导入同样解除恢复消息墓碑（重跑重试）")


def test_import_duplicate_message_counts():
    """同一会话里重复的相同提问：按出现次数补齐，不多也不少。"""
    payload = {
        "chat_history": [
            {"role": "user", "content": "同一句话", "timestamp": "2026-11-01T09:00:00", "session_id": "s1"},
            {"role": "user", "content": "同一句话", "timestamp": "2026-11-01T09:01:00", "session_id": "s1"},
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    store = _real_store("u-dup")
    counts = import_user_data(store, sections)
    assert counts["messages_added"] == 2
    counts2 = import_user_data(store, sections)
    assert counts2["messages_added"] == 0 and counts2["messages_skipped"] == 2
    assert len(store.get_chat_history(limit=None)) == 2
    print("✓ 重复消息多重集去重")


def _run_import(
    monkeypatch,
    user_id,
    path,
    store,
    as_json=False,
    dry_run=False,
    skip_knowledge=False,
):
    monkeypatch.setattr(cli, "_open_cli_store", lambda user_id, **kwargs: store)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_user_import_standalone(
            user_id,
            path,
            as_json=as_json,
            dry_run=dry_run,
            skip_knowledge=skip_knowledge,
        )
    return code, buf.getvalue()


def test_cli_import_truncated_skips_disclose_remaining(monkeypatch):
    """文本模式只列前 10 条跳过原因时必须明示「其余 N 条」，--json 给全量。"""
    payload = _export_payload()
    payload["chat_history"] = [
        {
            "role": "user",
            "content": "合法消息",
            "timestamp": "2026-11-01T09:00:00",
            "session_id": "s1",
        }
    ] + [
        {
            "role": "bad",
            "content": f"坏消息{i}",
            "timestamp": "2026-11-01T09:00:01",
            "session_id": "s1",
        }
        for i in range(15)
    ]
    path = _write_json(payload)
    store = _real_store("u-trunc")
    code, out = _run_import(monkeypatch, "u-trunc", path, store, dry_run=True)
    skip_lines = [
        line for line in out.splitlines() if line.strip().startswith("跳过：")
    ]
    assert len(skip_lines) == 10, out
    assert "其余 5 条跳过原因未显示" in out, out

    code, out = _run_import(
        monkeypatch, "u-trunc", path, store, dry_run=True, as_json=True
    )
    data = json.loads(out)
    assert len(data["skipped"]) == 15
    print("✓ user-import 文本截断明示其余条数")


def test_runner_json_output(monkeypatch):
    path = _write_json(_export_payload())
    store = _real_store("u-cli")
    code, out = _run_import(monkeypatch, "u-cli", path, store, as_json=True)
    payload = json.loads(out)
    assert code == 0 and payload["ok"] is True
    assert payload["preferences"] == 2
    assert payload["trips_created"] == 2
    assert payload["messages_added"] == 2
    assert payload["skipped"] == []
    print("✓ user-import --json 输出")


def test_runner_dry_run(monkeypatch):
    path = _write_json(_export_payload())
    store = _real_store("u-dry")
    code, out = _run_import(
        monkeypatch, "u-dry", path, store, as_json=True, dry_run=True
    )
    payload = json.loads(out)
    assert code == 0 and payload["dry_run"] is True
    assert payload["preferences"] == 2 and payload["messages_added"] == 2
    assert payload["trips_created"] == 2
    assert store.get_chat_history(limit=None) == []
    assert store.get_trip_history(limit=None) == []
    print("✓ user-import --dry-run 预览且不写库")


def test_runner_errors(monkeypatch):
    store = _real_store("u-err")
    code, out = _run_import(monkeypatch, "bad id!", "/tmp/x.json", store)
    assert code == 1 and "用户 ID" in out
    code, out = _run_import(monkeypatch, "u1", "/nonexistent/file.json", store)
    assert code == 1 and "文件不存在" in out

    bad = os.path.join(tempfile.mkdtemp(prefix="chailv_uimport_"), "bad.json")
    io.open(bad, "w", encoding="utf-8").write("{}")
    code, out = _run_import(monkeypatch, "u1", bad, store, as_json=True)
    payload = json.loads(out)
    assert code == 1 and payload["ok"] is False
    assert "没有可恢复的数据" in payload["error"]
    print("✓ 非法用户 / 文件不存在 / 空备份失败")


def test_runner_reports_partial_commit_when_late_section_fails(monkeypatch):
    """后段（消息）写入失败时，已提交的偏好 / 行程必须如实报告。"""
    path = _write_json(_export_payload())
    store = _real_store("u-partial")

    def boom(*args, **kwargs):
        raise RuntimeError("模拟消息批量写盘失败：磁盘已满")

    monkeypatch.setattr(store, "add_chat_messages", boom)
    code, out = _run_import(monkeypatch, "u-partial", path, store)
    assert code == 1
    assert "已提交" in out and "可安全重跑" in out, out
    # 偏好 / 行程确实已落库（部分提交口径与实际一致）
    assert store.get_preference()["home_location"] == "北京"
    trips = store.get_trip_history(limit=None)
    assert {trip["destination"] for trip in trips} == {"上海", "成都"}

    # 未提交任何数据的失败不制造「已提交 0 条」噪音
    cold = _real_store("u-cold")

    def no_write(*args, **kwargs):
        raise RuntimeError("任何写入之前失败")

    monkeypatch.setattr(cold, "save_trip_histories", no_write)
    # 备份只有行程段：行程段失败于任何写入之前
    trips_only = {"trip_history": _export_payload()["trip_history"]}
    code, out = _run_import(
        monkeypatch, "u-cold", _write_json(trips_only), cold
    )
    assert code == 1 and "已提交" not in out, out
    print("✓ user-import 后段失败如实报告已提交部分")


def test_runner_all_sessions_skipped_reports_failure(monkeypatch):
    """备份条目全部落在保留字会话：不能报「已恢复」+ 退出 0。"""
    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "保留字会话",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "export",
            }
        ],
        "session_titles": {"export": "坏标题"},
    }
    path = _write_json(payload)
    store = _real_store("u-skipped")
    code, out = _run_import(monkeypatch, "u-skipped", path, store, as_json=True)
    data = json.loads(out)
    assert code == 1 and data["ok"] is False, data
    assert "没有可恢复的数据" in data["error"], data
    assert "保留字" in data["error"], data
    assert store.get_chat_history(limit=None) == []

    code, out = _run_import(monkeypatch, "u-skipped", path, store)
    assert code == 1 and "已恢复" not in out, out

    code, out = _run_import(
        monkeypatch, "u-skipped", path, store, as_json=True, dry_run=True
    )
    assert code == 1, out

    # 混合备份（保留字会话 + 正常会话）仍应成功并恢复正常会话
    mixed = {
        "chat_history": [
            {
                "role": "user",
                "content": "坏会话",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "export",
            },
            {
                "role": "user",
                "content": "好会话",
                "timestamp": "2026-11-01T09:01:00",
                "session_id": "s-ok",
            },
        ]
    }
    mixed_path = _write_json(mixed)
    code, out = _run_import(
        monkeypatch, "u-mixed", mixed_path, store, as_json=True
    )
    data = json.loads(out)
    assert code == 0 and data["ok"] is True, data
    assert data["messages_added"] == 1, data
    print("✓ 全部跳过会话的恢复报失败，混合备份仍成功")


def test_runner_rejects_oversized_backup(monkeypatch):
    from utils import user_import as user_import_module

    path = _write_json(_export_payload())
    store = _real_store("u-big")
    # CLI 预检按原始字节读取上限拒绝（逻辑 50 MB 上限在解析后按导出形状
    # 复核）；monkeypatch 原始预算验证解析前早退路径
    monkeypatch.setattr(user_import_module, "MAX_BACKUP_RAW_BYTES", 1)
    code, out = _run_import(monkeypatch, "u-big", path, store, as_json=True)
    payload = json.loads(out)
    assert code == 1 and "读取上限" in payload["error"]
    print("✓ 超大备份文件被拒绝")


def test_runner_dispatch(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli,
        "run_user_import_standalone",
        lambda user_id, path, as_json=False, dry_run=False, skip_knowledge=False: (
            calls.append((user_id, path, as_json, dry_run, skip_knowledge)) or 0
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["cli.py", "user-import", "u1", "backup.json", "--json", "--dry-run"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("u1", "backup.json", True, True, False)

    monkeypatch.setattr(sys, "argv", ["cli.py", "user-import", "u1"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    print("✓ user-import dispatch 与用法错误")


def test_bulk_storage_helpers():
    """批量接口：行程去重计数、会话元数据只对存在的会话生效。"""
    store = _real_store("u-bulk")
    created, updated = store.save_trip_histories(
        [
            {"origin": "北京", "destination": "上海", "start_date": "2026-12-01"},
            {"origin": "北京", "destination": "上海", "start_date": "2026-12-01", "purpose": "会议"},
            {"origin": "杭州", "destination": "成都", "start_date": "2026-12-10"},
        ]
    )
    assert (created, updated) == (2, 1), (created, updated)
    trips = store.get_trip_history(limit=None)
    assert len(trips) == 2
    assert trips[0]["purpose"] == "会议", "批量内的重复行程应更新既有记录"
    again = store.save_trip_histories(trips[:1])
    assert again == (0, 1)

    store.add_chat_message("user", "hi", "sess-bulk")
    assert store.set_session_titles({"sess-bulk": "批量标题", "ghost": "悬空"}) == 1
    assert store.set_sessions_pinned(["sess-bulk", "ghost"]) == 1
    assert store.set_sessions_archived(["sess-bulk", "ghost"]) == 1
    assert store.get_session_titles() == {"sess-bulk": "批量标题"}
    assert store.get_pinned_sessions() == ["sess-bulk"]
    assert store.get_archived_sessions() == ["sess-bulk"]
    print("✓ 批量存储接口（行程去重 / 元数据仅存在会话）")


def test_parse_tolerates_bad_timestamps_and_rows():
    payload = {
        "preferences": {"k" * 65: "太长键", "ok": "值"},
        "trip_history": [
            "不是对象",
            {"destination": "上海", "start_date": "2026-12-01", "end_date": "2026-12-32"},
        ],
        "chat_history": [
            "不是对象",
            {"role": "user", "content": "时间戳非法", "session_id": "s1", "timestamp": "not-a-date"},
            {"role": "assistant", "content": "数字时间", "session_id": "s1", "timestamp": 123},
            {"role": "user", "content": "空时间", "session_id": "s1", "timestamp": ""},
        ],
        "session_titles": {"s1": "  ", "missing": "悬空"},
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert sections["preferences"] == {"ok": "值"}
    # 无法解析的返程日期原样保留（保真），不整条丢弃
    assert [t["end_date"] for t in sections["trips"]] == ["2026-12-32"]
    assert [m["timestamp"] for m in sections["messages"]] == [None, None, None]
    assert sections["titles"] == {}
    joined = "；".join(errors)
    assert "键名非法" in joined
    assert "不是对象" in joined
    print("✓ 非法时间戳 / 行类型 / 超长键名逐条容忍")


def test_parse_limits_preferences():
    payload = {"preferences": {f"k{i}": i for i in range(205)}}
    sections, errors = parse_user_export(json.dumps(payload))
    assert len(sections["preferences"]) == 200
    assert any("偏好超过 200 个" in e for e in errors)
    print("✓ 偏好数量上限")



def test_parse_trip_and_knowledge_edge_rows():
    """行程空出发日期 / 非法会话 ID、知识片段 NUL 与坏 parts 元数据逐条处理。"""
    from utils.user_import import drop_sessions

    payload = {
        "trip_history": [
            {"destination": "上海", "start_date": "", "end_date": ""},
            {"destination": "杭州", "start_date": "2026-01-01", "session_id": "bad id!"},
        ],
        "knowledge": [
            {
                "content": "含NUL" + chr(0) + "内容",
                "metadata": {"group": "g1", "part": "1", "parts": "2"},
            },
            {
                "content": "元数据坏",
                "metadata": {
                    "group": "g2",
                    "part": "1",
                    "parts": "2",
                    "category": "坏" + chr(0) + "值",
                },
            },
            {"content": "坏parts", "metadata": {"group": "g3", "part": "1", "parts": "abc"}},
            {"content": "坏part号", "metadata": {"group": "g4", "part": "x", "parts": "2"}},
        ],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert [trip["destination"] for trip in sections["trips"]] == ["杭州"]
    assert any("出发日期为空" in error for error in errors), errors
    assert any("会话 ID 非法" in error for error in errors), errors
    # 内容与元数据各一条 NUL：都按「包含 NUL 字符」逐条跳过
    assert sum("包含 NUL 字符" in error for error in errors) == 2, errors
    # part 非数字按 0 处理 → 组校验按分片编号问题报出该组
    assert any("知识分片组" in error for error in errors), errors

    # 空集合直接返回（Web / CLI 墓碑剔除路径）
    sections_before = {"messages": [{"content": "x"}]}
    drop_sessions(sections_before, set())
    assert sections_before["messages"] == [{"content": "x"}]
    print("✓ 行程空日期 / 坏会话 ID、知识片段 NUL 与坏 parts 元数据")


def test_import_restores_archived_and_reports_generic_knowledge_error(monkeypatch):
    """归档会话随备份恢复；知识库导入的通用异常计入 knowledge_error 而非中断。"""
    from utils import knowledge_admin as admin_module

    payload = {
        "archived_sessions": ["s-arch"],
        "chat_history": [
            {"role": "user", "content": "旧消息", "session_id": "s-arch"}
        ],
        "knowledge": [{"content": "知识", "metadata": {}}],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == [], errors
    store = _real_store("u-arch")
    try:

        def boom(documents, dry_run=False, *, return_pieces=False):
            if dry_run:
                # 锁内复核的规划照常成功（失败的是真实写入）
                return {
                    "imported": 0,
                    "skipped": 0,
                    "would_import": len(documents),
                    "pieces": list(documents),
                }
            raise RuntimeError("milvus down")

        monkeypatch.setattr(admin_module, "import_documents", boom)
        counts = import_user_data(store, sections)
        assert counts.get("archived") == 1, counts
        assert "知识片段恢复失败" in counts.get("knowledge_error", ""), counts
        assert "s-arch" in store.get_archived_sessions()
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ 归档恢复与知识库通用错误上报")


def test_parse_limits_trips_messages_and_knowledge(monkeypatch):
    """行程 / 消息 / 知识片段超出上限时截断并报错（含坏 parts 声明）。"""
    from utils import user_import as module

    monkeypatch.setattr(module, "_MAX_TRIPS", 1)
    monkeypatch.setattr(module, "_MAX_MESSAGES", 1)
    monkeypatch.setattr(module, "_MAX_KNOWLEDGE", 1)
    payload = {
        "trip_history": [
            {"destination": "甲", "start_date": "2026-01-01"},
            {"destination": "乙", "start_date": "2026-01-02"},
        ],
        "chat_history": [
            {"role": "user", "content": "一", "session_id": "s1"},
            {"role": "user", "content": "二", "session_id": "s1"},
        ],
        "knowledge": [
            {
                "content": "组片",
                "metadata": {"group": "g-cap", "part": "1", "parts": "abc"},
            },
            {"content": "多出来了", "metadata": {}},
        ],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert any("行程超过" in error for error in errors), errors
    assert any("聊天消息超过" in error for error in errors), errors
    assert any("知识片段超过" in error for error in errors), errors
    assert [trip["destination"] for trip in sections["trips"]] == ["甲"]
    assert len(sections["messages"]) == 1
    assert [item["content"] for item in sections["knowledge"]] == ["组片"]
    print("✓ 行程 / 消息 / 知识片段超限截断（含坏 parts 声明）")


def test_parse_knowledge_section_and_import(monkeypatch):
    """备份的 knowledge 段：解析校验、预览计数、导入计数与错误上报。"""
    from utils import knowledge_admin as admin_module

    payload = {
        "knowledge": [
            {"content": "知识一", "metadata": {"category": "住宿"}},
            {"content": "", "metadata": {}},
            "不是对象",
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert [item["content"] for item in sections["knowledge"]] == ["知识一"]
    assert sum("知识片段" in error for error in errors) == 2
    preview = None
    store = _real_store("u-knowledge")
    from utils.user_import import preview_user_import

    preview = preview_user_import(store, sections)
    assert preview["knowledge"] == 1

    calls = []

    def fake_import(documents, dry_run=False, *, return_pieces=False):
        calls.append(documents)
        return {"imported": 1, "skipped": 0, "skipped_invalid": 0, "skipped_duplicate": 0}

    monkeypatch.setattr(admin_module, "import_documents", fake_import)
    counts = import_user_data(store, sections)
    assert counts["knowledge_imported"] == 1 and counts["knowledge_skipped"] == 0
    assert calls and calls[0][0]["content"] == "知识一"

    def missing_db(documents, dry_run=False, *, return_pieces=False):
        raise FileNotFoundError("知识库未初始化")

    monkeypatch.setattr(admin_module, "import_documents", missing_db)
    counts = import_user_data(store, sections)
    assert "knowledge_error" in counts and "未初始化" in counts["knowledge_error"]
    print("✓ knowledge 段解析 / 预览 / 导入与错误上报")


def test_parse_knowledge_section_wrong_type():
    sections, errors = parse_user_export(json.dumps({"knowledge": {"a": 1}}))
    assert sections == {}
    assert any("knowledge 段不是数组" in error for error in errors)
    print("✓ knowledge 段类型错误显式报告")

def test_runner_knowledge_error_and_skip(monkeypatch):
    """知识片段恢复失败：用户数据已恢复但退出码 1；--skip-knowledge 跳过。"""
    from utils import knowledge_admin as admin_module

    path = _write_json(
        {"knowledge": [{"content": "知识一"}], "preferences": {"home_location": "北京"}}
    )
    store = _real_store("u-kb-cli")

    def missing(documents, dry_run=False, *, return_pieces=False):
        raise FileNotFoundError("知识库未初始化")

    monkeypatch.setattr(admin_module, "import_documents", missing)
    code, out = _run_import(monkeypatch, "u-kb-cli", path, store, as_json=True)
    payload = json.loads(out)
    assert code == 1 and payload["ok"] is False
    assert "knowledge_error" in payload
    assert store.get_preference().get("home_location") == "北京", "用户数据仍应恢复"

    calls = []

    def fake_import(documents, dry_run=False, *, return_pieces=False):
        calls.append(documents)
        return {"imported": 1, "skipped": 0, "skipped_invalid": 0, "skipped_duplicate": 0}

    monkeypatch.setattr(admin_module, "import_documents", fake_import)
    code, out = _run_import(
        monkeypatch,
        "u-kb-cli-skip",
        path,
        _real_store("u-kb-cli-skip"),
        as_json=True,
        skip_knowledge=True,
    )
    payload = json.loads(out)
    assert code == 0 and payload["ok"] is True
    assert payload["skip_knowledge"] is True
    assert payload["knowledge_imported"] == 0
    assert calls == [], "--skip-knowledge 不得触碰知识库"
    print("✓ 知识片段失败上报 / --skip-knowledge 跳过")

def test_parse_rejects_nul_and_lone_surrogates():
    """NUL / 孤立代理项在 PostgreSQL / JSON 后端不可恢复，导入时拒绝。"""
    payload = {
        "chat_history": [
            {"role": "user", "content": "a\x00b", "session_id": "s1"},
            {"role": "user", "content": "bad\ud800", "session_id": "s1"},
            {"role": "user", "content": "正常提问", "session_id": "s1"},
        ],
        "trip_history": [
            {"destination": "上海\x00", "start_date": "2026-01-01"},
        ],
        "session_titles": {"s1": "标题\ud800"},
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=True))
    assert [message["content"] for message in sections["messages"]] == ["正常提问"]
    assert sections["trips"] == []
    assert sections["titles"] == {}
    assert any("NUL" in error for error in errors), errors
    assert any("孤立代理项" in error for error in errors), errors
    print("✓ NUL / 孤立代理项在导入时被拒绝")


def test_parse_rejects_non_finite_meta_durations():
    """_meta.elapsed / agents[].duration 非有限数会让状态接口永久 500。"""
    payload = {
        "chat_history": [
            {
                "role": "assistant",
                "content": json.dumps(
                    {"status": "completed", "results": [], "_meta": {"elapsed": float("inf")}}
                ),
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "status": "completed",
                        "results": [],
                        "_meta": {"agents": [{"name": "x", "duration": float("nan")}]},
                    }
                ),
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": json.dumps(
                    {"status": "completed", "results": [], "_meta": {"elapsed": 1.5}}
                ),
                "session_id": "s1",
            },
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=True))
    assert len(sections["messages"]) == 1, "只有合法耗时的消息可恢复"
    assert any("消息耗时不是有限数" in error for error in errors), errors
    assert any("智能体耗时不是有限数" in error for error in errors), errors
    print("✓ 非有限耗时在导入时被拒绝")


def test_parse_rejects_bad_meta_shapes():
    """_meta 内的类型错误、深嵌套与非有限数列表都被拒绝，旧文本消息保留。"""

    def content(meta):
        return json.dumps({"status": "completed", "results": [], "_meta": meta})

    deep = []
    cursor = deep
    for _ in range(40):
        nested = []
        cursor.append(nested)
        cursor = nested

    payload = {
        "chat_history": [
            {
                "role": "assistant",
                "content": content({"agents": [{"duration": "5s"}]}),
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": content({"schedule": 5}),
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": content({"elapsed": "3s"}),
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": content({"usage": 5}),
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": content({"anything": deep}),
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": content({"list": [float("nan")]}),
                "session_id": "s1",
            },
            # 以 { 开头但不是合法 JSON 的普通文本：按旧格式原样保留
            {
                "role": "assistant",
                "content": "{这不是 JSON",
                "session_id": "s1",
            },
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload))
    assert len(sections["messages"]) == 1, errors
    assert sections["messages"][0]["content"].startswith("{这不是"), errors
    assert any("智能体耗时不是数字" in error for error in errors), errors
    assert any("消息执行路线不是数组" in error for error in errors), errors
    assert any("消息耗时不是数字" in error for error in errors), errors
    assert any("消息用量不是对象" in error for error in errors), errors
    assert any("消息元数据嵌套过深" in error for error in errors), errors
    assert any("消息元数据含非有限数" in error for error in errors), errors
    print("✓ _meta 形状错误 / 深嵌套 / 非有限数列表被拒绝")


def test_parse_drops_whole_knowledge_group_with_invalid_part():
    """组内有无效分片时整组丢弃：只删坏分片会让知识恢复因缺片整体失败。"""
    payload = {
        "knowledge": [
            {
                "content": "第一片",
                "metadata": {"group": "gX", "part": "1", "parts": "2"},
            },
            {
                "content": "",
                "metadata": {"group": "gX", "part": "2", "parts": "2"},
            },
            {"content": "完整文档", "metadata": {}},
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert [item["content"] for item in sections["knowledge"]] == ["完整文档"]
    assert any("同组含无效分片" in error for error in errors), errors
    print("✓ knowledge 组内坏分片整组跳过（不拖垮其它文档）")


def test_import_enforces_preference_type_limit():
    """恢复后偏好类型并集超过上限时拒绝（否则导出会永久被拒）。"""
    store = _real_store("u-pref-limit")
    try:
        for index in range(200):
            store.save_preference(f"p{index}", "v")
        sections, _errors = parse_user_export(
            json.dumps({"preferences": {f"q{i}": "v" for i in range(200)}})
        )
        with pytest.raises(ValueError) as info:
            import_user_data(store, sections)
        assert "偏好类型" in str(info.value), info.value
        assert len(store.get_preference()) == 200, "拒绝时不能已写入部分新类型"
        # 覆盖同名类型不增加总量：并集仍为 200，允许恢复
        sections2, _errors2 = parse_user_export(
            json.dumps({"preferences": {f"p{i}": "new" for i in range(200)}})
        )
        import_user_data(store, sections2)
        assert len(store.get_preference()) == 200
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ 偏好类型并集上限在恢复入口生效")


def test_import_keeps_existing_purpose_when_backup_lacks_it():
    """备份行程缺目的时不补默认「出差」：不能改写用户编辑过的目的。"""
    store = _real_store("u-purpose")
    try:
        store.save_trip_history(
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "2026-12-03",
                "purpose": "拜访客户",
            }
        )
        sections, _errors = parse_user_export(
            json.dumps(
                {
                    "trip_history": [
                        {
                            "origin": "北京",
                            "destination": "上海",
                            "start_date": "2026-12-01",
                            "end_date": "2026-12-03",
                        }
                    ]
                }
            )
        )
        counts = import_user_data(store, sections)
        assert counts["trips_updated"] == 1, counts
        trips = store.get_trip_history(limit=None)
        assert trips[0]["purpose"] == "拜访客户", trips
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ 恢复不覆盖既有行程目的")


def test_sections_limit_problem_reflects_export_format(monkeypatch):
    """恢复段按导出格式（indent=2）复核体积，紧凑备份不能绕过。"""
    from utils import user_import as module

    messages = [
        {"role": "user", "content": "内容", "session_id": "s1"} for _ in range(50)
    ]
    sections, _errors = parse_user_export(
        json.dumps({"chat_history": messages}, ensure_ascii=False)
    )
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 10**9)
    assert module.sections_limit_problem(sections) is None
    compact_len = len(
        json.dumps(
            {"chat_history": sections["messages"]}, ensure_ascii=False
        ).encode("utf-8")
    )
    # 阈值落在紧凑体积与导出体积（indent=2 明显更大）之间时，紧凑备份也必须被拒
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", compact_len + 10)
    problem = module.sections_limit_problem(sections)
    assert problem and "MB" in problem, (compact_len, problem)
    print("✓ 恢复前按导出格式复核体积")


def test_parse_many_oversized_knowledge_groups_completes_quickly():
    """大量超大 parts 声明的分组必须快速丢弃（不能构造巨型 range 集合）。"""
    import time

    entries = [
        {
            "content": "x",
            "metadata": {"group": f"g{index}", "parts": 999999, "part": 1},
        }
        for index in range(2000)
    ]
    started = time.monotonic()
    sections, errors = parse_user_export(json.dumps({"knowledge": entries}))
    elapsed = time.monotonic() - started
    assert not sections.get("knowledge"), sections.get("knowledge")
    assert any("分片数声明异常" in error for error in errors), errors[:3]
    assert elapsed < 5, f"解析 2000 个超组耗时 {elapsed:.2f}s"
    print("✓ 超大知识分片组快速丢弃（无 range 构造）")


def test_parse_pinned_list_dedupes_in_linear_time():
    """接受 / 置顶列表去重走集合：大列表不能被放大成 O(n²)。"""
    messages = [
        {"role": "user", "content": "hi", "session_id": "s1"},
        {"role": "user", "content": "hello", "session_id": "s2"},
    ]
    pinned = ["s1"] * 20000 + ["s2"] * 20000
    sections, _errors = parse_user_export(
        json.dumps({"chat_history": messages, "pinned_sessions": pinned})
    )
    assert sections["pinned"] == ["s1", "s2"], sections["pinned"][:5]
    print("✓ 置顶 / 归档列表线性去重")


def test_parse_rejects_deep_nested_assistant_content():
    """`[` 开头的深嵌套 JSON 会在展示 / 摘要路径抛 RecursionError，导入时拒绝。"""
    deep = "[" * 5000 + "]" * 5000
    sections, errors = parse_user_export(
        json.dumps(
            {
                "chat_history": [
                    {"role": "assistant", "content": deep, "session_id": "s1"},
                    {"role": "user", "content": "正常提问", "session_id": "s1"},
                ]
            },
            ensure_ascii=False,
        )
    )
    assert [message["role"] for message in sections["messages"]] == ["user"]
    assert any("嵌套过深" in error for error in errors), errors
    print("✓ 深嵌套 assistant 内容在导入时被拒绝")


def test_parse_accepts_leading_dash_session_ids():
    """Web API 允许的 "-abc" 会话 ID 在导入时不能丢（否则自己的备份恢复不了）。"""
    payload = {
        "chat_history": [
            {"role": "user", "content": "hi", "session_id": "-abc"},
            {"role": "assistant", "content": "在", "session_id": "-abc"},
        ],
        "session_titles": {"-abc": "深链接会话"},
        "pinned_sessions": ["-abc"],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert [m["session_id"] for m in sections["messages"]] == ["-abc", "-abc"]
    assert sections["titles"] == {"-abc": "深链接会话"}
    assert sections["pinned"] == ["-abc"]
    assert errors == []
    print("✓ 前导 - 的会话 ID 导入保留（与 Web API 同口径）")


def test_parse_rejects_bad_preference_text():
    """偏好键 / 值（含列表内字符串）里的 NUL / 孤立代理项必须拒绝。"""
    payload = {
        "preferences": {
            "home_location": "a\x00b",
            "hotel_brands": ["汉庭", "bad\ud800"],
            "budget_level": "经济",
        }
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=True))
    assert sections["preferences"] == {"budget_level": "经济"}
    assert any("NUL" in error for error in errors), errors
    assert any("孤立代理项" in error for error in errors), errors
    print("✓ 偏好里的 NUL / 孤立代理项在导入时拒绝")


def test_parse_rejects_non_object_agent_entries():
    """_meta.agents / schedule 里的非对象条目会让面板渲染 TypeError，导入拒绝。"""
    payload = {
        "chat_history": [
            {
                "role": "assistant",
                "content": json.dumps({"results": [], "_meta": {"agents": [None]}}),
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "results": [],
                        "_meta": {"agents": [{"name": "x"}], "schedule": [1]},
                    }
                ),
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "results": [],
                        "_meta": {
                            "agents": [{"name": "x"}],
                            "schedule": [{"agent_name": "x"}],
                        },
                    }
                ),
                "session_id": "s1",
            },
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=True))
    assert len(sections["messages"]) == 1
    assert any("消息智能体列表包含非法条目" in error for error in errors), errors
    assert any("消息执行路线包含非法条目" in error for error in errors), errors
    print("✓ agents / schedule 非对象条目在导入时拒绝")


def test_parse_user_export_tolerates_recursion_error(monkeypatch):
    """结构性深层嵌套的 JSON 解析抛 RecursionError 时按错误返回，不打 traceback。"""
    from utils import user_import as user_import_module

    def boom(text):
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(user_import_module.json, "loads", boom)
    sections, errors = user_import_module.parse_user_export("{}")
    assert sections == {}
    assert any("嵌套过深" in error for error in errors), errors
    print("✓ 深嵌套备份解析报结构化错误（RecursionError 被捕获）")


def test_runner_recovers_knowledge_only_backup(monkeypatch):
    """只含 knowledge 段的备份（未加 --skip-knowledge）必须恢复知识片段。"""
    from utils import knowledge_admin as admin_module

    path = _write_json({"knowledge": [{"content": "知识一"}]})
    store = _real_store("u-kb-only")
    calls = []

    def fake_import(documents, dry_run=False, *, return_pieces=False):
        calls.append(documents)
        return {"imported": 1, "skipped": 0, "skipped_invalid": 0, "skipped_duplicate": 0}

    monkeypatch.setattr(admin_module, "import_documents", fake_import)
    code, out = _run_import(monkeypatch, "u-kb-only", path, store, as_json=True)
    payload = json.loads(out)
    assert code == 0, payload
    assert payload["knowledge_imported"] == 1
    assert calls and calls[0][0]["content"] == "知识一"
    print("✓ 只含知识片段的备份可正常恢复")

def test_parse_truncation_drops_split_knowledge_group(monkeypatch):
    """50000 条截断点落在多分片组中间时整组丢弃（不触发组完整性拒绝）。"""
    from utils import user_import as user_import_module

    monkeypatch.setattr(user_import_module, "_MAX_KNOWLEDGE", 3)
    payload = {
        "knowledge": [
            {"content": "甲", "metadata": {"group": "gX", "part": "1", "parts": "3"}},
            {"content": "乙", "metadata": {"group": "gX", "part": "2", "parts": "3"}},
            {"content": "完整文档", "metadata": {}},
            {"content": "丙", "metadata": {"group": "gX", "part": "3", "parts": "3"}},
        ]
    }
    sections, errors = user_import_module.parse_user_export(
        json.dumps(payload, ensure_ascii=False)
    )
    assert [item["content"] for item in sections["knowledge"]] == ["完整文档"]
    assert any("截断" in error for error in errors), errors
    print("✓ 截断点落在分片组中间时整组丢弃")


def test_import_matches_unpadded_stored_trip_dates():
    """库内未补零日期（2026-1-5）与导入补零后的行程按同一键去重。"""
    store = _real_store("u-unpadded")
    store.data["trip_history"].append(
        {
            "trip_id": "trip_1",
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-1-5",
            "end_date": "",
            "purpose": "出差",
        }
    )
    store.data["statistics"]["total_trips"] = 1
    store._save()
    payload = {
        "trip_history": [
            {"origin": "北京", "destination": "上海", "start_date": "2026-1-5", "purpose": "出差"}
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == []
    counts = import_user_data(store, sections)
    assert counts["trips_created"] == 0 and counts["trips_updated"] == 1, counts
    assert len(store.get_trip_history(limit=None)) == 1
    print("✓ 未补零日期的既有行程不再被重复新增")


def test_parse_rejects_deeply_nested_preference_value():
    """近递归上限的嵌套偏好值按非法值拒绝，不能以 RecursionError 崩溃 CLI。

    深度取 200：Python 3.10 的 json 编码器在约 1000 层就会自身抛
    RecursionError（用例本身无法构造 payload）；200 层同样超过合法偏好
    应支持的层级，足以覆盖「递归解析先于 json 护栏溢出」的路径。
    """
    value: object = "x"
    for _ in range(200):
        value = [value]
    payload = {"preferences": {"hotel_brands": value}}
    sections, errors = parse_user_export(json.dumps(payload))
    assert "hotel_brands" not in sections.get("preferences", {}), sections
    assert any("嵌套过深" in error for error in errors), errors
    print("✓ 深嵌套偏好值按非法值拒绝")


def _nested(depth: int, leaf: object) -> object:
    value = leaf
    for _ in range(depth):
        value = [value]
    return value


def test_parse_rejects_content_deeper_than_export_saves():
    """超过导出截断深度（sanitize_json 的 50）的非空内容在导入时拒绝。

    否则导入「成功」的数据在下一次导出被静默截成 null，备份链丢数据；
    已经导出过的备份在该深度只剩 null，必须仍可导入（导出 → 恢复闭环）。
    """
    from utils.json_safe import MAX_JSON_DEPTH

    # assistant JSON：60 层带内容 → 拒绝
    deep = json.dumps(_nested(MAX_JSON_DEPTH + 10, "x"))
    sections, errors = parse_user_export(
        json.dumps(
            {
                "chat_history": [
                    {"role": "assistant", "content": deep, "session_id": "s1"},
                    {"role": "user", "content": "正常提问", "session_id": "s1"},
                ]
            },
            ensure_ascii=False,
        )
    )
    assert [message["role"] for message in sections["messages"]] == ["user"]
    assert any("超过导出保存深度" in error for error in errors), errors

    # 导出产物形状（MAX_JSON_DEPTH 层容器 + 末端 null）→ 仍可导入
    exported = json.dumps(_nested(MAX_JSON_DEPTH, None))
    sections, errors = parse_user_export(
        json.dumps(
            {
                "chat_history": [
                    {"role": "assistant", "content": exported, "session_id": "s1"}
                ]
            },
            ensure_ascii=False,
        )
    )
    assert len(sections["messages"]) == 1, errors
    assert not any("嵌套" in error for error in errors), errors

    # 偏好值：绝对深度 = 自身深度 + 2（{"preferences": {name: value}}）
    payload = {
        "preferences": {
            "hotel_brands": _nested(MAX_JSON_DEPTH, "汉庭"),
            "ok_list": _nested(10, "如家"),
        }
    }
    sections, errors = parse_user_export(json.dumps(payload))
    assert "hotel_brands" not in sections.get("preferences", {}), sections
    assert sections["preferences"].get("ok_list") == _nested(10, "如家")
    # 深度 > 16 的偏好在与 Web PUT 同口径的校验里即被拒绝（错误文案
    # 「嵌套过深（超过 16 层）」）；导出保存深度同样不得放行
    assert any(
        ("超过导出保存深度" in error) or ("嵌套过深" in error)
        for error in errors
    ), errors
    print("✓ 深于导出截断点的内容在导入时拒绝，已导出的 null 结尾备份仍可恢复")


def test_json_nesting_guard_fast_path_matches_scan():
    """开括号计数快路径不改变判定：超限回退逐字符扫描，结果逐项一致。"""
    from utils.user_import import _MAX_JSON_DEPTH, _json_nesting_too_deep

    def reference(text: str, limit: int = _MAX_JSON_DEPTH) -> bool:
        depth = 0
        in_string = False
        escape = False
        for char in text:
            if in_string:
                if escape:
                    escape = False
                elif char == "\\":
                    escape = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char in "[{":
                depth += 1
                if depth > limit:
                    return True
            elif char in "]}":
                depth -= 1
        return False

    assert _json_nesting_too_deep("[" * (_MAX_JSON_DEPTH + 1)) is True
    assert _json_nesting_too_deep("[" * 10 + "]" * 10) is False
    # 字符串内的开括号让计数超限：快路径必须回退逐字符扫描
    quoted = '{"note": "' + "[" * (_MAX_JSON_DEPTH + 50) + '"}'
    assert _json_nesting_too_deep(quoted) is False
    # 确定性伪随机串与参考实现逐项比对（含引号 / 反斜杠 / 括号）
    import random

    rng = random.Random(62)
    alphabet = '[]{}"\\abc '
    for _ in range(300):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 400)))
        assert _json_nesting_too_deep(text) is reference(text)
    print("✓ 嵌套深度快路径与逐字符扫描等价")


def test_sections_limit_problem_computes_size_once(monkeypatch):
    """sections 预检不再对同一份 payload 重复 sanitize + 序列化两遍。"""
    from utils import user_import
    from utils.user_import import _MAX_PREFERENCES, sections_limit_problem

    sections = {"preferences": {f"k{i}": "v" for i in range(_MAX_PREFERENCES + 1)}}
    calls: list[int] = []
    original = user_import._backup_payload_size

    def tracked(backup, **kwargs):
        calls.append(1)
        return original(backup, **kwargs)

    monkeypatch.setattr(user_import, "_backup_payload_size", tracked)
    message = sections_limit_problem(sections)
    assert message and "偏好" in message, message
    assert len(calls) == 1, calls
    print("✓ sections 预检只序列化一次")


def test_drop_sessions_only_clears_matching_trip_links():
    """被丢弃会话的行程关联只清真正指向它的记录，不误清存活会话的链接。"""
    from utils.user_import import drop_sessions

    backup_trip = {
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-01",
        "end_date": "2026-12-03",
        "purpose": "会议",
        "session_id": "s-dead",
    }

    # 目标库同一行程关联着另一条存活会话：恢复不能把活链接清掉
    store = LongTermMemory("u-trip-live", tempfile.mkdtemp())
    store.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "会议",
            "session_id": "s-live",
        }
    )
    payload = {
        "trip_history": [backup_trip],
        "chat_history": [{"role": "user", "content": "hi", "session_id": "s-dead"}],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    drop_sessions(sections, {"s-dead"})
    counts = import_user_data(store, sections)
    assert counts["trips_updated"] == 1, counts
    trips = store.get_trip_history(limit=None)
    assert trips[0]["session_id"] == "s-live", "存活会话的既有链接不能被清掉"
    assert all("_dropped_session_id" not in trip for trip in trips), trips

    # 目标库同一行程链接的正是被丢弃的会话：清除死链
    store = LongTermMemory("u-trip-dead", tempfile.mkdtemp())
    store.save_trip_history(dict(backup_trip))
    payload = {"trip_history": [dict(backup_trip)]}
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    drop_sessions(sections, {"s-dead"})
    import_user_data(store, sections)
    trips = store.get_trip_history(limit=None)
    assert trips[0].get("session_id") is None, "死链应被清除"
    assert "_dropped_session_id" not in trips[0]

    # 新建行程（目标库没有同路线记录）：不产生指向已删除会话的链接
    store = LongTermMemory("u-trip-new", tempfile.mkdtemp())
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    drop_sessions(sections, {"s-dead"})
    counts = import_user_data(store, sections)
    assert counts["trips_created"] == 1, counts
    trips = store.get_trip_history(limit=None)
    assert "session_id" not in trips[0], trips
    assert "_dropped_session_id" not in trips[0]
    print("✓ 丢弃会话只清真正命中的行程关联（活链接保留）")


def test_runner_skips_reserved_and_deleted_sessions(monkeypatch):
    """CLI user-import 与 Web 同一口径：保留字 / 墓碑期会话不能被恢复写回。"""
    from utils import tombstones

    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "保留字会话",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "export",
            },
            {
                "role": "user",
                "content": "刚删除的会话",
                "timestamp": "2026-11-01T09:01:00",
                "session_id": "s-del",
            },
            {
                "role": "user",
                "content": "正常会话",
                "timestamp": "2026-11-01T09:02:00",
                "session_id": "s-ok",
            },
        ],
        "session_titles": {"export": "坏标题", "s-del": "删掉", "s-ok": "好标题"},
        "pinned_sessions": ["export", "s-del"],
        "trip_history": [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2027-01-01",
                "session_id": "export",
            }
        ],
    }
    path = _write_json(payload)
    store = _real_store("u-cli-skip")
    monkeypatch.setattr(
        tombstones,
        "is_session_deleted",
        lambda user_id, session_id: session_id == "s-del",
    )
    code, out = _run_import(monkeypatch, "u-cli-skip", path, store, as_json=True)
    result = json.loads(out)
    assert code == 0, out
    assert any("保留字" in item for item in result["skipped"]), result
    assert any("最近被删除" in item for item in result["skipped"]), result
    ids = {msg.get("session_id") for msg in store.get_chat_history(limit=None)}
    assert ids == {"s-ok"}, ids
    trips = store.get_trip_history(limit=None)
    assert trips and trips[0].get("session_id") in (None, ""), trips
    print("✓ user-import 跳过保留字 / 墓碑期会话")


def test_runner_skips_trip_only_reserved_and_deleted_sessions(monkeypatch):
    """备份只有行程引用保留字 / 墓碑期会话（无消息）时同样清空关联。"""
    from utils import tombstones

    payload = {
        "trip_history": [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2027-02-01",
                "session_id": "export",
            },
            {
                "origin": "北京",
                "destination": "广州",
                "start_date": "2027-02-05",
                "session_id": "s-del",
            },
            {
                "origin": "北京",
                "destination": "深圳",
                "start_date": "2027-02-09",
                "session_id": "s-keep",
            },
        ]
    }
    path = _write_json(payload)
    store = _real_store("u-cli-triponly")
    monkeypatch.setattr(
        tombstones,
        "is_session_deleted",
        lambda user_id, session_id: session_id == "s-del",
    )
    code, out = _run_import(monkeypatch, "u-cli-triponly", path, store, as_json=True)
    result = json.loads(out)
    assert code == 0, out
    assert any("保留字" in item for item in result["skipped"]), result
    assert any("最近被删除" in item for item in result["skipped"]), result
    trips = {trip["destination"]: trip for trip in store.get_trip_history(limit=None)}
    assert trips["上海"].get("session_id") in (None, ""), trips["上海"]
    assert trips["广州"].get("session_id") in (None, ""), trips["广州"]
    assert trips["深圳"].get("session_id") == "s-keep"
    print("✓ user-import 过滤仅被行程引用的保留字 / 墓碑期会话")


def test_runner_rolls_back_session_deleted_during_write(monkeypatch):
    """CLI 恢复写库期间会话被其它实例删除：写完复查共享墓碑并回滚。"""
    from utils import tombstones
    from utils import user_import as user_import_module

    payload = {
        "chat_history": [
            {"role": "user", "content": "恢复期间被删", "session_id": "s-late"}
        ],
        "session_titles": {"s-late": "恢复期间被删"},
        "pinned_sessions": ["s-late"],
        "archived_sessions": ["s-late"],
    }
    path = _write_json(payload)
    store = _real_store("u-cli-late")
    flags = {"late": False}
    original_import = user_import_module.import_user_data

    def import_then_delete(store_obj, sections, **kwargs):
        counts = original_import(store_obj, sections, **kwargs)
        flags["late"] = True
        return counts

    monkeypatch.setattr(user_import_module, "import_user_data", import_then_delete)
    monkeypatch.setattr(
        tombstones,
        "is_session_deleted",
        lambda user_id, session_id: session_id == "s-late" and flags["late"],
    )
    code, out = _run_import(monkeypatch, "u-cli-late", path, store, as_json=True)
    result = json.loads(out)
    assert code == 0, out
    assert result["messages_added"] == 0, result
    # delete_chat_session 连同标题 / 置顶 / 归档一起清除：计数同步扣减
    # （与 Web /api/import 同口径），不能再报「已恢复」
    assert result["titles"] == 0, result
    assert result["pinned"] == 0, result
    assert result["archived"] == 0, result
    assert any("写入期间被删除" in item for item in result["skipped"]), result
    assert store.get_chat_history(session_id="s-late") == []
    print("✓ CLI 恢复回滚写入期间被删除的会话")


def test_runner_rollback_failure_reports_failure(monkeypatch):
    """迟到回滚失败：被删会话消息已复活，ok=false / 退出码 1。"""
    from utils import tombstones
    from utils import user_import as user_import_module

    payload = {
        "chat_history": [
            {"role": "user", "content": "回滚会失败", "session_id": "s-late"}
        ]
    }
    path = _write_json(payload)
    store = _real_store("u-cli-rbfail")
    flags = {"late": False}
    original_import = user_import_module.import_user_data

    def import_then_delete(store_obj, sections, **kwargs):
        counts = original_import(store_obj, sections, **kwargs)
        flags["late"] = True
        return counts

    monkeypatch.setattr(user_import_module, "import_user_data", import_then_delete)
    monkeypatch.setattr(
        tombstones,
        "is_session_deleted",
        lambda user_id, session_id: session_id == "s-late" and flags["late"],
    )

    # 迟到回滚现在只删除本次导入写入的消息（不再整会话删除）：让精确
    # 删除接口失败，模拟存储层故障
    def failing_delete(messages):
        raise OSError("disk gone")

    monkeypatch.setattr(store, "delete_imported_messages", failing_delete)
    code, out = _run_import(monkeypatch, "u-cli-rbfail", path, store, as_json=True)
    result = json.loads(out)
    assert code == 1, out
    assert result["ok"] is False, result
    assert result["rollback_failed"] is True, result
    assert any("回滚失败" in item for item in result["rollback_errors"]), result
    assert not any("回滚失败" in item for item in result["skipped"]), result
    print("✓ CLI 恢复回滚失败 → ok=false / 退出码 1")


def test_cli_import_warns_when_tombstone_channel_unavailable(monkeypatch):
    """共享墓碑不可用时恢复照常执行，但输出必须提示「可能写回刚删除的会话」。"""
    from utils import tombstones

    monkeypatch.setattr(
        tombstones, "tombstone_checks_available", lambda force=False: False
    )
    payload = _export_payload()
    path = _write_json(payload)
    store = _real_store("u-cli-tombwarn")
    code, out = _run_import(monkeypatch, "u-cli-tombwarn", path, store, as_json=True)
    result = json.loads(out)
    assert code == 0, out
    assert result["tombstone_check_unavailable"] is True, result
    assert any(
        "无法检查共享删除墓碑" in warning
        for warning in result.get("warnings", [])
    ), result
    assert not any(
        "无法检查共享删除墓碑" in item for item in result.get("skipped", [])
    ), "提示不能混进跳过清单"

    store2 = _real_store("u-cli-tombwarn2")
    code2, out2 = _run_import(
        monkeypatch, "u-cli-tombwarn2", path, store2, as_json=False
    )
    assert code2 == 0, out2
    assert "无法检查共享删除墓碑" in out2, out2
    print("✓ 墓碑通道不可用时 CLI 恢复给出提示")


def test_cli_import_no_warning_when_tombstone_channel_available(monkeypatch):
    """墓碑通道可用时不产生额外说明（避免每次恢复都刷提示）。"""
    from utils import tombstones

    monkeypatch.setattr(
        tombstones, "tombstone_checks_available", lambda force=False: True
    )
    payload = _export_payload()
    path = _write_json(payload)
    store = _real_store("u-cli-tombok")
    code, out = _run_import(monkeypatch, "u-cli-tombok", path, store, as_json=True)
    result = json.loads(out)
    assert code == 0, out
    assert result["tombstone_check_unavailable"] is False, result
    assert not any(
        "无法检查共享删除墓碑" in warning
        for warning in result.get("warnings", [])
    ), result
    print("✓ 墓碑通道可用时不产生额外提示")


def test_cli_import_partial_failure_still_rolls_back_late_deleted(monkeypatch):
    """CLI 导入部分成功（消息已提交、随后失败）也要回滚迟到删除的会话。"""
    from utils import tombstones
    from utils import user_import as user_import_module
    from utils.errors import PartialImportError

    payload = {
        "chat_history": [
            {"role": "user", "content": "恢复期间被删", "session_id": "s-late"}
        ]
    }
    path = _write_json(payload)
    store = _real_store("u-cli-partial-late")
    flags = {"late": False}
    original_import = user_import_module.import_user_data

    def import_then_fail(store_obj, sections, **kwargs):
        counts = original_import(store_obj, sections, **kwargs)
        flags["late"] = True
        raise PartialImportError(
            "模拟元数据写入失败",
            int(counts.get("messages_added") or 0),
            0,
        )

    monkeypatch.setattr(user_import_module, "import_user_data", import_then_fail)
    monkeypatch.setattr(
        tombstones,
        "is_sessions_deleted",
        lambda user_id, session_ids: (
            {"s-late"} if flags["late"] else set()
        ),
    )
    code, out = _run_import(
        monkeypatch, "u-cli-partial-late", path, store, as_json=True
    )
    assert code == 1, out
    assert store.get_chat_history(session_id="s-late") == [], (
        "部分成功路径同样要回滚写入期间被删除的会话"
    )
    print("✓ CLI 导入部分失败时仍回滚迟到删除的会话")


def test_import_partial_failure_backfills_applied_messages():
    """消息段提交后失败：applied_out 必须已回填，供异常路径精确回滚。

    等函数末尾一次性回填时，元数据段失败抛出的异常路径 applied 恒为空，
    迟到删除回滚退化为 no-op，本次写入的消息永远留在库中。
    """
    from utils.errors import MemoryPersistenceError
    from utils.user_import import import_user_data

    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "已提交消息",
                "session_id": "s-applied",
                "timestamp": "2026-11-01T09:00:00",
            }
        ],
        "session_titles": {"s-applied": "标题"},
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == []
    store = _real_store("u-applied")

    def boom(*args, **kwargs):
        raise MemoryPersistenceError("模拟元数据段落盘失败")

    store.set_session_titles = boom
    applied: dict = {}
    with pytest.raises(MemoryPersistenceError):
        import_user_data(store, sections, applied_out=applied)
    assert applied.get("added_messages"), (
        "消息段已原子提交后失败，applied 必须已回填供回滚"
    )
    assert applied["added_messages"][0]["content"] == "已提交消息"
    assert applied.get("messages_by_session") == {"s-applied": 1}
    assert not applied.get("titles"), "回滚掉（batch 失败）的元数据不能报为已生效"
    print("✓ 导入中途失败时 applied 已增量回填（消息段）")


def test_cli_import_internal_failure_still_rolls_back_late_deleted(monkeypatch):
    """导入内部中途失败（非 import_user_data 外层抛出）也要回滚迟到删除。"""
    from utils import tombstones

    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "恢复期间被删",
                "session_id": "s-int-late",
                "timestamp": "2026-11-01T09:00:00",
            }
        ],
        "session_titles": {"s-int-late": "标题"},
    }
    path = _write_json(payload)
    store = _real_store("u-cli-int-late")
    flags = {"late": False}
    original_add = store.add_chat_messages

    def add_then_mark(*args, **kwargs):
        written = original_add(*args, **kwargs)
        flags["late"] = True
        return written

    from utils.errors import MemoryPersistenceError

    def fail_metadata(*args, **kwargs):
        raise MemoryPersistenceError("模拟元数据段落盘失败")

    monkeypatch.setattr(store, "add_chat_messages", add_then_mark)
    monkeypatch.setattr(
        store, "set_session_titles", fail_metadata, raising=False
    )
    monkeypatch.setattr(
        tombstones,
        "is_sessions_deleted",
        lambda user_id, session_ids: (
            {"s-int-late"} if flags["late"] else set()
        ),
    )
    code, out = _run_import(
        monkeypatch, "u-cli-int-late", path, store, as_json=True
    )
    assert code == 1, out
    assert store.get_chat_history(session_id="s-int-late") == [], (
        "导入中途失败也要按已回填的 applied 精确删除本次写入的消息"
    )
    print("✓ 导入内部中途失败时仍回滚迟到删除的会话")


def test_cli_import_keyboard_interrupt_still_rolls_back_late_deleted(monkeypatch):
    """CLI 导入被 Ctrl-C 中断时，写入期间被删的会话仍要回滚。"""
    from utils import tombstones
    from utils import user_import as user_import_module

    payload = {
        "chat_history": [
            {"role": "user", "content": "恢复期间被删", "session_id": "s-late"}
        ]
    }
    path = _write_json(payload)
    store = _real_store("u-cli-int-late")
    flags = {"late": False}
    original_import = user_import_module.import_user_data

    def import_then_interrupt(store_obj, sections, **kwargs):
        original_import(store_obj, sections, **kwargs)
        flags["late"] = True
        raise KeyboardInterrupt()

    monkeypatch.setattr(
        user_import_module, "import_user_data", import_then_interrupt
    )
    monkeypatch.setattr(
        tombstones,
        "is_sessions_deleted",
        lambda user_id, session_ids: (
            {"s-late"} if flags["late"] else set()
        ),
    )
    with pytest.raises(KeyboardInterrupt):
        _run_import(monkeypatch, "u-cli-int-late", path, store, as_json=True)
    assert store.get_chat_history(session_id="s-late") == [], (
        "中断路径同样要回滚写入期间被删除的会话"
    )
    print("✓ CLI 导入被 Ctrl-C 中断时仍回滚迟到删除的会话")


def test_cli_import_rollback_counts_only_applied_entries(monkeypatch):
    """CLI 迟到回滚按实际生效集合扣减（备份段会误减存活会话）。"""
    from utils import tombstones
    from utils import user_import as user_import_module

    payload = {
        "chat_history": [
            {"role": "user", "content": "被删会话", "session_id": "s-del"},
            {"role": "user", "content": "存活会话", "session_id": "s-ok"},
        ],
        "session_titles": {"s-del": "删", "s-ok": "存"},
        "pinned_sessions": ["s-del", "s-ok"],
        "archived_sessions": ["s-del", "s-ok"],
    }
    path = _write_json(payload)
    store = _real_store("u-cli-applied")
    flags = {"late": False, "pre_deleted": False}
    original_titles = LongTermMemory.set_session_titles

    def titles_after_delete(self, titles, **kwargs):
        if not flags["pre_deleted"]:
            flags["pre_deleted"] = True
            self.delete_chat_session("s-del")
        return original_titles(self, titles, **kwargs)

    monkeypatch.setattr(LongTermMemory, "set_session_titles", titles_after_delete)
    original_import = user_import_module.import_user_data

    def import_then_flag(store_obj, sections, **kwargs):
        counts = original_import(store_obj, sections, **kwargs)
        flags["late"] = True
        return counts

    monkeypatch.setattr(user_import_module, "import_user_data", import_then_flag)
    monkeypatch.setattr(
        tombstones,
        "is_session_deleted",
        lambda user_id, session_id: session_id == "s-del" and flags["late"],
    )
    code, out = _run_import(
        monkeypatch, "u-cli-applied", path, store, as_json=True
    )
    result = json.loads(out)
    assert code == 0, out
    assert result["messages_added"] == 1, result
    assert result["titles"] == 1, result
    assert result["pinned"] == 1, result
    assert result["archived"] == 1, result
    assert any("写入期间被删除" in item for item in result["skipped"]), result
    assert store.get_session_titles().get("s-ok") == "存"
    assert "s-ok" in (store.get_pinned_sessions() or [])
    assert "s-ok" in (store.get_archived_sessions() or [])
    print("✓ CLI 迟到回滚只扣本次实际生效的条目")


def test_parse_rejects_huge_integer_literal_content():
    """含超 4300 位整数字面量的助手消息在导入时拒绝（否则汇总/查看永久 500）。"""
    payload = {
        "chat_history": [
            {
                "role": "assistant",
                "content": '{"n": ' + "1" * 5000 + "}",
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "s1",
            }
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload))
    assert sections == {} or sections.get("messages") == [], sections
    assert any("超长数字字面量" in error for error in errors), errors
    print("✓ 超长整数字面量的助手消息被拒绝")


def test_parse_survives_extreme_timestamp():
    """极端年份时间戳（.NET DateTime.MinValue）不再让整份备份解析崩溃。"""
    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "hi",
                "timestamp": "0001-01-01T00:00:00",
                "session_id": "s1",
            }
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload))
    assert errors == [], errors
    assert len(sections["messages"]) == 1
    assert sections["messages"][0]["timestamp"] is None, "越界年份按缺失处理"
    print("✓ 极端年份时间戳的备份可正常解析")
def test_parse_rejects_non_finite_preference_values():
    """偏好值里的 NaN / Infinity 在导入时拒绝（PG JSONB 确定性失败）。"""
    text = '{"preferences": {"x": NaN, "y": [1.0, Infinity], "ok": 1}}'
    sections, errors = parse_user_export(text)
    prefs = sections.get("preferences", {})
    assert "x" not in prefs and "y" not in prefs, prefs
    assert prefs.get("ok") == 1, prefs
    assert sum("非有限数" in error for error in errors) == 2, errors
    print("✓ 非有限数偏好值被拒绝")


def test_parse_rejects_unsafe_integer_preference_values():
    """超过 2^53-1 的整数偏好恢复后会被浏览器舍入成僵尸值，导入时跳过。"""
    big = "1" + "0" * 400
    text = (
        '{"preferences": {"big": '
        + big
        + ', "edge": 9007199254740991, "normal": 2}}'
    )
    sections, errors = parse_user_export(text)
    prefs = sections.get("preferences", {})
    assert "big" not in prefs, prefs
    assert prefs.get("edge") == 9007199254740991, prefs
    assert prefs.get("normal") == 2, prefs
    assert any("安全表示范围" in error for error in errors), errors
    print("✓ 超安全整数偏好值被拒绝")


def test_parse_rejects_non_finite_unknown_meta_keys():
    """已知字段之外的 _meta 数值（usage.time 等）非有限数同样拒绝。"""
    content = json.dumps({"results": [], "_meta": {"usage": {"time": float("nan")}}})
    payload = {
        "chat_history": [
            {
                "role": "assistant",
                "content": content,
                "timestamp": "2026-11-01T09:00:00",
                "session_id": "s1",
            }
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload))
    assert sections == {} or sections.get("messages") == [], sections
    assert any("非有限数" in error for error in errors), errors
    print("✓ _meta 任意键的非有限数被拒绝")


def test_parse_rejects_slash_preference_keys():
    """含 "/" 的偏好键落库后面板 / CLI 都无法编辑或删除，导入时拒绝。"""
    payload = {"preferences": {"a/b": "x", "ok": 1}}
    sections, errors = parse_user_export(json.dumps(payload))
    prefs = sections.get("preferences", {})
    assert "a/b" not in prefs, prefs
    assert prefs.get("ok") == 1, prefs
    assert any("键名非法" in error for error in errors), errors
    print("✓ 含斜杠的偏好键被拒绝")


def test_parse_rejects_bad_trip_date_text():
    """行程日期里的 NUL / 孤立代理项同样跳过该行（PG 整份恢复不再 503）。"""
    payload = {
        "trip_history": [
            {"destination": "上海", "start_date": "2026-01-01\x00"},
            {
                "destination": "广州",
                "start_date": "2026-01-02",
                "end_date": "2026-01-01\ud800",
            },
            {"destination": "北京", "start_date": "2026-01-03"},
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload))
    assert [trip["destination"] for trip in sections["trips"]] == ["北京"]
    assert sum("NUL" in error for error in errors) == 1, errors
    assert sum("孤立代理项" in error for error in errors) == 1, errors
    print("✓ 行程日期文本门禁（NUL / 孤立代理项）")


def test_extreme_timestamps_fall_back_to_restore_time():
    """极端年份（含时区偏移越界）按缺失处理，不落库成 PG 不可读的时间。"""
    payload = {
        "chat_history": [
            {
                "role": "user",
                "content": "a",
                "timestamp": "0001-01-01T00:00:00+08:00",
                "session_id": "s1",
            },
            {
                "role": "user",
                "content": "b",
                "timestamp": "9999-12-31T23:59:59-08:00",
                "session_id": "s1",
            },
            {
                "role": "user",
                "content": "ok",
                "timestamp": "2026-01-01T00:00:00",
                "session_id": "s1",
            },
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload))
    assert errors == [], errors
    timestamps = [message["timestamp"] for message in sections["messages"]]
    assert sum(value is None for value in timestamps) == 2, timestamps
    assert any(value is not None for value in timestamps)


def test_parse_drops_broken_knowledge_groups_and_bad_metadata():
    """知识元数据含坏文本 / 分片编号重复或缺失的组整组丢弃，其余照常恢复。"""
    payload = {
        "knowledge": [
            {"content": "正常文档", "metadata": {}},
            {"content": "坏元数据", "metadata": {"title": "x\x00"}},
            {
                "content": "组一号",
                "metadata": {"group": "g", "part": "1", "parts": "2"},
            },
            {
                "content": "组一号",
                "metadata": {"group": "g", "part": "1", "parts": "2"},
            },
            {
                "content": "缺号",
                "metadata": {"group": "g2", "part": "2", "parts": "2"},
            },
            {"content": "独立片段", "metadata": {}},
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload))
    contents = [entry["content"] for entry in sections["knowledge"]]
    assert "坏元数据" not in contents
    assert "组一号" not in contents and "缺号" not in contents
    assert "正常文档" in contents and "独立片段" in contents
    assert any("NUL" in error for error in errors), errors
    assert any("分片编号重复或缺失" in error for error in errors), errors
    print("✓ 知识元数据文本门禁与残缺组整组丢弃")


def test_parse_drops_knowledge_group_with_absurd_parts():
    """parts 声明无上限时 set(range(1, parts+1)) 会被 1e9 撑爆内存：

    百字节备份即可触发 OOM，必须在构造 range 之前按异常组整组丢弃。
    """
    payload = {
        "knowledge": [
            {
                "content": "异常分片",
                "metadata": {
                    "group": "gBoom",
                    "part": "1",
                    "parts": "1000000000",
                },
            },
            {"content": "正常文档", "metadata": {}},
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert [item["content"] for item in sections["knowledge"]] == ["正常文档"]
    assert any("分片数声明异常" in error for error in errors), errors
    print("✓ 异常 parts 声明整组丢弃（不构造巨型 range）")


def test_parse_rejects_escaped_surrogate_in_assistant_json():
    """转义形态的孤立代理项 / NUL 绕过原文门禁：

    assistant 内容里的 ``\\ud800`` 在原文中是 ASCII，解析后才是孤立代理项，
    渲染 / 导出 / 总结每次编码都失败（会话永久 500），必须在导入时拒绝。
    """
    bad_surrogate = (
        '{"results": [{"reply": "\\ud800"}], "_meta": {"agents": []}}'
    )
    bad_nul = (
        '{"results": [{"reply": "a\\u0000b"}], "_meta": {"agents": []}}'
    )
    good = '{"results": [{"reply": "正常回答"}], "_meta": {"agents": []}}'
    payload = {
        "chat_history": [
            {"role": "assistant", "content": bad_surrogate, "session_id": "s1"},
            {"role": "assistant", "content": bad_nul, "session_id": "s1"},
            {"role": "assistant", "content": good, "session_id": "s1"},
        ]
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert [m["content"] for m in sections["messages"]] == [good]
    assert any("孤立代理项" in error for error in errors), errors
    assert any("NUL" in error for error in errors), errors
    print("✓ 转义代理项 / NUL 的 assistant 内容在导入时被拒绝")


def test_parse_limits_trip_id_length_and_preference_keys():
    """超大 trip_id 丢弃编号、偏好键与 Web 同口径、上限不被非法键绕过。"""
    sections, errors = parse_user_export(
        json.dumps(
            {
                "trip_history": [
                    {
                        "trip_id": "trip_" + "9" * 19,
                        "destination": "上海",
                        "start_date": "2026-12-01",
                    },
                    {
                        "trip_id": "trip_123456789012345678",
                        "destination": "北京",
                        "start_date": "2026-12-02",
                    },
                ]
            }
        )
    )
    assert sections["trips"][0].get("trip_id") is None, (
        "19 位编号会毒化 BIGINT 编号水位，必须按新编号恢复"
    )
    assert sections["trips"][1]["trip_id"] == "trip_123456789012345678"
    assert any("trip_id" in error for error in errors), errors

    sections, errors = parse_user_export(
        json.dumps({"preferences": {"x" + chr(10) + "y": 1, " home": "上海"}})
    )
    assert "x" + chr(10) + "y" not in sections["preferences"]
    assert sections["preferences"] == {" home": "上海"}, (
        "键名不能 strip：改名会让相邻键碰撞互相覆盖"
    )
    assert any("键名非法" in error for error in errors)

    # 5000 个非法键：错误列表必须被 200 条上限截断（旧实现全部处理）
    many_bad = {f"bad/{index}": 1 for index in range(5000)}
    sections, errors = parse_user_export(json.dumps({"preferences": many_bad}))
    assert sections.get("preferences", {}) == {}
    assert len(errors) <= 205, len(errors)
    print("✓ trip_id / 偏好键 / 上限校验收口")


def test_import_rejects_when_existing_totals_exceed_limits():
    """存量 + 本备份越过导出上限时恢复必须中止（否则永久无法导出）。"""
    sections = {
        "preferences": {},
        "trips": [],
        "messages": [{"session_id": "s", "role": "user", "content": "hi"}],
    }

    class _FullStore:
        def get_statistics(self):
            return {"total_messages": 200000, "total_trips": 0}

        def save_preference(self, key, value):  # pragma: no cover - 不应被调用
            raise AssertionError("超限时不能开始写入")

    try:
        import_user_data(_FullStore(), sections)
    except ValueError as exc:
        assert "上限" in str(exc), exc
    else:
        raise AssertionError("越过导出上限的恢复必须被拒绝")

    class _TripFullStore:
        def get_statistics(self):
            return {"total_messages": 0, "total_trips": 5000}

    trip_sections = {
        "preferences": {},
        "trips": [{"destination": "上海", "start_date": "2026-12-01"}],
        "messages": [],
    }
    try:
        import_user_data(_TripFullStore(), trip_sections)
    except ValueError as exc:
        assert "上限" in str(exc), exc
    else:
        raise AssertionError("行程超限的恢复必须被拒绝")
    print("✓ 存量超限时恢复中止")


def test_preview_normalizes_legacy_integer_session_id():
    """dry-run 与真实导入共用归一化去重键（旧整数 session_id 不多报）。"""
    from utils.user_import import preview_user_import

    class _LegacyStore:
        def get_trip_history(self, limit=None):
            return []

        def get_chat_history(self, limit=None):
            return [{"session_id": 123, "role": "user", "content": "Q"}]

    sections = {
        "preferences": {},
        "trips": [],
        "messages": [{"session_id": "123", "role": "user", "content": "Q"}],
    }
    preview = preview_user_import(_LegacyStore(), sections)
    assert preview["messages_added"] == 0, preview
    assert preview["messages_skipped"] == 1, preview
    print("✓ 预览与导入的会话去重键归一化一致")


def test_import_repeat_backup_at_limit_is_idempotent(monkeypatch):
    """接近上限时重复导入自己的备份成功；--dry-run 与真实执行同一结论。"""
    from utils import user_import as module

    payload = {
        "trip_history": [
            {"origin": "北京", "destination": "上海", "start_date": "2026-03-01"}
        ],
        "chat_history": [{"role": "user", "content": "你好", "session_id": "s1"}],
    }
    sections, errors = module.parse_user_export(
        json.dumps(payload, ensure_ascii=False)
    )
    assert errors == [], errors
    # 备份里多一条新行程：先在正常上限下解析（解析侧也会按上限截断），
    # 再收紧恢复上限验证「新增越限」路径
    extra = json.loads(json.dumps(payload))
    extra["trip_history"].append(
        {"origin": "北京", "destination": "杭州", "start_date": "2026-03-02"}
    )
    sections2, _ = module.parse_user_export(
        json.dumps(extra, ensure_ascii=False)
    )
    assert len(sections2["trips"]) == 2

    store = _real_store("u-limit-idem")
    module.import_user_data(store, sections)
    stats = store.get_statistics()
    assert stats["total_trips"] == 1 and stats["total_messages"] == 1

    monkeypatch.setattr(module, "_MAX_TRIPS", 1)
    monkeypatch.setattr(module, "_MAX_MESSAGES", 1)
    counts = module.import_user_data(store, sections)
    assert counts["trips_created"] == 0 and counts["trips_updated"] == 1
    assert counts["messages_added"] == 0 and counts["messages_skipped"] == 1
    preview = module.preview_user_import(store, sections)
    assert preview["trips_created"] == 0 and preview["messages_added"] == 0

    with pytest.raises(ValueError, match="上限"):
        module.preview_user_import(store, sections2)
    with pytest.raises(ValueError, match="上限"):
        module.import_user_data(store, sections2)
    print("✓ 上限内幂等重放与 dry-run 一致")

def test_merged_trip_rows_empty_keys_backend_aware():
    """purpose / session_id 空键仅 PG 形状补写（JSON 后端不加）。"""
    from utils import user_import as module

    incoming = [
        {"origin": "上海", "destination": "成都", "start_date": "2026-05-01"}
    ]
    json_rows = module._merged_trip_rows([], incoming)
    assert "purpose" not in json_rows[0], json_rows[0]
    pg_rows = module._merged_trip_rows(
        [], incoming, include_empty_keys=True
    )
    assert pg_rows[0].get("purpose", "missing") is None
    print("✓ 合并预演的空键按后端形状补写")


def test_merged_backup_limit_previews_dedupe(monkeypatch):
    """重导自己的备份：合并上限检查按导入去重语义预演，接近上限不再误拒。"""
    from utils import user_import as module

    store = _real_store("u-merge-dedupe")
    sections, errors = parse_user_export(
        json.dumps(
            {
                "trip_history": [
                    {
                        "origin": "北京",
                        "destination": "上海",
                        "start_date": "2026-03-01",
                    },
                    {
                        "origin": "上海",
                        "destination": "杭州",
                        "start_date": "2026-04-01",
                    },
                ],
                "chat_history": [
                    {"role": "user", "content": "你好", "session_id": "s1"},
                    {"role": "assistant", "content": "你好！", "session_id": "s1"},
                ],
            },
            ensure_ascii=False,
        )
    )
    assert errors == [], errors
    module.import_user_data(store, sections)

    # 重导同一备份：重复行按去重语义跳过，合并后的条数等于现有条数
    monkeypatch.setattr(module, "_MAX_MESSAGES", 2)
    monkeypatch.setattr(module, "_MAX_TRIPS", 2)
    assert module.merged_backup_limit_problem(store, sections) is None, (
        "重导自己的备份不应被合并上限误拒"
    )

    # 备份里有真正新增的行：越过上限仍必须拒绝（去重预演不能放行新增）
    extra = dict(sections)
    extra["messages"] = list(sections["messages"]) + [
        {"session_id": "s1", "role": "user", "content": "新问题"}
    ]
    problem = module.merged_backup_limit_problem(store, extra)
    assert problem and "上限" in problem, problem

    # 体积轴：与现有行程同身份的行会被导入更新（不新增条数），更新后的
    # 行更大——合并体积必须按更新后的行估算，整行跳过会低估、放行一个
    # 让账号恢复后永久无法导出的恢复
    big_sections = dict(sections)
    big_rows = []
    for trip in sections["trips"]:
        row = dict(trip)
        row["purpose"] = "超长目的" * 100_000
        big_rows.append(row)
    big_sections["trips"] = big_rows
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 400_000)
    problem = module.merged_backup_limit_problem(store, big_sections)
    assert problem and "超过导入上限" in problem, problem
    print("✓ 合并上限检查按导入去重语义预演（含更新行体积）")


def test_merged_trip_rows_mirror_storage_semantics():
    """合并预演与 save_trip_histories 一致：同身份只更新第一条既有行；
    同批重复新行先建后更新（前行其余字段保留）；缺目的地/日期的行逐条新增。"""
    from utils import user_import as module

    existing = [
        {
            "trip_id": "trip_1",
            "origin": "上海",
            "destination": "杭州",
            "start_date": "2026-03-01",
        },
        {
            # 同身份重复的历史行（旧数据）：存储层只更新 index 里的第一条
            "trip_id": "trip_2",
            "origin": "上海",
            "destination": "杭州",
            "start_date": "2026-03-01",
        },
        {
            "trip_id": "trip_3",
            "origin": "北京",
            "destination": "无日期",
        },
    ]
    trips = [
        {
            "origin": "上海",
            "destination": "杭州",
            "start_date": "2026-03-01",
            "purpose": "第一次更新",
        },
        {
            "origin": "上海",
            "destination": "杭州",
            "start_date": "2026-03-01",
            "purpose": "第二次更新",
        },
        {"origin": "北京", "destination": "无日期"},
        {"origin": "北京", "destination": "无日期"},
    ]
    merged = module._merged_trip_rows(existing, trips)
    assert len(merged) == 5, merged  # 3 条既有 + 2 条无身份新行
    assert merged[0]["purpose"] == "第二次更新", merged[0]
    assert "purpose" not in merged[1], "同身份只应更新第一条既有行"
    assert "purpose" not in existing[0], "预演不能原地修改既有行"

    # 同批重复的新行先建后更新：后行的 purpose 覆盖前行，前行其余字段保留
    fresh = module._merged_trip_rows(
        [],
        [
            {
                "origin": "上海",
                "destination": "成都",
                "start_date": "2026-05-01",
                "purpose": "长目的",
                "note": "保留字段",
            },
            {
                "origin": "上海",
                "destination": "成都",
                "start_date": "2026-05-01",
                "purpose": "短",
            },
        ],
    )
    assert len(fresh) == 1, fresh
    assert fresh[0]["purpose"] == "短"
    assert fresh[0]["note"] == "保留字段"
    # 存储层补写的字段同样进入预演形状；drop_sessions 内部标记不会落库
    marked = module._merged_trip_rows(
        [],
        [
            {
                "origin": "上海",
                "destination": "南京",
                "start_date": "2026-06-01",
                module._DROPPED_SESSION_KEY: "s-gone",
            }
        ],
    )
    assert len(marked) == 1
    assert "trip_id" in marked[0] and "timestamp" in marked[0], marked[0]
    assert module._DROPPED_SESSION_KEY not in marked[0], marked[0]

    # 与真实写入层对照：预演形状必须与 save_trip_histories 的落库结果一致
    # （身份匹配字段、purpose / session_id 覆盖、新行补写字段）
    from context.long_term_memory import LongTermMemory as _LTM

    storage_dir = tempfile.mkdtemp(prefix="chailv_merge_parity_")
    real_store = _LTM("u-merge-parity", storage_dir)
    real_store.save_trip_histories(
        [
            {
                "origin": "上海",
                "destination": "杭州",
                "start_date": "2026-03-01",
                "purpose": "旧目的",
                "session_id": "s-old",
            }
        ]
    )
    incoming = [
        {
            "origin": "上海",
            "destination": "杭州",
            "start_date": "2026-03-01",
            "purpose": "新目的",
            "session_id": "s-new",
        },
        {"origin": "北京", "destination": "无日期"},
        {"origin": "北京", "destination": "无日期"},
    ]
    preview = module._merged_trip_rows(
        real_store.get_trip_history(limit=None), incoming
    )
    real_store.save_trip_histories(incoming)
    stored = real_store.get_trip_history(limit=None)
    assert len(preview) == len(stored), (preview, stored)
    by_key = {
        (
            row.get("destination"),
            row.get("start_date"),
            row.get("purpose"),
        )
        for row in stored
    }
    preview_keys = {
        (
            row.get("destination"),
            row.get("start_date"),
            row.get("purpose"),
        )
        for row in preview
    }
    assert preview_keys == by_key, (preview_keys, by_key)
    print("✓ 合并预演与存储层的行程索引 / 更新语义一致（含补写字段）")


def test_merged_trip_rows_default_purpose_matches_write_path():
    """新增行的默认目的必须进入体积预演：临近 50MB 时预检与落库同形状。"""
    from utils import user_import as module

    rows = module._merged_trip_rows(
        [],
        [{"origin": "北京", "destination": "上海", "start_date": "2026-12-01"}],
        default_new_purpose="出差",
    )
    assert rows[0]["purpose"] == "出差", rows[0]
    # 同身份更新沿用库内目的，不被默认值覆盖
    existing = [
        {
            "trip_id": "trip_1",
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "purpose": "客户会议",
        }
    ]
    updated = module._merged_trip_rows(
        existing,
        [{"origin": "北京", "destination": "上海", "start_date": "2026-12-01"}],
        default_new_purpose="出差",
    )
    assert updated[0]["purpose"] == "客户会议"
    # 显式目的优先
    explicit = module._merged_trip_rows(
        [],
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-02",
                "purpose": "面试",
            }
        ],
        default_new_purpose="出差",
    )
    assert explicit[0]["purpose"] == "面试"

    # 与真实写入层对照：预演形状（含默认目的）与落库一致
    from context.long_term_memory import LongTermMemory

    store = LongTermMemory("u-default-purpose-parity", tempfile.mkdtemp())
    incoming = [
        {"origin": "北京", "destination": "上海", "start_date": "2026-12-03"}
    ]
    preview = module._merged_trip_rows(
        [], incoming, default_new_purpose="出差"
    )
    store.save_trip_histories(incoming, default_new_purpose="出差")
    stored = store.get_trip_history(limit=None)
    assert stored[0]["purpose"] == preview[0]["purpose"] == "出差"
    print("✓ 体积预演计入新增行默认目的（与落库形状一致）")


def test_import_without_user_data_keeps_quarantine_guidance():
    """隔离账号 + 备份不含任何用户数据：不重建主文件（重建会抹掉
    .corrupt-* / .quarantine 的恢复指引，让用户误以为已恢复），返回
    recovery_incomplete；一旦真正写回用户数据，才重建并解除隔离。"""
    from pathlib import Path as _Path

    from context.long_term_memory import LongTermMemory

    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_recover_")
    backup = (
        _Path(storage_dir)
        / "u-recover-empty.json.corrupt-20260101000000000000-1"
    )
    backup.write_text("{}", encoding="utf-8")
    store = LongTermMemory(
        "u-recover-empty", storage_dir, allow_quarantined=True
    )
    assert store.get_recovered_corrupt_backup()
    counts = import_user_data(
        store, {"preferences": {}, "trips": [], "messages": []}
    )
    assert counts.get("recovery_incomplete") is True, counts
    assert not (_Path(storage_dir) / "u-recover-empty.json").exists(), (
        "无用户数据的恢复不能重建主文件、抹掉隔离指引"
    )
    fresh = LongTermMemory("u-recover-empty", storage_dir)
    assert fresh.get_recovered_corrupt_backup(), "隔离证据必须仍然可见"
    assert backup.exists(), "隔离备份必须仍在磁盘上"

    # 真正写回用户数据：照常重建主文件并解除隔离
    counts = import_user_data(
        store, {"preferences": {"home_location": "北京"}}
    )
    assert "recovery_incomplete" not in counts
    assert (_Path(storage_dir) / "u-recover-empty.json").exists()
    recovered = LongTermMemory("u-recover-empty", storage_dir)
    assert recovered.get_recovered_corrupt_backup() is None
    print("✓ 无用户数据的隔离恢复保留指引，有数据才重建")


def test_preview_read_failure_raises_memory_error():
    """--dry-run 读取既有数据失败按持久化失败上报（503 脱敏），不能伪装成
    用户可修正的 ValueError（/api/import 会回 400 并回显底层错误文本）。"""
    from utils import user_import as module
    from utils.errors import MemoryPersistenceError

    class _BrokenStore:
        def get_trip_history(self, limit=None):
            raise OSError("disk")

    with pytest.raises(MemoryPersistenceError) as info:
        module.preview_user_import(
            _BrokenStore(),
            {"preferences": {}, "trips": [], "messages": []},
        )
    assert "读取既有行程失败" in str(info.value), str(info.value)

    class _BrokenChatStore:
        def get_trip_history(self, limit=None):
            return []

        def get_chat_history(self, limit=None):
            raise OSError("disk")

    with pytest.raises(MemoryPersistenceError) as info:
        module.preview_user_import(
            _BrokenChatStore(),
            {
                "preferences": {},
                "trips": [],
                "messages": [
                    {"role": "user", "content": "hi", "session_id": "s1"}
                ],
            },
        )
    assert "读取既有消息失败" in str(info.value), str(info.value)

    class _QuarantinedStore:
        def get_trip_history(self, limit=None):
            raise MemoryPersistenceError("记忆主文件缺失且存在损坏隔离备份")

    with pytest.raises(MemoryPersistenceError) as info:
        module.preview_user_import(
            _QuarantinedStore(),
            {"preferences": {}, "trips": [], "messages": []},
        )
    assert str(info.value).startswith("记忆主文件缺失且存在损坏隔离备份")
    print("✓ 合并预演读失败按持久化失败上报")


def test_merged_payload_top_level_placeholders_equal_length(monkeypatch):
    """合并体积复核的顶层占位与真实导出信封等长（短占位会低估体积）。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    class _Store:
        snapshot_based = False

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    assert module.merged_backup_limit_problem(_Store(), {}) is None
    payload = captured["payload"]
    assert len(payload["user_id"]) == 64, payload["user_id"]
    assert (
        len(payload["exported_at"]) == 26
        and payload["exported_at"].endswith("000000")
    ), payload["exported_at"]
    assert payload["session_id"] == ""
    # 真实导出恒含该键（空 dict 也序列化）
    assert payload["statistics"]["frequent_destinations"] == {}
    print("✓ 合并预演顶层占位等长")


def test_merged_trip_rows_wired_to_backend_shape(monkeypatch):
    """include_empty_keys 接线按后端：PG 行含空键与带时区时间戳，JSON 行
    没有；行级 trip_id 占位按落库后的最坏长度。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    def make_store(snapshot_based):
        class _Store:
            pass

        store = _Store()
        store.snapshot_based = snapshot_based
        store.export_snapshot = lambda: {
            "chat_history": [],
            "trip_history": [],
            "preferences": {},
            "session_titles": {},
            "pinned_sessions": [],
            "archived_sessions": [],
            "statistics": {},
        }
        return store

    incoming = {
        "trips": [
            {"origin": "上海", "destination": "成都", "start_date": "2026-05-01"}
        ]
    }
    # JSON 后端 snapshot_based=True：导出行没有 purpose / session_id 键
    module.merged_backup_limit_problem(make_store(True), incoming)
    json_row = captured["payload"]["trip_history"][0]
    assert "purpose" not in json_row and "session_id" not in json_row, json_row
    # 编号仲裁：无既有水位时首行分配 trip_1（不再用 9*19 假占位）
    assert json_row["trip_id"] == "trip_1", json_row["trip_id"]
    assert len(json_row["timestamp"]) == 26, json_row["timestamp"]

    # PostgreSQL 后端 snapshot_based=False：空键也序列化，时间戳带时区
    module.merged_backup_limit_problem(make_store(False), incoming)
    pg_row = captured["payload"]["trip_history"][0]
    assert pg_row.get("purpose", "missing") is None, pg_row
    assert pg_row.get("session_id", "missing") is None, pg_row
    assert len(pg_row["timestamp"]) == 32, pg_row["timestamp"]
    print("✓ 合并预演行形状按后端接线")


def test_merged_statistics_trip_number_raised(monkeypatch):
    """预演 statistics.last_trip_number 随备份有效编号抬升（占位不计入）。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {"last_trip_number": 5},
            }

    module.merged_backup_limit_problem(
        _Store(),
        {
            "trips": [
                {
                    "origin": "上海",
                    "destination": "成都",
                    "start_date": "2026-05-01",
                    "trip_id": "trip_42",
                },
                {
                    "origin": "北京",
                    "destination": "西安",
                    "start_date": "2026-06-01",
                },
            ]
        },
    )
    stats = captured["payload"]["statistics"]
    # 保守上界：最大有效编号 42 + 新建行数（每行至少推进一次水位）
    assert stats["last_trip_number"] >= 43, stats["last_trip_number"]
    print("✓ 合并预演抬升 trip_id 水位（占位不参与）")


def test_merged_message_rows_timestamp_backend_shape(monkeypatch):
    """缺时间戳消息的合并占位按后端导出形状：PG 32 字符、JSON 26。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    def make_store(snapshot_based):
        class _Store:
            pass

        store = _Store()
        store.snapshot_based = snapshot_based
        store.export_snapshot = lambda: {
            "chat_history": [],
            "trip_history": [],
            "preferences": {},
            "session_titles": {},
            "pinned_sessions": [],
            "archived_sessions": [],
            "statistics": {},
        }
        return store

    incoming = {
        "messages": [
            {
                "role": "user",
                "content": "hi",
                "session_id": "s1",
                "timestamp": None,
            }
        ]
    }
    module.merged_backup_limit_problem(make_store(False), incoming)
    pg_row = captured["payload"]["chat_history"][0]
    assert len(pg_row["timestamp"]) == 32, pg_row["timestamp"]

    module.merged_backup_limit_problem(make_store(True), incoming)
    json_row = captured["payload"]["chat_history"][0]
    assert len(json_row["timestamp"]) == 26, json_row["timestamp"]
    print("✓ 合并预演消息时间戳按后端形状占位")


def test_sections_limit_counts_missing_timestamps_as_export_shape(monkeypatch):
    """备份自身体积预检：缺时间戳行按导出端带时区时间戳计（不是 null）。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)
    module.sections_limit_problem(
        {"messages": [{"role": "user", "content": "x", "timestamp": None}]}
    )
    row = captured["payload"]["chat_history"][0]
    assert isinstance(row["timestamp"], str), row
    # JSON 后端默认 26 字符（带时区 32 会把可恢复备份每条多算 6 字节）
    assert len(row["timestamp"]) == 26, row["timestamp"]
    module.sections_limit_problem(
        {"messages": [{"role": "user", "content": "x", "timestamp": None}]},
        pg_shape=True,
    )
    pg_row = captured["payload"]["chat_history"][0]
    assert len(pg_row["timestamp"]) == 32, pg_row["timestamp"]
    print("✓ 备份自身体积预检按导出时间戳形状计")


def test_merged_update_rows_get_timestamp(monkeypatch):
    """同身份更新行落库时无条件刷新时间戳：预演必须同样补占位，
    否则导出形状（含时间戳键）比预演多出每行约 40 字节。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    def run(snapshot_based):
        class _Store:
            pass

        store = _Store()
        store.snapshot_based = snapshot_based
        store.export_snapshot = lambda: {
            "chat_history": [],
            "trip_history": [
                {
                    "origin": "上海",
                    "destination": "成都",
                    "start_date": "2026-05-01",
                }
            ],
            "preferences": {},
            "session_titles": {},
            "pinned_sessions": [],
            "archived_sessions": [],
            "statistics": {},
        }
        module.merged_backup_limit_problem(
            store,
            {
                "trips": [
                    {
                        "origin": "上海",
                        "destination": "成都",
                        "start_date": "2026-05-01",
                    }
                ]
            },
        )
        return captured["payload"]["trip_history"][0]

    # JSON 后端（snapshot_based=True）：naive 26 字符
    json_row = run(True)
    assert isinstance(json_row.get("timestamp"), str), json_row
    assert len(json_row["timestamp"]) == 26, json_row["timestamp"]
    # PostgreSQL 后端：带时区偏移 32 字符
    pg_row = run(False)
    assert isinstance(pg_row.get("timestamp"), str), pg_row
    assert len(pg_row["timestamp"]) == 32, pg_row["timestamp"]
    print("✓ 合并预演更新行补时间戳占位")


def test_merged_fallback_uses_backend_shape(monkeypatch):
    """快照读失败回退到备份自检时，缺时间戳占位仍按后端形状
    （JSON 26 / PG 32）。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    def run(snapshot_based):
        class _Store:
            pass

        store = _Store()
        store.snapshot_based = snapshot_based

        def boom():
            raise RuntimeError("snapshot down")

        store.export_snapshot = boom
        module.merged_backup_limit_problem(
            store,
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "x",
                        "session_id": "s1",
                        "timestamp": None,
                    }
                ]
            },
        )
        return captured["payload"]["chat_history"][0]["timestamp"]

    assert len(run(True)) == 26
    assert len(run(False)) == 32
    print("✓ 合并回退分支的时间戳占位按后端形状")


def test_import_limit_read_failure_is_memory_error():
    """接近上限时读取既有数据失败：按持久化失败（503）上报，不能
    伪造「0 条重复」并回 400 引导用户清理历史。"""
    from utils import user_import as module
    from utils.errors import MemoryPersistenceError

    class _StatsStore:
        def get_statistics(self):
            return {"total_messages": 199_999}

        def get_chat_history(self, limit=None):
            raise MemoryPersistenceError(
                "PostgreSQL 操作失败：connection reset"
            )

    sections = {
        "messages": [
            {"role": "user", "content": "a", "session_id": "s1"},
            {"role": "assistant", "content": "b", "session_id": "s1"},
        ]
    }
    for call in (module.preview_user_import, module.import_user_data):
        with pytest.raises(MemoryPersistenceError):
            call(_StatsStore(), sections)

    class _TripStore:
        def get_statistics(self):
            return {"total_trips": 4_999}

        def get_trip_history(self, limit=None):
            raise OSError("lock timeout")

    trips_backup = {
        "trips": [
            {
                "origin": "上海",
                "destination": "成都",
                "start_date": "2026-05-01",
            },
            {
                "origin": "北京",
                "destination": "西安",
                "start_date": "2026-05-02",
            },
        ]
    }
    # 4_999 + 2 > 上限：预演与真实导入两条路径都必须按持久化失败上报
    for call in (module.preview_user_import, module.import_user_data):
        with pytest.raises(MemoryPersistenceError) as info:
            call(_TripStore(), trips_backup)
        assert "读取既有行程失败" in str(info.value), str(info.value)

    class _TripQuarantineStore:
        def get_statistics(self):
            return {"total_trips": 4_999}

        def get_trip_history(self, limit=None):
            raise MemoryPersistenceError("lock timeout")

    # 存储类异常原样透传（保留隔离等前缀供 503 文案分层）
    with pytest.raises(MemoryPersistenceError) as info:
        module.import_user_data(_TripQuarantineStore(), trips_backup)
    assert str(info.value) == "lock timeout"
    print("✓ 上限预检的读取失败按持久化失败上报")


def test_sections_limit_uses_neighbor_timestamp_anchor(monkeypatch):
    """缺时间戳消息的导出形状预检复用写入层模型：同会话有锚点时
    取邻居的 UTC 键（32 字符），不能按无锚点占位低估。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)
    module.sections_limit_problem(
        {
            "messages": [
                {
                    "role": "user",
                    "content": "a",
                    "session_id": "s1",
                    "timestamp": "2026-05-01T10:00:00.123456+08:00",
                },
                {
                    "role": "assistant",
                    "content": "b",
                    "session_id": "s1",
                    "timestamp": None,
                },
            ]
        }
    )
    rows = captured["payload"]["chat_history"]
    # JSON 形状预检按真实导出宽度估算：解析得到的带偏移时间戳截到 26 字符
    assert rows[0]["timestamp"] == "2026-05-01T10:00:00.123456", rows[0]
    anchored = rows[1]["timestamp"]
    assert isinstance(anchored, str) and len(anchored) == 26, rows[1]
    # 锚点语义保留：缺时间戳行取邻居的 UTC 键（10:00+08:00 → 02:00Z）
    assert anchored.startswith("2026-05-01T02:00:00"), anchored
    print("✓ 导出形状预检复用邻居时间戳锚点（JSON 宽度）")


def test_merged_trip_ids_mirror_storage_renumbering(monkeypatch):
    """预演复刻存储层编号仲裁：冲突的备份编号被改写成 trip_<水位>
    （18 位水位后为 24 字符），未被占用的编号沿用并抬水位。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [
                    {
                        "origin": "上海",
                        "destination": "成都",
                        "start_date": "2026-05-01",
                        "trip_id": "trip_1",
                    },
                    {
                        "origin": "北京",
                        "destination": "西安",
                        "start_date": "2026-06-01",
                        "trip_id": "trip_2",
                    },
                ],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {"last_trip_number": 999999999999999999},
            }

    module.merged_backup_limit_problem(
        _Store(),
        {
            "trips": [
                {
                    # 同身份更新：编号保持不变
                    "origin": "上海",
                    "destination": "成都",
                    "start_date": "2026-05-01",
                },
                {
                    # 新身份但备份编号与既有行冲突：存储层会改号
                    "origin": "上海",
                    "destination": "杭州",
                    "start_date": "2026-07-01",
                    "trip_id": "trip_1",
                },
                {
                    # 未占用的备份编号：沿用并抬水位
                    "origin": "上海",
                    "destination": "南京",
                    "start_date": "2026-08-01",
                    "trip_id": "trip_5",
                },
            ]
        },
    )
    rows = captured["payload"]["trip_history"]
    assert rows[0]["trip_id"] == "trip_1"
    conflict_row = rows[2]
    assert conflict_row["trip_id"] == "trip_1000000000000000000", (
        conflict_row["trip_id"]
    )
    assert len(conflict_row["trip_id"]) == 24
    assert rows[3]["trip_id"] == "trip_5"
    stats = captured["payload"]["statistics"]
    assert stats["last_trip_number"] >= 10**18, stats["last_trip_number"]
    print("✓ 合并预演复刻编号仲裁（冲突改号/沿用抬水位）")


def test_merged_preview_uses_pg_counter_watermark(monkeypatch):
    """PG 账号的编号水位来自 aligo_trip_counters（快照 statistics 不带
    last_trip_number）：读得到按真实值起号，读不到按 BIGINT 上限
    （trip_ + 19 位 = 24 字符）占位；JSON 无统计从 trip_1 起号。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    snapshot = {
        "chat_history": [],
        "trip_history": [],
        "preferences": {},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    incoming = {
        "trips": [
            {"origin": "上海", "destination": "成都", "start_date": "2026-05-01"}
        ]
    }

    class _PgWithCounter:
        snapshot_based = False

        def export_snapshot(self):
            return dict(snapshot)

        def get_trip_number_watermark(self):
            return 7

    module.merged_backup_limit_problem(_PgWithCounter(), incoming)
    row = captured["payload"]["trip_history"][0]
    # 计数器小值必须真实采用（与未知回退的 24 字符占位可区分）
    assert row["trip_id"] == "trip_8", row["trip_id"]

    class _PgNoCounterApi:
        snapshot_based = False

        def export_snapshot(self):
            return dict(snapshot)

    module.merged_backup_limit_problem(_PgNoCounterApi(), incoming)
    row = captured["payload"]["trip_history"][0]
    assert row["trip_id"] == "trip_1000000000000000000", (
        "PG 水位未知时必须按 BIGINT 上限占位，不能从 trip_1 起算"
    )
    assert len(row["trip_id"]) == 24

    class _PgBrokenCounter:
        snapshot_based = False

        def export_snapshot(self):
            return dict(snapshot)

        def get_trip_number_watermark(self):
            raise RuntimeError("counter query failed")

    module.merged_backup_limit_problem(_PgBrokenCounter(), incoming)
    row = captured["payload"]["trip_history"][0]
    assert len(row["trip_id"]) == 24, (
        "读水位失败同样必须按最坏占位，不能静默从 trip_1 起算"
    )

    class _JsonStore:
        snapshot_based = True

        def export_snapshot(self):
            return dict(snapshot)

    module.merged_backup_limit_problem(_JsonStore(), incoming)
    assert captured["payload"]["trip_history"][0]["trip_id"] == "trip_1"
    print("✓ 合并预演按 PG 计数器水位 / 最坏占位起号")


def test_merged_preview_ids_match_real_storage(monkeypatch):
    """预演编号必须与真实 save_trip_histories 逐行一致（含重复折叠、
    冲突改号与沿用编号）。"""
    import tempfile
    from pathlib import Path as pathlib_path

    from config import STORAGE_CONFIG
    from context.long_term_memory import LongTermMemory
    from utils import user_import as module

    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_dir = tempfile.mkdtemp()
    path = pathlib_path(storage_dir) / "u-ids.json"
    seed = {
        "user_id": "u-ids",
        "preferences": [],
        "chat_history": [],
        "trip_history": [],
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {
            "last_trip_number": 10**18 - 1,
            "total_trips": 0,
            "total_messages": 0,
            "frequent_destinations": {},
        },
    }
    path.write_text(json.dumps(seed), encoding="utf-8")
    store = LongTermMemory("u-ids", storage_dir)

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    trips = [
        {"origin": "上海", "destination": "成都", "start_date": "2026-05-01"},
        {
            "origin": "上海",
            "destination": "成都",
            "start_date": "2026-05-01",
            "purpose": "会",
        },
        {
            "origin": "上海",
            "destination": "杭州",
            "start_date": "2026-07-01",
            "trip_id": "trip_1",
        },
        {
            "origin": "上海",
            "destination": "南京",
            "start_date": "2026-08-01",
            "trip_id": "trip_5",
        },
    ]
    module.merged_backup_limit_problem(
        store, {"trips": [dict(item) for item in trips]}
    )
    preview_ids = [
        row["trip_id"] for row in captured["payload"]["trip_history"]
    ]

    store.save_trip_histories([dict(item) for item in trips])
    stored_ids = [row["trip_id"] for row in store.get_trip_history(limit=None)]
    assert preview_ids == stored_ids, (preview_ids, stored_ids)
    print("✓ 合并预演编号与真实落库逐行一致")


def test_sections_limit_uses_merged_export_shape(monkeypatch):
    """备份自身体积预检与合并复核同一导出形状：同身份行程折叠、
    会话元数据与重算统计计入、PG 空键按后端补写。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    sections = {
        "trips": [
            {"origin": "上海", "destination": "成都", "start_date": "2026-05-01"},
            {
                "origin": "上海",
                "destination": "成都",
                "start_date": "2026-05-01",
                "purpose": "会",
            },
        ],
        "messages": [],
        "titles": {"s1": "标题"},
        "pinned": ["s1"],
        "archived": [],
    }
    module.sections_limit_problem(sections)
    payload = captured["payload"]
    assert len(payload["trip_history"]) == 1, "同身份重复行必须折叠"
    assert payload["trip_history"][0]["purpose"] == "会"
    assert payload["session_titles"] == {"s1": "标题"}
    assert payload["pinned_sessions"] == ["s1"]
    assert payload["statistics"]["total_trips"] == 1
    assert payload["statistics"]["total_queries"] == 0
    assert payload["statistics"]["last_trip_number"] >= 1
    assert "frequent_destinations" in payload["statistics"]

    # 空键后端形状：单条无 purpose 行程，JSON 无键、PG 补 None

    single = {
        "trips": [
            {"origin": "北京", "destination": "西安", "start_date": "2026-06-01"}
        ]
    }
    module.sections_limit_problem(single)
    json_row = captured["payload"]["trip_history"][0]
    assert "purpose" not in json_row and "session_id" not in json_row
    module.sections_limit_problem(single, pg_shape=True)
    pg_payload = captured["payload"]
    pg_row = pg_payload["trip_history"][0]
    assert pg_row.get("purpose", "missing") is None
    assert pg_row.get("session_id", "missing") is None
    # 独立预检没有 store、拿不到 PG 计数器：起号从 0（不按最坏占位
    # 误拒），权威合并复核随后用真实水位兜底
    assert pg_row["trip_id"] == "trip_1", pg_row["trip_id"]
    assert "last_trip_number" not in pg_payload["statistics"], (
        "PG 的 get_statistics 没有该字段，预检保持后端真实形状"
    )

    # JSON 空行程：统计恒含 last_trip_number（0）
    module.sections_limit_problem({"trips": []})
    empty_stats = captured["payload"]["statistics"]
    assert empty_stats["last_trip_number"] == 0
    assert empty_stats["total_queries"] == 0
    print("✓ 备份自身体积预检与合并复核同形状")


def _fake_knowledge_planner(pieces):
    """规划替身：合并预检与真实导入共用 import_documents 的计划接口。"""

    def fake_import(documents, dry_run=False, *, return_pieces=False):
        if not dry_run:
            return {
                "imported": 0,
                "skipped": 0,
                "skipped_invalid": 0,
                "skipped_duplicate": 0,
                "skipped_conflict": 0,
            }
        payload = {
            "imported": 0,
            "skipped": 0,
            "skipped_invalid": 0,
            "skipped_duplicate": 0,
            "skipped_conflict": 0,
            "would_import": len(pieces),
        }
        if return_pieces:
            payload["pieces"] = [dict(piece) for piece in pieces]
        return payload

    return fake_import


def test_merged_preview_includes_global_knowledge(monkeypatch):
    """合并体积复核的知识段 = 现有全局库 + 导入层规划出的「真正会写入」
    分片（去重 / 分组 / 切分同源，重导自己的备份不会被双计误拒）。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)
    monkeypatch.setattr(
        module,
        "_existing_knowledge_rows",
        lambda: [{"content": "旧知识", "metadata": {}}],
    )
    pieces = [
        {
            "content": "拆分后的新知识一",
            "metadata": {"part": "1", "parts": "2", "group": "g1"},
        },
        {
            "content": "拆分后的新知识二",
            "metadata": {"part": "2", "parts": "2", "group": "g1"},
        },
    ]
    monkeypatch.setattr(
        kb, "import_documents", _fake_knowledge_planner(pieces)
    )

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    module.merged_backup_limit_problem(
        _Store(), {"knowledge": [{"content": "原始长文"}]}
    )
    knowledge = captured["payload"]["knowledge"]
    assert knowledge[0]["content"] == "旧知识"
    # 规划出的分片原样计入（含派生元数据），不再自造体积估算
    assert [row["content"] for row in knowledge[1:]] == [
        piece["content"] for piece in pieces
    ]
    assert knowledge[1]["metadata"]["group"] == "g1"

    # 备份不带知识段：现有库也必须计入（带知识库导出会带上它们）
    module.merged_backup_limit_problem(_Store(), {})
    assert captured["payload"]["knowledge"] == [
        {"content": "旧知识", "metadata": {}}
    ]

    # 现有库读失败：不阻断用户数据恢复（知识轴跳过、不抛错）
    from utils.errors import MemoryPersistenceError as _MPE

    def boom(*args, **kwargs):
        raise _MPE("kb busy")

    monkeypatch.setattr(module, "_existing_knowledge_rows", boom)
    assert (
        module.merged_backup_limit_problem(
            _Store(), {"knowledge": [{"content": "新"}]}
        )
        is None
    )
    print("✓ 合并预检知识段与导入规划同源（含恒计入/读失败降级）")


def test_merged_knowledge_unverify_reports_reason(monkeypatch):
    """知识轴不可核对（现有库读不到 / 规划失败）必须经 knowledge_unverified
    上报：跳过知识轴后真实导入不能仍无上限写入全局知识库。

    现有库读不到时用户数据照常恢复（知识体积轴冻结约定：不得引入
    阻断用户数据恢复类回归）——只是本次跳过知识写入并上报原因。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module
    from utils.errors import MemoryPersistenceError as _MPE

    class _Store:
        user_id = "u1"
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    # 读取现有知识库失败：降级 + 上报原因（不抛错）
    def boom(*args, **kwargs):
        raise _MPE("kb busy")

    monkeypatch.setattr(module, "_existing_knowledge_rows", boom)
    unverified: dict[str, str] = {}
    assert (
        module.merged_backup_limit_problem(
            _Store(),
            {"knowledge": [{"content": "新"}]},
            knowledge_unverified=unverified,
        )
        is None
    )
    assert "不可读" in unverified.get("reason", ""), unverified
    # 备份不带知识段：没有知识写入，无需上报
    empty: dict[str, str] = {}
    module.merged_backup_limit_problem(
        _Store(), {}, knowledge_unverified=empty
    )
    assert empty == {}, empty

    # 规划失败同样不可核对
    monkeypatch.setattr(module, "_existing_knowledge_rows", lambda: [])

    def plan_boom(*args, **kwargs):
        raise RuntimeError("milvus down")

    monkeypatch.setattr(kb, "import_documents", plan_boom)
    unverified = {}
    module.merged_backup_limit_problem(
        _Store(),
        {"knowledge": [{"content": "新"}]},
        knowledge_unverified=unverified,
    )
    assert "规划失败" in unverified.get("reason", ""), unverified
    print("✓ 知识轴不可核对经 knowledge_unverified 上报")


def test_import_and_preview_skip_unverified_knowledge(monkeypatch):
    """不可核对的知识段：真实导入与预览都跳过知识写入并上报
    knowledge_error（用户数据照常恢复，重跑可补齐）。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    calls: list[tuple] = []

    def fake_import(documents, dry_run=False, *, return_pieces=False):
        calls.append((list(documents), dry_run))
        return {
            "imported": len(documents),
            "skipped": 0,
            "would_import": len(documents),
            "pieces": list(documents),
        }

    monkeypatch.setattr(kb, "import_documents", fake_import)
    sections = {"knowledge": [{"content": "新知识", "metadata": {}}]}

    class _Store:
        user_id = "u1"

        def get_trip_history(self, limit=None):
            return []

    reason = "知识库当前不可读，无法核对恢复后的知识体积；本次未恢复知识片段"
    counts = module.import_user_data(
        _Store(), sections, knowledge_unverified=reason
    )
    assert counts.get("knowledge_error") == reason, counts
    preview = module.preview_user_import(
        _Store(), sections, knowledge_unverified=reason
    )
    assert preview.get("knowledge_error") == reason, preview
    assert calls == [], "不可核对时不能写 / 规划知识片段"

    # 无 skip 原因时照常写入（回归：跳过只针对不可核对路径）
    counts = module.import_user_data(_Store(), sections)
    assert counts["knowledge_imported"] == 1, counts
    assert "knowledge_error" not in counts, counts
    assert calls, calls
    print("✓ 不可核对的知识段在导入与预览中一致跳过并上报")


def test_import_aborts_when_baseline_snapshot_unreadable():
    """存量快照读取失败时中止恢复（可重试 503），不能按备份自身放行体积轴。"""
    from utils import user_import as module
    from utils.errors import MemoryPersistenceError

    writes: list[str] = []

    class _Store:
        user_id = "u1"

        def export_snapshot(self):
            raise OSError("file busy")

        def get_statistics(self):
            return {}

        def get_preference(self):
            return {}

        def save_preference(self, *args, **kwargs):
            writes.append("preference")

        def write_batch(self):
            writes.append("batch")
            raise AssertionError("快照不可读时不得进入写入")

    sections = {"preferences": {"home_location": "北京"}}
    try:
        module.import_user_data(_Store(), sections)
    except MemoryPersistenceError as exc:
        assert "无法读取账号现有数据" in str(exc), str(exc)
    else:
        raise AssertionError("存量快照不可读时必须在写入前中止")
    assert not writes, writes
    print("✓ 存量快照不可读时导入中止（可重试）")


def test_merged_and_sections_payload_use_real_user_id(monkeypatch):
    """账号 ID 已知时合并 / 预检 payload 都用真实 ID：256 字节最坏占位
    会把逼近 50MB 的合法账号重导自身备份误拒 413。"""
    from utils import user_import as module

    captured: dict[str, dict] = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)
    monkeypatch.setattr(module, "_existing_knowledge_rows", lambda: [])

    class _Store:
        user_id = "u1"
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    assert module.merged_backup_limit_problem(_Store(), {}) is None
    assert captured["payload"]["user_id"] == "u1", captured["payload"]
    assert module.sections_limit_problem({}, user_id="u1") is None
    assert captured["payload"]["user_id"] == "u1", captured["payload"]
    # ID 未知（旧调用 / 测试替身）时仍用最坏占位兜底
    assert module.sections_limit_problem({}) is None
    assert len(captured["payload"]["user_id"]) == 64
    print("✓ 合并 / 预检 payload 使用真实 user_id")


def test_sections_defers_size_axis_to_merged_with_snapshot(monkeypatch):
    """有存量快照时体积轴交给合并复核：空行程表预演会给缺 trip_id 的
    历史行程逐行补 id，比真实导入（同身份批量更新、不补 id）更严，
    临近上限的合法备份会被预检误拒 413。"""
    from utils import user_import as module

    trips = [
        {"destination": f"城市{i}", "start_date": "2026-01-01", "purpose": "出差"}
        for i in range(40)
    ]
    existing = {
        "chat_history": [],
        "trip_history": [dict(row) for row in trips],
        "preferences": {},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    baseline_size = module._backup_payload_size(
        module._export_shape_baseline(existing, [])
    )
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", baseline_size + 100)
    sections = {"trips": [dict(row) for row in trips]}
    # 无快照（保守回退）：仍按备份自有形状严格判定（空表预演即超限）
    problem = module.sections_limit_problem(sections)
    assert problem and "MB" in problem, problem
    # 有快照：体积轴交给随后必定执行的合并复核，不再因补 id 预演误拒
    assert module.sections_limit_problem(sections, existing=existing) is None
    print("✓ 有快照时预检把体积轴交给合并复核")


def test_import_rechecks_volume_under_import_lock(monkeypatch):
    """锁外预检挡不住并发导入：锁内重取快照后的合并复核必须拒绝并
    零写入（两次导入各自通过预检后合计越限会让账号永久无法导出）。"""
    from utils import user_import as module

    store = LongTermMemory("u-race", tempfile.mkdtemp())
    store.save_preference("home_location", "北京")
    sections = {
        "messages": [
            {"role": "user", "content": "n" * 400, "session_id": f"t{i}"}
            for i in range(10)
        ]
    }
    other_import = {
        "chat_history": [
            {"role": "user", "content": "x" * 400, "session_id": f"s{i}"}
            for i in range(10)
        ],
        "trip_history": [],
        "preferences": {},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    real_snapshot = module._store_export_snapshot
    monkeypatch.setattr(module, "_existing_knowledge_rows", lambda: [])
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 7000)
    # 模拟另一个导入已在本次锁外预检之后写入
    monkeypatch.setattr(
        module, "_store_export_snapshot", lambda store_obj: dict(other_import)
    )
    with pytest.raises(module.ImportVolumeError):
        module.import_user_data(store, sections)
    assert store.get_chat_history() == []
    assert store.get_preference("home_location") == "北京"

    # 没有并发导入时同一份备份通过锁内复核并写入（导入幂等，重试安全）
    monkeypatch.setattr(module, "_store_export_snapshot", real_snapshot)
    counts = module.import_user_data(store, sections)
    assert counts["messages_added"] == 10, counts
    print("✓ 锁内体积复核拒绝并发导入合计越限")


def test_parse_rejects_reserved_preferences_pref_type():
    """「preferences」是保留偏好类型：旧版包裹层（嵌套列表）按加载端口径
    展开为独立偏好类型（显式顶层键优先），展开后超过类型上限仍整条跳过
    并报错；非列表包裹层（dict / 标量）维持拒绝，与 Web PUT / CLI
    pref-set 同口径。"""
    payload = {
        "preferences": {
            "preferences": [
                {"type": f"x{i}", "value": f"v{i}"} for i in range(250)
            ],
            "home_location": "北京",
        }
    }
    sections, errors = parse_user_export(
        json.dumps(payload, ensure_ascii=False)
    )
    assert sections["preferences"] == {"home_location": "北京"}, sections
    assert any("展开后偏好超过" in item for item in errors), errors

    payload = {"preferences": {"preferences": {"home_location": "北京"}}}
    sections, errors = parse_user_export(
        json.dumps(payload, ensure_ascii=False)
    )
    # 整份备份没有任何可恢复段：解析返回空 dict
    assert sections == {}, sections
    assert any("保留的偏好类型" in item for item in errors), errors
    print("✓ 导入拒绝 / 展开保留偏好类型 preferences")


def test_merged_limit_ignores_invisible_pg_preference_rows():
    """PG 存量不可见行（不可寻址键）不能计入恢复后的 200 类型上限。

    导出口径本来就会过滤这些行：把它们计入预检会让「199 可见 + 1 脏行」
    的账号恢复一个只新增 1 个类型的合法备份时被误拒 409/413。
    """
    from utils import user_import as module

    visible = {f"pref_{index}": f"v{index}" for index in range(199)}

    def _store(preferences: dict) -> object:
        class _Store:
            snapshot_based = False
            user_id = "u1"

            def export_snapshot(self):
                return {
                    "preferences": dict(preferences),
                    "trip_history": [],
                    "chat_history": [],
                    "session_titles": {},
                    "pinned_sessions": [],
                    "archived_sessions": [],
                }

        return _Store()

    dirty = dict(visible)
    dirty["bad/key"] = "脏行"
    sections = {"preferences": {"new_type": "v"}}
    assert module.merged_backup_limit_problem(_store(dirty), sections) is None

    # 200 个真实可见 + 脏行 + 新类型：越过上限必须拒绝（防 fail-open）
    full = {f"pref_{index}": f"v{index}" for index in range(200)}
    full["bad/key"] = "脏行"
    problem = module.merged_backup_limit_problem(_store(full), sections)
    assert problem and "上限" in problem, problem
    print("✓ 合并上限按可见偏好计数（PG 脏行不占名额）")


def test_import_restores_legacy_preferences_wrapper():
    """PG 导出的旧版 preferences 包裹层经 /api/import 恢复为独立偏好。

    显式顶层键优先、同类型嵌套保留最后一条；否则导出保留该行、恢复
    整条跳过，备份往返丢偏好。
    """
    from utils import user_import as module

    store = LongTermMemory("u-wrapper", tempfile.mkdtemp())
    try:
        payload = {
            "preferences": {
                "preferences": [
                    {"type": "home_location", "value": "北京"},
                    {"type": "airlines", "value": "东航"},
                    {"type": "airlines", "value": "国航"},
                    {"type": "bad/key", "value": "注入"},
                    {"type": "seat", "value": None},
                ],
                "home_location": "上海",
            }
        }
        sections, errors = parse_user_export(
            json.dumps(payload, ensure_ascii=False)
        )
        assert sections["preferences"] == {
            "home_location": "上海",
            "airlines": "国航",
        }, sections
        assert not any("保留的偏好类型" in item for item in errors), errors
        module.import_user_data(store, sections)
        assert store.get_preference("home_location") == "上海"
        assert store.get_preference("airlines") == "国航"
        assert "bad/key" not in store.get_preference()
        print("✓ 旧版 preferences 包裹层恢复为独立偏好")
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()


def test_import_user_data_survives_knowledge_outage(monkeypatch):
    """知识库忙 / 不可读不能阻断用户数据恢复（含不含知识段的备份与
    --skip-knowledge）：知识体积轴冻结约定，不得引入阻断恢复类回归。"""
    from utils import user_import as module
    from utils.errors import MemoryPersistenceError as _MPE

    store = LongTermMemory("u-kb-outage", tempfile.mkdtemp())

    def boom(*args, **kwargs):
        raise _MPE("知识库正在写入（导入进行中）")

    monkeypatch.setattr(module, "_existing_knowledge_rows", boom)
    counts = module.import_user_data(
        store, {"preferences": {"home_location": "北京"}}
    )
    assert counts["preferences"] == 1, counts
    assert store.get_preference("home_location") == "北京"
    assert "knowledge_error" not in counts, counts

    # 含知识段的备份：用户数据照常恢复，知识段跳过并上报
    counts = module.import_user_data(
        store,
        {
            "preferences": {"hotel_brands": ["汉庭"]},
            "knowledge": [{"content": "片段", "metadata": {}}],
        },
    )
    assert counts["preferences"] == 1, counts
    assert counts.get("knowledge_error"), counts
    assert store.get_preference("hotel_brands") == ["汉庭"]
    print("✓ 知识库忙时用户数据照常恢复（知识段跳过并上报）")


def test_probe_embedding_model_path_fallback(monkeypatch):
    """预览探针的模型路径解析与技能侧同口径：默认本地模型缺失 → BAAI
    HF ID；显式配置的其它本地路径缺失报错；本地存在时用解析后路径；
    维度不可读报错。"""
    import config
    from agents.rag_knowledge_agent import RAGKnowledgeAgent
    from pathlib import Path
    from utils import embedding_model as em
    from utils import user_import as module

    calls: list[str] = []
    # 切到空的临时目录：默认相对模型路径在仓库根下存在，不切目录会走
    # 「本地存在」分支（本用例要模拟默认模型未下载的部署）
    monkeypatch.chdir(tempfile.mkdtemp())
    monkeypatch.setitem(
        config.RAG_CONFIG, "embedding_model", "data/models/bge-small-zh-v1.5"
    )
    monkeypatch.setattr(
        RAGKnowledgeAgent,
        "_model_path_candidates",
        staticmethod(lambda path_obj: []),
    )
    monkeypatch.setattr(
        RAGKnowledgeAgent,
        "_looks_like_filesystem_path",
        staticmethod(lambda value: True),
    )
    monkeypatch.setattr(
        em, "get_embedding_model", lambda path, **_kwargs: calls.append(path) or object()
    )
    monkeypatch.setattr(em, "embedding_dimension", lambda model: 512)
    module._probe_embedding_model()
    assert calls == ["BAAI/bge-small-zh-v1.5"], calls

    # 显式配置的其它本地路径缺失：报错且不加载任何模型
    calls.clear()
    monkeypatch.setitem(config.RAG_CONFIG, "embedding_model", "./missing-model")
    with pytest.raises(RuntimeError, match="不存在"):
        module._probe_embedding_model()
    assert calls == []

    # 本地模型存在：使用解析后的绝对路径
    model_dir = Path(tempfile.mkdtemp()) / "model"
    model_dir.mkdir()
    monkeypatch.setitem(config.RAG_CONFIG, "embedding_model", str(model_dir))
    module._probe_embedding_model()
    assert calls == [str(model_dir.resolve())], calls

    # 维度不可读：报错
    monkeypatch.setitem(
        config.RAG_CONFIG, "embedding_model", "data/models/bge-small-zh-v1.5"
    )
    monkeypatch.setattr(em, "embedding_dimension", lambda model: None)
    with pytest.raises(RuntimeError, match="维度"):
        module._probe_embedding_model()
    print("✓ 预览探针的模型路径回退与错误分支")


def test_preview_dropped_trip_links_mirrors_storage_semantics():
    """合并预演复刻 _resolve_dropped_trip_links 的两条分支：既有链接正是
    被丢弃会话 → 显式 session_id=None；否则去标记、保留既有链接。"""
    from utils import user_import as module

    base = {
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-01-01",
        "purpose": "出差",
    }
    dropped = "sess-gone"
    marked = dict(base)
    marked[module._DROPPED_SESSION_KEY] = dropped

    # 既有同身份行程链接被丢弃会话 → 预演为显式清空
    hit = module._preview_dropped_trip_links(
        [dict(base, session_id=dropped)], [dict(marked)]
    )
    assert hit[0]["session_id"] is None
    assert module._DROPPED_SESSION_KEY not in hit[0]

    # 既有链接指向仍存活的会话 → 去标记、保留链接（键缺失）
    keep = module._preview_dropped_trip_links(
        [dict(base, session_id="sess-alive")], [dict(marked)]
    )
    assert "session_id" not in keep[0]
    assert module._DROPPED_SESSION_KEY not in keep[0]

    # 无标记行原样返回（不复制、不改写标记）
    plain = dict(base, session_id="sess-alive")
    out = module._preview_dropped_trip_links([], [plain])
    assert out[0] is plain
    print("✓ 行程链接预演与真实落库语义一致")


def test_preview_probe_skips_write_agent_when_collection_missing(monkeypatch):
    """半初始化库（集合缺失）下预览探针只验证嵌入模型，不构造写路径
    Agent——后者 create_if_missing 会在「只读」预览里创建空集合。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    calls = {"agent": 0, "model": 0}
    monkeypatch.setattr(kb, "_collection_exists", lambda: False)
    monkeypatch.setattr(
        kb, "_get_agent", lambda: calls.__setitem__("agent", calls["agent"] + 1)
    )
    monkeypatch.setattr(
        module,
        "_probe_embedding_model",
        lambda: calls.__setitem__("model", calls["model"] + 1),
    )
    _real_knowledge_ready_probe()
    assert calls == {"agent": 0, "model": 1}, calls

    # 集合存在：仍走写路径 Agent（计数替身真实执行，initialized 判定生效）
    monkeypatch.setattr(kb, "_collection_exists", lambda: True)
    agent_calls = {"n": 0}

    class _Agent:
        initialized = True

    def fake_get_agent():
        agent_calls["n"] += 1
        return _Agent()

    monkeypatch.setattr(kb, "_get_agent", fake_get_agent)
    _real_knowledge_ready_probe()
    assert agent_calls["n"] == 1, agent_calls
    assert calls["model"] == 1, calls

    # initialized=False 视为不可用
    class _BadAgent:
        initialized = False

    monkeypatch.setattr(kb, "_get_agent", lambda: _BadAgent())
    with pytest.raises(RuntimeError, match="不可用"):
        _real_knowledge_ready_probe()
    print("✓ 半初始化库的预览探针不创建集合")


def test_existing_knowledge_rows_tolerates_missing_collection(
    monkeypatch, tmp_path
):
    """库文件存在但集合缺失（半初始化）按空库处理：写路径会自动建集合，
    把它当「不可读」会让每次导入都跳过知识段并报不可恢复的错误；
    集合探测失败（视为存在）仍保持 fail-closed。"""
    from utils import knowledge_admin
    from utils.errors import MemoryPersistenceError as _MPE

    db = tmp_path / "milvus_lite.db"
    db.write_bytes(b"")
    monkeypatch.setattr(
        knowledge_admin, "knowledge_db_path", lambda *args, **kwargs: db
    )

    def boom(*args, **kwargs):
        raise RuntimeError("collection not found")

    monkeypatch.setattr(knowledge_admin, "export_documents", boom)
    monkeypatch.setattr(knowledge_admin, "_collection_exists", lambda: False)
    assert _real_existing_knowledge_rows() == []

    monkeypatch.setattr(knowledge_admin, "_collection_exists", lambda: True)
    with pytest.raises(_MPE):
        _real_existing_knowledge_rows()
    print("✓ 集合缺失按空知识库处理，探测失败仍 fail-closed")


def test_merged_knowledge_plan_failure_keeps_existing_library(monkeypatch):
    """知识规划失败（本次跳过知识写入）时合并 payload 必须保留已知的
    现有全局库：用空列表替换会让用户数据增长把 with_knowledge 导出推过
    50MB 而复核放行（此后永久 413）。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module
    from utils.errors import MemoryPersistenceError as _MPE

    existing_kb = [{"content": "k" * 900, "metadata": {}}]
    monkeypatch.setattr(
        module, "_existing_knowledge_rows", lambda: list(existing_kb)
    )

    def boom(*args, **kwargs):
        raise _MPE("milvus down")

    monkeypatch.setattr(kb, "import_documents", boom)

    existing = {
        "chat_history": [],
        "trip_history": [],
        "preferences": {},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    incoming = {
        "messages": [
            {"role": "user", "content": "n" * 100, "session_id": "t1"}
        ],
        "knowledge": [{"content": "新知识", "metadata": {}}],
    }

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return dict(existing)

    captured: dict[str, dict] = {}
    real_limit = module.backup_limit_problem

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)
    unverified: dict[str, str] = {}
    assert (
        module.merged_backup_limit_problem(
            _Store(), incoming, knowledge_unverified=unverified
        )
        is None
    )
    payload = captured["payload"]
    assert payload["knowledge"] == existing_kb, payload["knowledge"]
    assert "规划失败" in unverified.get("reason", ""), unverified

    # 上限落在「不含库」与「含库」之间：纳入现有库后必须拒绝
    monkeypatch.setattr(module, "backup_limit_problem", real_limit)
    without = dict(payload)
    without["knowledge"] = []
    assert module._backup_payload_size(payload) > module._backup_payload_size(
        without
    )
    baseline_size = module._backup_payload_size(
        module._export_shape_baseline(existing, existing_kb)
    )
    total_size = module._backup_payload_size(payload)
    assert total_size > baseline_size, (total_size, baseline_size)
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", baseline_size + 100)
    problem = module.merged_backup_limit_problem(_Store(), incoming)
    assert problem and "MB" in problem, problem
    print("✓ 规划失败时合并 payload 保留现有知识库、体积轴照常拦截")


def test_merged_knowledge_duplicate_backup_not_rejected(monkeypatch):
    """幂等重导自己的一体化备份：规划结果为空分片时知识段只剩现有库，
    不会因「现有 + 备份」双计超过上限。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)
    existing = [
        {"content": f"分片{i}", "metadata": {"part": "1", "parts": "1"}}
        for i in range(30_000)
    ]
    monkeypatch.setattr(
        module, "_existing_knowledge_rows", lambda: list(existing)
    )
    # 导入层判重后没有任何新片段
    monkeypatch.setattr(kb, "import_documents", _fake_knowledge_planner([]))

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    backup_rows = [{"content": f"分片{i}"} for i in range(30_000)]
    assert (
        module.merged_backup_limit_problem(
            _Store(), {"knowledge": backup_rows}
        )
        is None
    )
    assert len(captured["payload"]["knowledge"]) == 30_000
    print("✓ 幂等重导知识备份不被双计误拒")


def test_merged_knowledge_over_limit_library_does_not_block(monkeypatch):
    """部署级知识库自身已超导入上限：任何恢复都无法把它推得更糟，
    不能据此拒绝用户数据（含 --skip-knowledge 路径）。"""
    from utils import user_import as module

    over_limit = [
        {"content": f"片{i}", "metadata": {}} for i in range(50_001)
    ]
    monkeypatch.setattr(
        module, "_existing_knowledge_rows", lambda: list(over_limit)
    )
    # 用真实计数上限判定基线：库自身超过 50000 片
    import utils.knowledge_admin as kb

    monkeypatch.setattr(
        kb, "import_documents", _fake_knowledge_planner([])
    )

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    # 走真实的 backup_limit_problem（基线判定依赖它）
    problem = module.merged_backup_limit_problem(
        _Store(), {"preferences": {"home_location": "北京"}}
    )
    assert problem is None, problem
    problem = module.merged_backup_limit_problem(
        _Store(), {"knowledge": [{"content": "新"}]}
    )
    assert problem is None, problem
    print("✓ 已超限的全局知识库不阻断用户数据恢复")


def test_merged_knowledge_increment_guard_preserved(monkeypatch):
    """合规知识库 + 本次新增分片越过上限：仍按增量拒绝（保护的正是
    「恢复后无法再导出」这一状态）。"""
    from utils import user_import as module
    import utils.knowledge_admin as kb

    existing = [
        {"content": f"片{i}", "metadata": {}} for i in range(49_999)
    ]
    monkeypatch.setattr(
        module, "_existing_knowledge_rows", lambda: list(existing)
    )
    pieces = [
        {"content": "新片一", "metadata": {}},
        {"content": "新片二", "metadata": {}},
    ]
    monkeypatch.setattr(
        kb, "import_documents", _fake_knowledge_planner(pieces)
    )

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    problem = module.merged_backup_limit_problem(
        _Store(), {"knowledge": [{"content": "原始"}]}
    )
    assert problem and "知识片段" in problem, problem
    print("✓ 合规知识库的增量越限仍被拒绝")


def test_merged_knowledge_increment_guard_survives_other_axis_over(monkeypatch):
    """账号在其它轴（消息条数）已超限（按轴豁免）时，知识轴不得被连带
    豁免：把全局知识库推过片数上限的恢复仍必须拒绝——否则所有用户的
    带知识库导出从此永久 413。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    existing_kb = [{"content": "旧片", "metadata": {}}]
    monkeypatch.setattr(
        module, "_existing_knowledge_rows", lambda: list(existing_kb)
    )
    monkeypatch.setattr(
        kb,
        "import_documents",
        _fake_knowledge_planner(
            [{"content": f"新片{i}", "metadata": {}} for i in range(5)]
        ),
    )
    monkeypatch.setattr(module, "_MAX_KNOWLEDGE", 5)
    monkeypatch.setattr(module, "_MAX_MESSAGES", 2)
    messages = [
        {"role": "user", "content": f"m{i}", "session_id": "s1"}
        for i in range(3)
    ]

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [dict(item) for item in messages],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    problem = module.merged_backup_limit_problem(
        _Store(), {"knowledge": [{"content": "原始长文"}]}
    )
    assert problem and "知识片段" in problem, problem
    print("✓ 其它轴超限不连带豁免知识轴")


def test_merged_knowledge_baseline_uses_full_export_shape(monkeypatch):
    """知识轴的基线是「导入前完整导出形状」（存量 + 现有库）：库单独合规
    但两者合计已超限时，任何恢复都无法更糟，不得据此拒绝用户数据；
    用户数据轴仍照常复核。"""
    from utils import user_import as module
    import utils.knowledge_admin as kb

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 8000)
    kb_rows = [
        {"content": "k" * 300, "metadata": {"part": "1", "parts": "1"}}
        for _ in range(6)
    ]
    monkeypatch.setattr(
        module, "_existing_knowledge_rows", lambda: list(kb_rows)
    )
    monkeypatch.setattr(kb, "import_documents", _fake_knowledge_planner([]))
    messages = [
        {
            "role": "user",
            "content": "m" * 300,
            "session_id": "s1",
            "timestamp": "2026-01-01T00:00:00.000000",
        }
        for _ in range(14)
    ]

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": list(messages),
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    # 库单独合规、合计超限
    assert module.backup_limit_problem({"knowledge": list(kb_rows)}) is None
    assert (
        module.merged_backup_limit_problem(
            _Store(), {"preferences": {"home_location": "北京"}}
        )
        is None
    )
    # 幂等重导自身备份（消息全部命中去重、零写入）同样放行
    idempotent = {"messages": [dict(message) for message in messages]}
    assert module.merged_backup_limit_problem(_Store(), idempotent) is None
    print("✓ 知识轴基线按导入前完整导出形状判定")


def test_merged_knowledge_size_axis_baseline(monkeypatch):
    """基线的尺寸轴：知识库单独超过（按导出格式）体积上限时跳过知识轴。"""
    from utils import user_import as module
    import utils.knowledge_admin as kb

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 2000)
    kb_rows = [
        {"content": "k" * 700, "metadata": {}} for _ in range(5)
    ]
    monkeypatch.setattr(
        module, "_existing_knowledge_rows", lambda: list(kb_rows)
    )
    monkeypatch.setattr(kb, "import_documents", _fake_knowledge_planner([]))

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    assert module.backup_limit_problem({"knowledge": list(kb_rows)}) is not None
    assert (
        module.merged_backup_limit_problem(
            _Store(), {"preferences": {"home_location": "北京"}}
        )
        is None
    )
    print("✓ 知识轴尺寸基线超限时跳过")


def test_merged_user_data_baseline_allows_oversized_account(monkeypatch):
    """存量用户数据自身（不含知识库）已超导出上限的账号（正常聊天积累
    到 50MB 以上）：任何恢复都无法让它更糟，体积轴不得把该账号的所有
    导入都 413（连幂等重导自身备份都不行）；条数轴仍照常拒绝。"""
    from utils import user_import as module

    messages = [
        {
            "role": "user",
            "content": "m" * 3000,
            "session_id": "s1",
            "timestamp": "2026-01-01T00:00:00.000000",
        }
        for _ in range(10)
    ]

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [dict(item) for item in messages],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 8000)
    assert (
        module.backup_limit_problem(
            module._export_shape_baseline(_Store().export_snapshot(), [])
        )
        is not None
    )
    # 小备份不再被体积轴拒绝（否则该账号换机 / 恢复完全不可用）
    assert (
        module.merged_backup_limit_problem(
            _Store(), {"preferences": {"home_location": "北京"}}
        )
        is None
    )
    # 幂等重导自身备份（消息全部命中去重、零写入）同样放行
    assert (
        module.merged_backup_limit_problem(
            _Store(), {"messages": [dict(item) for item in messages]}
        )
        is None
    )
    # 条数轴照常生效：把账号推过消息条数上限的备份仍然拒绝
    monkeypatch.setattr(module, "_MAX_MESSAGES", 12)
    assert (
        module.merged_backup_limit_problem(
            _Store(), {"preferences": {"home_location": "北京"}}
        )
        is None
    )
    too_many = {
        "messages": [dict(item) for item in messages]
        + [
            {"role": "user", "content": "新", "session_id": "s2"}
            for _ in range(5)
        ]
    }
    problem = module.merged_backup_limit_problem(_Store(), too_many)
    assert problem and "上限" in problem, problem
    # 存量自身已超条数上限（硬上限上线前的越限账号）：条数轴同样豁免，
    # 任何导入都不能被存量条数拒绝；_enforce_import_limits 同口径
    monkeypatch.setattr(module, "_MAX_MESSAGES", 8)

    class _CapStore:
        def get_statistics(self):
            return {"total_messages": 10}

    assert (
        module.merged_backup_limit_problem(
            _Store(), {"preferences": {"home_location": "北京"}}
        )
        is None
    )
    # 已越限账号导入新增消息也不再按「推过上限」拒绝（与基线语义一致）
    module._enforce_import_limits(
        _CapStore(),
        {"messages": [{"role": "user", "content": "新", "session_id": "s2"}]},
    )
    print("✓ 存量已超限账号的体积轴放行、条数轴保留")


def test_sections_limit_baseline_exempts_over_limit_axis(monkeypatch):
    """备份自身体积预检同样按导入前基线豁免：存量已超限的账号恢复
    自身体积超限的备份不能被预检 413（合并复核的放行必须可达）；
    不同轴互不豁免。"""
    from utils import user_import as module

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 2000)
    message = {
        "role": "user",
        "content": "m" * 3000,
        "session_id": "s1",
        "timestamp": "2026-01-01T00:00:00.000000",
    }
    sections = {"messages": [dict(message)]}
    existing = {
        "chat_history": [],
        "trip_history": [
            {
                "origin": "A",
                "destination": "B",
                "start_date": "2026-01-01",
                "purpose": "p" * 3000,
            }
        ],
        "preferences": {},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    # 无基线：原严格口径（体积超限）
    assert module.sections_limit_problem(sections) is not None
    # 存量体积已超限：体积轴豁免
    assert module.sections_limit_problem(sections, existing=existing) is None
    # 有快照时体积轴整体交给合并复核（空行程表预演会给缺 trip_id 的
    # 历史行程补 id，独立判定比真实导入更严）；合并复核用同一快照拒绝
    assert (
        module.sections_limit_problem(sections, existing={"chat_history": []})
        is None
    )

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {"chat_history": []}

    merged_problem = module.merged_backup_limit_problem(_Store(), sections)
    assert merged_problem and "MB" in merged_problem, merged_problem
    # 不同轴互不豁免：存量只在体积轴超限，不能放行条数轴超限的备份
    monkeypatch.setattr(module, "_MAX_MESSAGES", 0)
    problem = module.sections_limit_problem(sections, existing=existing)
    assert problem and "消息" in problem, problem
    print("✓ 备份体积预检按导入前基线豁免")


def test_cli_import_baseline_allows_oversized_backup(monkeypatch):
    """CLI 入口：存量已超导出上限的账号导入「按导出形状超限」的备份
    不再被预检拒绝（预检需要打开 store 取基线，与合并复核同结论）。"""
    from utils import user_import as module

    # 原始文件（紧凑 JSON）低于上限、按导出形状（indent=2）超限：
    # 覆盖真实场景里「紧凑备份预检通过、导出形状复核超限」的差异
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 8000)
    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_bigcli_")
    store = LongTermMemory("u-bigcli", storage_dir)
    for index in range(60):
        store.add_chat_message("user", "m" * 40, f"old-{index}")
    path = _write_json(
        {
            "chat_history": [
                {
                    "role": "user",
                    "content": "m" * 40,
                    "session_id": f"new-{index}",
                }
                for index in range(60)
            ]
        }
    )
    code, out = _run_import(monkeypatch, "u-bigcli", path, store)
    assert code == 0, out
    assert len(store.get_chat_history()) == 120
    print("✓ 存量超限账号的 CLI 导入按基线放行")


def test_import_user_data_over_limit_account_real_write(monkeypatch):
    """预检与写层同口径：存量已越限账号导入含新增行的备份真实执行成功
    （不再出现「预览成功、真实写入 400」的部分失败），重复导入幂等。"""
    import utils.trip_import as trip_module
    from utils import user_import as module

    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_over_")
    store = LongTermMemory("u-over-write", storage_dir)
    for index in range(3):
        store.save_trip_history(
            {"destination": f"城市{index}", "start_date": "2026-01-01"}
        )
    for index in range(3):
        store.add_chat_message("user", "old", f"s{index}")
    # 种入越限存量之后再收紧上限（上限上线前的历史账号）
    monkeypatch.setattr(trip_module, "MAX_TOTAL_TRIPS", 2)
    monkeypatch.setattr(module, "_MAX_MESSAGES", 2)
    sections = {
        "messages": [{"role": "user", "content": "new", "session_id": "s9"}],
        "trips": [{"destination": "新城市", "start_date": "2026-02-01"}],
    }
    preview = module.preview_user_import(store, sections)
    assert preview["messages_added"] == 1, preview
    counts = module.import_user_data(store, sections)
    assert counts["messages_added"] == 1, counts
    assert counts["trips_created"] == 1, counts
    # 幂等重导（本批新增为 0）：写层同样放行
    counts = module.import_user_data(store, sections)
    assert counts["messages_added"] == 0, counts
    assert counts["trips_created"] == 0, counts
    print("✓ 存量超限账号的真实导入与幂等重导放行")


def test_sections_limit_defers_knowledge_axis_to_merged(monkeypatch):
    """有存量快照时备份自身体积预检不把知识段计入：知识轴（含其体积）
    由随后的合并复核按「用户数据 + 现有知识库」完整基线判定，否则
    部署级超限知识库的重导会被预检 413 而 merged 本会放行。"""
    from utils import user_import as module

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 3000)
    sections = {"knowledge": [{"content": "k" * 4000, "metadata": {}}]}
    existing = {
        "chat_history": [],
        "trip_history": [],
        "preferences": {},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    # 无基线（快照读不到、后续没有权威复核）：保持严格口径
    assert module.sections_limit_problem(sections) is not None
    # 有基线：知识段不计入预检体积（交给 merged 的完整基线判定）
    assert (
        module.sections_limit_problem(sections, existing=existing) is None
    )
    print("✓ 备份预检把知识轴交给合并复核")


def test_import_merges_prior_commits_into_partial_error(monkeypatch):
    """行程批 PartialImportError 只含本批条数：已提交的偏好必须合并上报。"""
    from utils.errors import PartialImportError
    from utils.user_import import import_user_data

    store = _real_store("u-merge-partial")

    def boom(trips, **kwargs):
        raise PartialImportError("批量保存在第 9 条后失败", 9, 0)

    monkeypatch.setattr(store, "save_trip_histories", boom)
    sections = {
        "preferences": {"home_location": "上海", "seat": "window"},
        "trips": [
            {"origin": "北京", "destination": "杭州", "start_date": "2026-12-01"}
        ],
        "messages": [],
    }
    with pytest.raises(PartialImportError) as info:
        import_user_data(store, sections)
    # 2 个偏好（已 autocommit）+ 行程批自报的 9 条
    assert info.value.created == 11, info.value.created
    assert info.value.updated == 0
    assert store.get_preference("home_location") == "上海"
    print("✓ PartialImportError 合并此前已提交段条数")


def test_cli_import_reports_partial_commit(monkeypatch):
    """CLI user-import 遇 PartialImportError 如实报告已提交条数并可安全
    重跑（与 trips-import / Web 同口径），不再只说「写入失败」。"""
    from utils import user_import as module
    from utils.errors import PartialImportError

    def boom(store, sections, **kwargs):
        raise PartialImportError("批量保存在第 1 条后失败：db down", 1, 0)

    monkeypatch.setattr(module, "import_user_data", boom)
    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_partial_")
    store = LongTermMemory("u-partial", storage_dir)
    path = _write_json({"preferences": {"home_location": "北京"}})
    code, out = _run_import(monkeypatch, "u-partial", path, store)
    assert code == 1, out
    assert "已提交 1 条新增、0 条更新" in out, out
    assert "可安全重跑" in out, out
    code, out = _run_import(monkeypatch, "u-partial", path, store, as_json=True)
    payload = json.loads(out)
    assert code == 1 and payload["ok"] is False, payload
    assert "已提交 1 条新增" in payload["error"], payload
    print("✓ 主恢复入口报告部分提交")


def test_cli_import_uses_file_newline_for_size_axis(monkeypatch):
    """CLI 导入的体积轴固定按 LF（与 CLI / Web 导出落盘口径一致）：
    导入文件自身是 LF 还是 CRLF 不影响结论——否则 Windows 上恢复一份
    LF 备份后，同一账号的 CLI 导出（当时按 CRLF 估算）会永久中止。"""
    from pathlib import Path as pathlib_path

    from utils import user_import as module

    captured: list[tuple[str, object]] = []

    def fake_sections(sections, **kwargs):
        captured.append(("sections", kwargs.get("crlf")))
        return None

    def fake_merged(store, sections, **kwargs):
        captured.append(("merged", kwargs.get("crlf")))
        return None

    monkeypatch.setattr(module, "sections_limit_problem", fake_sections)
    monkeypatch.setattr(module, "merged_backup_limit_problem", fake_merged)
    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_nl_")
    store = LongTermMemory("u-nl", storage_dir)
    payload = json.dumps(
        {"preferences": {"home_location": "北京"}},
        ensure_ascii=False,
        indent=2,
    )
    lf_path = pathlib_path(storage_dir) / "lf.json"
    lf_path.write_text(payload, encoding="utf-8", newline="\n")
    crlf_path = pathlib_path(storage_dir) / "crlf.json"
    crlf_path.write_text(payload, encoding="utf-8", newline="\r\n")

    for path in (lf_path, crlf_path):
        captured.clear()
        code, out = _run_import(monkeypatch, "u-nl", str(path), store)
        assert code == 0, out
        # 真实写入只在导入互斥锁内复核一次（同为 LF 口径）：解析并剔除
        # 后的 sections 已截断到各条数上限，锁外的条数 / 体积预检恒为空
        # 操作，不再执行（也不再为此读一次全量快照）
        assert captured == [("merged", False)], captured
    print("✓ CLI 导入体积轴固定 LF（与导出口径一致）")


def test_merged_payload_empty_trips_keeps_last_trip_number(monkeypatch):
    """JSON 导出恒带 statistics.last_trip_number（空账号 0）：恢复后行程
    为空时合并预演同样必须写该键，否则低估真实导出体积；user_id 占位
    按最坏字节宽度（64 个 3 字节汉字）而不是 64 个 ASCII 字节。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    module.merged_backup_limit_problem(_Store(), {})
    payload = captured["payload"]
    assert payload["statistics"].get("last_trip_number") == 0, payload
    assert len(payload["user_id"].encode("utf-8")) == 256, payload["user_id"]
    print("✓ 空行程预演保留 last_trip_number 与最坏 user_id 占位")


def test_preview_reports_knowledge_unavailable(monkeypatch):
    """--dry-run 预览与真实执行同结论：知识库未初始化时 knowledge_error
    同样出现在预览结果里（CLI ok=false / 退出码 1）。"""
    import utils.knowledge_admin as kb

    def boom(documents, dry_run=False, *, return_pieces=False):
        raise FileNotFoundError("no db")

    monkeypatch.setattr(kb, "import_documents", boom)
    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_kbpreview_")
    store = LongTermMemory("u-kbpreview", storage_dir)
    path = _write_json(
        {
            "preferences": {"home_location": "北京"},
            "knowledge": [{"content": "知识片段"}],
        }
    )
    code, out = _run_import(
        monkeypatch, "u-kbpreview", path, store, as_json=True, dry_run=True
    )
    payload = json.loads(out)
    assert code == 1, (code, out)
    assert payload["ok"] is False, payload
    assert "知识库未初始化" in payload.get("knowledge_error", ""), payload
    print("✓ 预览与真实执行同报知识库不可用")


def test_preview_reports_knowledge_plan_counts(monkeypatch):
    """dry-run 的知识计数来自规划结果（将新增 / 跳过），而不是备份
    输入条数：幂等重导全部命中时预览同样显示 0 新增。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    def fake_import(documents, dry_run=False, *, return_pieces=False):
        assert dry_run
        return {"would_import": 0, "skipped": 2, "skipped_duplicate": 2}

    monkeypatch.setattr(kb, "import_documents", fake_import)
    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_plan_")
    store = LongTermMemory("u-plan", storage_dir)
    sections = {"knowledge": [{"content": "k1"}, {"content": "k2"}]}
    preview = module.preview_user_import(store, sections)
    assert preview["knowledge"] == 2, preview  # 输入条数保留
    assert preview["knowledge_imported"] == 0, preview
    assert preview["knowledge_skipped"] == 2, preview
    print("✓ 预览知识计数按规划结果")


def test_preview_reports_model_unavailable(monkeypatch):
    """嵌入模型不可用：dry-run 规划可通过、真实导入才失败——预览必须
    同样报 knowledge_error（与真实执行同结论）。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    def fake_import(documents, dry_run=False, *, return_pieces=False):
        return {"would_import": 1, "skipped": 0, "pieces": []}

    def boom():
        raise RuntimeError("model files missing")

    monkeypatch.setattr(kb, "import_documents", fake_import)
    monkeypatch.setattr(module, "_knowledge_ready_probe", boom)
    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_model_")
    store = LongTermMemory("u-model", storage_dir)
    path = _write_json(
        {
            "preferences": {"home_location": "北京"},
            "knowledge": [{"content": "知识片段"}],
        }
    )
    code, out = _run_import(
        monkeypatch, "u-model", path, store, as_json=True, dry_run=True
    )
    payload = json.loads(out)
    assert code == 1, (code, out)
    assert payload["ok"] is False, payload
    assert "知识片段恢复失败" in payload.get("knowledge_error", ""), payload
    print("✓ 预览同样报告嵌入模型不可用")


def test_merged_knowledge_size_increment_guarded_when_account_over_size(
    monkeypatch,
):
    """账号自身在 size 轴已超限（按轴豁免）时，知识增量仍按「全局库
    单独导出」复核：把知识库推过体积上限的恢复必须拒绝（size 轴与
    用户数据共享，不能把知识库的越限连带豁免）。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 3000)
    existing_kb = [{"content": "k" * 1000, "metadata": {}}]
    planned = [{"content": "k" * 1000, "metadata": {}} for _ in range(2)]
    monkeypatch.setattr(
        module, "_existing_knowledge_rows", lambda: list(existing_kb)
    )
    monkeypatch.setattr(kb, "import_documents", _fake_knowledge_planner(planned))
    messages = [
        {"role": "user", "content": "m" * 400, "session_id": "s1"}
        for _ in range(8)
    ]

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [dict(item) for item in messages],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    # 账号用户数据自身已超 size 轴（会被按轴豁免）
    assert module.backup_limit_problem({"chat_history": messages}) is not None
    problem = module.merged_backup_limit_problem(
        _Store(), {"knowledge": [{"content": "原始长文"}]}
    )
    assert problem and "MB" in problem, problem
    print("✓ 知识库体积增量不受其它轴连带豁免")


def test_knowledge_ready_probe_checks_initialized_agent(monkeypatch):
    """探针不能只看构造是否抛错：构造成功但 initialized=False（依赖
    缺失 / 集合不可用）同样视为不可用。"""
    import utils.knowledge_admin as kb

    class _Uninitialized:
        initialized = False

    monkeypatch.setattr(kb, "_get_agent", lambda: _Uninitialized())
    with pytest.raises(RuntimeError):
        # conftest 把模块属性替换成 no-op：这里调用 import 时捕获的真实现
        _real_knowledge_ready_probe()

    class _Ready:
        initialized = True

    monkeypatch.setattr(kb, "_get_agent", lambda: _Ready())
    _real_knowledge_ready_probe()
    print("✓ 探针校验 Agent 初始化状态")


def test_preview_skips_probe_when_knowledge_all_exists(monkeypatch):
    """知识片段全部已存在时真实导入走快速判重、不加载模型：预览同样
    不探测，模型不可用也不报错（与真实执行同结论）。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    def fake_import(documents, dry_run=False, *, return_pieces=False):
        return {"would_import": 0, "skipped": 2, "skipped_duplicate": 2}

    def boom():
        raise RuntimeError("model files missing")

    monkeypatch.setattr(kb, "import_documents", fake_import)
    monkeypatch.setattr(module, "_knowledge_ready_probe", boom)
    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_allkb_")
    store = LongTermMemory("u-allkb", storage_dir)
    sections = {"knowledge": [{"content": "k1"}, {"content": "k2"}]}
    preview = module.preview_user_import(store, sections)
    assert "knowledge_error" not in preview, preview
    assert preview["knowledge_imported"] == 0, preview
    assert preview["knowledge_skipped"] == 2, preview
    print("✓ 全部已存在时预览不加载模型")


def test_preview_honors_planner_needs_model(monkeypatch):
    """预览按规划器的 needs_model 决定是否探测（与写层快速判重同一
    谓词）：快速判重路径不探测，重排组等会加载模型的路径必须探测；
    探测失败时不给乐观的新增计数。"""
    import utils.knowledge_admin as kb
    from utils import user_import as module

    probes = []

    def slow_plan(documents, dry_run=False, *, return_pieces=False):
        return {"would_import": 0, "skipped": 2, "needs_model": True}

    def boom():
        probes.append(True)
        raise RuntimeError("model files missing")

    monkeypatch.setattr(kb, "import_documents", slow_plan)
    monkeypatch.setattr(module, "_knowledge_ready_probe", boom)
    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_needs_")
    store = LongTermMemory("u-needs", storage_dir)
    preview = module.preview_user_import(
        store, {"knowledge": [{"content": "k1"}, {"content": "k2"}]}
    )
    assert probes, "needs_model=True 时必须探测"
    assert "knowledge_error" in preview, preview
    assert "knowledge_imported" not in preview, preview

    def fast_plan(documents, dry_run=False, *, return_pieces=False):
        return {"would_import": 2, "skipped": 0, "needs_model": False}

    monkeypatch.setattr(kb, "import_documents", fast_plan)
    preview = module.preview_user_import(
        store, {"knowledge": [{"content": "k1"}, {"content": "k2"}]}
    )
    assert "knowledge_error" not in preview, preview
    assert preview["knowledge_imported"] == 2, preview
    print("✓ 预览按 needs_model 探测模型")


def test_merged_baseline_uses_real_user_id(monkeypatch):
    """基线按真实账号 ID 估算：最坏占位会把实际未超限的账号误判成
    基线超限、连带豁免本次导入的体积增长。"""
    from utils import user_import as module

    messages = [
        {"role": "user", "content": "m" * 500, "session_id": f"s{i}"}
        for i in range(3)
    ]
    existing = {
        "chat_history": [dict(item) for item in messages],
        "trip_history": [],
        "preferences": {},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    real_size = module._backup_payload_size(
        module._export_shape_baseline(existing, [], user_id="u1")
    )
    placeholder_size = module._backup_payload_size(
        module._export_shape_baseline(existing, [])
    )
    assert placeholder_size - real_size == 254, (
        placeholder_size,
        real_size,
    )
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", real_size + 10)

    class _Store:
        user_id = "u1"
        snapshot_based = True

        def export_snapshot(self):
            return dict(existing)

    incoming = {
        "messages": [
            {"role": "user", "content": "n" * 200, "session_id": "new"}
        ]
    }
    problem = module.merged_backup_limit_problem(_Store(), incoming)
    assert problem and "MB" in problem, problem
    print("✓ 基线按真实 user_id 估算")


def test_merged_default_export_axis_not_exempted_by_kb(monkeypatch):
    """知识库只进 with_knowledge 全量导出，不能抬高默认导出的体积基线：
    用户数据单独被恢复推过 50 MB 时必须拒绝（即使含知识库的合计基线
    早已超限）。"""
    from utils import user_import as module

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 3000)
    existing_messages = [
        {"role": "user", "content": "m" * 400, "session_id": f"s{i}"}
        for i in range(5)
    ]
    incoming_messages = [
        {"role": "user", "content": "n" * 400, "session_id": f"t{i}"}
        for i in range(10)
    ]
    existing_kb = [{"content": "k" * 900, "metadata": {}}]

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            return {
                "chat_history": [dict(item) for item in existing_messages],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    monkeypatch.setattr(module, "_existing_knowledge_rows", lambda: list(existing_kb))
    # 用户数据自身合规，但与现有知识库合计已超体积上限
    assert module.backup_limit_problem({"chat_history": existing_messages}) is None
    assert (
        module.backup_limit_problem(
            module._export_shape_baseline(_Store().export_snapshot(), existing_kb)
        )
        is not None
    )
    problem = module.merged_backup_limit_problem(
        _Store(), {"messages": [dict(item) for item in incoming_messages]}
    )
    assert problem and "MB" in problem, problem
    print("✓ 默认导出体积轴不被知识库基线连带豁免")


def test_merged_default_export_has_no_synthetic_knowledge_key(monkeypatch):
    """默认导出的独立复核不能给 payload / 基线注入 knowledge 键（真实
    默认导出没有该键）：合成键让判定边界整体平移，临近上限时会把
    基线误判成「已超限」从而豁免本次增长（fail-open）。"""
    from utils import user_import as module

    payloads: list[dict] = []
    real_limit_problems = module._limit_problems

    def spy_limit_problems(payload, **kwargs):
        # 默认导出复核只用 _limit_problems 判定（不经过 backup_limit_problem）
        payloads.append(dict(payload))
        return real_limit_problems(payload, **kwargs)

    monkeypatch.setattr(module, "_limit_problems", spy_limit_problems)
    # 强制进入「主检查有超限 → 按轴豁免 → 默认导出独立复核」分支
    monkeypatch.setattr(
        module, "backup_limit_problem", lambda payload, **kwargs: "模拟超限"
    )
    monkeypatch.setattr(module, "_existing_knowledge_rows", lambda: [])
    existing = {
        "chat_history": [
            {"role": "user", "content": "m" * 200, "session_id": "s1"}
        ],
        "trip_history": [],
        "preferences": {},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }

    class _Store:
        user_id = "u1"
        snapshot_based = True

        def export_snapshot(self):
            return dict(existing)

    # 上限取「真实默认导出（无 knowledge / 无 session_id）基线 + 10B」：
    # 完整基线（含 knowledge 键）越过上限 → 主检查按轴豁免；默认导出
    # 复核必须拒绝（旧实现给 user payload / 基线也加合成 knowledge 键
    # → 基线同样「已超限」→ 豁免后返回 None）
    real_baseline_size = module._backup_payload_size(
        module._export_shape_baseline(
            existing,
            [],
            user_id="u1",
            include_knowledge=False,
            include_session_id=False,
        )
    )
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", real_baseline_size + 10)
    problem = module.merged_backup_limit_problem(_Store(), {})
    assert problem and "MB" in problem, problem
    # 调用序：完整基线 / 主（with_knowledge）payload / 默认导出基线 /
    # 默认导出 payload——主形状带 knowledge 键，默认导出形状不带
    assert "knowledge" in payloads[1], payloads[1].keys()
    assert "knowledge" not in payloads[-1], payloads[-1].keys()
    print("✓ 默认导出复核键集与真实导出一致（无合成 knowledge 键）")


def test_merged_baseline_matches_real_web_export_shape(monkeypatch):
    """导入前基线必须与真实 Web 导出键集 / 宽度一致（无合成 session_id）：
    基线高估 ~18 字节会把临近上限的账号误判成「已超限」、size 轴整体
    豁免，导入把真实导出推过 50MB 后永久 413。"""
    from utils import user_import as module

    existing = {
        "chat_history": [
            {"role": "user", "content": "m" * 200, "session_id": "s1"}
        ],
        "trip_history": [],
        "preferences": {"home_location": "北京"},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }
    baseline = module._export_shape_baseline(
        existing,
        [],
        user_id="u1",
        include_knowledge=False,
        include_session_id=False,
    )
    assert "session_id" not in baseline, baseline.keys()
    # 与真实 Web 导出（version + user_id + exported_at + snapshot，无
    # session_id）同形状同字节
    web_export = {
        "version": 1,
        "user_id": "u1",
        "exported_at": baseline["exported_at"],
        **existing,
    }
    assert module._backup_payload_size(baseline) == module._backup_payload_size(
        web_export
    )

    class _Store:
        user_id = "u1"
        snapshot_based = True

        def export_snapshot(self):
            return dict(existing)

    # 真实 Web 导出距上限只有 5 字节：导入一条新偏好必须被拒；旧实现
    # 的基线多出合成 session_id（+16B）→ 基线「已超限」→ 整轴豁免
    monkeypatch.setattr(
        module, "MAX_BACKUP_BYTES", module._backup_payload_size(web_export) + 5
    )
    monkeypatch.setattr(module, "_existing_knowledge_rows", lambda: [])
    incoming = {"preferences": {"hotel_brands": ["汉庭"]}}
    problem = module.merged_backup_limit_problem(_Store(), incoming)
    assert problem and "MB" in problem, problem
    print("✓ 基线形状与真实 Web 导出一致（临近上限不误判超限）")


def test_merged_estimate_counts_export_wrapper_version(monkeypatch):
    """重建的导出形状必须计入真实备份恒有的顶层 version（16 字节）。

    漏掉它时 (50 MiB, 50 MiB+16] 的恢复会穿过体积闸门，随后 CLI
    user-export 按真实字节永久 413——正是该闸门要避免的导出/导入非对称。
    """
    from utils import user_import as module

    existing = {
        "chat_history": [
            {"role": "user", "content": "m" * 200, "session_id": "s1"}
        ],
        "trip_history": [],
        "preferences": {"home_location": "北京"},
        "session_titles": {},
        "pinned_sessions": [],
        "archived_sessions": [],
        "statistics": {},
    }

    class _Store:
        user_id = "u1"
        snapshot_based = True

        def export_snapshot(self):
            return dict(existing)

    payloads: list[dict] = []
    real_backup_limit_problem = module.backup_limit_problem

    def spy(backup, **kwargs):
        payloads.append(backup)
        return real_backup_limit_problem(backup, **kwargs)

    monkeypatch.setattr(module, "backup_limit_problem", spy)
    monkeypatch.setattr(module, "_existing_knowledge_rows", lambda: [])
    module.merged_backup_limit_problem(_Store(), {})
    # 调用序：完整基线 / 主（with_knowledge）payload / 默认导出基线 /
    # 默认导出 payload——每一份重建形状都必须带真实 wrapper 的 version
    assert payloads, "merged 复核应实际计算体积"
    assert all(payload.get("version") == 1 for payload in payloads), payloads
    # 默认导出 payload（无 knowledge 键）即 CLI 默认导出形状：把上限压到
    # 少 1 字节时必须判定超限；旧实现少算 16 字节会放行（fail-open）
    default_payload_size = module._backup_payload_size(payloads[-1])
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", default_payload_size - 1)
    problem = module.merged_backup_limit_problem(_Store(), {})
    assert problem and "MB" in problem, problem

    # CLI 导入的独立预检（sections_limit_problem）同样按含 version 的形状
    captured: list[dict] = []

    def capture(backup, **kwargs):
        captured.append(backup)
        return real_backup_limit_problem(backup, **kwargs)

    monkeypatch.setattr(module, "backup_limit_problem", capture)
    module.sections_limit_problem({}, conservative=True, crlf=False, user_id="u1")
    assert captured and all(payload.get("version") == 1 for payload in captured)
    print("✓ 导入体积复核计入导出 wrapper 的 version 字段")


def test_recovery_incomplete_reported_with_knowledge_error(monkeypatch):
    """知识片段恢复失败不能吞掉「用户数据未恢复」：隔离账号 + 备份只有
    保留字会话消息 + 一条知识片段，导入结果同时带 knowledge_error 与
    recovery_incomplete，CLI 文案不得声称「用户数据已恢复」。"""
    import utils.knowledge_admin as kb
    from pathlib import Path as pathlib_path

    def boom(documents, *args, **kwargs):
        raise RuntimeError("kb down")

    monkeypatch.setattr(kb, "import_documents", boom)
    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_combo_")
    leftover = (
        pathlib_path(storage_dir)
        / "u-combo.json.corrupt-20260101000000000000-9"
    )
    leftover.write_text("{}", encoding="utf-8")
    store = LongTermMemory("u-combo", storage_dir, allow_quarantined=True)
    assert store.get_recovered_corrupt_backup()
    path = _write_json(
        {
            "chat_history": [
                {"role": "user", "content": "x", "session_id": "export"}
            ],
            "knowledge": [{"content": "知识片段"}],
        }
    )
    code, out = _run_import(monkeypatch, "u-combo", path, store, as_json=True)
    payload = json.loads(out)
    assert code == 1, (code, out)
    assert payload.get("recovery_incomplete") is True, payload
    assert payload.get("knowledge_error"), payload
    # 预览与真实执行同结论：--dry-run 同样报告恢复未完成
    code, out = _run_import(
        monkeypatch, "u-combo", path, store, as_json=True, dry_run=True
    )
    payload = json.loads(out)
    assert code == 1, (code, out)
    assert payload.get("recovery_incomplete") is True, payload
    code, out = _run_import(monkeypatch, "u-combo", path, store)
    assert code == 1, (code, out)
    assert "⚠ 用户数据未恢复" in out, out
    assert "用户数据已恢复" not in out, out
    print("✓ 知识失败与空恢复同时报告")


def test_user_import_warns_when_quarantined_and_no_user_data(monkeypatch):
    """隔离账号 + 备份无可写回用户数据：CLI ok=false、退出码 1 并明确
    提示账号仍处隔离态（不能报告为恢复成功）。"""
    from pathlib import Path as pathlib_path

    from context.long_term_memory import LongTermMemory

    storage_dir = tempfile.mkdtemp(prefix="chailv_uimport_incomplete_")
    leftover = (
        pathlib_path(storage_dir)
        / "u-inc.json.corrupt-20260101000000000000-9"
    )
    leftover.write_text("{}", encoding="utf-8")
    store = LongTermMemory("u-inc", storage_dir, allow_quarantined=True)
    assert store.get_recovered_corrupt_backup()
    path = _write_json(
        {
            "chat_history": [
                {"role": "user", "content": "x", "session_id": "export"}
            ]
        }
    )
    code, out = _run_import(monkeypatch, "u-inc", path, store)
    assert code == 1, (code, out)
    assert "用户数据未恢复" in out, out
    code, out = _run_import(monkeypatch, "u-inc", path, store, as_json=True)
    payload = json.loads(out)
    assert code == 1 and payload["ok"] is False, payload
    assert payload.get("recovery_incomplete") is True, payload
    print("✓ 隔离账号空恢复 CLI 报告未完成")


def test_backup_size_accounts_for_lf_vs_crlf(monkeypatch):
    """Windows 上 Web 响应体是 LF：体积轴按通道选择行尾口径，
    否则接近 50 MB 的合法 Web 备份每行多算 1 字节被误判超限。"""
    from utils import user_import as module

    backup = {"preferences": {"home_location": "北京", "note": "x" * 200}}
    lf = module._backup_payload_size(backup, crlf=False)
    crlf = module._backup_payload_size(backup, crlf=True)
    assert crlf > lf, (lf, crlf)
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", (lf + crlf) // 2)
    assert module.backup_limit_problem(backup, crlf=False) is None
    assert module.backup_limit_problem(backup, crlf=True) is not None
    print("✓ 体积轴按 LF/CRLF 通道口径区分")


def test_merged_reuses_provided_snapshot(monkeypatch):
    """调用方传入导出快照后合并复核不得再次全量读取（两次读取既费时
    又可能读到不一致的快照）。"""
    from utils import user_import as module

    calls = {"n": 0}

    class _Store:
        snapshot_based = True

        def export_snapshot(self):
            calls["n"] += 1
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    snapshot = _Store().export_snapshot()
    calls["n"] = 0
    assert (
        module.merged_backup_limit_problem(
            _Store(), {"preferences": {"home_location": "北京"}},
            existing=snapshot,
        )
        is None
    )
    assert calls["n"] == 0, "传入快照后不得再次读取"
    module.merged_backup_limit_problem(
        _Store(), {"preferences": {"home_location": "北京"}}
    )
    assert calls["n"] == 1
    print("✓ 合并复核复用调用方快照")


def test_merged_fallback_counts_full_timestamp_width(monkeypatch):
    """快照读不到时该预检即最终判定：JSON 时间戳按落库后的真实宽度
    32 计（不再截成 26 低估，避免放行恢复后永久 413 的备份）。"""
    from utils import user_import as module

    captured = {}

    def fake_limit(payload, **kwargs):
        captured["payload"] = payload
        return None

    monkeypatch.setattr(module, "backup_limit_problem", fake_limit)

    class _Broken:
        snapshot_based = True

        def export_snapshot(self):
            raise RuntimeError("disk busy")

    module.merged_backup_limit_problem(
        _Broken(),
        {
            "messages": [
                {
                    "role": "user",
                    "content": "x",
                    "session_id": "s1",
                    "timestamp": "2026-05-01T10:00:00.123456+08:00",
                }
            ]
        },
    )
    rows = captured["payload"]["chat_history"]
    assert len(rows[0]["timestamp"]) == 32, rows[0]
    print("✓ 回退口径按真实时间戳宽度计")


def test_merged_payload_includes_snapshot_extra_fields(monkeypatch):
    """合并体积复核以现有快照为底：statistics 等额外字段同样计入
    （真实 /api/export 会带上它们，缺失会让预演偏乐观）。"""
    from utils import user_import as module

    class _Store:
        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "custom_pointer": "y" * 2000,
                "session_titles": {"s1": "t"},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {"total_queries": 1},
                "user_id": "u1",
                "exported_at": "2026-01-01T00:00:00",
            }

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 4000)
    problem = module.merged_backup_limit_problem(
        _Store(),
        {
            # 写入的偏好本身不超限：只有把现有快照的额外字段计入才超限
            "preferences": {"home_location": "p" * 2000},
            "trips": [],
            "messages": [],
        },
    )
    assert problem and "超过导入上限" in problem, problem
    print("✓ 合并复核计入现有快照的额外字段")


def test_merged_preview_keeps_existing_frequent_destinations(monkeypatch):
    """存量 statistics 与 trip_history 不一致时取并集（保守，不低估体积）。"""
    from utils import user_import as module

    class _Store:
        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {
                    "frequent_destinations": {"旧城市" * 600: 3},
                },
            }

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 6000)
    problem = module.merged_backup_limit_problem(
        _Store(),
        {
            "preferences": {"home_location": "p" * 1500},
            "trips": [],
            "messages": [],
        },
    )
    # 存量统计（旧城市×180 字 × 3 的键文本）保留 → 合并超限；
    # 丢掉存量 frequent_destinations 则合并体积在上限内
    assert problem and "超过导入上限" in problem, problem
    print("✓ 合并预演保留存量 frequent_destinations")


def test_merged_payload_recomputes_frequent_destinations(monkeypatch):
    """导入会为每个唯一目的地复制完整文本进 statistics：合并体积按导入后
    重算（沿用导入前快照会系统性低估、放行导出永久 413 的恢复）。"""
    from utils import user_import as module

    class _Store:
        def export_snapshot(self):
            return {
                "chat_history": [],
                "trip_history": [],
                "preferences": {},
                "session_titles": {},
                "pinned_sessions": [],
                "archived_sessions": [],
                "statistics": {},
            }

    big_dest = "目的地" * 80
    trips = [
        {
            "origin": "上海",
            "destination": f"{big_dest}{i}",
            "start_date": "2027-01-01",
        }
        for i in range(50)
    ]
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 50_000)
    problem = module.merged_backup_limit_problem(
        _Store(), {"preferences": {}, "trips": trips, "messages": []}
    )
    assert problem and "超过导入上限" in problem, problem
    print("✓ 合并体积按导入后重算 frequent_destinations")


def test_preview_counts_identityless_trips_as_created():
    """--dry-run 与真实导入同一去重口径：缺目的地 / 出发日期的行程行
    逐条新增（裸 trip_identity 会把它们折叠，预览与真跑结论相反）。"""
    from utils.user_import import preview_user_import

    class _Store:
        def get_trip_history(self, limit=None):
            return []

        def get_statistics(self):
            return {"total_messages": 0, "total_trips": 0}

        def get_chat_history(self, limit=None):
            return []

        def get_preference(self):
            return {}

    sections = {
        "preferences": {},
        "trips": [
            {"origin": "北京", "destination": "无日期"},
            {"origin": "北京", "destination": "无日期"},
        ],
        "messages": [],
    }
    preview = preview_user_import(_Store(), sections)
    assert preview["trips_created"] == 2, preview
    print("✓ 预览把无身份行程按逐条新增计数")


def test_import_accepts_device_like_session_ids():
    """会话 ID 不拼文件名：nul / con 不再被判非法并丢弃消息。"""
    payload = {
        "chat_history": [
            {"role": "user", "content": "hi", "session_id": "nul"}
        ]
    }
    sections, errors = parse_user_export(
        json.dumps(payload, ensure_ascii=False)
    )
    assert errors == [], errors
    assert sections["messages"][0]["session_id"] == "nul"
    store = _real_store("u-device-session")
    counts = import_user_data(store, sections)
    assert counts["messages_added"] == 1
    print("✓ 备份导入接受设备名会话 ID")

def test_import_knowledge_error_redacts_paths(monkeypatch):
    """知识片段恢复失败回流给用户的文本遮蔽本机路径 / 上游 URL。"""
    from utils import knowledge_admin as knowledge_module

    def boom(documents, dry_run=False, *, return_pieces=False):
        if dry_run:
            # 锁内复核的规划照常成功（失败的是真实写入）
            return {
                "imported": 0,
                "skipped": 0,
                "would_import": len(documents),
                "pieces": list(documents),
            }
        raise RuntimeError(
            "加载失败: C:\\Users\\alice\\.cache\\model 与 "
            "https://huggingface.co/BAAI/bge (Connection refused)"
        )

    monkeypatch.setattr(knowledge_module, "import_documents", boom)
    sections = {
        "preferences": {},
        "trips": [],
        "messages": [],
        "knowledge": [{"content": "片段", "metadata": {}}],
    }
    store = _real_store("u-kb-redact")
    counts = import_user_data(store, sections)
    error = counts["knowledge_error"]
    assert "alice" not in error, error
    assert "huggingface.co" not in error, error
    assert "<路径>" in error and "http(s)://***" in error, error
    assert "Connection refused" in error, "瞬时错误关键词要保留"
    print("✓ 知识片段恢复错误脱敏（路径 / URL）")

def test_knowledge_volume_plan_ignores_existing_library(monkeypatch):
    """导出体积预演按「导入空库」规划：不能对源库去重后只剩新增分片。"""
    from utils import knowledge_admin, user_import

    calls: dict = {}

    def fake_import(rows, dry_run=False, return_pieces=False, **kwargs):
        calls.update(kwargs)
        return {"pieces": [{"content": "片1", "metadata": {}}]}

    monkeypatch.setattr(knowledge_admin, "import_documents", fake_import)
    pieces = user_import.knowledge_rows_for_volume_check(
        [{"content": "原始行", "metadata": {}}]
    )
    assert calls.get("ignore_existing") is True
    assert pieces == [{"content": "片1", "metadata": {}}]
    print("✓ 导出体积预演按空库规划知识分片")


def test_knowledge_volume_plan_empty_pieces_kept_empty(monkeypatch):
    """规划结果为空时返回空列表，不能回退原始行替换真实分片形状。"""
    from utils import knowledge_admin, user_import

    monkeypatch.setattr(
        knowledge_admin,
        "import_documents",
        lambda rows, dry_run=False, return_pieces=False, **kwargs: {
            "pieces": []
        },
    )
    assert user_import.knowledge_rows_for_volume_check(
        [{"content": "x", "metadata": {}}]
    ) == []
    print("✓ 空分片计划保持为空")


def test_knowledge_volume_plan_error_is_fail_closed(monkeypatch):
    """规划失败返回 None，导出端按「无法确认可恢复」拒绝而不是放行。"""
    from utils import knowledge_admin, user_import

    def boom(*args, **kwargs):
        raise RuntimeError("kb down")

    monkeypatch.setattr(knowledge_admin, "import_documents", boom)
    assert (
        user_import.knowledge_rows_for_volume_check(
            [{"content": "x", "metadata": {}}]
        )
        is None
    )
    problem = user_import.export_backup_limit_problem(
        {
            "chat_history": [],
            "knowledge": [{"content": "x", "metadata": {}}],
        }
    )
    assert problem and "无法确认" in problem, problem
    print("✓ 知识规划失败按 fail-closed 拒绝导出")


def test_export_volume_check_checks_raw_backup_first(monkeypatch):
    """原始备份字节轴先于规划：规划为空也不能放过超限文件。"""
    from utils import user_import

    monkeypatch.setattr(user_import, "MAX_BACKUP_BYTES", 200)
    monkeypatch.setattr(
        user_import, "knowledge_rows_for_volume_check", lambda rows: []
    )
    backup = {
        "chat_history": [],
        "knowledge": [{"content": "长" * 500, "metadata": {}}],
    }
    problem = user_import.export_backup_limit_problem(backup)
    assert problem and "MB" in problem, problem
    print("✓ 导出体积自检先看原始备份字节")


def test_import_documents_ignore_existing_returns_all_pieces(monkeypatch):
    """真实 ignore_existing 分支：不扫描源库、返回全部分片，而不是只剩新增。"""
    from pathlib import Path

    from utils import knowledge_admin

    rows = [
        {"content": "住宿标准说明", "metadata": {"category": "住宿"}},
        {"content": "交通标准说明", "metadata": {"category": "交通"}},
    ]
    scans: list[int] = []
    monkeypatch.setattr(
        knowledge_admin,
        "knowledge_db_path",
        lambda: Path(project_root) / "pyproject.toml",
    )
    monkeypatch.setattr(
        knowledge_admin,
        "_existing_contents",
        lambda: scans.append(1) or [row["content"] for row in rows],
    )
    deduped = knowledge_admin.import_documents(
        rows, dry_run=True, return_pieces=True
    )
    assert deduped["pieces"] == [], "普通 dry-run 对源库判重后没有新增分片"
    assert scans, "普通 dry-run 应扫描现有库"
    scans.clear()
    planned = knowledge_admin.import_documents(
        rows, dry_run=True, return_pieces=True, ignore_existing=True
    )
    assert len(planned["pieces"]) == len(rows), planned
    assert scans == [], "ignore_existing 不能扫描现有库"
    print("✓ ignore_existing 真实分支返回全部分片且不扫库")


def test_export_shape_check_catches_unrestorable_backup(monkeypatch):
    """导出 200 / 导入 413 的非对称修复：落库形状超过上限也要拒绝。

    恢复端把缺 timestamp 的旧消息归一为带时区 32 字符并补键；只按原始
    文件形状自检会产出「在源账号可导出、到新账号无法恢复」的备份。
    """
    from utils import user_import

    messages = [
        {"role": "user", "content": "问题" + "x" * 40, "session_id": "s"}
        for _ in range(600)
    ]
    backup = {
        "user_id": "u1",
        "chat_history": messages,
        "trip_history": [],
        "preferences": {},
        "statistics": {},
    }
    raw = user_import._backup_payload_size(backup, crlf=False)
    shaped = user_import._backup_payload_size(
        {
            **backup,
            "chat_history": user_import._export_shape_messages(
                [dict(item) for item in messages]
            ),
        },
        crlf=False,
    )
    assert shaped > raw + 8192, f"前提：落库形状确实更大 {(raw, shaped)}"
    monkeypatch.setattr(user_import, "MAX_BACKUP_BYTES", raw + 8192)
    problem = user_import.export_backup_limit_problem(backup)
    assert problem and problem.startswith("恢复后"), problem
    # 上限放宽到落库形状之上：同一备份可正常导出（两端口径对称）
    monkeypatch.setattr(user_import, "MAX_BACKUP_BYTES", shaped + 1024)
    assert user_import.export_backup_limit_problem(backup) is None
    print("✓ 导出按落库形状复核，不再产出无法恢复的备份")


def test_parse_stats_counts_dropped_knowledge_rows():
    """解析阶段丢弃的残缺知识行计入 stats（恢复结果的 knowledge_skipped 口径）。"""
    from utils.user_import import parse_user_export_data

    stats: dict[str, int] = {}
    sections, errors = parse_user_export_data(
        {
            "preferences": {"home_location": "北京"},
            "knowledge": [
                {
                    "content": "缺片组",
                    "metadata": {"group": "g1", "part": "1", "parts": "2"},
                },
                {"content": "有效单条", "metadata": {}},
            ],
        },
        stats_out=stats,
    )
    assert len(sections["knowledge"]) == 1
    assert stats["knowledge_dropped"] == 1
    assert any("知识分片组" in err for err in errors)

    stats2: dict[str, int] = {}
    parse_user_export_data(
        {
            "preferences": {"home_location": "北京"},
            "knowledge": [{"content": "有效", "metadata": {}}],
        },
        stats_out=stats2,
    )
    assert stats2["knowledge_dropped"] == 0
    print("✓ 解析阶段丢弃的知识行有结构化计数")


def test_import_skips_oversized_preference_values():
    """恢复不写进面板保存不了的超大偏好值（与 PUT / CLI 同一序列化口径）。"""
    from utils.user_import import (
        PREFERENCE_VALUE_MAX_CHARS,
        parse_user_export_data,
    )

    sections, errors = parse_user_export_data(
        {
            "preferences": {
                # 字符串序列化后含两侧引号：留 2 字符余量才在限额内
                "ok": "x" * (PREFERENCE_VALUE_MAX_CHARS - 2),
                "too_big": "x" * PREFERENCE_VALUE_MAX_CHARS,
                "nested_big": {"k": "y" * PREFERENCE_VALUE_MAX_CHARS},
            },
            "chat_history": [],
        }
    )
    assert "ok" in sections["preferences"]
    assert "too_big" not in sections["preferences"]
    assert "nested_big" not in sections["preferences"]
    assert any("序列化后超过" in err for err in errors)
    print("✓ 超大偏好值在恢复时按条跳过")


def test_export_volume_warning_for_skipped_knowledge(monkeypatch):
    """导出体积通过但规划会跳过知识行时，回填恢复提示与计数。

    计数按行口径：planner 的 ``skipped_invalid`` 已含坏组内的各分片，
    ``skipped_groups`` 只是组数，不能再相加（否则跳过数会大于备份里的
    知识行总数）。
    """
    from utils import knowledge_admin, user_import

    monkeypatch.setattr(
        knowledge_admin,
        "import_documents",
        lambda rows, dry_run=False, return_pieces=False, **kwargs: {
            "pieces": [{"content": "可恢复", "metadata": {}}],
            # 坏组 parts=1 的分片已计入 skipped_invalid（真实 planner 口径）
            "skipped_invalid": 2,
            "skipped_groups": [{"group": "g", "reason": "缺片", "parts": 1}],
            "skipped_conflict": 1,
        },
    )
    warning: dict = {}
    problem = user_import.export_backup_limit_problem(
        {
            "chat_history": [],
            "knowledge": [{"content": "旧行", "metadata": {}}],
        },
        warning_out=warning,
    )
    assert problem is None
    assert warning["knowledge_skipped_count"] == 3, warning
    assert "3 条" in warning["knowledge_skipped"]
    print("✓ 导出提示恢复时会跳过的知识行（组数不重复计数）")


def test_parse_rejects_unmanageable_preference_keys():
    """纯空白 / "." / ".." 偏好键在恢复时拒绝：前者会被 JSON 后端加载
    迁移静默丢弃，后者在面板的路径式编辑 / 删除里被 URL 规范化成别的
    路径，与「无法寻址即拒绝」的既有口径一致。"""
    from utils.user_import import parse_user_export_data

    sections, errors = parse_user_export_data(
        {
            "preferences": {
                "   ": "v",
                ".": "x",
                "..": "y",
                " .": "z",
                ".. ": "w",
                " home": "北京",
                "home": "上海",
            }
        }
    )
    prefs = sections.get("preferences", {})
    assert "   " not in prefs and "." not in prefs and ".." not in prefs, prefs
    assert " ." not in prefs and ".. " not in prefs, "strip 后的 . / .. 同样拒绝"
    assert prefs.get(" home") == "北京" and prefs.get("home") == "上海"
    assert sum("键名非法" in error for error in errors) == 5, errors
    print("✓ 恢复拒绝纯空白与 . / .. 偏好键（可寻址性口径）")


def test_parse_preference_depth_matches_web_put():
    """偏好值嵌套深度与 Web PUT / CLI 同一上限（16 层）：导入接受更深
    的值会形成「面板未修改直接保存就 422」的僵尸偏好。"""
    from utils.user_import import parse_user_export_data

    def nested(levels: int, leaf: str):
        value: object = leaf
        for _ in range(levels):
            value = [value]
        return value

    sections, errors = parse_user_export_data(
        {"preferences": {"ok": nested(16, "x"), "deep": nested(17, "x")}}
    )
    prefs = sections.get("preferences", {})
    assert "ok" in prefs and "deep" not in prefs, prefs
    assert any("嵌套过深" in error for error in errors), errors
    print("✓ 偏好值嵌套深度与 Web PUT 同口径（16 层）")


def test_parse_clears_unparseable_overlong_trip_end():
    """ICS 身份载体上限 2000 字符：更长且无法解析的返程日期会在导出后
    身份漂移、回导时重复新增行程，恢复端收口为单日并报错。"""
    from utils.user_import import parse_user_export_data

    sections, errors = parse_user_export_data(
        {
            "trip_history": [
                {
                    "origin": "北京",
                    "destination": "上海",
                    "start_date": "2026-05-01",
                    "end_date": "x" * 2001,
                }
            ]
        }
    )
    trips = sections.get("trips") or []
    assert len(trips) == 1, (sections, errors)
    assert not trips[0].get("end_date"), trips[0]
    assert any("返程日期过长" in error for error in errors), errors
    print("✓ 超长且无法解析的返程日期按单日恢复并报错")


def test_parse_metadata_limit_is_lazy():
    """知识片段 metadata 的 200 条上限必须惰性迭代：此前先把整个
    metadata 字典物化成元组列表再切片，数百万键时纯放大内存。"""
    from utils.user_import import parse_user_export_data

    metadata = {f"k{index}": str(index) for index in range(5000)}
    sections, errors = parse_user_export_data(
        {"knowledge": [{"content": "hello", "metadata": metadata}]}
    )
    entries = sections.get("knowledge") or []
    assert len(entries) == 1, (sections, errors)
    cleaned = entries[0]["metadata"]
    assert len(cleaned) == 200, len(cleaned)
    assert "k0" in cleaned and "k199" in cleaned and "k200" not in cleaned
    print("✓ metadata 上限只取前 200 条（惰性迭代）")


def test_sections_limit_with_existing_skips_size_axis(monkeypatch):
    """传入存量快照时体积轴交给合并复核：预检不再做一次必被丢弃的
    sanitize 深拷贝 + indent=2 序列化（大备份的内存放大来源）。"""
    from utils import user_import as module

    calls = {"n": 0}

    def counting_size(*args, **kwargs):
        calls["n"] += 1
        return 1

    monkeypatch.setattr(module, "_backup_payload_size", counting_size)
    sections = {
        "messages": [
            {
                "session_id": "s1",
                "role": "user",
                "content": "hi",
                "timestamp": "2026-01-01T00:00:00",
            }
        ],
        "trips": [],
        "preferences": {},
        "titles": {},
        "pinned": [],
        "archived": [],
    }
    assert (
        module.sections_limit_problem(sections, existing={}, crlf=False) is None
    )
    assert calls["n"] == 0, "existing 非空时预检不得再计算体积"
    print("✓ 预检传存量快照时跳过体积轴（交给合并复核）")


def test_merged_limit_mirrors_export_conservative_shape(monkeypatch):
    """导入闸门必须镜像导出端的「恢复到新账号」保守形状：naive 时间戳
    恢复后归一为 32 字符（每条 +6 字节），只按原始形状放行会让账号在
    恢复成功后 /api/export 因保守估算永久 413。"""
    from context.long_term_memory import LongTermMemory
    from utils import user_import as module

    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 118100)
    monkeypatch.setattr(module, "_existing_knowledge_rows", lambda: [])
    store = LongTermMemory(
        "u-conservative", tempfile.mkdtemp(prefix="chailv_conservative_")
    )
    store.add_chat_messages(
        [
            {
                "role": "user",
                "content": "x" * 60,
                "session_id": "s1",
                # naive 26 字符：恢复后会被归一成带时区的 32 字符
                "timestamp": "2026-11-01T09:00:00.123456",
            }
            for _ in range(600)
        ]
    )
    existing = store.export_snapshot()
    sections = {
        "messages": [
            {
                "session_id": "s1",
                "role": "user",
                "content": "新增" * 30,
                "timestamp": "2026-11-02T10:00:00.123456+08:00",
            }
            for _ in range(5)
        ],
        "trips": [],
        "preferences": {},
        "titles": {},
        "pinned": [],
        "archived": [],
    }
    problem = module.merged_backup_limit_problem(
        store, sections, existing=existing, crlf=False
    )
    assert problem and "恢复后" in problem, problem
    print("✓ 合并闸门镜像导出端的保守形状复核")


def test_trip_import_default_purpose_keeps_concurrent_edit(monkeypatch):
    """导入的默认目的「出差」只能在存储写锁内的新增分支补：锁外按陈旧
    快照预填会把并发期间用户刚设置的 purpose 当成显式更新覆盖。"""
    from context.long_term_memory import LongTermMemory
    from utils.trip_import import import_trips_from_text

    store = LongTermMemory(
        "u-purpose-race", tempfile.mkdtemp(prefix="chailv_purpose_race_")
    )
    store.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "面试",
        }
    )
    real_get = store.get_trip_history
    calls = {"n": 0}

    def stale_get(limit=None):
        # 第一次（导入读取历史）返回陈旧快照：同身份行程「尚不存在」
        calls["n"] += 1
        if calls["n"] == 1:
            return []
        return real_get(limit=limit)

    monkeypatch.setattr(store, "get_trip_history", stale_get)
    import_trips_from_text(
        store,
        "origin,destination,start_date,end_date\n北京,上海,2026-12-01,2026-12-03\n",
    )
    rows = real_get(limit=None)
    assert len(rows) == 1, rows
    assert rows[0].get("purpose") == "面试", rows
    print("✓ 行程导入的默认目的不覆盖并发设置的真实目的")


def test_knowledge_only_limit_hint_mentions_skip_knowledge(monkeypatch):
    """仅知识轴超限时提示 --skip-knowledge，而不是让用户清理 / 拆分数据。"""
    from utils import user_import as ui

    calls = []

    def fake_merged(store, sections, **kwargs):
        calls.append("knowledge" in sections)
        if sections.get("knowledge"):
            return "知识片段 50141 条超过导入上限 50000"
        return None

    monkeypatch.setattr(ui, "merged_backup_limit_problem", fake_merged)
    store = object()
    hint = ui.knowledge_only_limit_hint(
        store, {"knowledge": [{"content": "x"}], "trips": []}
    )
    assert "--skip-knowledge" in hint and "kb-import" in hint
    assert calls == [False], "复核的是去掉知识段后的合并体积"
    assert ui.knowledge_only_limit_hint(store, {"trips": []}) == ""
    # 用户数据轴本身也超限时沿用原提示（--skip-knowledge 救不了）
    monkeypatch.setattr(
        ui,
        "merged_backup_limit_problem",
        lambda store, sections, **kwargs: "消息体积超过导入上限",
    )
    assert (
        ui.knowledge_only_limit_hint(
            store, {"knowledge": [{"content": "x"}]}
        )
        == ""
    )
    print("✓ 仅知识轴超限提示 --skip-knowledge")


def test_import_reports_partial_knowledge_commit(monkeypatch):
    """知识段批次中途失败：已提交条数如实计入 knowledge_imported。

    此前 PartialImportError 落进通用分支只写 knowledge_error，结构化计数
    报 0，与错误文本里的「已导入 137 条」自相矛盾（面板 / --json / 迁移
    脚本都会把部分恢复误判为一条都没写）。
    """
    from utils import knowledge_admin as admin_module
    from utils.errors import PartialImportError

    payload = {
        "preferences": {"home_location": "北京"},
        "knowledge": [{"content": "知识", "metadata": {}}],
    }
    sections, errors = parse_user_export(json.dumps(payload, ensure_ascii=False))
    assert errors == [], errors
    store = _real_store("u-kbpartial")
    try:

        def boom(documents, dry_run=False, *, return_pieces=False):
            if dry_run:
                return {
                    "imported": 0,
                    "skipped": 0,
                    "would_import": len(documents),
                    "pieces": list(documents),
                }
            raise PartialImportError(
                "第 2 批导入失败（已导入 137 条）：boom", 137, 0
            )

        monkeypatch.setattr(admin_module, "import_documents", boom)
        counts = import_user_data(store, sections)
        assert counts["knowledge_imported"] == 137, counts
        assert counts["knowledge_skipped"] == 0, counts
        assert "部分恢复" in counts["knowledge_error"], counts
        assert "137" in counts["knowledge_error"], counts
        # 用户数据不受知识段部分失败影响
        assert counts["preferences"] == 1, counts
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ 知识段部分提交如实上报已写入条数")


def test_parse_warnings_out_separates_fidelity_notes():
    """「已写入、仅作保真处理」的说明走 warnings_out，不再混进跳过列表。"""
    payload = {
        "trip_history": [
            {
                "destination": "北京",
                "start_date": "2026-05-10",
                "end_date": "2026-05-05",
            },
            {"destination": "", "start_date": "2026-05-10"},
        ],
        "session_titles": {"s1": "长" * 80},
        "chat_history": [{"role": "user", "content": "Q", "session_id": "s1"}],
    }
    text = json.dumps(payload, ensure_ascii=False)
    warnings: list[str] = []
    sections, errors = parse_user_export(text, warnings_out=warnings)
    assert any("按原样保留" in item for item in warnings), warnings
    assert any("已截断" in item for item in warnings), warnings
    # 真跳过（空目的地）仍在 errors，保真说明不再出现
    assert any("目的地为空" in item for item in errors), errors
    assert not any("按原样保留" in item for item in errors), errors
    assert len(sections["trips"]) == 1
    assert sections["titles"]["s1"] == "长" * 60
    # 不传 warnings_out 时行为与旧版一致（Web 恢复仍按处理说明展示）
    _, default_errors = parse_user_export(text)
    assert any("按原样保留" in item for item in default_errors)
    print("✓ 保真说明与真跳过分流")


def test_backup_structure_problem_counts_nodes_outside_strings(monkeypatch):
    """结构预算只数对象 / 数组起始符：字符串里的花括号不计、超限即拒绝。"""
    from utils import user_import as module

    assert (
        module.backup_structure_problem(
            '{"backup":{"chat_history":[{"content":"{}{}[][]"}]}}'
        )
        is None
    )
    # 单个长字符串里嵌大量括号：仍按 0 个节点
    assert module.backup_structure_problem('"' + "{}" * 100000 + '"') is None
    monkeypatch.setattr(module, "_MAX_BACKUP_JSON_NODES", 10)
    assert module.backup_structure_problem("[" * 10) is None
    problem = module.backup_structure_problem("[" * 11)
    assert problem and "结构过于复杂" in problem, problem
    print("✓ 结构预算跳过字符串、超限拒绝")


def test_truncated_session_messages_still_drop_trip_links(monkeypatch):
    """只被截断尾部消息的会话仍要清掉行程链接（集合有界不改变语义）。"""
    from utils import user_import as module

    payload = {
        "chat_history": [
            {"role": "user", "content": "A", "session_id": "s1"},
            {"role": "user", "content": "B", "session_id": "s2"},
        ],
        "trip_history": [
            {
                "destination": "北京",
                "start_date": "2026-05-01",
                "session_id": "s2",
            }
        ],
    }
    monkeypatch.setattr(module, "_MAX_MESSAGES", 1)
    sections, errors = parse_user_export(
        json.dumps(payload, ensure_ascii=False)
    )
    assert [m["session_id"] for m in sections["messages"]] == ["s1"]
    assert "session_id" not in sections["trips"][0]
    assert any("部分行程关联的会话" in item for item in errors), errors
    print("✓ 截断尾部会话的行程链接仍被清除")


def test_cli_import_reads_utf16_backup(monkeypatch):
    """CLI 与 /api/import 同编码口径：UTF-16 BOM 备份可恢复，GBK 仍拒绝。"""
    payload = {"preferences": {"home_location": "北京"}}
    folder = tempfile.mkdtemp(prefix="chailv_uimport_utf16_")
    utf16_path = os.path.join(folder, "backup.json")
    with io.open(utf16_path, "w", encoding="utf-16") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False))
    code, out = _run_import(
        monkeypatch, "u-utf16", utf16_path, _real_store("u-utf16")
    )
    assert code == 0, out
    assert "已恢复" in out, out

    store = _real_store("u-gbk")
    try:
        gbk_path = os.path.join(folder, "gbk.json")
        with io.open(gbk_path, "w", encoding="gbk") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False))
        code, out = _run_import(monkeypatch, "u-gbk", gbk_path, store)
        assert code == 1, out
        assert "UTF-8" in out, out
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ CLI 备份读取按 BOM 识别 UTF-16，GBK 仍明确拒绝")


def test_cli_import_labels_fidelity_notes_as_explanations(monkeypatch):
    """CLI 摘要区分「说明：」（已写入）与「跳过：」（未写入）。"""
    payload = {
        "trip_history": [
            {
                "destination": "北京",
                "start_date": "2026-05-10",
                "end_date": "2026-05-05",
            }
        ],
        "session_titles": {"s1": "长" * 80},
        "chat_history": [{"role": "user", "content": "Q", "session_id": "s1"}],
    }
    path = _write_json(payload)
    store = _real_store("u-notes")
    try:
        code, out = _run_import(monkeypatch, "u-notes", path, store)
        assert code == 0, out
        assert "行程新增 1 条" in out, out
        assert "说明：" in out and "按原样保留" in out, out
        assert "跳过：第 1 条行程" not in out, out
        code, out = _run_import(
            monkeypatch, "u-notes", path, store, as_json=True, dry_run=True
        )
        assert code == 0, out
        payload_json = json.loads(out)
        assert any("按原样保留" in item for item in payload_json["warnings"])
        assert not any(
            "按原样保留" in item for item in payload_json["skipped"]
        ), payload_json
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ CLI 区分「说明」与「跳过」")


def test_parse_user_export_applies_structure_budget(monkeypatch):
    """CLI 解析路径与 /api/import 同一结构预算：对象炸弹在解析前拒绝。"""
    from utils import user_import as module

    monkeypatch.setattr(module, "_MAX_BACKUP_JSON_NODES", 10)
    text = '{"chat_history":[' + ",".join(["{}"] * 10) + "]}"
    sections, errors = module.parse_user_export(text)
    assert sections == {}
    assert any("结构过于复杂" in item for item in errors), errors
    # 小备份不受结构预算影响
    sections, errors = module.parse_user_export('{"preferences":{"a":"b"}}')
    assert errors == [] and sections["preferences"] == {"a": "b"}
    print("✓ CLI 解析路径与 /api/import 结构预算同口径")


def test_cli_utf16_backup_size_budget_is_encoding_aware(monkeypatch):
    """原始字节预检按编码折算：UTF-16 备份不因双倍体积被误拒。"""
    from utils import user_import as module

    payload = {"preferences": {"home_location": "北京"}}
    folder = tempfile.mkdtemp(prefix="chailv_uimport_budget_")
    utf8_text = json.dumps(payload, ensure_ascii=False)
    utf16_path = os.path.join(folder, "backup-utf16.json")
    with io.open(utf16_path, "w", encoding="utf-16") as fh:
        fh.write(utf8_text)
    file_size = os.path.getsize(utf16_path)
    utf8_size = len(utf8_text.encode("utf-8"))
    assert file_size > utf8_size, "UTF-16 文件应比 UTF-8 内容大"
    # 预算取两者之间：旧实现按原始字节会以「超过 50 MB」拒绝该文件
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", file_size - 1)
    store = _real_store("u-budget")
    try:
        code, out = _run_import(
            monkeypatch, "u-budget", utf16_path, store
        )
        assert code == 0, out
        assert "已恢复" in out, out
    finally:
        store._close() if hasattr(store, "_close") else None

    # 真正超过编码折算预算的 UTF-16 文件仍要在解析前被拒
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", 10)
    store = _real_store("u-budget-big")
    try:
        code, out = _run_import(
            monkeypatch, "u-budget-big", utf16_path, store
        )
        assert code == 1, out
        assert "超过" in out, out
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ CLI 备份体积预检按 UTF-16 / UTF-32 编码折算")


def test_cli_utf8_escaped_backup_not_rejected_by_raw_budget(monkeypatch):
    """ensure_ascii 转义的 UTF-8 备份按逻辑体积判定，不因原始字节误拒。"""
    from utils import user_import as module

    payload = {"preferences": {"home_location": "北" * 2000}}
    folder = tempfile.mkdtemp(prefix="chailv_uimport_escaped_")
    escaped_path = os.path.join(folder, "backup-escaped.json")
    escaped_text = json.dumps(payload, ensure_ascii=True)
    with io.open(escaped_path, "w", encoding="utf-8") as fh:
        fh.write(escaped_text)
    raw_size = os.path.getsize(escaped_path)
    logical_size = len(
        json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    )
    assert raw_size > logical_size + 1000, (raw_size, logical_size)
    # 原始预算放行、逻辑上限仍按导出形状（+ 余量）判定：旧实现拿原始
    # 字节对比逻辑上限，会把该备份误判为超过 50 MB
    monkeypatch.setattr(module, "MAX_BACKUP_RAW_BYTES", raw_size + 1)
    monkeypatch.setattr(module, "MAX_BACKUP_BYTES", logical_size + 1000)
    store = _real_store("u-escaped")
    try:
        code, out = _run_import(monkeypatch, "u-escaped", escaped_path, store)
        assert code == 0, out
        assert "已恢复" in out, out
    finally:
        store._close() if hasattr(store, "_close") else None
    print("✓ ensure_ascii 备份按逻辑体积判定，不被原始字节误拒")


def test_import_exclusion_pg_lock_timeout_reports_busy():
    """PG 导入互斥等锁超时（55P03）与 JSON 文件锁同义：报「另一个导入正在进行」。"""
    from utils import user_import
    from utils.errors import MemoryPersistenceError

    class _Busy:
        def __enter__(self):
            cause = type("_PgBusy", (Exception,), {"sqlstate": "55P03"})()
            raise MemoryPersistenceError(
                "PostgreSQL 操作失败：canceling statement due to lock timeout"
            ) from cause

        def __exit__(self, *args):
            return False

    class _Store:
        user_id = "u1"

        def _advisory_lock(self, name):
            return _Busy()

    try:
        with user_import._import_exclusion(_Store()):
            pass
    except MemoryPersistenceError as exc:
        assert str(exc).startswith("另一个导入正在进行"), str(exc)
    else:
        raise AssertionError("等锁超时必须报导入占用")

    class _Down:
        def __enter__(self):
            raise MemoryPersistenceError("PostgreSQL 操作失败：connection refused")

        def __exit__(self, *args):
            return False

    class _DownStore:
        user_id = "u1"

        def _advisory_lock(self, name):
            return _Down()

    try:
        with user_import._import_exclusion(_DownStore()):
            pass
    except MemoryPersistenceError as exc:
        assert "另一个导入" not in str(exc), "存储故障不能被误标成导入占用"
    else:
        raise AssertionError("存储故障必须上抛")
    print("✓ PG 导入互斥只有等锁超时才报导入占用")


def test_parse_rejects_padded_session_ids_instead_of_renaming():
    """首尾空白的旧会话 ID 按非法跳过，不能静默改名成另一会话。"""
    payload = {
        "chat_history": [
            {"role": "user", "content": "旧问", "session_id": " s3 "},
            {"role": "user", "content": "正常", "session_id": "s3"},
        ]
    }
    sections, errors = parse_user_export(
        json.dumps(payload, ensure_ascii=False)
    )
    assert [m["content"] for m in sections["messages"]] == ["正常"]
    assert {m["session_id"] for m in sections["messages"]} == {"s3"}
    assert any("会话 ID 非法" in e for e in errors), errors
    print("✓ 首尾空白会话 ID 报非法，不再 strip 改名")


def test_export_check_warns_unrecoverable_legacy_rows():
    """导出成功但恢复必被跳过的旧行要显式告警，不能静默写出丢数据的备份。"""
    from utils import user_import as module

    backup = {
        "user_id": "u1",
        "exported_at": "2026-12-02T10:00:00",
        "preferences": {
            "airlines": 9007199254740993,
            "hotel_brands": ["汉庭"],
        },
        "trip_history": [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": None,
                "end_date": None,
            },
            {
                "origin": "北京",
                "destination": "杭州",
                "start_date": "2026-12-05",
                "end_date": "2026-12-07",
            },
        ],
        "chat_history": [],
    }
    warnings: dict[str, object] = {}
    assert module.export_backup_limit_problem(backup, warning_out=warnings) is None
    assert warnings.get("trips_skipped_count") == 1
    assert "1 条行程" in str(warnings.get("trips_skipped") or "")
    assert warnings.get("preferences_skipped_count") == 1
    assert "1 个偏好值" in str(warnings.get("preferences_skipped") or "")
    print("✓ 导出自检提示恢复时必被跳过的旧行")


def test_parse_user_export_warns_unknown_top_level_sections():
    """跨版本备份的未知顶层段要提示而不是静默忽略。"""
    from utils import user_import as module

    warnings: list[str] = []
    data = {
        "version": 2,
        "preferences": {"hotel_brands": ["汉庭"]},
        "reminders": [{"id": 1, "text": "吃药"}],
    }
    module.parse_user_export_data(data, warnings_out=warnings)
    assert any("reminders" in warning for warning in warnings), warnings
    assert any("不识别的段" in warning for warning in warnings), warnings

    clean_warnings: list[str] = []
    module.parse_user_export_data(
        {
            "version": 1,
            "user_id": "u1",
            "exported_at": "2026-12-02T10:00:00",
            "preferences": {"hotel_brands": ["汉庭"]},
            "statistics": {},
        },
        warnings_out=clean_warnings,
    )
    assert clean_warnings == [], clean_warnings
    print("✓ 恢复端对未知顶层段给出跨版本提示")

def test_normalize_trip_date_uses_ascii_year():
    """非 ASCII Nd 年份归一为规范 ISO，与 normalize_identity_date 同口径。"""
    from utils.user_import import _normalize_trip_date

    for text in (
        "٢٠٢٦-٣-١٢",  # 阿拉伯-印度数字 U+0660
        "۲۰۲۶-۳-۱۲",  # 扩展阿拉伯-印度数字 U+06F0
        "२०२६-३-१२",  # 天城文数字 U+0966
        "２０２６-０３-１２",  # 全角数字
    ):
        assert _normalize_trip_date(text) == "2026-03-12", text
    assert _normalize_trip_date("2026-3-12") == "2026-03-12"
    assert _normalize_trip_date("2026-13-40") == "2026-13-40"
    assert _normalize_trip_date("待定") == "待定"
    print("✓ 行程日期年份按 ASCII 归一")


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
        print(
            f"\n执行完成（{ran} 个通过；{skipped} 个按条件跳过 / "
            "需 pytest 专用夹具）"
        )
    else:
        print(f"\n全部通过（{ran}/{total} 个用例）")
