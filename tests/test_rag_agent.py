#!/usr/bin/env python
"""
测试RAG知识库智能体

使用方法：
  # 先初始化知识库
  python scripts/init_knowledge_base.py

  # 然后运行测试
  python tests/test_rag_agent.py
"""
import asyncio
import json
import os
import sys
import time

import pytest

# 添加项目根目录到 Python 路径
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from agentscope.message import Msg

from agents.rag_knowledge_agent import RAGKnowledgeAgent
from config import LLM_CONFIG
from config_agentscope import create_chat_model, init_agentscope

requires_llm_key = pytest.mark.skipif(
    not LLM_CONFIG["api_key"],
    reason="需要真实模型密钥（LLM_API_KEY 或 config_local.API_KEY）；未配置时如实跳过",
)

# 真实模型质量评估（8 题里命中 ≥7）是概率性断言：同一份代码下模型偶发
# 答偏一题就让本机全量回归变红（CI 未配置密钥本就跳过）。改为显式开启：
# ALIGO_RUN_LLM_EVALS=1 时运行，其余场景跳过。
_runs_llm_eval = os.environ.get("ALIGO_RUN_LLM_EVALS", "").strip() == "1"
requires_llm_eval = pytest.mark.skipif(
    not _runs_llm_eval,
    reason="真实模型质量评估不参与常规回归（模型输出非确定性）；设 ALIGO_RUN_LLM_EVALS=1 启用",
)


@requires_llm_eval
@requires_llm_key
async def test_rag_agent():
    """测试RAG知识库智能体"""

    print("="*70)
    print("RAG知识库智能体测试")
    print("="*70)
    print()

    # 初始化
    print("初始化 AgentScope...")
    init_agentscope()
    print("✓ AgentScope initialized")
    print()

    print("创建模型...")
    model = create_chat_model()
    print("✓ 模型创建成功")
    print()

    print("创建RAG Knowledge Agent...")
    agent = RAGKnowledgeAgent(
        name="RAGKnowledgeAgent",
        model=model,
        collection_name="business_travel_knowledge",
        top_k=3,
    )

    if not agent.initialized:
        pytest.skip("RAG Agent 未初始化（请先运行初始化脚本）")

    print("✓ RAG Agent创建成功")
    stats = agent.get_stats()
    if stats["status"] == "success":
        print(f"   - 知识库文档数: {stats['total_documents']}")
        print(f"   - 存储路径: {stats['knowledge_base_path']}")
    print()

    # 测试用例 - 涵盖8个文档类别
    test_cases = [
        {
            "name": "住宿标准查询",
            "query": "北京出差的住宿标准是多少？",
            "expected": ["500", "一线"]
        },
        {
            "name": "报销规定查询",
            "query": "差旅费用应该在什么时候报销？",
            "expected": ["30", "天"]
        },
        {
            "name": "预订建议查询",
            "query": "机票应该提前多久预订比较好？",
            "expected": ["7", "14"]
        },
        {
            "name": "FAQ查询",
            "query": "出差可以携带家属吗？",
            "expected": ["不可以"]
        },
        {
            "name": "紧急情况查询",
            "query": "航班延误了应该怎么办？",
            "expected": ["改签", "凭证"]
        },
        {
            "name": "城市指南查询",
            "query": "北京有哪些机场？",
            "expected": ["首都", "大兴"]
        },
        {
            "name": "平台功能查询",
            "query": "阿里商旅平台有哪些功能？",
            "expected": ["申请", "预订"]
        },
        {
            "name": "环保建议查询",
            "query": "出差怎么做到环保？",
            "expected": ["高铁", "公共交通"]
        },
    ]

    passed = 0
    failed = 0
    total_time = 0

    for i, test_case in enumerate(test_cases, 1):
        print("\n" + "="*70)
        print(f"测试 {i}/{len(test_cases)}: {test_case['name']}")
        print("="*70)
        print(f"用户查询: {test_case['query']}")
        print()

        start_time = time.time()
        try:
            # 创建消息
            user_msg = Msg(name="User", content=test_case['query'], role="user")

            # 调用RAG Agent
            result = await agent(user_msg)

            # 解析结果
            result_data = json.loads(result.content)

            elapsed = time.time() - start_time
            total_time += elapsed

            # 显示结果
            status = result_data.get('status', 'unknown')
            print(f"【状态】{status}")
            print()

            if status == 'success':
                answer = result_data.get('answer', '')
                print("【AI回答】")
                print("-" * 60)
                print(answer)
                print("-" * 60)
                print()

                # 验证关键词
                found_keywords = [kw for kw in test_case.get('expected', []) if kw in answer]
                if found_keywords:
                    print(f"✓ 关键词验证通过: {', '.join(found_keywords)}")
                    success = True
                else:
                    print(f"⚠️  未找到预期关键词: {', '.join(test_case.get('expected', []))}")
                    success = False

                # 显示检索到的文档
                retrieved_docs = result_data.get('retrieved_documents', [])
                if retrieved_docs:
                    print(f"✓ 检索到 {len(retrieved_docs)} 篇参考文档")
                    for j, doc in enumerate(retrieved_docs, 1):
                        metadata = doc.get('metadata', {})
                        print(f"  [{j}] {metadata.get('title', 'Unknown')} ({metadata.get('category', 'N/A')})")

                print(f"\n⏱️  响应时间: {elapsed:.1f}秒")

                if success:
                    print("✅ 测试通过")
                    passed += 1
                else:
                    print("⚠️  测试未完全通过")
                    failed += 1

            else:
                error_msg = result_data.get('message', result_data.get('answer', ''))
                print(f"❌ 查询失败: {error_msg}")
                failed += 1

        except Exception as e:
            print(f"❌ 测试失败: {e}")
            import traceback
            traceback.print_exc()
            failed += 1

        print()

    # 打印统计
    print("\n" + "="*70)
    print("测试结果汇总")
    print("="*70)
    print(f"总测试数: {len(test_cases)}")
    print(f"✓ 通过: {passed} ({passed/len(test_cases)*100:.0f}%)")
    print(f"✗ 失败: {failed} ({failed/len(test_cases)*100:.0f}%)")
    # 汇总即结论：失败计数必须让测试失败（此前只打印，全部失败也判通过）
    assert failed == 0, f"{failed}/{len(test_cases)} 个 RAG 用例失败"
    assert passed == len(test_cases)
    print(f"平均响应时间: {total_time/len(test_cases):.1f}秒")
    print(f"总耗时: {total_time:.1f}秒")
    print("="*70)


def test_rag_query_extraction_falls_back_to_raw_query():
    """rewritten_query 缺失 / 为空 / null 时用原始提问检索。"""
    import importlib.util
    from pathlib import Path

    path = Path(project_root) / ".claude/skills/ask-question/script/agent.py"
    spec = importlib.util.spec_from_file_location("_test_ask_question_agent", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    extract = getattr(module, "extract_user_query")

    assert (
        extract(
            json.dumps({"context": {"rewritten_query": "", "user_query": "住宿标准是多少"}})
        )
        == "住宿标准是多少"
    )
    assert (
        extract(
            json.dumps({"context": {"rewritten_query": None, "user_query": "出差报销流程"}})
        )
        == "出差报销流程"
    )
    assert (
        extract(
            json.dumps(
                {"context": {"rewritten_query": "改写后问题", "user_query": "原始问题"}}
            )
        )
        == "改写后问题"
    )
    assert extract(json.dumps({"rewritten_query": "顶层改写"})) == "顶层改写"
    assert extract("直接提问") == "直接提问"
    assert extract("{不是JSON") == "{不是JSON"
    print("✓ RAG 使用原始提问兜底（空 / null 改写结果）")


def test_search_error_log_is_redacted(monkeypatch, caplog):
    """检索失败日志：本机库路径遮蔽、换行单行化（#965 同文件漏网的分支）。"""
    import contextlib
    import logging

    import utils.knowledge_admin as knowledge_admin

    agent = object.__new__(RAGKnowledgeAgent)
    agent.initialized = True
    agent.collection_name = "kb"

    class _Vector:
        def tolist(self):
            return [0.0]

    class _Embedding:
        def encode(self, _query):
            return _Vector()

    class _Client:
        def load_collection(self, _name):
            return None

        def search(self, **_kwargs):
            raise RuntimeError(
                "milvus lite failed at C:\\Users\\alice\\kb\\milvus_lite.db\n伪造日志行"
            )

    agent.embedding_model = _Embedding()
    agent._milvus_db_path = "kb-test"
    # milvus_client 是只读 property（每次从共享注册表取）：替换类定义所在
    # 模块命名空间里的工厂函数（技能模块由兼容层动态加载，不在 sys.modules）
    skill_globals = RAGKnowledgeAgent.search_knowledge.__globals__
    monkeypatch.setitem(skill_globals, "get_milvus_client", lambda _path: _Client())
    agent.top_k = 3
    agent._ensure_connection = lambda: None
    monkeypatch.setattr(knowledge_admin, "_read_lock", contextlib.nullcontext)

    with caplog.at_level(logging.ERROR):
        with pytest.raises(RuntimeError):
            agent.search_knowledge("住宿标准是多少", strict=True)
    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "alice" not in text, text
    assert "C:\\Users" not in text, text
    assert "<路径>" in text, text
    assert "\n" not in text and "\r" not in text, text
    print("✓ 检索失败日志已脱敏且单行化")


def test_strict_search_error_has_top_level_message():
    """strict 检索失败的错误载荷要带顶层 error/message，编排聚合才能展示原因。"""
    agent = object.__new__(RAGKnowledgeAgent)
    agent.name = "RAGKnowledgeAgent"
    agent.initialized = True

    def _boom(*args, **kwargs):
        raise RuntimeError("milvus locked")

    agent.search_knowledge = _boom
    # 绕过 AgentScope 需要完整实例 hook 的 reply 包装器，直接调用原始实现
    reply_impl = RAGKnowledgeAgent.reply.__wrapped__
    message = asyncio.run(
        reply_impl(agent, Msg(name="user", content="住宿标准是多少", role="user"))
    )
    payload = json.loads(message.content)
    assert payload["status"] == "error"
    assert payload.get("error"), "缺少顶层 error，编排聚合会丢弃原因"
    assert "milvus locked" in str(payload.get("message") or "")
    print("✓ strict 检索失败带顶层 error/message")


def test_skill_agent_anchors_model_to_repo_config_dir():
    """相对嵌入模型路径以 config 模块目录为首选锚点（不依赖技能脚本深度）。"""
    import importlib.util
    from pathlib import Path

    path = Path(project_root) / ".claude/skills/ask-question/script/agent.py"
    spec = importlib.util.spec_from_file_location(
        "_test_ask_question_agent_anchor", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    agent_cls = module.RAGKnowledgeAgent

    candidates = agent_cls._model_path_candidates(
        Path("data/models/bge-small-zh-v1.5")
    )
    expected_root = Path(project_root) / "data/models/bge-small-zh-v1.5"
    assert candidates[0] == expected_root, candidates[:2]
    # CWD 兜底在最后，且候选不重复
    assert candidates[-1] == Path.cwd() / "data/models/bge-small-zh-v1.5"
    print("✓ 相对模型路径以仓库 config 目录为首选锚点")


def test_skill_agent_model_candidates_strip_data_prefix(monkeypatch):
    """ALIGO_DATA_DIR / wheel 数据根已是 .../data：<数据根>/models 也要命中。"""
    import importlib.util
    import tempfile
    from pathlib import Path

    from utils import paths as paths_module

    path = Path(project_root) / ".claude/skills/ask-question/script/agent.py"
    spec = importlib.util.spec_from_file_location(
        "_test_ask_question_agent_data_root", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    agent_cls = module.RAGKnowledgeAgent

    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(paths_module, "default_data_root", lambda: Path(tmp))
        candidates = agent_cls._model_path_candidates(
            Path("data/models/bge-small-zh-v1.5")
        )
        expected = Path(tmp) / "models" / "bge-small-zh-v1.5"
        assert expected in candidates, candidates
    print("✓ RAG 技能候选包含 <数据根>/models（不重复拼 data）")


def test_grouped_missing_parts_listing_is_bounded():
    """declared parts 异常大时 missing_parts 有界，不把巨串注入 prompt。"""
    import importlib.util
    from pathlib import Path

    path = Path(project_root) / ".claude/skills/ask-question/script/agent.py"
    spec = importlib.util.spec_from_file_location(
        "_test_ask_question_agent_parts", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    docs = [
        {
            "id": "g1",
            "content": "分片一",
            "metadata": {"group": "g1", "part": 1, "parts": 100000},
            "distance": 0.9,
        }
    ]
    assembled = module.RAGKnowledgeAgent._assemble_grouped_documents(None, docs)
    missing = assembled[0]["metadata"]["missing_parts"]
    assert len(missing) < 300, len(missing)
    assert "共 99999 个缺失" in missing, missing
    print("✓ 缺失分片列表有界")


def test_ensure_connection_resets_only_with_cached_client(monkeypatch):
    """无缓存客户端（连接从未成功，例如库被其它进程占锁）时不 reset。

    reset 会清掉失败冷却并作废在途创建：占锁场景下每次调用都重新付出
    连接超时，且与真实原因无关。
    """
    globals_ = RAGKnowledgeAgent.search_knowledge.__globals__
    reset_calls = []

    class _Flaky:
        def __init__(self):
            self.calls = 0

        def has_collection(self, name):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("Open local milvus failed")
            return True

    flaky = _Flaky()
    monkeypatch.setitem(globals_, "get_milvus_client", lambda _p: flaky)
    monkeypatch.setitem(globals_, "reset_milvus_client", reset_calls.append)

    agent = object.__new__(RAGKnowledgeAgent)
    agent._milvus_db_path = "cooldown-kb/milvus_lite.db"
    agent.collection_name = "knowledge"

    monkeypatch.setitem(globals_, "has_cached_milvus_client", lambda _p: False)
    RAGKnowledgeAgent._ensure_connection(agent)
    assert reset_calls == [], "无缓存客户端时不得 reset（清冷却 / 作废在途创建）"

    monkeypatch.setitem(globals_, "has_cached_milvus_client", lambda _p: True)
    flaky = _Flaky()  # 第二段用新客户端：首次调用再失败一次
    RAGKnowledgeAgent._ensure_connection(agent)
    assert reset_calls == [agent._milvus_db_path], "持有坏客户端时照常重连"
    print("✓ _ensure_connection 仅在有缓存客户端时 reset")


_DIRECT_RUN_SKIP: dict[str, str] = {
}

if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    # @requires_llm_eval / @requires_llm_key 只是 pytest 收集期标记，
    # 直跑不会被拦截：实时模型评测默认跳过，显式开启且配置密钥才运行
    if _runs_llm_eval and LLM_CONFIG["api_key"]:
        try:
            asyncio.run(test_rag_agent())
        except pytest.skip.Exception as exc:
            # 用例内部（RAG Agent 未初始化）的 pytest.skip 在直跑中同样
            # 按跳过处理，而不是冒泡成 traceback
            print(f"已跳过实时模型评测（{exc}）")
    else:
        print(
            "已跳过实时模型评测（设 ALIGO_RUN_LLM_EVALS=1 且配置模型密钥后启用）"
        )
    print("\n测试完成！")
    test_grouped_missing_parts_listing_is_bounded()
    test_rag_query_extraction_falls_back_to_raw_query()
    test_skill_agent_anchors_model_to_repo_config_dir()
    _mp = pytest.MonkeyPatch()
    try:
        test_skill_agent_model_candidates_strip_data_prefix(_mp)
    finally:
        _mp.undo()
    test_strict_search_error_has_top_level_message()
    _mp3 = pytest.MonkeyPatch()
    try:
        test_ensure_connection_resets_only_with_cached_client(_mp3)
    finally:
        _mp3.undo()
    import _caplog_shim

    _mp2 = pytest.MonkeyPatch()
    _shim = _caplog_shim.CaplogShim()
    try:
        test_search_error_log_is_redacted(_mp2, _shim)
    finally:
        _mp2.undo()
        _shim.close()
