"""Personal Agent 意图评测（v2.0）。

把 ``IntentionAgent`` 跑在分层评测用例上：每条用例只做意图识别，预测
``agent_schedule`` 归一为标准智能体名集合，再用 ``utils.eval_harness``
的规则验收（意图集合完全匹配；答案关键词不参与，纯意图评测）。
"""

from __future__ import annotations

import json
from typing import Any, Sequence

from agentscope.message import Msg

from utils.agent_names import canonical_agent_name
from utils.eval_harness import run_eval


def case_message(case: dict[str, Any]) -> Msg:
    """把评测用例包装成意图智能体的输入消息。

    必须与线上入口同形：CLI / Web / plan-trip 技能喂给 ``IntentionAgent``
    的都是用户原话（自然语言最后一条 user 消息），``reply`` 对单条 Msg
    直接把 content 当【用户Query】。此前这里包装成子智能体契约的 JSON
    信封（context / previous_results），评测 prompt 与生产不一致，Pass@1
    不可比。

    ``base_query`` 是去掉「（第 N 次确认）」唯一化后缀后的自然问句：评测
    输入必须与线上同形，重复用例的后缀只用于标识。
    """
    query = str(case.get("base_query") or case.get("query") or "")
    return Msg(name="user", content=query, role="user")


def _degraded_reasoning_prefix() -> str:
    """意图智能体降级结果的 reasoning 前缀（延迟导入避免拉起重型依赖）。"""
    try:
        from agents.intention_agent import DEFAULT_INTENT_REASONING_PREFIX

        return DEFAULT_INTENT_REASONING_PREFIX
    except Exception:  # noqa: BLE001 - 导入失败时退回同文案字面量
        return "意图识别出错，使用默认策略"


def prediction_from_intention_content(content: object) -> dict[str, Any]:
    """从意图智能体输出解析预测：标准名去重列表 + 空答案。

    解析失败 / 结构非法时带 ``error`` 标记：空意图集合与问候类用例的
    期望集合相等，若继续按「空意图」计分会把模型输出故障误判为通过。

    真实 ``IntentionAgent`` 从不把解析失败抛给调用方：它会把 JSON 解析
    失败、调度缺失 / 类型非法、调度条目全部未知统一兜底成
    ``_default_intent_result``（默认 ``information_query``）再返回合法
    JSON。只看 JSON 形状会把这类降级当成真实预测（模型持续输出垃圾时
    仍按 information_query 类用例计分），因此按 ``reasoning`` 前缀识别
    降级并同样标记 ``error``。
    """
    try:
        data = json.loads(str(content or ""))
    except (json.JSONDecodeError, ValueError):
        data = None
    if isinstance(data, dict):
        reasoning = str(data.get("reasoning") or "").lstrip()
        if reasoning.startswith(_degraded_reasoning_prefix()):
            return {
                "intents": [],
                "answer": "",
                "error": "意图识别降级为默认调度",
            }
    schedule = data.get("agent_schedule") if isinstance(data, dict) else None
    if not isinstance(schedule, list):
        return {
            "intents": [],
            "answer": "",
            "error": "意图输出解析失败",
        }
    intents: list[str] = []
    for item in schedule:
        if not isinstance(item, dict):
            continue
        name = str(item.get("agent_name") or "").strip()
        if not name:
            continue
        canonical = canonical_agent_name(name)
        if canonical and canonical not in intents:
            intents.append(canonical)
    return {"intents": intents, "answer": ""}


def _validate_case_ids(cases: Sequence[Any]) -> None:
    """预测按 id 对齐：缺失 / 重复 id 会让多条用例串用同一预测。

    非对象条目交给 ``run_eval`` 逐条判「用例无效」（坏用例隔离），但
    字典用例必须带非空且唯一的 id，否则 Pass@1 会静默失真。
    """
    keys: list[str] = []
    for case in cases:
        if not isinstance(case, dict):
            continue
        case_id = case.get("id")
        key = "" if case_id is None else str(case_id)
        if not key:
            raise ValueError("评测用例缺少 id，预测无法按 id 对齐")
        keys.append(key)
    if len(set(keys)) != len(keys):
        raise ValueError("评测用例 id 重复，预测无法按 id 对齐")


async def collect_intent_predictions(
    cases: Sequence[dict[str, Any]],
    intention_agent: Any,
) -> dict[str, dict[str, Any]]:
    """逐条调用意图智能体，返回 ``{case_id: prediction}``。"""
    selected = list(cases)
    _validate_case_ids(selected)
    predictions: dict[str, dict[str, Any]] = {}
    failed = 0
    resilience: Any = None
    for case in selected:
        if not isinstance(case, dict):
            failed += 1
            predictions[f"__invalid_{len(predictions)}"] = {
                "intents": [],
                "answer": "",
                "error": "用例不是对象",
            }
            continue
        try:
            if resilience is None:
                # 延迟导入：评测命令不应在 import 阶段拉起整个配置/重试栈
                from config import RESILIENCE_CONFIG
                from utils.llm_resilience import retry_with_backoff

                resilience = (RESILIENCE_CONFIG, retry_with_backoff)
            rc, retry_with_backoff = resilience

            async def _reply_once(case: dict[str, Any] = case) -> Any:
                return await intention_agent.reply(case_message(case))

            # 单条瞬时 429 / 超时不能直接记为「预测失败」污染 Pass@1：
            # 只对可重试错误退避重试（与生产同口径），上限 2 次避免持续
            # 故障时把评测总时长放大到 3 倍以上
            response = await retry_with_backoff(
                _reply_once,
                max_retries=min(int(rc.get("max_retries", 3)), 2),
                base_delay_sec=float(rc.get("retry_base_delay_sec", 1.0)),
                max_delay_sec=float(rc.get("retry_max_delay_sec", 30.0)),
            )
        except Exception as exc:  # noqa: BLE001 - 单条失败不能中止整批评测
            failed += 1
            predictions[str(case.get("id"))] = {
                "intents": [],
                "answer": "",
                "error": f"预测异常：{type(exc).__name__}",
            }
            continue
        prediction = prediction_from_intention_content(
            getattr(response, "content", None)
        )
        if prediction.get("error"):
            # 解析失败 / 降级同样计入失败：模型持续输出不可用内容时
            # 不能被「全部失败」保护看成正常评测（Pass@1 会虚高）
            failed += 1
        predictions[str(case.get("id"))] = prediction
    if selected and failed == len(selected):
        # 全部失败（密钥失效 / 网关整体不可用 / 模型持续输出不可解析内容
        # 被兜底成默认调度）不是「模型能力 0 分」：交给 CLI 的既有失败
        # 分支，避免 min_pass=0.0 时把故障算成达标
        raise RuntimeError(f"全部 {failed} 条评测预测失败")
    return predictions


def evaluate_intent_predictions(
    cases: Sequence[dict[str, Any]],
    predictions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """只按意图集合验收（答案关键词清空，不做 Judge）。"""
    _validate_case_ids(cases)
    intent_cases: list[dict[str, Any]] = []
    for case in cases:
        if not isinstance(case, dict):
            # 非对象条目交给 run_eval/_case_problem 判「用例无效」，
            # 不能在 dict(case) 处抛异常中止整批评测
            intent_cases.append(case)
            continue
        intent_case = dict(case)
        intent_case["required_keywords"] = []
        intent_case["forbidden_keywords"] = []
        intent_cases.append(intent_case)
    missing_prediction = {
        "intents": [],
        "answer": "",
        "error": "未收集到预测",
    }

    def _predict(case: Any) -> dict[str, Any]:
        if not isinstance(case, dict):
            return {}
        return predictions.get(str(case.get("id"))) or dict(missing_prediction)

    return run_eval(intent_cases, _predict)
