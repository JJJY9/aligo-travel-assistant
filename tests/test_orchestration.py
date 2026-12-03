#!/usr/bin/env python
"""
测试智能体协调系统
"""
import asyncio
import atexit
import json
import os
import shutil
import sys
import tempfile
import uuid
from datetime import datetime

import pytest

# 添加项目根目录到路径
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

# 每次运行使用独立的用户/会话命名空间，避免上一次运行残留的长期记忆影响本次结论
RUN_TAG = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}-{uuid.uuid4().hex[:8]}"
RUN_USER_ID = f"orchestration-check-{RUN_TAG}"
RUN_SESSION_ID = f"orchestration-session-{RUN_TAG}"
RUN_STORAGE_PATH = os.path.join(
    tempfile.gettempdir(), "chailv_test_memory", "orchestration", RUN_TAG
)


def _cleanup_run_storage() -> None:
    """本进程专属的 RUN_TAG 目录退出时删除，避免每次运行都留下记忆样本。"""
    shutil.rmtree(RUN_STORAGE_PATH, ignore_errors=True)
    # 父目录只在空时删除（其它 RUN_TAG / 并发运行不受影响）
    try:
        os.rmdir(os.path.dirname(RUN_STORAGE_PATH))
    except OSError:
        pass


atexit.register(_cleanup_run_storage)

from agentscope.message import Msg

from agents.event_collection_agent import EventCollectionAgent
from agents.information_query_agent import InformationQueryAgent
from agents.intention_agent import IntentionAgent
from agents.itinerary_planning_agent import ItineraryPlanningAgent
from agents.orchestration_agent import OrchestrationAgent
from agents.rag_knowledge_agent import RAGKnowledgeAgent
from config import LLM_CONFIG
from config_agentscope import create_chat_model, init_agentscope
from context.memory_manager import MemoryManager

requires_llm_key = pytest.mark.skipif(
    not LLM_CONFIG["api_key"],
    reason="需要真实模型密钥（LLM_API_KEY 或 config_local.API_KEY）；未配置时如实跳过",
)


@requires_llm_key
async def test_orchestration():
    """测试智能体协调系统"""
    print("=" * 70)
    print("智能体协调系统测试")
    print("=" * 70)
    print()

    # ========== 初始化 ==========
    print("[1] 初始化系统")
    print("-" * 60)

    # 初始化AgentScope
    init_agentscope()

    # 初始化模型
    model = create_chat_model()
    print("✓ 模型加载成功")

    # 初始化记忆管理器
    memory = MemoryManager(
        user_id=RUN_USER_ID,
        session_id=RUN_SESSION_ID,
        storage_path=RUN_STORAGE_PATH
    )
    print("✓ 记忆管理器初始化成功")

    # 初始化意图识别智能体
    intention_agent = IntentionAgent(
        name="IntentionAgent",
        model=model
    )
    print("✓ 意图识别智能体初始化成功")

    # 初始化子智能体
    agents = {
        "event_collection": EventCollectionAgent(
            name="EventCollectionAgent",
            model=model
        ),
        "itinerary_planning": ItineraryPlanningAgent(
            name="ItineraryPlanningAgent",
            model=model
        ),
        "information_query": InformationQueryAgent(
            name="InformationQueryAgent",
            model=model
        ),
        "rag_knowledge": RAGKnowledgeAgent(
            name="RAGKnowledgeAgent",
            model=model
        )
    }
    print(f"✓ {len(agents)} 个子智能体初始化成功")

    # 初始化协调器
    orchestrator = OrchestrationAgent(
        name="OrchestrationAgent",
        agent_registry=agents,
        memory_manager=memory
    )
    print("✓ 协调器初始化成功")
    print()

    # ========== 测试场景 1: 行程规划 ==========
    print("[2] 测试场景 1: 行程规划")
    print("-" * 60)

    user_query = "我要2月27日从上海去北京出差"
    print(f"用户输入: {user_query}")
    print()

    # 意图识别
    print("步骤 1: 意图识别")
    intention_msg = Msg(name="user", content=user_query, role="user")
    intention_result = await intention_agent.reply(intention_msg)

    try:
        intention_data = json.loads(intention_result.content)
        print(f"✓ 识别意图: {[i['type'] for i in intention_data.get('intents', [])]}")
        print(f"✓ 提取实体: {intention_data.get('key_entities', {})}")
        print(f"✓ 调度计划: {len(intention_data.get('agent_schedule', []))} 个智能体")
        print()
        assert intention_data.get("agent_schedule"), (
            "行程场景必须调度至少一个智能体"
        )
    except json.JSONDecodeError as e:
        print(f"✗ 意图识别失败: {e}")
        raise AssertionError(f"意图识别结果不是合法 JSON：{e}") from e

    # 智能体协调（与 CLI / Web 一致：先把用户消息写入记忆）
    memory.add_message("user", user_query)
    print("步骤 2: 智能体协调执行")
    orchestration_result = await orchestrator.reply(intention_result)
    memory.add_message("assistant", orchestration_result.content)

    try:
        result_data = json.loads(orchestration_result.content)
        print(f"✓ 执行状态: {result_data.get('status')}")
        print(f"✓ 执行智能体数: {result_data.get('agents_executed')}")
        print()

        # 显示每个智能体的结果
        for result in result_data.get("results", []):
            agent_name = result.get("agent_name")
            status = result.get("status")
            print(f"  • {agent_name}: {status}")

        print()
        assert result_data.get("results"), "编排结果必须包含子智能体执行记录"
        assert int(result_data.get("agents_executed") or 0) >= 1
    except json.JSONDecodeError as e:
        print(f"✗ 协调执行失败: {e}")
        raise AssertionError(f"编排结果不是合法 JSON：{e}") from e

    # ========== 测试场景 2: 信息查询 ==========
    print("[3] 测试场景 2: 信息查询")
    print("-" * 60)

    user_query = "北京的住宿标准是多少？"
    print(f"用户输入: {user_query}")
    print()

    # 意图识别
    intention_msg = Msg(name="user", content=user_query, role="user")
    intention_result = await intention_agent.reply(intention_msg)

    try:
        intention_data = json.loads(intention_result.content)
        print(f"✓ 识别意图: {[i['type'] for i in intention_data.get('intents', [])]}")
        print()
    except json.JSONDecodeError as e:
        print("✗ 意图识别失败")
        raise AssertionError(f"意图识别结果不是合法 JSON：{e}") from e

    # 智能体协调（与 CLI / Web 一致：先把用户消息写入记忆）
    memory.add_message("user", user_query)
    orchestration_result = await orchestrator.reply(intention_result)
    memory.add_message("assistant", orchestration_result.content)

    try:
        result_data = json.loads(orchestration_result.content)
        print(f"✓ 执行状态: {result_data.get('status')}")
        print(f"✓ 执行智能体数: {result_data.get('agents_executed')}")
        print()
    except json.JSONDecodeError as e:
        print("✗ 协调执行失败")
        raise AssertionError(f"编排结果不是合法 JSON：{e}") from e

    # ========== 测试记忆更新 ==========
    print("[4] 测试记忆更新")
    print("-" * 60)

    # 检查短期记忆
    full_context = memory.get_full_context()
    short_stats = full_context["short_term"]["statistics"]
    print(f"✓ 短期记忆: {short_stats['total_messages']} 条消息")
    recent = memory.short_term.get_recent_context(2)
    print(f"✓ 最近对话: {len(recent)} 条")
    print()
    # 两轮对话各写入 user + assistant：记忆更新不能是空操作
    assert short_stats["total_messages"] >= 4, "两轮对话应写入至少 4 条短期记忆"
    assert recent, "短期记忆必须能读回最近的对话"

    # ========== 完成 ==========
    print("=" * 70)
    print("✅ 所有测试通过！")
    print("=" * 70)


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    # @requires_llm_key 只对 pytest 收集生效：直跑必须自己守卫
    if not LLM_CONFIG["api_key"]:
        print("未配置模型密钥（LLM_API_KEY / config_local），跳过实时模型用例")
        raise SystemExit(0)
    asyncio.run(test_orchestration())
