"""
执行行程规划任务
处理用户的出差行程规划需求
"""
import asyncio
import json
import sys
from pathlib import Path

# Add project root to sys.path：脚本位于 .claude/skills/plan-trip/script/，
# 仓库根是第 5 层父目录（parents[0] 是 script 目录）；此前后退 4 层得到的是
# .claude，直接运行脚本会在 import config 处 ModuleNotFoundError。
# 只有确认祖先目录是 aligo 源码根才插入：ALIGO_SKILLS_DIR 可指向仓库外
# 的技能树，盲目 insert(0) 会把宿主项目的模块放到导入路径最前。
project_root = Path(__file__).resolve().parents[4]
if (
    (project_root / "utils" / "paths.py").is_file()
    and (project_root / "config_agentscope.py").is_file()
    and str(project_root) not in sys.path
):
    sys.path.insert(0, str(project_root))

# Windows 中文 locale 下重定向 / 管道时 stdout 是 GBK：脚本里的 ✓ / ❌
# 会抛 UnicodeEncodeError 让直跑整体失败，统一切 UTF-8
from utils.console import configure_stdio

configure_stdio(probe_stdin=False)

# 与校验层同一活动键归一（activities / schedule / 安排 / 计划 / time_slots）
from utils.itinerary_validation import RENDER_ACTIVITY_KEYS, day_activities

from agentscope.message import Msg

import config

# Import from absolute paths
import config_agentscope
from agents.intention_agent import IntentionAgent
from agents.orchestration_agent import OrchestrationAgent

LLM_CONFIG = config.LLM_CONFIG
init_agentscope = config_agentscope.init_agentscope
create_chat_model = config_agentscope.create_chat_model

# Import agents
import importlib.util


def load_agent_module(skill_name, agent_class_name):
    """Dynamically load agent module from skill directory"""
    # Navigate from current file's location to the skills directory
    # Current: /path/to/shanglv/.claude/skills/plan-trip/script/plan_trip_execution.py
    # Target: /path/to/shanglv/.claude/skills/<skill_name>/script/agent.py
    current_file = Path(__file__).resolve()
    skills_dir = current_file.parent.parent.parent  # Go up to .claude/skills/
    agent_path = skills_dir / skill_name / "script" / "agent.py"

    if not agent_path.exists():
        raise FileNotFoundError(f"Agent file not found: {agent_path}")

    spec = importlib.util.spec_from_file_location(f"{skill_name}_agent", agent_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, agent_class_name)


def _extract_itinerary(result_data):
    """从编排结果中提取成功的行程（不依赖聚合状态）。

    ``partial_failure`` 时行程本身仍可能成功——例如调度里出现未注册技能、
    或信息查询类子任务失败；整体降级不能把已经拿到的行程一并丢掉。
    """
    if not isinstance(result_data, dict):
        return None
    results = result_data.get("results")
    if not isinstance(results, list):
        return None
    for agent_result in results:
        if not isinstance(agent_result, dict):
            continue
        if agent_result.get("agent_name") != "itinerary_planning":
            continue
        # 该条被判失败时 data 里仍可能有兜底的「行程规划/待完善」空行程：
        # 只看 itinerary 真值会把失败包装成成功（main 打印「规划完成」并
        # 渲染空行程），必须按条目状态过滤。缺 status 的旧形状按成功兼容
        status = str(agent_result.get("status") or "success").lower()
        if status != "success":
            continue
        data = agent_result.get("data")
        if (
            isinstance(data, dict)
            and data.get("itinerary")
            and not data.get("error")
        ):
            return data
    return None


async def plan_trip(user_query: str):
    """
    行程规划主流程

    Args:
        user_query: 用户输入的行程需求

    Returns:
        dict: 行程规划结果
    """
    # 初始化 AgentScope
    init_agentscope()

    # 创建模型：与 Web / CLI 共用同一工厂（stream=False + generate_kwargs）。
    # 直接构造 OpenAIChatModel 默认走流式，当前依赖组合下首个流块即崩；
    # temperature / max_tokens 作为构造顶层参数也会被静默忽略
    model = create_chat_model()

    print("✓ 模型初始化完成")

    # 创建用户消息
    user_msg = Msg(name="user", content=user_query, role="user")

    # 1. 意图识别
    print("\n[步骤 1/3] 正在识别意图...")
    intention_agent = IntentionAgent(name="IntentionAgent", model=model)
    intention_result = await intention_agent.reply(user_msg)
    intention_data = json.loads(intention_result.content)

    # intents 的元素可能是字符串（模型把对象数组写成了字符串列表）
    raw_intents = intention_data.get("intents")
    intent_names = (
        [
            str(item.get("type"))
            for item in raw_intents
            if isinstance(item, dict) and item.get("type")
        ]
        if isinstance(raw_intents, list)
        else []
    )
    print(f"✓ 识别到意图: {', '.join(intent_names) or '（未识别）'}")
    print(f"✓ 改写后的查询: {intention_data.get('rewritten_query', user_query)}")

    # 2. 加载子智能体
    print("\n[步骤 2/3] 正在加载智能体...")
    EventCollectionAgent = load_agent_module("event-collection", "EventCollectionAgent")
    ItineraryPlanningAgent = load_agent_module("plan-trip", "ItineraryPlanningAgent")

    # 创建智能体实例
    event_agent = EventCollectionAgent(name="EventCollectionAgent", model=model)
    itinerary_agent = ItineraryPlanningAgent(name="ItineraryPlanningAgent", model=model)

    # 创建协调器并注册智能体
    orchestrator = OrchestrationAgent(
        name="OrchestrationAgent",
        agent_registry={
            "event_collection": event_agent,
            "itinerary_planning": itinerary_agent
        }
    )

    print("✓ 智能体加载完成")

    # 3. 执行协调流程
    print("\n[步骤 3/3] 正在生成行程规划...")
    orchestration_input = Msg(
        name="user",
        content=json.dumps(intention_data, ensure_ascii=False),
        role="user"
    )

    # 无 memory_manager 时编排层拿不到本轮原话：显式传入，否则改写后的
    # query 丢「必去 / 预算」等口语约束，校验层只看得到天数
    orchestration_result = await orchestrator.reply(
        orchestration_input, user_query=user_query
    )
    result_data = json.loads(orchestration_result.content)

    extracted = _extract_itinerary(result_data)
    if extracted is not None:
        print("✓ 行程规划完成")
    else:
        # partial_failure / 解析失败时不能宣称完成：下方会打印完整结果
        print("⚠ 行程规划未生成有效行程，请查看下方结果中的错误信息")
    return extracted if extracted is not None else result_data


async def main() -> int:
    """主函数：成功返回 0，未生成有效行程 / 抛异常返回 1（供 CI / 包装脚本判成败）。"""
    user_query = "我从3月11日从北京出发，在杭州出差一周，3月18日返回北京，帮我安排行程"

    print("=" * 60)
    print("Aligo 行程规划系统")
    print("=" * 60)
    print(f"\n用户需求: {user_query}\n")

    try:
        result = await plan_trip(user_query)

        print("\n" + "=" * 60)
        print("行程规划结果")
        print("=" * 60)
        print(json.dumps(result, ensure_ascii=False, indent=2))

        # 格式化输出行程（模型可能返回非标准形状：逐层做类型防御，
        # 不能让展示逻辑的 KeyError / TypeError 把成功结果报成「规划失败」）
        itinerary = result.get("itinerary") if isinstance(result, dict) else None
        ok = (
            isinstance(result, dict)
            and isinstance(itinerary, dict)
            and bool(itinerary)
            and not result.get("error")
        )
        if isinstance(itinerary, dict):
            print()
            print("=" * 60)
            print(f"【{itinerary.get('title', '行程规划')}】")
            print("=" * 60)
            print(f"总行程: {itinerary.get('duration', 'N/A')}")
            print(f"路线: {itinerary.get('route', 'N/A')}")
            print()

            # 每日行程
            daily_plans = itinerary.get("daily_plans") or []
            if isinstance(daily_plans, dict):
                daily_plans = list(daily_plans.values())
            if not isinstance(daily_plans, list):
                daily_plans = []
            for day_plan in daily_plans:
                if not isinstance(day_plan, dict):
                    continue
                print(
                    f"Day {day_plan.get('day', '?')} - {day_plan.get('date', 'N/A')} "
                    f"({day_plan.get('city', 'N/A')})"
                )
                print(f"主题: {day_plan.get('theme', 'N/A')}")
                print()

                activities = day_activities(
                    day_plan, RENDER_ACTIVITY_KEYS, keep_raw=True
                )
                for activity in activities:
                    if not isinstance(activity, dict):
                        continue
                    print(
                        f"  [{activity.get('time', 'N/A')}] "
                        f"{activity.get('location') or activity.get('title') or activity.get('name') or 'N/A'}"
                    )
                    print(f"  {activity.get('description', 'N/A')}")
                    if activity.get("transport"):
                        print(f"  交通: {activity['transport']}")
                    print()

                # 用餐信息
                meals = day_plan.get("meals")
                meals = meals if isinstance(meals, dict) else {}
                if meals:
                    print("  用餐:")
                    if meals.get("lunch"):
                        print(f"    午餐: {meals['lunch']}")
                    if meals.get("dinner"):
                        print(f"    晚餐: {meals['dinner']}")
                    print()

            # 注意事项
            notes = itinerary.get("notes") or []
            if isinstance(notes, str):
                notes = [notes]
            if not isinstance(notes, list):
                notes = []
            if notes:
                print("注意事项:")
                for note in notes:
                    print(f"  • {note}")
                print()

            # 预算
            if itinerary.get("estimated_budget"):
                print(f"预计费用: {itinerary['estimated_budget']}")

        if not ok:
            print("\n⚠ 行程规划未生成有效行程（退出码 1）")
        return 0 if ok else 1

    except Exception as e:
        # 异常文本可能含上游回显的 API Key / base_url 凭据与本机路径：
        # 直跑脚本的输出常进 CI / cron 日志，按仓库统一口径先脱敏
        from utils.log_redact import redact_paths

        print(f"\n❌ 规划失败: {redact_paths(e)}")
        import traceback

        tb_text = "".join(traceback.format_exception(type(e), e, e.__traceback__))
        print(redact_paths(tb_text), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
