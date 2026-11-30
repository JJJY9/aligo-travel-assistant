"""
`python cli.py sessions-export` 测试（无需 API Key、不访问网络）

运行：python tests/test_cli_sessions_export.py
"""
import contextlib
import io
import os
import sys
import tempfile
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import cli
from context import storage


class _FakeStore:
    def __init__(self, messages, titles=None):
        self.messages = list(messages)
        self.titles = dict(titles or {})
        self.fail = False
        self.closed = False

    def get_chat_history(self, limit=None, session_id=None):
        if self.fail:
            raise RuntimeError("db down")
        return list(self.messages)

    def get_session_titles(self):
        if self.fail:
            raise RuntimeError("db down")
        return dict(self.titles)

    def close(self):
        self.closed = True


def _msg(role, content, session_id, timestamp):
    return {
        "role": role,
        "content": content,
        "session_id": session_id,
        "timestamp": timestamp,
    }


def _store():
    return _FakeStore(
        [
            _msg("user", "第一问：住宿标准", "exp-a", "2026-11-01T10:00:00"),
            _msg("assistant", "回答一", "exp-a", "2026-11-01T10:01:00"),
            _msg("user", "第二问：杭州行程", "exp-b", "2026-11-02T10:00:00"),
        ],
        titles={"exp-b": "杭州行程"},
    )


def _run(monkeypatch, store, *args, **kwargs):
    monkeypatch.setattr(storage, "create_long_term_memory", lambda *a, **k: store)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_sessions_export_standalone(*args, **kwargs)
    return code, out.getvalue()


def test_export_to_stdout(monkeypatch):
    code, out = _run(monkeypatch, _store(), "u-export", None, True)
    assert code == 0
    assert out.startswith("# Aligo 会话导出")
    assert "会话数：2" in out
    assert "杭州行程" in out and "第一问：住宿标准" in out
    assert "### 用户" in out and "### Aligo" in out
    print("✓ sessions-export 输出到 stdout")


def test_export_to_file_and_overwrite_protection(monkeypatch):
    store = _store()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sessions.md"
        path.write_text("keep", encoding="utf-8")
        code, out = _run(monkeypatch, store, "u-export", str(path))
        assert code == 1 and "文件已存在" in out
        assert "0 字节" not in out, "真实备份不应被提示为崩溃占位"
        assert path.read_text(encoding="utf-8") == "keep"

        # 硬杀留下的 0 字节占位：提示与真实备份区分（否则备份脚本会
        # 一直把它当有效备份，同名导出也永被挡住）
        empty = Path(tmp) / "empty.md"
        empty.write_text("", encoding="utf-8")
        code, out = _run(monkeypatch, store, "u-export", str(empty))
        assert code == 1 and "文件已存在" in out and "0 字节" in out
        assert empty.stat().st_size == 0

        code, out = _run(
            monkeypatch, store, "u-export", str(empty), to_stdout=False, force=True
        )
        assert code == 0, "--force 可覆盖 0 字节占位"
        assert empty.stat().st_size > 0

        code, out = _run(
            monkeypatch, store, "u-export", str(path), to_stdout=False, force=True
        )
        assert code == 0 and "已导出 2 个会话" in out
        assert "杭州行程" in path.read_text(encoding="utf-8")
    print("✓ sessions-export 写入文件 / 默认拒绝覆盖 / --force")


def test_export_html_bundle(monkeypatch):
    """--html：全部会话渲染为独立 HTML，标题与正文只转义一次。"""
    store = _FakeStore(
        [
            _msg(
                "user",
                "<script>alert(1)</script> 与 & 符号",
                "exp-a",
                "2026-11-01T10:00:00",
            ),
            _msg("assistant", "回答一", "exp-a", "2026-11-01T10:01:00"),
            _msg("user", "第二问：杭州行程", "exp-b", "2026-11-02T10:00:00"),
        ],
        titles={"exp-b": "预算<5000 对比 A>B"},
    )
    code, out = _run(monkeypatch, store, "u-export", to_stdout=True, html=True)
    assert code == 0
    assert out.startswith("<!doctype html>")
    assert "<title>Aligo 会话导出</title>" in out
    assert "全部会话（2 个）" in out
    assert "<h2>预算&lt;5000 对比 A&gt;B</h2>" in out
    assert "&amp;lt;" not in out, "标题只应转义一次"
    assert "&lt;script&gt;alert(1)&lt;/script&gt; 与 &amp; 符号" in out
    assert "会话 exp-a · 2 条消息" in out

    # 默认后缀：--html 时写 .html
    import tempfile

    monkeypatch.chdir(tempfile.mkdtemp())
    code, out = _run(monkeypatch, store, "u-export", None, False, False, True)
    assert code == 0 and "已导出 2 个会话" in out
    assert os.path.exists(os.path.join("exports", "aligo_sessions_u-export.html"))
    print("✓ sessions-export --html 合集导出与单次转义")


def test_export_write_failure_reports(monkeypatch):
    """父路径被文件占用时写入失败明确报错并退出 1。"""
    import tempfile

    blocker = Path(tempfile.mkdtemp(prefix="chailv_sessions_")) / "blocker"
    blocker.write_text("x", encoding="utf-8")
    code, out = _run(monkeypatch, _store(), "u-export", str(blocker / "out.md"))
    assert code == 1 and "写入失败" in out
    print("✓ sessions-export 写入失败友好报错")


def test_stdout_failure_writes_stderr(monkeypatch):
    """--stdout 是数据通道：失败时 stdout 必须为空、错误走 stderr。"""
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *a, **k: _FakeStore([])
    )
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.run_sessions_export_standalone("u-x", None, True)
    assert code == 1
    assert out.getvalue() == "", "stdout 混入错误文本会污染 Markdown 产物"
    assert "没有可导出的会话" in err.getvalue()
    print("✓ sessions-export --stdout 失败不污染数据通道")


def test_export_cleans_placeholder_on_interrupt(monkeypatch):
    """Ctrl-C 中断写入不能把 0 字节占位留在正式导出名上。"""
    import tempfile

    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *a, **k: _store()
    )
    target = Path(tempfile.mkdtemp(prefix="chailv_export_")) / "out.md"
    real_writer = cli.write_text_atomic

    def interrupted(path, text, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "write_text_atomic", interrupted)
    with pytest.raises(KeyboardInterrupt):
        cli.run_sessions_export_standalone("u-export", str(target))
    assert not target.exists(), "中断后占位文件残留，后续导出会永远报已存在"

    # 真实写入随后可以成功（占位已被清理）
    monkeypatch.setattr(cli, "write_text_atomic", real_writer)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_sessions_export_standalone("u-export", str(target))
    assert code == 0 and target.exists()
    print("✓ 导出中断清理占位文件")


def test_export_keeps_concurrent_force_snapshot(monkeypatch):
    """写入失败前名字已被并发 --force 的完整快照替换：不能删别人的文件。"""
    import tempfile

    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *a, **k: _store()
    )
    target = Path(tempfile.mkdtemp(prefix="chailv_export_")) / "out.md"

    def replace_then_fail(path, text, **kwargs):
        path.unlink()
        path.write_text("完整快照", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(cli, "write_text_atomic", replace_then_fail)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_sessions_export_standalone("u-export", str(target))
    assert code == 1 and "写入失败" in buf.getvalue()
    assert target.exists()
    assert target.read_text(encoding="utf-8") == "完整快照"
    print("✓ 导出失败不误删并发写入的完整快照")


def test_export_without_sessions(monkeypatch):
    code, out = _run(monkeypatch, _FakeStore([]), "u-export")
    assert code == 1 and "没有可导出的会话" in out
    print("✓ sessions-export 无会话返回 1")


def test_export_without_sessions_hints_unassigned(monkeypatch):
    """全部消息无会话归属：失败提示要指向 user-export 完整备份。"""
    store = _FakeStore(
        [
            _msg("user", "旧消息", "", "2026-11-01T10:00:00"),
            _msg("assistant", "旧回答", None, "2026-11-01T10:01:00"),
        ]
    )
    code, out = _run(monkeypatch, store, "u-export")
    assert code == 1
    assert "没有可导出的会话" in out
    assert "另有 2 条无会话归属的历史消息未包含" in out
    assert "user-export" in out, "提示必须给出唯一可行出口"
    print("✓ 无归属消息的全空导出给出 user-export 指引")


def test_export_writes_lf_newlines(monkeypatch):
    """Windows 落盘固定 LF：与 Web 下载 / 其它导出格式逐字节同口径。"""
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *a, **k: _store()
    )
    target = Path(tempfile.mkdtemp(prefix="chailv_export_")) / "out.md"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_sessions_export_standalone("u-export", str(target))
    assert code == 0
    raw = target.read_bytes()
    assert b"\r\n" not in raw, "导出行尾必须固定为 LF"
    assert raw.decode("utf-8").startswith("# Aligo 会话导出")
    print("✓ sessions-export 落盘固定 LF")


def test_export_cleans_orphan_temp_from_previous_crash(monkeypatch):
    """一次性目标名的崩溃残留（含完整会话内容）要被后续导出回收。"""
    import time as _time

    from utils.atomic_write import _temp_prefix

    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *a, **k: _store()
    )
    directory = Path(tempfile.mkdtemp(prefix="chailv_export_"))
    prefix = _temp_prefix(Path("one-shot-name.md"))
    stale = directory / f"{prefix}abcdef12.tmp"
    fresh = directory / f"{prefix}abcdef99.tmp"
    stale.write_text("完整会话正文", encoding="utf-8")
    fresh.write_text("并发写者的临时文件", encoding="utf-8")
    old = _time.time() - 3600
    os.utime(stale, (old, old))
    target = directory / "out.md"
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_sessions_export_standalone("u-export", str(target))
    assert code == 0
    assert not stale.exists(), "超龄孤儿临时文件必须被回收"
    assert fresh.exists(), "新鲜临时文件属于并发写者，不能误删"
    print("✓ 会话导出回收崩溃残留的孤儿临时文件")


def test_export_failures(monkeypatch):
    failing = _store()
    failing.fail = True
    code, out = _run(monkeypatch, failing, "u-export")
    assert code == 1 and "读取会话失败" in out and failing.closed

    def boom(*args, **kwargs):
        raise RuntimeError("connect refused")

    monkeypatch.setattr(storage, "create_long_term_memory", boom)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_sessions_export_standalone("u-export")
    assert code == 1 and "打开长期记忆失败" in out.getvalue()
    print("✓ sessions-export 读取 / 打开失败返回 1")


def test_export_rejects_bad_user_id(monkeypatch):
    called = {"n": 0}

    def factory(*args, **kwargs):
        called["n"] += 1
        return _FakeStore([])

    monkeypatch.setattr(storage, "create_long_term_memory", factory)
    for user_id in ("bad id", "-u1", "a" * 65):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.run_sessions_export_standalone(user_id)
        assert code == 1 and "用户 ID" in out.getvalue()
    assert called["n"] == 0
    print("✓ sessions-export 非法用户 ID")


def test_dispatch_option_before_positional(monkeypatch):
    """--stdout 可出现在 user_id 之前（与 stats / trips 同一口径）。"""
    calls = []

    def fake(user, target=None, to_stdout=False, force=False, html=False):
        calls.append((user, target, to_stdout, force, html))
        return 0

    monkeypatch.setattr(cli, "run_sessions_export_standalone", fake)
    monkeypatch.setattr(
        sys, "argv", ["cli.py", "sessions-export", "--stdout", "u1"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("u1", None, True, False, False)
    print("✓ sessions-export 选项可在位置参数之前")


def test_dispatch_strict(monkeypatch):
    calls = []

    def fake(user, target=None, to_stdout=False, force=False, html=False):
        calls.append((user, target, to_stdout, force, html))
        return 0

    monkeypatch.setattr(cli, "run_sessions_export_standalone", fake)
    monkeypatch.setattr(
        sys, "argv", ["cli.py", "sessions-export", "u1", "out.md", "--stdout", "--force"]
    )
    out, err = io.StringIO(), io.StringIO()
    with (
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
        pytest.raises(SystemExit) as exc,
    ):
        cli.main()
    assert exc.value.code == 2, "--stdout 与 path 冲突应返回用法错误"
    assert out.getvalue() == "", "--stdout 下用法错误不能污染重定向产物"
    assert "用法：python cli.py sessions-export" in err.getvalue()

    monkeypatch.setattr(sys, "argv", ["cli.py", "sessions-export", "u1", "--stdout"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls == [("u1", None, True, False, False)]

    monkeypatch.setattr(
        sys, "argv", ["cli.py", "sessions-export", "u1", "out.html", "--html"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("u1", "out.html", False, False, True), "--html 必须传给导出实现"

    for argv in (
        ["cli.py", "sessions-export"],
        ["cli.py", "sessions-export", "-u1"],
        ["cli.py", "sessions-export", "u1", "--unknown"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2, argv
        assert "用法：python cli.py sessions-export" in out.getvalue()
    print("✓ sessions-export 严格参数解析")


def test_dispatch_rejects_bad_ids(monkeypatch):
    """dispatch 层非法用户 / 会话 ID 是用法错误（退出码 2），不是执行失败 1。"""
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return 0

    monkeypatch.setattr(cli, "run_session_export_standalone", fake)
    monkeypatch.setattr(cli, "run_sessions_export_standalone", fake)
    for argv in (
        ["cli.py", "session-export", "bad/id", "s1"],
        ["cli.py", "session-export", "u1", "bad/id"],
        ["cli.py", "sessions-export", "bad/id"],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2, argv
        assert "用法" in out.getvalue(), argv
    assert calls == [], "非法 ID 不能进入 run_* 实现"
    print("✓ session(s)-export dispatch 非法 ID 退出码 2")


def test_export_reports_unassigned_messages(monkeypatch):
    """无会话归属的历史消息被跳过时明确提示（文件模式 stdout / --stdout 走
    stderr），不再静默输出「全部会话」的成功摘要。"""
    messages = [
        _msg("user", "有归属", "exp-a", "2026-11-01T10:00:00"),
        _msg("user", "孤儿一", None, "2026-11-01T11:00:00"),
        _msg("assistant", "孤儿二", None, "2026-11-01T11:01:00"),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sessions.md"
        store = _FakeStore(messages)
        code, out = _run(monkeypatch, store, "u-unassigned", str(path))
        assert code == 0, out
        assert "另有 2 条无会话归属的历史消息未包含" in out, out
        assert "user-export" in out
        assert "孤儿一" not in path.read_text(encoding="utf-8")

    store = _FakeStore(messages)
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *a, **k: store
    )
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.run_sessions_export_standalone("u-unassigned", None, True)
    assert code == 0
    assert out.getvalue().startswith("# Aligo 会话导出")
    assert "无会话归属" not in out.getvalue(), "数据通道不能被提示污染"
    assert "另有 2 条无会话归属的历史消息未包含" in err.getvalue()
    print("✓ sessions-export 提示无会话归属消息（stdout 保持纯净）")


def test_export_message_strips_controls_from_target(monkeypatch):
    """成功消息回显的目标路径也要剥终端控制序列（OSC 52 / 伪造链接）。"""
    monkeypatch.setattr(storage, "create_long_term_memory", lambda *a, **k: _store())
    monkeypatch.setattr(cli, "_write_export_target", lambda path, force, write: 0)
    target = "aligo_\x1b]52;c;SGVsbG8=\x07_export.md"
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_sessions_export_standalone("u-export", target)
    text = out.getvalue()
    assert code == 0, text
    assert "\x1b" not in text and "\x07" not in text, repr(text)
    assert "已导出" in text and "export.md" in text
    print("✓ 导出成功消息剥离目标路径控制序列")


def test_export_existing_message_strips_display_format_controls(monkeypatch):
    """「文件已存在」消息同样剥格式符（U+202E 本机可落盘复现）。"""
    import tempfile

    monkeypatch.setattr(storage, "create_long_term_memory", lambda *a, **k: _store())
    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "exists‮.md"
        target.write_text("x", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.run_sessions_export_standalone("u-export", str(target))
    text = out.getvalue()
    assert code == 1, text
    assert "‮" not in text, repr(text)
    assert "文件已存在" in text
    print("✓ 文件已存在消息剥离格式符")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    for case in (
        test_export_to_stdout,
        test_export_to_file_and_overwrite_protection,
        test_export_html_bundle,
        test_export_without_sessions,
        test_export_failures,
        test_export_rejects_bad_user_id,
        test_dispatch_strict,
        test_dispatch_rejects_bad_ids,
        test_dispatch_option_before_positional,
        test_export_write_failure_reports,
        test_stdout_failure_writes_stderr,
        test_export_cleans_placeholder_on_interrupt,
        test_export_keeps_concurrent_force_snapshot,
        test_export_reports_unassigned_messages,
        test_export_without_sessions_hints_unassigned,
        test_export_writes_lf_newlines,
        test_export_cleans_orphan_temp_from_previous_crash,
        test_export_message_strips_controls_from_target,
        test_export_existing_message_strips_display_format_controls,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    print("\n全部通过")
