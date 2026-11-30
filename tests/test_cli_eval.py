"""
`python cli.py eval` 退出码语义测试（无需 API Key、不访问网络）

覆盖：
1. 知识库未初始化 → 跳过（退出码 0）；
2. 读取失败 / 后端故障 → 失败（退出码 1），不能当“跳过”；
3. RAG Agent 初始化失败 → 失败（退出码 1）；
4. hit@5 达标 / 未达标 / 全部未命中的输出与退出码。

运行：python tests/test_cli_eval.py
"""
import contextlib
import io
import json
import os
import sys

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import pytest

import cli
from agents import rag_knowledge_agent
from utils import knowledge_stats, rag_eval


def _status(available, reason=None, collection="business_travel_knowledge", documents=3):
    data = {"available": available, "collection": collection}
    if available:
        # 空集合（documents=0）会命中 CLI 的「集合为空」守卫：普通用例
        # 默认给非空集合，避免被新增的预检短路
        data["documents"] = documents
    if reason:
        data["reason"] = reason
    return data


def _run(monkeypatch, as_json=False, min_hit5=0.8):
    """执行评测并捕获 stdout（pytest 与脚本直跑均可）。"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_rag_eval_standalone(as_json=as_json, min_hit5=min_hit5)
    return code, buf.getvalue()


def test_skip_when_uninitialized(monkeypatch):
    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "知识库未初始化")
    )
    code, out = _run(monkeypatch)
    assert code == 0
    assert "跳过评测" in out
    print("✓ 未初始化 → 跳过（退出码 0）")


def test_collection_missing_is_failure(monkeypatch):
    """数据库存在但集合缺失（初始化中断）：退出 1（与 Web 503 同口径）。"""
    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "集合不存在")
    )
    code, out = _run(monkeypatch)
    assert code == 1
    assert "集合不存在" in out
    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 1
    assert payload["ok"] is False, payload
    print("✓ 集合缺失 → 失败（退出码 1）")


def test_failure_on_infra_error(monkeypatch):
    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: _status(False, "Fail connecting to server on 127.0.0.1:1"),
    )
    code, out = _run(monkeypatch)
    assert code == 1
    assert "评测失败" in out
    print("✓ 后端故障 → 失败（退出码 1）")


def test_failure_when_agent_init_raises(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))

    class _BoomAgent:
        def __init__(self, **kwargs):
            raise RuntimeError("嵌入模型缺失")

    monkeypatch.setattr(rag_knowledge_agent, "RAGKnowledgeAgent", _BoomAgent)
    code, out = _run(monkeypatch)
    assert code == 1
    assert "无法初始化 RAG Agent" in out
    print("✓ RAG Agent 初始化失败 → 失败（退出码 1）")


def test_model_problem_precheck_before_empty_and_agent(monkeypatch):
    """模型缺失 + 空集合：先报模型原因，不构造 Agent、不误导去跑初始化。"""
    from utils import embedding_model

    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(True, documents=0)
    )
    monkeypatch.setattr(
        embedding_model,
        "configured_embedding_problem",
        lambda: "配置的本地嵌入模型路径不存在：/missing/model",
    )

    class _NoAgent:
        def __init__(self, **kwargs):
            raise AssertionError("模型缺失时不应构造 Agent")

    monkeypatch.setattr(rag_knowledge_agent, "RAGKnowledgeAgent", _NoAgent)
    code, out = _run(monkeypatch)
    assert code == 1
    assert "路径不存在" in out and "集合为空" not in out, out
    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 1 and payload["model_unavailable"] is True
    assert "路径不存在" in payload["error"]
    print("✓ eval 模型缺失先于空集合与 Agent 构造")


def test_model_problem_precheck_before_collection_missing(monkeypatch):
    """集合缺失 + 显式模型路径缺失：先报模型原因，初始化指引才不会必然失败。"""
    from utils import embedding_model

    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "集合不存在")
    )
    monkeypatch.setattr(
        embedding_model,
        "configured_embedding_problem",
        lambda: "配置的本地嵌入模型路径不存在：/missing/model",
    )
    code, out = _run(monkeypatch)
    assert code == 1
    assert "路径不存在" in out and "集合不存在" not in out, out
    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 1 and payload["model_unavailable"] is True
    print("✓ eval 模型缺失先于「集合不存在」的初始化指引")


def test_failure_when_agent_import_breaks(monkeypatch):
    """agents.rag_knowledge_agent 导入失败（依赖装坏）→ 友好失败而非 traceback。"""
    import sys as _sys

    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))
    monkeypatch.setitem(_sys.modules, "agents.rag_knowledge_agent", None)
    code, out = _run(monkeypatch)
    assert code == 1
    assert "无法初始化 RAG Agent" in out
    print("✓ 智能体模块导入失败 → 友好失败（退出码 1）")


def test_error_detail_is_redacted(monkeypatch):
    """评测失败原因不能把本机路径 / 密钥原文带到终端与 CI 日志。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))

    class _LeakyAgent:
        def __init__(self, **kwargs):
            raise RuntimeError(
                "load failed at D:\\Users\\someone\\models\\x with key sk-abc123DEF456"
            )

    monkeypatch.setattr(rag_knowledge_agent, "RAGKnowledgeAgent", _LeakyAgent)
    code, out = _run(monkeypatch)
    assert code == 1
    assert "sk-abc123DEF456" not in out
    assert "D:\\Users\\someone" not in out
    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 1
    assert "sk-abc123DEF456" not in payload["error"]
    assert "D:\\Users\\someone" not in payload["error"]
    print("✓ 评测失败原因脱敏（路径 / 密钥）")


class _FakeAgent:
    initialized = True

    def search_knowledge(self, query, top_k=5, strict=False):
        return [{"content": "命中"}]


class _SearchBoomAgent:
    initialized = True

    def __init__(self, **kwargs):
        pass

    def search_knowledge(self, query, top_k=5, strict=False):
        raise ConnectionError("milvus down")


def test_failure_when_search_backend_raises(monkeypatch):
    """逐题检索故障要报后端错误，不能算成 hit@5=0% 的质量不达标。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))
    monkeypatch.setattr(
        rag_knowledge_agent, "RAGKnowledgeAgent", _SearchBoomAgent
    )
    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 1
    assert payload["ok"] is False
    assert "检索后端不可用" in payload["error"]
    print("✓ 检索故障 → 失败（退出码 1）")


def _fake_result(hit5):
    return {
        "total": 2,
        "hit1": hit5,
        "hit3": hit5,
        "hit5": hit5,
        "mrr": hit5,
        "rows": [
            {"query": "问题一", "rank": 1 if hit5 else None},
            {"query": "问题二", "rank": None},
        ],
    }


def test_pass_and_fail_thresholds(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))
    monkeypatch.setattr(rag_knowledge_agent, "RAGKnowledgeAgent", lambda **kw: _FakeAgent())

    monkeypatch.setattr(rag_eval, "evaluate_retrieval", lambda search, **kwargs: _fake_result(1.0))
    code, out = _run(monkeypatch)
    assert code == 0
    assert "hit@5 100%" in out

    monkeypatch.setattr(rag_eval, "evaluate_retrieval", lambda search, **kwargs: _fake_result(0.5))
    code, out = _run(monkeypatch)
    assert code == 1
    assert "低于阈值" in out
    print("✓ 达标 / 未达标退出码正确")


def test_min_hit5_flag_changes_threshold(monkeypatch):
    """--min-hit5 可调阈值：同一结果 0.5 达标记 0、默认 0.8 时退出 1。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))
    monkeypatch.setattr(
        rag_knowledge_agent, "RAGKnowledgeAgent", lambda **kw: _FakeAgent()
    )
    monkeypatch.setattr(rag_eval, "evaluate_retrieval", lambda fn, **kwargs: _fake_result(0.5))

    code, out = _run(monkeypatch, min_hit5=0.5)
    assert code == 0, out
    code, out = _run(monkeypatch)
    assert code == 1 and "低于阈值 hit@5 >= 80%" in out

    code, out = _run(monkeypatch, as_json=True, min_hit5=0.6)
    payload = json.loads(out)
    assert payload["threshold"] == 0.6 and payload["ok"] is False
    code, out = _run(monkeypatch, as_json=True, min_hit5=0.4)
    assert json.loads(out)["ok"] is True
    print("✓ --min-hit5 调整达标阈值（文本 / JSON）")


def test_parse_eval_args(monkeypatch):
    assert cli._parse_eval_args([]) == (False, 0.8)
    assert cli._parse_eval_args(["--json"]) == (True, 0.8)
    assert cli._parse_eval_args(["--min-hit5", "0.5"]) == (False, 0.5)
    assert cli._parse_eval_args(["--min-hit5=1"]) == (False, 1.0)
    assert cli._parse_eval_args(["--json", "--min-hit5=0"]) == (True, 0.0)
    assert cli._parse_eval_args(["--min-hit5"]) is None
    assert cli._parse_eval_args(["--min-hit5", "1.1"]) is None
    assert cli._parse_eval_args(["--min-hit5", "-0.1"]) is None
    assert cli._parse_eval_args(["--min-hit5", "abc"]) is None
    # float() / argparse 都接受的省略写法：.8 / 1.
    assert cli._parse_eval_args(["--min-hit5", ".8"]) == (False, 0.8)
    assert cli._parse_eval_args(["--min-hit5", "1."]) == (False, 1.0)
    assert cli._parse_eval_args(["--min-hit5", "nan"]) is None
    assert cli._parse_eval_args(["--min-hit5", "1e-1"]) is None
    assert cli._parse_eval_args(["--min-hit5", "0_8"]) is None
    assert cli._parse_eval_args(["--bad"]) is None
    print("✓ eval 参数解析（阈值范围 / 缺值 / 未知参数）")


def test_eval_dispatch_passes_threshold(monkeypatch):
    calls = {}

    def fake_eval(**kwargs):
        calls.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "run_rag_eval_standalone", fake_eval)
    monkeypatch.setattr(
        sys, "argv", ["cli.py", "eval", "--json", "--min-hit5", "0.5"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls == {"as_json": True, "min_hit5": 0.5}

    monkeypatch.setattr(sys, "argv", ["cli.py", "eval", "--min-hit5", "2"])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2 and "用法" in buf.getvalue()
    print("✓ dispatch 层 eval 传递阈值 / 越界拒绝")


def test_hint_when_all_miss(monkeypatch):
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))
    monkeypatch.setattr(rag_knowledge_agent, "RAGKnowledgeAgent", lambda **kw: _FakeAgent())
    monkeypatch.setattr(rag_eval, "evaluate_retrieval", lambda search, **kwargs: _fake_result(0.0))
    code, out = _run(monkeypatch)
    assert code == 1
    assert "索引未加载" in out, "全部未命中时应提示可能是索引故障，而不是切分策略"
    print("✓ 全部未命中时提示索引故障")


def test_text_mode_shows_rag_eval_warning(monkeypatch):
    """文本模式必须展示 rag_eval 的多原因诊断（含 min_score），不能只归因切分。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))
    monkeypatch.setattr(
        rag_knowledge_agent, "RAGKnowledgeAgent", lambda **kw: _FakeAgent()
    )
    warning = (
        "没有命中任何评测题：请先确认知识库已初始化且片段数量正常，"
        "再检查 min_score 阈值是否过严"
    )
    monkeypatch.setattr(
        rag_eval,
        "evaluate_retrieval",
        lambda search, **kwargs: {**_fake_result(0.0), "warning": warning},
    )
    code, out = _run(monkeypatch)
    assert code == 1
    assert "min_score" in out, out
    assert "索引未加载" in out, "仍保留索引故障提示"
    print("✓ 文本模式展示评测 warning（含 min_score 归因）")


def test_empty_kb_guard_before_agent(monkeypatch):
    """空集合：在加载嵌入模型 / 构造 Agent 之前失败（与 Web 评测同口径）。"""
    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: {**_status(True, documents=0), "dimension": 512},
    )
    monkeypatch.setattr(
        knowledge_stats, "configured_dimension_mismatch", lambda dimension: None
    )
    constructed = []

    class _Agent:
        def __init__(self, **kwargs):
            constructed.append(kwargs)
            raise AssertionError("空库不应构造 Agent（会加载嵌入模型）")

    monkeypatch.setattr(rag_knowledge_agent, "RAGKnowledgeAgent", _Agent)
    code, out = _run(monkeypatch)
    assert code == 1
    assert "集合为空" in out, out
    assert constructed == []

    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 1
    assert payload["ok"] is False and payload["skipped"] is False
    assert payload["empty"] is True
    assert "集合为空" in payload["error"]
    assert constructed == []
    print("✓ 空集合在构造 Agent 前失败（文本 / JSON）")


def test_config_dimension_mismatch_precheck_before_agent(monkeypatch):
    """换模型未重建：CLI eval 在加载嵌入模型前按配置维度失败（与 kb 同口径）。"""
    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda: {**_status(True), "documents": 3, "dimension": 512},
    )
    monkeypatch.setattr(
        knowledge_stats, "configured_dimension_mismatch", lambda dimension: 1024
    )
    constructed = []

    class _Agent:
        def __init__(self, **kwargs):
            constructed.append(kwargs)
            raise AssertionError("维度不一致时不应构造 Agent（会加载嵌入模型）")

    monkeypatch.setattr(rag_knowledge_agent, "RAGKnowledgeAgent", _Agent)
    code, out = _run(monkeypatch)
    assert code == 1
    assert "维度" in out and "不一致" in out, out
    assert constructed == []

    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 1 and payload["dimension_mismatch"] is True
    assert payload["configured_dimension"] == 1024
    assert constructed == []
    print("✓ 维度预检先于 Agent 构造（文本 / JSON）")


def test_json_output(monkeypatch):
    """eval --json：成功 / 未达标 / 跳过 / 基础设施故障四种状态。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))
    monkeypatch.setattr(rag_knowledge_agent, "RAGKnowledgeAgent", lambda **kw: _FakeAgent())
    monkeypatch.setattr(rag_eval, "evaluate_retrieval", lambda search, **kwargs: _fake_result(1.0))

    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 0
    assert payload["ok"] is True and payload["skipped"] is False
    assert payload["hit5"] == 1.0 and payload["threshold"] == 0.8

    monkeypatch.setattr(rag_eval, "evaluate_retrieval", lambda search, **kwargs: _fake_result(0.5))
    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 1
    assert payload["ok"] is False and payload["hit5"] == 0.5

    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "知识库未初始化")
    )
    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 0
    assert payload["skipped"] is True and payload["ok"] is True

    monkeypatch.setattr(
        knowledge_stats, "knowledge_status", lambda: _status(False, "Fail connecting")
    )
    code, out = _run(monkeypatch, as_json=True)
    payload = json.loads(out)
    assert code == 1
    assert payload["ok"] is False and "Fail" in payload["reason"]
    # 统一失败字段：脚本按 .error 取原因，不必区分是哪个分支
    assert "Fail" in payload["error"]
    print("✓ eval --json 四种状态与退出码")


def test_threshold_display_does_not_contradict_itself(monkeypatch):
    """取整后得分与阈值相同（76.7% / 0.77）时不能输出「低于阈值 >= 77%」。"""
    monkeypatch.setattr(knowledge_stats, "knowledge_status", lambda: _status(True))
    monkeypatch.setattr(
        rag_knowledge_agent, "RAGKnowledgeAgent", lambda **kw: _FakeAgent()
    )
    monkeypatch.setattr(
        rag_eval, "evaluate_retrieval", lambda search, **kwargs: _fake_result(0.7667)
    )
    code, out = _run(monkeypatch, min_hit5=0.77)
    assert code == 1
    assert "hit@5 77%" in out
    assert "76.7%" in out and "阈值 0.77" in out, out
    assert "低于阈值 hit@5 >= 77%" not in out
    print("✓ eval 阈值显示撞车时升精度")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    import pytest

    for case in (
        test_skip_when_uninitialized,
        test_collection_missing_is_failure,
        test_failure_on_infra_error,
        test_failure_when_agent_init_raises,
        test_model_problem_precheck_before_empty_and_agent,
        test_model_problem_precheck_before_collection_missing,
        test_failure_when_agent_import_breaks,
        test_error_detail_is_redacted,
        test_failure_when_search_backend_raises,
        test_pass_and_fail_thresholds,
        test_min_hit5_flag_changes_threshold,
        test_threshold_display_does_not_contradict_itself,
        test_eval_dispatch_passes_threshold,
        test_hint_when_all_miss,
        test_text_mode_shows_rag_eval_warning,
        test_config_dimension_mismatch_precheck_before_agent,
        test_empty_kb_guard_before_agent,
        test_json_output,
        test_parse_eval_args,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    print("\n全部通过")
