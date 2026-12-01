#!/usr/bin/env python
"""
测试意图识别智能体

使用方法：
  conda activate base  # 先激活conda环境
  python tests/test_intention_agent.py
"""
import asyncio
import json
import os
import sys

# 添加项目根目录到 Python 路径
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

try:
    import agentscope
    print(f"AgentScope: {agentscope.__version__}")
    print("=" * 70)
    print()
except ImportError as e:
    print("❌ AgentScope 未安装或路径不正确")
    print(f"错误: {e}")
    print()
    print("解决方案：")
    print("1. 打开新终端")
    print("2. 运行: conda activate base")
    print("3. 运行: python tests/test_intention_agent.py")
    print()
    print("或者使用绝对路径:")
    print("  /opt/miniconda3/bin/python tests/test_intention_agent.py")
    print("=" * 70)
    sys.exit(1)

import pytest
from agentscope.message import Msg
from config import LLM_CONFIG
from config_agentscope import create_chat_model, init_agentscope

from agents.intention_agent import IntentionAgent

requires_llm_key = pytest.mark.skipif(
    not LLM_CONFIG["api_key"],
    reason="需要真实模型密钥（LLM_API_KEY 或 config_local.API_KEY）；未配置时如实跳过",
)


@requires_llm_key
async def test_intention_agent():
    """测试意图识别智能体的各种场景"""

    # 初始化AgentScope
    print("初始化 AgentScope...")
    try:
        init_agentscope()
    except Exception as e:
        print(f"❌ 初始化失败: {e}")
        import traceback
        traceback.print_exc()
        pytest.fail(f"AgentScope 初始化失败: {e}")

    # 创建模型配置
    print("创建模型...")
    try:
        model = create_chat_model()
        print("✓ 模型创建成功")
    except Exception as e:
        print(f"❌ 模型创建失败: {e}")
        import traceback
        traceback.print_exc()
        pytest.fail(f"模型创建失败: {e}")

    # 创建意图识别智能体
    print("创建意图识别智能体...")
    try:
        agent = IntentionAgent(
            name="IntentionAgent",
            model=model
        )
        print("✓ Agent 创建成功")
    except Exception as e:
        print(f"❌ Agent 创建失败: {e}")
        import traceback
        traceback.print_exc()
        pytest.fail(f"意图识别 Agent 创建失败: {e}")

    # 测试用例
    test_cases = [
        {
            "name": "行程规划",
            "query": "我要从北京去上海出差3天"
        },
        {
            "name": "偏好收集",
            "query": "我的家在杭州，我喜欢住汉庭酒店"
        },
        {
            "name": "个性化需求",
            "query": "我要大机型，靠窗座位"
        },
        {
            "name": "信息查询",
            "query": "上海的天气怎么样？"
        },
    ]

    failures: list[str] = []
    for i, test_case in enumerate(test_cases, 1):
        print("\n" + "="*70)
        print(f"测试 {i}: {test_case['name']}")
        print("="*70)
        print(f"用户查询: {test_case['query']}")
        print()

        try:
            # 创建消息
            user_msg = Msg(name="User", content=test_case['query'], role="user")

            # 调用意图识别 (async)
            result = await agent(user_msg)

            # 解析JSON结果
            result_data = json.loads(result.content)

            # 显示结果
            display_result(result_data)
        except Exception as e:
            print(f"❌ 测试失败: {e}")
            failures.append(f"{test_case['name']}: {e}")
            import traceback
            traceback.print_exc()

        print()

    assert not failures, f"以下用例失败: {failures}"


def display_result(result):
    """格式化显示结果"""

    # 推理过程
    if result.get("reasoning"):
        print("【推理过程】")
        print("-" * 60)
        print(result["reasoning"])
        print("-" * 60)
        print()

    # 识别的意图
    intents = result.get("intents", [])
    if intents:
        print("【识别的意图】")
        for intent in intents:
            intent_type = intent.get("type", "未知")
            confidence = intent.get("confidence", 0)
            description = intent.get("description", "")
            reason = intent.get("reason", "")
            print(f"  • {intent_type} (置信度: {confidence:.2f})")
            if description:
                print(f"    说明: {description}")
            if reason:
                print(f"    原因: {reason}")
        print()

    # 关键实体
    entities = result.get("key_entities", {})
    if entities and any(entities.values()):
        print("【提取的关键实体】")
        for key, value in entities.items():
            if value and value != f"{key}（如果有）":  # 过滤掉模板文本
                print(f"  • {key}: {value}")
        print()

    # 标准化查询
    rewritten = result.get("rewritten_query")
    if rewritten:
        print("【智能Query改写】")
        print(f"  {rewritten}")
        print()

    # 智能体调度计划
    schedule = result.get("agent_schedule", [])
    if schedule:
        print("【智能体调度计划】")
        for agent in schedule:
            agent_name = agent.get("agent_name") or agent.get("agent_type")  # 兼容两种命名
            priority = agent.get("priority", 0)
            reason = agent.get("reason", "")
            expected_output = agent.get("expected_output", "")
            print(f"  {priority}. {agent_name}")
            if reason:
                print(f"     原因: {reason}")
            if expected_output:
                print(f"     期望输出: {expected_output}")
        print()


def test_prompt_includes_year_rollover_rule():
    """意图提示词与事项收集同口径：无年份月日已过去取明年。"""
    import inspect

    from agents import intention_agent

    source = inspect.getsource(intention_agent)
    assert "今年已经过去" in source, "提示词未声明已过去的月日顺延明年"
    assert "取明年" in source
    print("✓ 意图提示词声明「已过去月日顺延明年」")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_prompt_includes_year_rollover_rule()
    # @requires_llm_key 只对 pytest 收集生效：直跑必须自己守卫
    if not LLM_CONFIG["api_key"]:
        print("未配置模型密钥（LLM_API_KEY / config_local），跳过实时模型用例")
        raise SystemExit(0)
    print("="*70)
    print("意图识别智能体测试")
    print("="*70)
    print()

    asyncio.run(test_intention_agent())

    print("\n" + "="*70)
    print("测试完成！")
    print("="*70)
