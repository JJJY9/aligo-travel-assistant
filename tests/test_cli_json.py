"""
`python cli.py health --json` / `kb --json` 测试（无需 API Key、不访问网络）

运行：python tests/test_cli_json.py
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


def _capture(func, *args) -> tuple[int, str]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = func(*args)
    return code, buf.getvalue()


def test_health_json_ok(monkeypatch):
    async def fake_health(**kwargs):
        return True, "deepseek-chat 可用"

    monkeypatch.setitem(cli.LLM_CONFIG, "api_key", "sk-test")
    monkeypatch.setattr(cli, "init_agentscope", lambda: print("✓ init noise"))
    monkeypatch.setattr(cli, "check_llm_health", fake_health)
    code, out = _capture(cli.run_health_check_standalone, True)
    payload = json.loads(out)
    assert code == 0
    assert payload == {"ok": True, "message": "deepseek-chat 可用"}
    assert "noise" not in out, "JSON 模式应屏蔽初始化日志"
    print("✓ health --json 成功")


def test_health_json_failure(monkeypatch):
    async def fake_health(**kwargs):
        return False, "timeout"

    monkeypatch.setitem(cli.LLM_CONFIG, "api_key", "sk-test")
    monkeypatch.setattr(cli, "init_agentscope", lambda: None)
    monkeypatch.setattr(cli, "check_llm_health", fake_health)
    code, out = _capture(cli.run_health_check_standalone, True)
    payload = json.loads(out)
    assert code == 1
    assert payload["ok"] is False
    assert "timeout" in payload["message"]
    print("✓ health --json 失败退出码 1")


def test_health_missing_api_key_friendly(monkeypatch):
    """未配置 API Key 的空状态：中文配置指引，不回显 SDK 英文原文、不发起探测。"""
    monkeypatch.setitem(cli.LLM_CONFIG, "api_key", "")
    monkeypatch.setattr(cli, "init_agentscope", lambda: None)

    async def should_not_probe(**kwargs):
        raise AssertionError("未配置 API Key 时不应发起探测")

    monkeypatch.setattr(cli, "check_llm_health", should_not_probe)
    code, out = _capture(cli.run_health_check_standalone, True)
    payload = json.loads(out)
    assert code == 1 and payload["ok"] is False
    assert "LLM_API_KEY" in payload["message"]
    assert "Missing credentials" not in out
    code, out = _capture(cli.run_health_check_standalone, False)
    assert code == 1 and "FAIL" in out and "LLM_API_KEY" in out
    print("✓ health 未配置 API Key 给出中文指引")


def test_health_text_failure_strips_terminal_controls(monkeypatch):
    """纯文本 health 的上游错误体可能含 ESC / OSC：不能原样打到终端。"""

    async def fake_health(**kwargs):
        return False, "gateway: \x1b]52;c;SGVsbG8=\x07\x1b[2J bad \x1b[31m"

    monkeypatch.setitem(cli.LLM_CONFIG, "api_key", "sk-test")
    monkeypatch.setattr(cli, "init_agentscope", lambda: None)
    monkeypatch.setattr(cli, "check_llm_health", fake_health)
    code, out = _capture(cli.run_health_check_standalone, False)
    assert code == 1
    assert "FAIL:" in out
    assert "\x1b" not in out, repr(out)
    assert "gateway: " in out and "bad " in out
    print("✓ health 纯文本失败剥离终端控制序列")


def test_kb_status_json(monkeypatch):
    from utils import knowledge_stats

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: {
            "available": True,
            "collection": "aligo_knowledge",
            "documents": 3,
            "path": "data/x.db",
        },
    )
    code, out = _capture(cli.run_knowledge_status_standalone, True)
    payload = json.loads(out)
    assert code == 0
    assert payload["documents"] == 3
    print("✓ kb --json 可用")

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: {"available": False, "reason": "知识库未初始化", "path": "data/x.db"},
    )
    code, out = _capture(cli.run_knowledge_status_standalone, True)
    payload = json.loads(out)
    assert code == 1
    assert payload["available"] is False
    print("✓ kb --json 不可用退出码 1")


def test_kb_status_flags_configured_dimension_mismatch(monkeypatch):
    """独立 CLI 从不加载模型：换模型未重建时 kb 必须以失败退出。"""
    from utils import knowledge_stats

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: {
            "available": True,
            "collection": "aligo_knowledge",
            "documents": 3,
            "path": "data/x.db",
            "dimension": 512,
        },
    )
    monkeypatch.setattr(
        knowledge_stats, "configured_dimension_mismatch", lambda dimension: 1024
    )
    code, out = _capture(cli.run_knowledge_status_standalone, False)
    assert code == 1, out
    assert "不一致" in out and "init_knowledge_base.py" in out, out

    code, out = _capture(cli.run_knowledge_status_standalone, True)
    payload = json.loads(out)
    assert code == 1 and payload["dimension_mismatch"] is True
    assert payload["configured_dimension"] == 1024
    # 集合维度不一致时检索必然 503：JSON 的 available / reason 必须与退出码、
    # 文本输出和 Web /api/knowledge 同口径
    assert payload["available"] is False
    assert "不一致" in payload["reason"]
    assert "init_knowledge_base.py" in payload["reason"]
    print("✓ kb 冷进程按配置维度判失败（文本 / JSON）")


def test_kb_status_flags_unavailable_local_model(monkeypatch):
    """显式配置的本地模型缺失：维度推不出也必须按不可用退出（不假绿）。"""
    from utils import embedding_model, knowledge_stats

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: {
            "available": True,
            "collection": "aligo_knowledge",
            "documents": 3,
            "path": "data/x.db",
        },
    )
    monkeypatch.setattr(
        embedding_model,
        "configured_embedding_problem",
        lambda: "配置的本地嵌入模型路径不存在：/missing/model",
    )
    code, out = _capture(cli.run_knowledge_status_standalone, False)
    assert code == 1, out
    assert "路径不存在" in out, out

    code, out = _capture(cli.run_knowledge_status_standalone, True)
    payload = json.loads(out)
    assert code == 1
    assert payload["available"] is False and payload["model_unavailable"] is True
    assert "路径不存在" in payload["reason"]
    print("✓ kb 显式本地模型缺失按不可用退出（文本 / JSON）")


def test_kb_status_empty_collection_is_failure(monkeypatch):
    """空集合（0 片段）按不可用退出 1：与 doctor 告警 / 检索全空同口径。"""
    from utils import knowledge_stats

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: {
            "available": True,
            "collection": "aligo_knowledge",
            "documents": 0,
            "path": "data/x.db",
        },
    )
    code, out = _capture(cli.run_knowledge_status_standalone, False)
    assert code == 1, out
    assert "集合为空" in out and "0 片段" not in out, out

    code, out = _capture(cli.run_knowledge_status_standalone, True)
    payload = json.loads(out)
    assert code == 1
    assert payload["available"] is False and payload["empty"] is True
    assert "集合为空" in payload["reason"]
    print("✓ 空集合按不可用退出 1（文本 / JSON 同口径）")


def test_kb_status_model_problem_precedes_empty_collection(monkeypatch):
    """模型缺失 + 空集合：先报模型原因，不能让用户去跑必然失败的初始化。"""
    from utils import embedding_model, knowledge_stats

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: {
            "available": True,
            "collection": "aligo_knowledge",
            "documents": 0,
            "path": "data/x.db",
        },
    )
    monkeypatch.setattr(
        embedding_model,
        "configured_embedding_problem",
        lambda: "配置的本地嵌入模型路径不存在：/missing/model",
    )
    code, out = _capture(cli.run_knowledge_status_standalone, False)
    assert code == 1
    assert "路径不存在" in out and "集合为空" not in out, out
    print("✓ kb 文本模型缺失先于空集合提示")


def test_kb_status_dimension_unverified_warning(monkeypatch):
    """维度不可推断：JSON 标记未校验、文本 stderr 警告，退出码仍 0。"""
    from utils import knowledge_stats

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: {
            "available": True,
            "collection": "aligo_knowledge",
            "documents": 3,
            "path": "data/x.db",
            "dimension": 512,
        },
    )
    monkeypatch.setattr(
        knowledge_stats, "configured_dimension_mismatch", lambda dimension: None
    )
    monkeypatch.setattr(
        knowledge_stats, "configured_dimension_unverified", lambda dimension: True
    )
    code, out = _capture(cli.run_knowledge_status_standalone, True)
    payload = json.loads(out)
    assert code == 0
    assert payload["dimension_unverified"] is True

    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        code, out = _capture(cli.run_knowledge_status_standalone, False)
    assert code == 0
    assert "未校验向量维度" in err.getvalue(), err.getvalue()
    print("✓ kb 维度不可推断时标记未校验（JSON / stderr 警告）")


def test_health_missing_runtime_dependencies(monkeypatch):
    """运行时依赖导入失败时给出提示而不是对 None 调用。"""
    monkeypatch.setattr(cli, "init_agentscope", None)
    code, out = _capture(cli.run_health_check_standalone, True)
    payload = json.loads(out)
    assert code == 1
    assert payload["ok"] is False and "缺少运行时依赖" in payload["message"]
    code, out = _capture(cli.run_health_check_standalone, False)
    assert code == 1 and "FAIL" in out
    print("✓ health 缺少运行时依赖时友好失败")

def test_trips_import_flags_are_case_insensitive(monkeypatch, capsys):
    """trips-import 的 --JSON / --DRY-RUN / --ICS 大小写不敏感。"""
    original_stdout = sys.stdout
    try:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "cli.py",
                "trips-import",
                "u1",
                "no-such-file-xyz.csv",
                "--JSON",
            ],
        )
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 1, "文件不存在属于运行期错误（exit 1）"
        sys.stdout = original_stdout
        out = capsys.readouterr().out
        payload = json.loads(out)
        assert payload["ok"] is False and "不存在" in payload["error"], payload
    finally:
        sys.stdout = original_stdout
    print("✓ trips-import 标志大小写不敏感")


def test_dispatch_usage_errors_respect_json(monkeypatch, capsys):
    """dispatch 级参数错误：带 --json 时 stdout 仍是合法 JSON。"""
    original_stdout = sys.stdout
    try:
        monkeypatch.setattr(
            sys, "argv", ["cli.py", "stats", "bad!", "--json"]
        )
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        sys.stdout = original_stdout
        out = capsys.readouterr().out
        payload = json.loads(out)
        assert payload["ok"] is False, payload
        assert "用法" in payload["error"], payload

        monkeypatch.setattr(sys, "argv", ["cli.py", "stats", "bad!"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        sys.stdout = original_stdout
        out = capsys.readouterr().out
        assert "用法" in out and not out.lstrip().startswith("{")

        monkeypatch.setattr(
            sys, "argv", ["cli.py", "user-import", "u1", "--json"]
        )
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        sys.stdout = original_stdout
        out = capsys.readouterr().out
        payload = json.loads(out)
        assert payload["ok"] is False, payload
        assert "user-import" in payload["error"], payload

        monkeypatch.setattr(sys, "argv", ["cli.py", "user-import", "u1"])
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        out = capsys.readouterr().out
        assert "user-import" in out

        # 其它一次性命令的用法错误同样遵守 --json 契约
        for argv, marker in [
            (["cli.py", "trip-add", "u1", "--destination", "上海", "--json"], "trip-add"),
            (["cli.py", "trip-update", "u1", "--json"], "trip-update"),
            (["cli.py", "trip-delete", "u1", "--json"], "trip-delete"),
            (["cli.py", "trips", "--json"], "trips"),
            (["cli.py", "trips-dedupe", "--json"], "trips-dedupe"),
            (["cli.py", "trips-import", "u1", "--json"], "trips-import"),
            (["cli.py", "health", "--json", "extra"], "health"),
            (["cli.py", "doctor", "--json", "--bogus"], "doctor"),
            (["cli.py", "eval", "--min-hit5", "nope", "--json"], "eval"),
        ]:
            monkeypatch.setattr(sys, "argv", argv)
            with pytest.raises(SystemExit) as exc:
                cli.main()
            assert exc.value.code == 2, argv
            sys.stdout = original_stdout
            out = capsys.readouterr().out
            payload = json.loads(out)
            assert payload["ok"] is False, (argv, payload)
            assert marker in payload["error"], (argv, payload)
    finally:
        sys.stdout = original_stdout
    print("✓ dispatch 用法错误遵守 --json 契约（全命令）")


def test_cli_id_validation_matches_web():
    """CLI 的 ID 校验与 Web（Rust \\w）同一字符集，前导 - 仍拒绝。"""
    connector = chr(0x203F)  # ‿ (Pc)：Web 接受、Python re \\w 不接受
    assert cli._valid_web_id("a" + connector + "b"), "连接符标点必须与 Web 一致"
    assert not cli._valid_web_id("²abc"), "上标数字 Web 拒绝，CLI 不能放行"
    assert not cli._valid_web_id("-lead"), "前导 - 会被 CLI 当选项"
    assert cli._valid_web_id("张三-1")
    print("✓ CLI 用户 / 会话 ID 校验与 Web 对齐")


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_trips_import_flags_are_case_insensitive": "需要 capsys 夹具",
    "test_dispatch_usage_errors_respect_json": "需要 capsys 夹具",
}

if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    for case in (
        test_health_json_ok,
        test_health_json_failure,
        test_health_missing_api_key_friendly,
        test_health_text_failure_strips_terminal_controls,
        test_kb_status_json,
        test_kb_status_flags_configured_dimension_mismatch,
        test_kb_status_flags_unavailable_local_model,
        test_kb_status_empty_collection_is_failure,

        test_kb_status_model_problem_precedes_empty_collection,
        test_kb_status_dimension_unverified_warning,
        test_health_missing_runtime_dependencies,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    test_cli_id_validation_matches_web()
    if _DIRECT_RUN_SKIP:
        print(f"直跑未纳入 {len(_DIRECT_RUN_SKIP)} 个用例（需 pytest 专用夹具或真实服务）")
    print("\n全部通过")
