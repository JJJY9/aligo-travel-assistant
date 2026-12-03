"""
测试事项收集智能体（无需 API Key，用确定性假模型驱动）

覆盖：
1. 偏好值为字符串时 prompt 保持完整（Issue #2 回归：不被 ', '.join 拆成单字）
2. 偏好值为列表时正常拼接
3. 正常提取流程与结果解析

运行：python tests/test_event_collection_agent.py
"""
import asyncio
import importlib.util
import json
import os
import sys

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from agentscope.message import Msg


def _load_agent_class():
    """与 LazyAgentRegistry 一致，从 .claude/skills 动态加载"""
    path = os.path.join(project_root, ".claude", "skills", "event-collection", "script", "agent.py")
    spec = importlib.util.spec_from_file_location("skills.event_collection.agent", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.EventCollectionAgent


def _load_agent_module():
    """加载技能模块本体（直接调用私有归一函数做白盒测试）。"""
    path = os.path.join(project_root, ".claude", "skills", "event-collection", "script", "agent.py")
    spec = importlib.util.spec_from_file_location(
        "skills.event_collection.agent.module_probe", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _CaptureModel:
    """记录 prompt 并返回固定 JSON 的确定性假模型（测试替身）"""

    def __init__(self, response_text: str):
        self.response_text = response_text
        self.prompts: list[str] = []

    async def __call__(self, messages):
        self.prompts.append(messages[-1]["content"])

        class _Resp:
            pass

        resp = _Resp()
        resp.text = self.response_text
        return resp


def _reply(agent):
    payload = json.dumps({
        "context": {
            "rewritten_query": "我要从北京去上海出差3天",
            "user_preferences": {
                "home_location": "北京朝阳区",
                "hotel_brands": "万豪酒店和希尔顿",
                "airlines": ["国航", "东航"],
            },
        }
    }, ensure_ascii=False)
    return asyncio.run(agent.reply(Msg(name="Orchestrator", content=payload, role="user")))


def test_string_preference_not_split():
    """Issue #2 回归：字符串偏好不能被拆成单字"""
    agent_class = _load_agent_class()
    model = _CaptureModel('{"origin": "北京", "destination": "上海", "duration_days": 3, "missing_info": []}')
    agent = agent_class(name="EventCollectionAgent", model=model)
    _reply(agent)

    prompt = model.prompts[0]
    assert "万豪酒店和希尔顿" in prompt, "字符串偏好应保持完整"
    assert "万, 豪" not in prompt, "字符串偏好被拆成了单字（Issue #2 复现）"
    print("✓ 字符串偏好保持完整")


def test_list_preference_joined():
    """列表偏好应拼接为 国航, 东航"""
    agent_class = _load_agent_class()
    model = _CaptureModel('{"origin": "北京", "destination": "上海", "missing_info": []}')
    agent = agent_class(name="EventCollectionAgent", model=model)
    _reply(agent)

    prompt = model.prompts[0]
    assert "国航, 东航" in prompt, "列表偏好应以 ', ' 拼接"
    print("✓ 列表偏好正常拼接")


def test_prompt_states_past_month_day_rolls_to_next_year():
    """提示词传达 normalize_date 的产品口径：无年份月日已过去取明年。"""
    from utils.clock import now as clock_now

    agent_class = _load_agent_class()
    model = _CaptureModel('{"origin": "北京", "missing_info": []}')
    agent = agent_class(name="EventCollectionAgent", model=model)
    _reply(agent)
    prompt = model.prompts[0]
    assert "今年已经过去" in prompt, prompt[-1200:]
    assert "明年" in prompt
    assert str(clock_now().year + 1) in prompt, "应显式注入明年的年份"
    print("✓ 事项收集提示词声明「已过去月日顺延明年」")


def test_result_parsed():
    """正常提取流程：假模型返回的 JSON 能被解析并返回"""

    # 说明：这里用确定性假模型替代真实 LLM（无需 API Key 与网络）。
    # 假模型只负责返回固定 JSON，被测的是真实的 EventCollectionAgent.reply
    # 与 prompt 组装逻辑，因此断言仍落在生产代码上。
    agent_class = _load_agent_class()
    model = _CaptureModel('{"origin": "北京", "destination": "上海", "duration_days": 3, "missing_info": []}')
    agent = agent_class(name="EventCollectionAgent", model=model)
    result = json.loads(_reply(agent).content)
    assert result["origin"] == "北京"
    assert result["destination"] == "上海"
    assert result["duration_days"] == 3
    print("✓ 提取结果解析正常")


def test_user_query_preferred_over_whole_context():
    """rewritten_query 缺失时优先用户本轮原话，不能把整段上下文当事项描述。"""
    agent_class = _load_agent_class()
    model = _CaptureModel(json.dumps({"events": []}, ensure_ascii=False))
    agent = agent_class(name="EventCollectionAgent", model=model)
    payload = json.dumps(
        {
            "context": {
                "user_query": "下周一从北京去杭州出差",
                "user_preferences": {},
                "recent_dialogue": [
                    {"role": "assistant", "content": "上一轮助手的无关建议ABCDEFG"}
                ],
            }
        },
        ensure_ascii=False,
    )
    asyncio.run(agent.reply(Msg(name="Orchestrator", content=payload, role="user")))
    prompt = model.prompts[0]
    assert "下周一从北京去杭州出差" in prompt
    assert "无关建议ABCDEFG" not in prompt, "不能把 recent_dialogue 整段注入事项描述"
    print("✓ 事项收集优先用户原话（不注入整段上下文）")


def test_non_object_payload_does_not_crash():
    """顶层 / context 非对象时按纯文本处理（.get 的 AttributeError 曾绕过 JSONDecodeError 兜底）。"""
    agent_class = _load_agent_class()
    model = _CaptureModel('{"origin": "北京", "missing_info": []}')
    agent = agent_class(name="EventCollectionAgent", model=model)
    for payload in ("[1, 2, 3]", "42", '"纯文本输入"', '{"context": null}'):
        out = asyncio.run(
            agent.reply(Msg(name="x", content=payload, role="user"))
        )
        data = json.loads(out.content)
        assert data.get("origin") == "北京", f"payload={payload} 未正常走提取流程"
    print("✓ 非对象 payload 不崩溃")


def test_reply_none_returns_valid_content():
    """reply(None) 的返回内容必须是 agentscope 合法类型，且为空结果。"""
    reply = asyncio.run(_load_agent_class()(model=None).reply(None))
    assert isinstance(reply.content, str)
    assert json.loads(reply.content) == {}
    print("✓ reply(None) 返回合法空 JSON")


def test_normalize_result_dates_anchors_ranges():
    """起止月日作为一个区间归一：进行中的行程不能被拆成明年 / 倒置。"""
    module = _load_agent_module()
    from utils import clock

    original = clock.today
    try:
        clock.today = lambda: __import__("datetime").date(2026, 11, 30)
        result = module._normalize_result_dates(
            {"start_date": "11月28号", "end_date": "12月2号"}
        )
        assert result["start_date"] == "2026-11-28", result
        assert result["end_date"] == "2026-12-02", result

        result = module._normalize_result_dates(
            {"start_date": "12月5号", "end_date": "12月10号"}
        )
        assert result["start_date"] == "2026-12-05", result
        assert result["end_date"] == "2026-12-10", result

        result = module._normalize_result_dates(
            {"start_date": "2026年3月4日", "end_date": "3月6日"}
        )
        assert result["start_date"] == "2026-03-04", result
        assert result["end_date"] == "2026-03-06", result
    finally:
        clock.today = original
    print("✓ 事项起止日期按区间整体归一")


def test_normalize_event_date_rejects_truncated_iso():
    """2026-11-100 不能被静默改写成 2026-11-10。"""
    module = _load_agent_module()
    assert module._normalize_event_date("2026-11-100") is None
    assert module._normalize_event_date("2026-11-10") == "2026-11-10"
    # 未补零日号 + 时间按日期归一；多一位日号 + 时间仍拒绝
    assert module._normalize_event_date("2026-12-1 09:00") == "2026-12-01"
    assert (
        module._normalize_event_date("2026年12月1日 09:00") == "2026-12-01"
    )
    assert module._normalize_event_date("2026-11-100 09:00") is None
    print("✓ 事项日期拒绝截断改写")


def test_event_collection_sentinel_prompt_echo_rejected():
    """逐字回显 prompt 输出示例（哨兵占位值）不能被当成真实提取。"""
    agent_class = _load_agent_class()
    module = _load_agent_module()
    echo = json.dumps(module._PROMPT_EXAMPLE_EVENT, ensure_ascii=False)
    model = _CaptureModel(echo)
    agent = agent_class(name="EventCollectionAgent", model=model)
    data = json.loads(_reply(agent).content)
    assert data.get("error"), data
    rendered = json.dumps(data, ensure_ascii=False)
    assert "出发城市" not in rendered and "目的城市" not in rendered, rendered
    print("✓ 事项 prompt 示例回显被拒绝")


def test_event_collection_partial_prompt_echo_stripped():
    """部分回显时哨兵占位字段被清空，真实字段保留。"""
    agent_class = _load_agent_class()
    model = _CaptureModel(
        json.dumps(
            {
                "destination": "杭州",
                "start_date": "YYYY-MM-DD",
                "end_date": "YYYY-MM-DD",
                "summary": "一句话摘要",
            },
            ensure_ascii=False,
        )
    )
    agent = agent_class(name="EventCollectionAgent", model=model)
    data = json.loads(_reply(agent).content)
    assert data.get("destination") == "杭州", data
    assert not data.get("start_date"), data
    assert not data.get("end_date"), data
    assert not data.get("summary"), data
    rendered = json.dumps(data, ensure_ascii=False)
    assert "YYYY-MM-DD" not in rendered, rendered
    print("✓ 事项部分回显占位字段被清空")


def test_missing_info_dict_shapes_are_declaration():
    """字段对象 / 裸映射 dict 形态的 missing_info 与展示层同口径。"""
    module = _load_agent_module()
    echo = (
        '{"origin": "北京", "destination": "北京", "start_date": "2026-02-27", '
        '"duration_days": 1, "extracted_count": 7}'
    )
    for missing in (
        {"field": "出发地"},
        [{"field": "出发地"}, {"name": "目的地"}],
        {"出发地": "未提供"},
    ):
        terminal = json.dumps(
            {
                "origin": None,
                "destination": None,
                "start_date": None,
                "end_date": None,
                "duration_days": None,
                "return_location": None,
                "trip_purpose": None,
                "missing_info": missing,
                "summary": "未提供",
            },
            ensure_ascii=False,
        )
        data = module._select_event_result(f"{echo}\n{terminal}")
        rendered = json.dumps(data, ensure_ascii=False)
        assert "北京" not in rendered and "2026-02-27" not in rendered, (
            missing,
            data,
        )
    print("✓ 事项 missing_info 对象 / 映射形态被识别")


def test_missing_synonyms_contradict_substantive():
    """「无法确定目的地 / 目的地不详」等口语变体同样判缺失矛盾。"""
    module = _load_agent_module()
    echo = (
        '{"origin": "北京", "destination": "北京", "start_date": "2026-02-27", '
        '"duration_days": 1, "extracted_count": 7}'
    )
    for phrase in (
        "无法确定目的地",
        "目的地不详",
        "不确定目的地",
        "目的地不确定",
        "无法确定出发地",
        "出发地不详",
    ):
        terminal = json.dumps(
            {"missing_info": [phrase], "summary": "未提供"},
            ensure_ascii=False,
        )
        data = module._select_event_result(f"{echo}\n{terminal}")
        rendered = json.dumps(data, ensure_ascii=False)
        assert "北京" not in rendered and "2026-02-27" not in rendered, (
            phrase,
            data,
        )
    print("✓ 事项缺失声明口语变体判矛盾")


def test_event_value_rejects_invisible_only():
    """仅不可见 / 控制字符的字段与空白同口径视为未提供。"""
    module = _load_agent_module()
    assert module._has_event_value("​") is False
    assert module._has_event_value("\x01") is False
    assert module._has_event_value("北京") is True
    assert module._has_event_value("​北京") is True
    print("✓ 事项字段空值口径（含不可见字符）")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_string_preference_not_split()
    test_list_preference_joined()
    test_prompt_states_past_month_day_rolls_to_next_year()
    test_result_parsed()
    test_user_query_preferred_over_whole_context()
    test_non_object_payload_does_not_crash()
    test_reply_none_returns_valid_content()
    test_normalize_result_dates_anchors_ranges()
    test_normalize_event_date_rejects_truncated_iso()
    test_event_collection_sentinel_prompt_echo_rejected()
    test_event_collection_partial_prompt_echo_stripped()
    test_missing_info_dict_shapes_are_declaration()
    test_missing_synonyms_contradict_substantive()
    test_event_value_rejects_invisible_only()
    print("\n全部通过")
