"""
`python cli.py preferences` 测试（无需 API Key、不访问网络）

运行：python tests/test_cli_preferences.py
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
from context import storage


class _FakeStore:
    def __init__(self, preferences):
        self.preferences = dict(preferences)
        self.fail = False
        self.closed = False

    def get_preference(self):
        if self.fail:
            raise RuntimeError("db down")
        return dict(self.preferences)

    def close(self):
        self.closed = True


def _run_list(monkeypatch, store):
    monkeypatch.setattr(storage, "create_long_term_memory", lambda *args, **kwargs: store)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preferences_list_standalone("u-prefs")
    return code, out.getvalue()


def test_preferences_list_json(monkeypatch):
    """--json 输出原始偏好值（列表 / 布尔 / 0 保持原类型）。"""
    store = _FakeStore(
        {
            "home_location": "北京",
            "hotel_brands": ["汉庭", "如家"],
            "eco_mode": True,
            "budget_level": 0,
        }
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preferences_list_standalone("u-prefs", as_json=True)
    assert code == 0
    data = json.loads(out.getvalue())
    assert data["user_id"] == "u-prefs" and data["count"] == 4
    assert data["preferences"]["hotel_brands"] == ["汉庭", "如家"]
    assert data["preferences"]["eco_mode"] is True
    assert data["preferences"]["budget_level"] == 0
    print("✓ preferences --json 保留原始类型")


def test_preferences_json_filters_blank_list_items(monkeypatch):
    """--json 与文本同口径：列表里的 null / 空白项逐项剔除。"""
    store = _FakeStore(
        {"hotel_brands": ["汉庭", None, "  "], "home_location": "北京"}
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preferences_list_standalone("u-prefs", as_json=True)
    assert code == 0
    data = json.loads(out.getvalue())
    assert data["preferences"]["hotel_brands"] == ["汉庭"]
    assert data["count"] == 2
    print("✓ preferences --json 剔除列表空项")


def test_preferences_dispatch_json_and_bad_args(monkeypatch):
    store = _FakeStore({"home_location": "北京"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    monkeypatch.setattr(sys, "argv", ["cli.py", "preferences", "u1", "--json"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0 and '"home_location"' in buf.getvalue()

    monkeypatch.setattr(
        sys, "argv", ["cli.py", "preferences", "u1", "--json", "x"]
    )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2 and "用法" in buf.getvalue()
    print("✓ dispatch 层 preferences --json / 多余参数拒绝")


def test_preferences_list_output(monkeypatch):
    store = _FakeStore(
        {
            "home_location": "北京",
            "hotel_brands": ["汉庭", "如家"],
            "seat_preference": "靠窗",
            "eco_mode": True,
            "budget_level": 0,
        }
    )
    code, out = _run_list(monkeypatch, store)
    assert code == 0 and store.closed
    assert "共 5 条偏好" not in out and "5 条偏好" in out
    assert "常驻地：北京" in out
    assert "酒店偏好：汉庭、如家" in out
    assert "座位偏好：靠窗" in out
    assert "环保模式：是" in out or "eco_mode：是" in out
    assert "预算等级：0" in out or "budget_level：0" in out
    print("✓ preferences 列表（中文标签 / 列表拼接 / 布尔）")


def test_preferences_hides_blank_and_null_items(monkeypatch):
    """文本与 --json 口径同面板：null / 空白串 / 全空列表不列出，列表内空项剔除。"""
    store = _FakeStore(
        {
            "hotel_brands": ["东航", None, "  ", {}, []],
            "home_location": "   ",
            "airlines": [""],
            "budget_level": 0,
        }
    )
    code, out = _run_list(monkeypatch, store)
    assert code == 0
    assert "2 条偏好" in out, out
    assert "东航" in out and "None" not in out
    assert "{}" not in out and "[]" not in out, "空容器条目不能显示"
    assert "home_location" not in out and "airlines" not in out
    assert "0" in out, "0 是合法偏好值"

    monkeypatch.setattr(storage, "create_long_term_memory", lambda *a, **k: store)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_preferences_list_standalone("u-prefs", as_json=True)
    payload = json.loads(buf.getvalue())
    assert payload["count"] == 2
    assert set(payload["preferences"]) == {"hotel_brands", "budget_level"}
    assert payload["preferences"]["hotel_brands"] == ["东航"]
    assert payload["preferences"]["budget_level"] == 0
    print("✓ preferences 隐藏空白 / null 项（文本与 JSON 同口径）")


def test_preferences_list_empty(monkeypatch):
    code, out = _run_list(monkeypatch, _FakeStore({}))
    assert code == 0 and "还没有偏好记录" in out
    print("✓ preferences 空列表")


def test_preferences_list_read_failure(monkeypatch):
    store = _FakeStore({})
    store.fail = True
    code, out = _run_list(monkeypatch, store)
    assert code == 1 and "读取偏好失败" in out and store.closed
    print("✓ preferences 读取失败返回 1")


def test_preferences_list_open_failure(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("connect refused")

    monkeypatch.setattr(storage, "create_long_term_memory", boom)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preferences_list_standalone("u-prefs")
    assert code == 1 and "打开长期记忆失败" in out.getvalue()
    print("✓ preferences 打开存储失败返回 1")


def test_preferences_rejects_bad_user_id(monkeypatch):
    for user_id in ("bad id", "-u1", "a" * 65):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.run_preferences_list_standalone(user_id)
        assert code == 1 and "用户 ID" in out.getvalue()
    print("✓ preferences 非法用户 ID")


def test_preferences_dispatch_json_flexible(monkeypatch):
    """--json 位置灵活、大小写不敏感、可重复（与 stats/sessions 一致）。"""
    store = _FakeStore({"home_location": "北京"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    for argv in (
        ["cli.py", "preferences", "--json", "u1"],
        ["cli.py", "preferences", "u1", "--json", "--json"],
        ["cli.py", "preferences", "u1", "--JSON"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 0, argv
        assert '"home_location"' in buf.getvalue(), argv
    print("✓ dispatch 层 preferences --json 位置 / 大小写 / 重复")


def test_preferences_dispatch_strict(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli,
        "run_preferences_list_standalone",
        lambda user, **kwargs: calls.append(user) or 0,
    )
    monkeypatch.setattr(sys, "argv", ["cli.py", "preferences", "u1"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls == ["u1"]

    for argv in (
        ["cli.py", "preferences"],
        ["cli.py", "preferences", "-u1"],
        ["cli.py", "preferences", "bad id"],
        ["cli.py", "preferences", "u1", "extra"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2, argv
        assert "用法：python cli.py preferences <user_id>" in out.getvalue()
    print("✓ preferences 严格参数解析")


class _WriteStore(_FakeStore):
    """支持 save_preference / delete_preference 的假存储。"""

    def __init__(self, preferences=(), save_error=None, delete_error=None, read_error=None):
        super().__init__(preferences)
        self.save_error = save_error
        self.delete_error = delete_error
        self.read_error = read_error
        self.saved = []
        self.deleted = []

    def save_preference(self, pref_type, value):
        if self.save_error:
            raise RuntimeError("disk full")
        self.preferences[pref_type] = value
        self.saved.append((pref_type, value))

    def get_preference(self, pref_type=None):
        if self.fail:
            raise RuntimeError("db down")
        # 上限预检是不带参数的读（pref_type=None）；写后读回带参数。
        # read_error 只让写后读回失败，模拟「UPSERT 已提交、随后 SELECT 失败」
        if self.read_error and pref_type is not None:
            raise RuntimeError("PostgreSQL 操作失败：connection lost")
        if pref_type is None:
            return dict(self.preferences)
        return self.preferences.get(pref_type)

    def delete_preference(self, pref_type):
        if self.delete_error:
            raise RuntimeError("disk error")
        existed = pref_type in self.preferences
        self.preferences.pop(pref_type, None)
        if existed:
            self.deleted.append(pref_type)
        return existed


def test_pref_set_text_and_json(monkeypatch):
    store = _WriteStore({"home_location": "北京"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "home_location", "上海")
    assert code == 0
    assert "已设置偏好 常驻地：上海" in out.getvalue()
    assert store.saved == [("home_location", "上海")] and store.closed

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "hotel_brands", "汉庭", as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 0
    assert data["type"] == "hotel_brands" and data["value"] == "汉庭"
    print("✓ pref-set 文本 / JSON")


def test_pref_delete_text_and_json(monkeypatch):
    store = _WriteStore({"home_location": "北京"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone("u1", "home_location")
    assert code == 0
    assert "已删除偏好 常驻地" in out.getvalue()
    assert store.deleted == ["home_location"]

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone("u1", "home_location")
    assert code == 1 and "未设置或已删除" in out.getvalue()

    store2 = _WriteStore({"home_location": "北京"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store2
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone(
            "u1", "home_location", as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 0 and data["deleted"] is True
    print("✓ pref-delete 文本 / JSON / 未设置")


def test_pref_delete_echo_strips_display_format_controls(monkeypatch):
    """删除回显的偏好类型必须与 pref-set 同口径剥格式符（RLO / 零宽）。"""
    evil = "hotel‮brands"
    store = _WriteStore({evil: "汉庭"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone("u1", evil)
    text = out.getvalue()
    assert code == 0
    assert "‮" not in text, repr(text)
    assert "已删除偏好 hotelbrands" in text, text
    assert store.deleted == [evil]
    print("✓ pref-delete 回显剥离显示格式符")


def test_pref_delete_allows_legacy_container(monkeypatch):
    """pref-delete 允许删除保留类型 preferences（清历史脏数据）；pref-set 仍拒绝。"""
    store = _WriteStore({"preferences": {"nested": "旧格式"}})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone("u1", "preferences")
    assert code == 0, out.getvalue()
    assert store.deleted == ["preferences"]
    assert "保留的偏好类型" not in out.getvalue()

    # 写入路径仍拒绝：该类型会在下次加载时被展开 / 丢弃
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "preferences", "北京")
    assert code == 1 and "保留的偏好类型" in out.getvalue()
    print("✓ pref-delete 可清保留类型 preferences，pref-set 仍拒绝")


def test_pref_write_validation_and_failures(monkeypatch):
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    cases = [
        (
            cli.run_preference_set_standalone,
            ("bad id", "home_location", "上海"),
            "用户 ID",
        ),
        (
            cli.run_preference_set_standalone,
            ("u1", "bad/type", "上海"),
            "偏好类型",
        ),
        (
            cli.run_preference_set_standalone,
            ("u1", "home_location", "  "),
            "不能为空",
        ),
        (
            cli.run_preference_delete_standalone,
            ("bad id", "home_location"),
            "用户 ID",
        ),
        (
            cli.run_preference_delete_standalone,
            ("u1", "bad/type"),
            "偏好类型",
        ),
    ]
    for func, args, needle in cases:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = func(*args)
        assert code == 1 and needle in out.getvalue(), args
    assert store.saved == [] and store.deleted == []

    save_fail = _WriteStore({}, save_error=True)
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: save_fail
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "home_location", "上海", as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 1 and "保存偏好失败" in data["error"]

    delete_fail = _WriteStore({"home_location": "北京"}, delete_error=True)
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: delete_fail
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone("u1", "home_location")
    assert code == 1 and "删除偏好失败" in out.getvalue()

    def boom(*args, **kwargs):
        raise RuntimeError("open down")

    monkeypatch.setattr(storage, "create_long_term_memory", boom)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "home_location", "上海")
    assert code == 1 and "打开长期记忆失败" in out.getvalue()
    print("✓ pref-set / pref-delete 校验与失败路径")


def test_pref_write_dispatch(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli,
        "run_preference_set_standalone",
        lambda user_id, pref_type, value, as_json=False, json_value=False: (
            calls.append(
                ("set", user_id, pref_type, value, as_json, json_value)
            )
            or 0
        ),
    )
    monkeypatch.setattr(
        cli,
        "run_preference_delete_standalone",
        lambda user_id, pref_type, as_json=False: (
            calls.append(("del", user_id, pref_type, as_json)) or 0
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["cli.py", "pref-set", "u1", "home_location", "上海", "--json"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("set", "u1", "home_location", "上海", True, False)

    monkeypatch.setattr(
        sys,
        "argv",
        ["cli.py", "pref-set", "u1", "hotel_brands", '["汉庭"]', "--json-value"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("set", "u1", "hotel_brands", '["汉庭"]', False, True)

    # 负数与以 '-' 开头的值：单 '-' 开头直接按值处理，'--' 之后一律按值
    monkeypatch.setattr(
        sys,
        "argv",
        ["cli.py", "pref-set", "u1", "budget", "-5", "--json-value", "--json"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("set", "u1", "budget", "-5", True, True)
    monkeypatch.setattr(
        sys,
        "argv",
        ["cli.py", "pref-set", "u1", "note", "--json-value", "--", "--x"],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("set", "u1", "note", "--x", False, True)

    monkeypatch.setattr(
        sys, "argv", ["cli.py", "pref-delete", "u1", "home_location"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("del", "u1", "home_location", False)

    for argv in (
        ["cli.py", "pref-set"],
        ["cli.py", "pref-set", "u1", "home_location"],
        ["cli.py", "pref-set", "u1", "home_location", "上海", "extra"],
        ["cli.py", "pref-delete"],
        ["cli.py", "pref-delete", "u1"],
        ["cli.py", "pref-delete", "u1", "home_location", "extra"],
        # dispatch 层非法用户 / 偏好 ID：用法错误（2），--json 也输出用法错误
        ["cli.py", "pref-set", "bad/id", "home_location", "上海"],
        ["cli.py", "pref-delete", "bad/id", "home_location"],
        ["cli.py", "pref-set", "u1", "bad/type", "上海"],
        ["cli.py", "pref-delete", "u1", "bad/type"],
        ["cli.py", "pref-set", "bad/id", "home_location", "上海", "--json"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2, argv
        assert "用法" in out.getvalue()
    print("✓ pref-set / pref-delete dispatch")


def test_pref_set_readback_failure_keeps_success(monkeypatch):
    """写入已提交、写后读回失败：按提交值展示并返回 0，不能报「保存失败」。"""
    store = _WriteStore({}, read_error=True)
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "home_location", "上海", as_json=True
        )
    assert code == 0, out.getvalue()
    data = json.loads(out.getvalue())
    assert data["value"] == "上海"
    assert store.preferences["home_location"] == "上海"
    print("✓ pref-set 写后读回失败按提交值展示")


def test_pref_set_clears_shadow_keys(monkeypatch):
    """写规范键时清理仅差首尾空白的影子行（历史备份导入保留键）。"""
    store = _WriteStore({" home_location": "北京", "home_location": "上海"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "home_location", "杭州")
    assert code == 0, out.getvalue()
    assert " home_location" not in store.preferences
    assert store.deleted == [" home_location"]
    assert store.preferences["home_location"] == "杭州"
    print("✓ pref-set 写规范键时清理影子偏好")


def test_pref_set_json_value_types(monkeypatch):
    """--json-value 写入带类型值（列表 / 数字 / 布尔），非法 JSON 拒绝。"""
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "hotel_brands", '["汉庭", "如家"]', json_value=True
        )
    assert code == 0 and store.saved[-1] == ("hotel_brands", ["汉庭", "如家"])
    assert "汉庭、如家" in out.getvalue()

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "budget_level", "3", json_value=True, as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 0 and data["value"] == 3
    assert isinstance(data["value"], int), "数字不能被存成字符串"

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "eco_mode", "false", json_value=True
        )
    assert code == 0 and store.saved[-1] == ("eco_mode", False)
    assert "否" in out.getvalue()

    saved_before = list(store.saved)
    for raw, needle in (("[x", "合法的 JSON"), ("null", "不能为空")):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.run_preference_set_standalone(
                "u1", "memo", raw, json_value=True
            )
        assert code == 1 and needle in out.getvalue(), (raw, out.getvalue())
    oversized = json.dumps("长" * 10001)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "memo", oversized, json_value=True
        )
    assert code == 1 and "10000" in out.getvalue()
    assert store.saved == saved_before, "非法值不应落库"
    print("✓ pref-set --json-value 类型值 / 校验")


def test_pref_set_rejects_oversized_value(monkeypatch):
    """与 Web PUT 同一序列化上限（10000 字符），文本与 JSON 模式同口径。"""
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "memo", "长" * 10001)
    assert code == 1
    assert "10000" in out.getvalue()
    assert store.saved == [], "超长偏好值不应落库"
    # 600 字（旧 500 上限）按 Web 口径可以保存
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "memo", "长" * 600)
    assert code == 0 and store.saved == [("memo", "长" * 600)]
    print("✓ pref-set 统一 10000 字符序列化上限（文本 / JSON 同口径）")


def test_pref_set_json_value_rejects_empty_shapes(monkeypatch):
    """--json-value 的空值（[] / \"\" / 空白串 / {}）不能静默清除偏好。"""
    store = _WriteStore({"hotel_brands": ["汉庭"]})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    for raw in ("[]", '""', '"   "', "{}"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.run_preference_set_standalone(
                "u1", "hotel_brands", raw, json_value=True, as_json=True
            )
        data = json.loads(out.getvalue())
        assert code == 1 and data["ok"] is False, (raw, data)
        assert "不能为空" in data["error"], (raw, data)
    assert store.saved == [], "空值不得落库"
    print("✓ --json-value 拒绝空值形状")


def test_pref_set_rejects_reserved_type_and_nul(monkeypatch):
    """保留类型 preferences 与 NUL 值拒绝（与 Web PUT 422 同口径）。"""
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "preferences", "x", as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 1 and "保留" in data["error"], data

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone(
            "u1", "preferences", as_json=True
        )
    data = json.loads(out.getvalue())
    # 删除路径已放行（历史脏数据只能经删除清理）：空库里如实报未设置
    assert code == 1 and "未设置或已删除" in data["error"], data
    assert "保留" not in data["error"], data

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "memo", json.dumps("a\x00b"), json_value=True, as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 1 and "NUL" in data["error"], data
    assert store.saved == [], store.saved
    print("✓ pref-set 拒绝保留类型与 NUL 值")


def test_pref_set_rejects_dot_types(monkeypatch):
    """「.」「..」类型面板路径无法寻址、加载端会丢弃：写入会假成功。"""
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    for bad_type in (".", "..", " . "):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.run_preference_set_standalone(
                "u1", bad_type, "上海", as_json=True
            )
        data = json.loads(out.getvalue())
        assert code == 1 and data["ok"] is False, (bad_type, data)
        assert "无法寻址" in data["error"], (bad_type, data)
    assert store.saved == [], store.saved

    # 含点号的正常类型不受影响（精确匹配才算点号键）
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "a.b", "x", as_json=True)
    assert code == 0, out.getvalue()
    # 删除路径保持放行（PG 历史脏行的唯一清理入口）
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone("u1", ".", as_json=True)
    data = json.loads(out.getvalue())
    assert code == 1 and "未设置或已删除" in data["error"], data
    print("✓ pref-set 拒绝 . / .. 类型，删除路径放行")


def test_pref_set_rejects_nul_in_dict_keys(monkeypatch):
    """--json-value 递归检查对象键：含 NUL 的键 Web PUT / 导入都会拒绝。"""
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    for raw in (
        '{"a\\u0000b": "x"}',
        '[{"a\\u0000b": "x"}]',
        '{"outer": {"a\\u0000b": 1}}',
    ):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.run_preference_set_standalone(
                "u1", "memo", raw, json_value=True, as_json=True
            )
        data = json.loads(out.getvalue())
        assert code == 1 and "NUL" in data["error"], (raw, data)
    assert store.saved == [], store.saved

    # 合法嵌套形状照常放行
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "room", '{"room": "window"}', json_value=True, as_json=True
        )
    assert code == 0 and store.saved, out.getvalue()
    print("✓ --json-value 拒绝嵌套对象键里的 NUL")


def test_pref_set_json_value_allows_blank_items_in_list(monkeypatch):
    """列表内部的 null / 空白项按忽略处理（与存储合并口径一致），不整体拒绝。"""
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1",
            "hotel_brands",
            '["汉庭", null, "  "]',
            json_value=True,
            as_json=True,
        )
    data = json.loads(out.getvalue())
    assert code == 0 and data["ok"] is True, data
    assert store.saved and store.saved[0][0] == "hotel_brands", store.saved
    print("✓ --json-value 允许列表内空项（按忽略）")


def test_pref_set_json_value_rejects_non_finite(monkeypatch):
    """1e999 溢出为 Infinity：直接拒绝（不能写非标准 JSON）。"""
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "budget", "1e999", json_value=True, as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 1 and data["ok"] is False, data
    assert "非有限数" in data["error"], data
    assert store.saved == []
    # 超过 2^53-1 的整数同理：面板 JSON.parse 会舍入成僵尸值
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "budget", "9007199254740993", json_value=True, as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 1 and data["ok"] is False, data
    assert "安全表示范围" in data["error"], data
    assert store.saved == []
    print("✓ --json-value 拒绝 Infinity（1e999）")


def test_pref_set_json_value_depth_guard(monkeypatch):
    """过深嵌套（>16 层）与触发 RecursionError 的输入都结构化报错。"""
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    deep_ok = "[" * 40 + "1" + "]" * 40
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "memo", deep_ok, json_value=True, as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 1 and "嵌套过深" in data["error"], data

    too_deep = "[" * 3000 + "]" * 3000
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "memo", too_deep, json_value=True, as_json=True
        )
    data = json.loads(out.getvalue())
    assert code == 1 and data["ok"] is False and "嵌套过深" in data["error"], data
    assert store.saved == []
    print("✓ --json-value 嵌套深度护栏（含 RecursionError）")


def test_pref_set_rejects_new_type_over_limit(monkeypatch):
    """偏好类型达到上限后拒绝新增类型；已有类型的更新不受影响。"""
    from utils import user_import as user_import_module

    store = _WriteStore({"home_location": "北京"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    monkeypatch.setattr(user_import_module, "_MAX_PREFERENCES", 1)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "hotel_brands", "汉庭")
    assert code == 1 and "上限" in out.getvalue(), out.getvalue()
    assert store.saved == [], "达到上限时不能写入新类型"

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "home_location", "上海")
    assert code == 0
    assert store.saved == [("home_location", "上海")]
    print("✓ pref-set 偏好类型超限时拒绝新增")

def test_pref_values_strip_controls_and_collapse_newlines(monkeypatch):
    """偏好值里的 OSC 序列 / 换行不能执行剪贴板写入或伪造列表行。"""
    store = _WriteStore(
        {"seat_pref": "靠窗\x1b]52;c;AAAA\x07\n  [置顶] fake  999 条"}
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preferences_list_standalone("u1")
    text = out.getvalue()
    assert code == 0, text
    assert "\x1b" not in text and "\x07" not in text, text
    assert "\n  [置顶] fake" not in text, text
    assert "靠窗" in text
    print("✓ 偏好值剥离控制序列并折叠换行")

def test_pref_type_allows_web_charset(monkeypatch):
    """与 Web 同一字符集：含空格 / 点号的类型可更新删除，斜杠与控制字符仍拒绝。"""
    store = _WriteStore({"hotel brand": "汉庭"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "hotel brand", "如家")
    assert code == 0 and store.saved == [("hotel brand", "如家")]

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone("u1", "hotel brand")
    assert code == 0 and store.deleted == ["hotel brand"]

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "bad/type", "x")
    assert code == 1 and "偏好类型" in out.getvalue()
    print("✓ 偏好类型字符集与 Web 对齐（空格 / 点号可用，斜杠拒绝）")

def test_pref_set_strips_type_and_rejects_blank(monkeypatch):
    """与 Web PUT 同口径：首尾空白 strip 后落库，纯空白类型拒绝。"""
    store = _WriteStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", " home_location ", "上海")
    assert code == 0
    assert store.saved == [("home_location", "上海")], (
        "带空格的类型会落成精确键消费方读不到的影子偏好"
    )

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "   ", "x")
    assert code == 1 and "偏好类型" in out.getvalue()
    assert store.saved == [("home_location", "上海")]
    print("✓ pref-set 类型 strip 后落库，纯空白拒绝")


def test_preferences_objects_render_as_json(monkeypatch):
    """对象项按 JSON 显示（与 Web 面板一致），不再是 Python repr。"""
    store = _FakeStore({"home_candidates": [{"city": "北京"}, "东航"]})
    code, out = _run_list(monkeypatch, store)
    assert code == 0
    assert '{"city": "北京"}、东航' in out, out
    assert "{'city'" not in out
    assert (
        cli.AligoCLI._format_result_value([{"a": 1}, "东航"])
        == '{"a": 1}、东航'
    )

    write_store = _WriteStore({"tags": []})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: write_store
    )
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_preference_set_standalone(
            "u1", "tags", '[{"city": "北京"}, null]', json_value=True
        )
    assert code == 0
    echo = buf.getvalue()
    assert '{"city": "北京"}' in echo and "None" not in echo, echo
    print("✓ 偏好对象项按 JSON 显示")


def test_pref_set_preserves_text_value_whitespace(monkeypatch):
    """文本模式按原样保存（与 Web PUT / --json-value 同口径），纯空白仍拒绝。"""
    store = _WriteStore({})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "home_location", "  上海  ")
    assert code == 0, out.getvalue()
    assert store.saved == [("home_location", "  上海  ")], store.saved

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone(
            "u1", "hotel_brands", '" 靠窗 "', json_value=True
        )
    assert code == 0, out.getvalue()
    assert store.saved[-1] == ("hotel_brands", " 靠窗 "), store.saved

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_set_standalone("u1", "home_location", "   ")
    assert code == 1, out.getvalue()
    print("✓ pref-set 文本值保留首尾空白")


def test_pref_delete_cleans_shadow_keys(monkeypatch):
    """删除规范键后同时清理首尾空白影子行（否则被删偏好仍回显）。"""
    store = _WriteStore({" home_location": "北京", "home_location": "上海"})
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preference_delete_standalone("u1", "home_location")
    assert code == 0, out.getvalue()
    assert " home_location" not in store.preferences, store.preferences
    print("✓ pref-delete 清理影子偏好行")


def test_preferences_list_hides_unmanageable_keys(monkeypatch):
    """PG 存量不可寻址脏键不在 pref-list 计数与列表里出现（与面板同口径）。"""
    store = _FakeStore(
        {"home_location": "北京", "bad/key": "脏行", "note\n": "脏行"}
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preferences_list_standalone("u-prefs", as_json=True)
    assert code == 0
    data = json.loads(out.getvalue())
    assert data["count"] == 1, data
    assert set(data["preferences"]) == {"home_location"}, data
    print("✓ pref-list 按可见口径隐藏不可寻址键")


def test_preferences_text_dict_and_nan_render_json(monkeypatch):
    """顶层对象偏好按 JSON 展示、NaN 不显示 nan / None（与 --json 同口径）。"""
    store = _FakeStore(
        {"seat_preference": {"row": 12}, "budget_level": float("nan")}
    )
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *a, **k: store
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_preferences_list_standalone("u1")
    text = out.getvalue()
    assert code == 0
    assert '{"row": 12}' in text and "'row'" not in text, (
        "对象按 JSON 展示（Python repr 无法回填 --json-value）"
    )
    assert "nan" not in text.lower() and "None" not in text
    print("✓ 对象偏好按 JSON 展示、NaN 显示占位符")


if __name__ == "__main__":
    import _tmp_registry

    _tmp_registry.install()
    import sys as _sys

    # Windows 控制台 / 重定向管道默认 GBK：✓ 等字符会抛 UnicodeEncodeError
    # 把清单截断在第一个用例；先切 UTF-8（不支持时保持原状）
    try:
        for _stream in (_sys.stdout, _sys.stderr):
            _reconfigure = getattr(_stream, "reconfigure", None)
            if callable(_reconfigure):
                _reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass
    for case in (
        test_preferences_list_output,
        test_preferences_text_dict_and_nan_render_json,
        test_preferences_list_empty,
        test_preferences_list_read_failure,
        test_preferences_list_open_failure,
        test_preferences_rejects_bad_user_id,
        test_preferences_dispatch_strict,
        test_preferences_dispatch_json_flexible,
        test_pref_set_text_and_json,
        test_pref_set_clears_shadow_keys,
        test_pref_set_readback_failure_keeps_success,
        test_pref_set_json_value_types,
        test_pref_set_json_value_rejects_empty_shapes,
        test_pref_set_rejects_reserved_type_and_nul,
        test_pref_set_rejects_dot_types,
        test_pref_set_rejects_nul_in_dict_keys,
        test_pref_set_json_value_allows_blank_items_in_list,
        test_pref_set_json_value_rejects_non_finite,
        test_pref_set_json_value_depth_guard,
        test_preferences_json_filters_blank_list_items,
        test_pref_delete_text_and_json,
        test_pref_delete_echo_strips_display_format_controls,
        test_pref_delete_allows_legacy_container,
        test_pref_set_preserves_text_value_whitespace,
        test_pref_delete_cleans_shadow_keys,
        test_preferences_list_hides_unmanageable_keys,
        test_pref_write_validation_and_failures,
        test_pref_write_dispatch,
        test_pref_set_rejects_oversized_value,
        test_pref_set_rejects_new_type_over_limit,
        test_pref_values_strip_controls_and_collapse_newlines,
        test_pref_type_allows_web_charset,
        test_pref_set_strips_type_and_rejects_blank,
        test_preferences_list_json,
        test_preferences_objects_render_as_json,
        test_preferences_dispatch_json_and_bad_args,
        test_preferences_hides_blank_and_null_items,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    print("\n全部通过")
