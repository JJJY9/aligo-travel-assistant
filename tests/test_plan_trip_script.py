"""plan_trip_execution 脚本辅助测试（无需 API Key、不访问网络）。

运行：python tests/test_plan_trip_script.py
"""
import importlib.util
import os
import sys
from pathlib import Path

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)


def _load_module():
    path = (
        Path(project_root)
        / ".claude"
        / "skills"
        / "plan-trip"
        / "script"
        / "plan_trip_execution.py"
    )
    spec = importlib.util.spec_from_file_location("_test_plan_trip_execution", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["_test_plan_trip_execution"] = module
    spec.loader.exec_module(module)
    return module


def test_extract_itinerary_from_partial_failure():
    """partial_failure 时仍提取成功的行程；失败 / 形状非法不提取。"""
    module = _load_module()
    data = {
        "status": "partial_failure",
        "results": [
            {"agent_name": "event_collection", "status": "error"},
            {
                "agent_name": "itinerary_planning",
                "status": "success",
                "data": {"itinerary": {"title": "杭州行"}},
            },
        ],
    }
    assert module._extract_itinerary(data) == {"itinerary": {"title": "杭州行"}}

    assert (
        module._extract_itinerary(
            {"results": [{"agent_name": "itinerary_planning", "data": {"error": "x"}}]}
        )
        is None
    )
    assert module._extract_itinerary("not a dict") is None
    assert module._extract_itinerary({"results": "bad"}) is None
    assert module._extract_itinerary({"results": [None, "x", 3]}) is None
    print("✓ partial_failure 时仍提取成功行程")


def test_extract_itinerary_skips_failed_fallback():
    """失败条目的兜底 itinerary 不能被当成成功行程（主流程会打印「规划完成」）。"""
    module = _load_module()
    failed = {
        "status": "partial_failure",
        "results": [
            {
                "agent_name": "itinerary_planning",
                "status": "error",
                "data": {
                    "itinerary": {
                        "title": "行程规划",
                        "duration": "待完善",
                        "daily_plans": [],
                    },
                    "planning_complete": False,
                    "error": "模型返回的数据格式有误",
                },
            }
        ],
    }
    assert module._extract_itinerary(failed) is None

    # 状态为 success 但 data 自带 error 的旧形状同样不提取
    inconsistent = {
        "results": [
            {
                "agent_name": "itinerary_planning",
                "status": "success",
                "data": {"itinerary": {"title": "x"}, "error": "上游超时"},
            }
        ]
    }
    assert module._extract_itinerary(inconsistent) is None
    print("✓ 失败条目的兜底行程不被当作成功结果")


def test_plan_trip_script_project_root():
    """脚本把仓库根（第 5 层父目录）加入 sys.path，可直接运行。"""
    module = _load_module()
    assert Path(module.project_root).resolve() == Path(project_root).resolve()
    print("✓ 行程脚本 project_root 指向仓库根")


def test_compact_recent_dialogue_trims_assistant_json():
    """追问时最近对话里的整轮结果 JSON 不能原样进入规划 prompt。"""
    import importlib.util
    import json

    path = (
        Path(project_root)
        / ".claude"
        / "skills"
        / "plan-trip"
        / "script"
        / "agent.py"
    )
    spec = importlib.util.spec_from_file_location("_test_plan_trip_agent", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    messages = [
        {"role": "user", "content": "第一问"},
        {
            "role": "assistant",
            "content": json.dumps(
                {"answer": "规划好了", "results": [{"data": "x" * 4000}], "_meta": {}},
                ensure_ascii=False,
            ),
        },
        {"role": "user", "content": "改成周五"},
        {
            "role": "assistant",
            "content": json.dumps({"results": [], "_meta": {}}),
        },
        {"role": "user", "content": "x" * 10000},
    ]
    compacted = module._compact_recent_dialogue(messages)
    # 固定取 4 条会从回答中间切开：回合对齐后补回上一轮的提问（5 条，
    # 以用户消息开头）
    assert len(compacted) == 5
    assert compacted[0]["role"] == "user"
    assert compacted[0]["content"] == "第一问"
    assert compacted[1]["content"] == "规划好了"
    assert compacted[2]["content"] == "改成周五"
    assert "已省略" in compacted[3]["content"]
    assert len(compacted[4]["content"]) == 4000
    print("✓ 最近对话压缩为摘要并截断")


def test_compact_recent_dialogue_summarizes_nested_answer():
    """追问摘要要看到 trip-budget / ask-question 的嵌套 data.answer。"""
    import importlib.util
    import json

    path = (
        Path(project_root)
        / ".claude"
        / "skills"
        / "plan-trip"
        / "script"
        / "agent.py"
    )
    spec = importlib.util.spec_from_file_location("_test_plan_trip_agent", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    content = json.dumps(
        {
            "status": "success",
            "results": [
                {
                    "agent_name": "trip-budget",
                    "status": "success",
                    "data": {"answer": "杭州三日预算约 2500 元"},
                }
            ],
            "_meta": {},
        },
        ensure_ascii=False,
    )
    compacted = module._compact_recent_dialogue(
        [{"role": "assistant", "content": content}]
    )
    assert compacted[0]["content"] == "杭州三日预算约 2500 元"
    print("✓ 嵌套 data.answer 进入追问摘要")


def test_plan_trip_uses_shared_model_factory():
    """模型必须经 create_chat_model 工厂创建（stream=False + generate_kwargs）。"""
    import inspect

    module = _load_module()
    assert module.create_chat_model is not None
    source = inspect.getsource(module.plan_trip)
    assert "create_chat_model()" in source
    assert "OpenAIChatModel(" not in source
    print("✓ 行程脚本使用共享模型工厂")


def test_script_configures_utf8_stdio_for_redirection():
    """直跑脚本在 GBK stdout（Windows 重定向 / 管道）下打印 ✓ 不能崩。"""
    import subprocess

    script = (
        Path(project_root) / ".claude" / "skills" / "plan-trip"
        / "script" / "plan_trip_execution.py"
    )
    driver = (
        "import importlib.util\n"
        "import sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "spec = importlib.util.spec_from_file_location('_pt_exec', sys.argv[2])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "print('✓ charset ok')\n"
    )
    env = {
        **os.environ,
        "PYTHONIOENCODING": "gbk",
        "PYTHONUTF8": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", driver, project_root, str(script)],
        capture_output=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert "charset ok" in result.stdout.decode("utf-8", "replace"), result.stdout
    print("✓ 直跑脚本切换 UTF-8 输出（GBK 重定向不崩）")


def test_main_returns_exit_code_by_result(monkeypatch):
    """直跑脚本失败时必须返回非 0 退出码（CI / 包装脚本判成败）。"""
    import asyncio

    module = _load_module()

    async def _fail(_query):
        raise RuntimeError("boom")

    monkeypatch.setattr(module, "plan_trip", _fail)
    assert asyncio.run(module.main()) == 1

    async def _partial(_query):
        return {"status": "partial_failure", "results": []}

    monkeypatch.setattr(module, "plan_trip", _partial)
    assert asyncio.run(module.main()) == 1

    async def _ok(_query):
        return {"itinerary": {"title": "行程", "daily_plans": [{"day": 1}]}}

    monkeypatch.setattr(module, "plan_trip", _ok)
    assert asyncio.run(module.main()) == 0
    print("✓ 直跑脚本按结果返回退出码")


def test_main_redacts_exception_output(monkeypatch):
    """直跑脚本的异常输出会进 CI / cron 日志：密钥、DSN 与路径必须脱敏。"""
    import asyncio
    import contextlib
    import io

    module = _load_module()

    async def _leak(_query):
        raise RuntimeError(
            "Incorrect API key provided: sk-LEAKCANARY0123456789 "
            "postgresql://alice:S3cr3tPw@db.internal/x "
            "C:\\Users\\secret-user\\keys.txt"
        )

    monkeypatch.setattr(module, "plan_trip", _leak)
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = asyncio.run(module.main())
    combined = out.getvalue() + err.getvalue()
    assert code == 1
    assert "sk-LEAKCANARY0123456789" not in combined, combined
    assert "S3cr3tPw" not in combined, combined
    assert "secret-user" not in combined, combined
    assert "Traceback" in combined, "栈仍应保留以便排查"
    print("✓ 直跑脚本异常输出已脱敏")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_extract_itinerary_from_partial_failure()
    test_extract_itinerary_skips_failed_fallback()
    test_plan_trip_script_project_root()


    test_compact_recent_dialogue_trims_assistant_json()
    test_compact_recent_dialogue_summarizes_nested_answer()
    test_plan_trip_uses_shared_model_factory()
    test_script_configures_utf8_stdio_for_redirection()
    _mp = __import__("pytest").MonkeyPatch()
    try:
        test_main_returns_exit_code_by_result(_mp)
    finally:
        _mp.undo()
    _mp2 = __import__("pytest").MonkeyPatch()
    try:
        test_main_redacts_exception_output(_mp2)
    finally:
        _mp2.undo()
    print("\n全部通过")
