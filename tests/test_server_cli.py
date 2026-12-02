"""
Web 服务启动参数测试（无需 API Key、不启动服务器）

运行：python tests/test_server_cli.py
"""
import logging
import os
import subprocess
import sys
import types

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from webapp import server


def test_loopback_host_detection():
    assert server._is_loopback_host("127.0.0.1")
    assert server._is_loopback_host("127.0.0.2")
    assert server._is_loopback_host("127.1.2.3")
    assert server._is_loopback_host("localhost")
    assert server._is_loopback_host("::1")
    assert not server._is_loopback_host("0.0.0.0")
    assert not server._is_loopback_host("192.168.1.5")
    assert not server._is_loopback_host("")
    print("✓ 环回地址判断（127.0.0.0/8 / localhost / ::1）")


def test_version_flag(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["aligo-web", "--version"])
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 0
    assert server.APP_VERSION in capsys.readouterr().out
    print("✓ --version 输出版本")


def test_public_bind_warns(monkeypatch, caplog):
    fake_uvicorn = types.ModuleType("uvicorn")
    calls = {}

    def run(app, host, port, **kwargs):
        calls["host"] = host

    fake_uvicorn.run = run
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr(server, "create_app", lambda: object())
    monkeypatch.setattr(
        sys, "argv", ["aligo-web", "--host", "0.0.0.0", "--port", "9000"]
    )
    caplog.set_level(logging.WARNING, logger=server.logger.name)

    server.main()

    assert calls["host"] == "0.0.0.0"
    assert any("0.0.0.0" in record.getMessage() for record in caplog.records)
    print("✓ 非环回监听地址给出安全警告")


def test_uds_option_passed_to_uvicorn(monkeypatch):
    """--uds 走项目入口（保留全部硬化参数），UDS 模式不再提示对外监听。"""
    fake_uvicorn = types.ModuleType("uvicorn")
    calls = {}

    def run(app, **kwargs):
        calls.update(kwargs)

    fake_uvicorn.run = run
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setattr(server, "create_app", lambda: object())
    warnings: list[str] = []
    monkeypatch.setattr(
        server.logger,
        "warning",
        lambda message, *args, **kwargs: warnings.append(str(message)),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["aligo-web", "--uds", "/run/aligo.sock", "--host", "0.0.0.0"],
    )

    server.main()

    assert calls["uds"] == "/run/aligo.sock"
    assert calls["proxy_headers"] is False
    assert calls["access_log"] is False
    assert calls["h11_max_incomplete_event_size"] == 64 * 1024
    # host 被 --uds 忽略：不再误报「服务监听在 0.0.0.0」
    assert not any("可能对外可访问" in message for message in warnings)
    print("✓ --uds 传入 uvicorn 且保留硬化参数、不误报对外监听")


def test_startup_failure_hint_conditioned_on_api_key(monkeypatch, capsys):
    """启动失败提示只在确实缺密钥时引导配置，否则指向 doctor。"""

    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(server, "create_app", boom)
    monkeypatch.setattr(sys, "argv", ["aligo-web"])

    monkeypatch.setitem(server.LLM_CONFIG, "api_key", "sk-test")
    with pytest.raises(SystemExit) as exc:
        server.main()
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "启动失败：boom" in out
    assert "请先配置 API Key" not in out
    assert "doctor" in out

    monkeypatch.setitem(server.LLM_CONFIG, "api_key", "")
    with pytest.raises(SystemExit):
        server.main()
    out = capsys.readouterr().out
    assert "请先配置 API Key" in out
    print("✓ 启动失败提示按是否配置密钥分支")


def test_startup_failure_logs_redacted_traceback(monkeypatch, caplog, capsys):
    """启动失败要进日志（脱敏 traceback），stdout 提示同样不含凭据/路径。"""
    canary = "sk-abcdefghijklmnopqrstuvwxyz"

    def boom():
        raise RuntimeError(
            f"boom {canary} postgresql://alice:S3cr3tPw@db.internal/x "
            "C:\\Users\\secret-user\\keys.txt"
        )

    monkeypatch.setattr(server, "create_app", boom)
    monkeypatch.setattr(sys, "argv", ["aligo-web"])
    monkeypatch.setitem(server.LLM_CONFIG, "api_key", "sk-test")

    with caplog.at_level(logging.ERROR, logger=server.logger.name):
        with pytest.raises(SystemExit) as exc:
            server.main()
    assert exc.value.code == 1
    text = caplog.text
    assert "Traceback" in text and "RuntimeError" in text, text
    assert canary not in text and "S3cr3tPw" not in text, text
    out = capsys.readouterr().out
    assert "启动失败：boom" in out, out
    assert canary not in out and "S3cr3tPw" not in out, out
    print("✓ 启动失败日志保留脱敏栈，终端提示不泄露凭据")


def test_app_text_log_format_includes_thread_name(monkeypatch):
    """文本日志格式带 threadName：导入 / 天气 / 自检等命名线程可归属。"""
    captured = {}

    def fake_basic_config(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(logging, "basicConfig", fake_basic_config)
    monkeypatch.setattr(server, "access_log_format", lambda **kwargs: "text")
    server._configure_app_logging()
    text_format = captured.get("format", "")
    assert "[%(threadName)s]" in text_format, captured
    assert "[%(request_id)s]" in text_format, captured
    print("✓ 文本日志格式包含 threadName 与请求 ID")


def test_help_output_survives_non_utf8_code_page():
    """--help 必须早于 argparse 之前切 UTF-8：非 CJK 代码页下中文帮助曾崩溃。

    Windows 英文/日文等默认代码页（cp1252 等）下，stdout 被重定向时
    argparse 用该代码页编码中文帮助 → UnicodeEncodeError，帮助以 traceback
    结束且 stdout 为空。用 PYTHONIOENCODING 模拟，与宿主平台无关。
    """
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    env["PYTHONPATH"] = project_root + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run(
        [sys.executable, "-m", "webapp.server", "--help"],
        cwd=project_root,
        env=env,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr[-800:]
    text = result.stdout.decode("utf-8", "replace")
    assert "usage:" in text, text[:200]
    assert "启动 Aligo Web 服务" in text, text[:200]
    print("✓ --help 在非 UTF-8 代码页下正常输出")


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_version_flag": "需要 capsys 夹具",
    "test_startup_failure_hint_conditioned_on_api_key": "需要 capsys 夹具",
    "test_startup_failure_logs_redacted_traceback": "需要 capsys / caplog 夹具",
}

if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_loopback_host_detection()
    _mp_fmt = pytest.MonkeyPatch()
    try:
        test_app_text_log_format_includes_thread_name(_mp_fmt)
    finally:
        _mp_fmt.undo()
    test_help_output_survives_non_utf8_code_page()
    # caplog 用例用共享替身真实执行（监听告警断言不能跳过，假绿）
    import _caplog_shim

    mp = pytest.MonkeyPatch()
    _shim = _caplog_shim.CaplogShim()
    try:
        test_public_bind_warns(mp, _shim)
    finally:
        _shim.close()
        mp.undo()
    mp2 = pytest.MonkeyPatch()
    try:
        test_uds_option_passed_to_uvicorn(mp2)
    finally:
        mp2.undo()
    print("\n全部通过（--version 用例需 pytest 的 capsys）")
    if _DIRECT_RUN_SKIP:
        print(f"直跑未纳入 {len(_DIRECT_RUN_SKIP)} 个用例（需 pytest 专用夹具或真实服务）")
