"""行程约束校验测试（纯 Python，无需模型 / Milvus）。

覆盖：需求提取（预算 / 必去项 / 天数）、五项校验、问题格式化。

运行：python tests/test_itinerary_validation.py
"""
import os
import sys

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.itinerary_validation import (
    extract_requirements,
    format_issues,
    validate_itinerary,
)


def test_extract_requirements_budget_must_see_duration():
    """从自然语言里提取预算、必去项（含「和」拆分）与天数。"""
    requirements = extract_requirements(
        "下周三去杭州玩3天，预算5000元，一定要去西湖和灵隐寺逛逛"
    )
    assert requirements["budget"] == 5000
    assert requirements["duration_days"] == 3
    assert "西湖" in requirements["must_see"]
    assert "灵隐寺" in requirements["must_see"]
    print("✓ 需求提取：预算 / 必去项 / 天数")


def test_extract_requirements_wan_and_chinese_duration():
    """万元预算与中文天数归一。"""
    requirements = extract_requirements("预算 2 万元，玩三天，必去故宫")
    assert requirements["budget"] == 20000
    assert requirements["duration_days"] == 3
    assert requirements["must_see"] == ["故宫"]
    print("✓ 万元预算 / 中文天数")


def test_date_day_is_not_duration_and_dates_drive_day_count():
    """「3月4日」的「4日」不是天数；起止日期完整时按日期算天数。"""
    requirements = extract_requirements("3月4日出发去杭州玩3天")
    assert requirements["duration_days"] == 3
    requirements = extract_requirements(
        "",
        {
            "start_date": "2026-03-04",
            "end_date": "2026-03-06",
            "duration_days": 5,
        },
    )
    assert requirements["duration_days"] == 3, "应按起止日期算天数（含首尾）"
    print("✓ 日期不再被当作天数，起止日期决定天数")


def test_budget_does_not_cross_clause_punctuation():
    """预算关键词不能越过逗号 / 句号去匹配后面无关的金额。"""
    assert "budget" not in extract_requirements("预算还没定，酒店 500 元")
    assert extract_requirements("预算大概是5000元")["budget"] == 5000
    print("✓ 预算提取不跨标点")


def test_must_see_trims_duration_and_budget_fragments():
    """必去项捕获里的天数 / 预算片段要截掉，不能变成完整地名。"""
    requirements = extract_requirements("必去西湖玩3天，预算5000元")
    assert requirements["must_see"] == ["西湖"], requirements
    requirements = extract_requirements("想去故宫预算5000")
    assert requirements["must_see"] == ["故宫"], requirements
    assert requirements["budget"] == 5000
    print("✓ 必去项截掉天数 / 预算片段")


def test_must_see_skips_narrative_and_preserves_connector_names():
    """「北京旅游」「景点有哪些」不是地名；颐和园 / 和平饭店不能被拆坏。"""
    assert extract_requirements("我想去北京旅游")["must_see"] == ["北京"]
    assert "must_see" not in extract_requirements("北京必去景点有哪些")
    assert extract_requirements("想去颐和园")["must_see"] == ["颐和园"]
    assert extract_requirements("必去和平饭店")["must_see"] == ["和平饭店"]
    assert extract_requirements("必去颐和园和圆明园")["must_see"] == [
        "颐和园",
        "圆明园",
    ]
    print("✓ 必去项保护连接字地名并过滤叙述词")


def test_must_see_strips_destination_and_purpose():
    """出行目的（北京出差）不是景点；城市前缀后的景点保留。"""
    requirements = extract_requirements(
        "想去北京出差3天", {"destination": "北京市"}
    )
    assert "must_see" not in requirements, requirements
    requirements = extract_requirements(
        "想去杭州西湖游玩", {"destination": "杭州市"}
    )
    assert requirements["must_see"] == ["西湖"], requirements
    print("✓ 必去项剥离城市前缀与出行目的")


def test_budget_does_not_cross_enumeration_punctuation():
    """顿号 / 冒号后的分项金额不能被当成总预算。"""
    assert "budget" not in extract_requirements(
        "预算还没定、酒店500元左右"
    )
    assert "budget" not in extract_requirements("费用：交通500，住宿600")
    assert extract_requirements("预算：5000元")["budget"] == 5000
    print("✓ 预算不跨顿号 / 冒号")


def test_must_see_only_checks_daily_plans():
    """备注里提到的地名不算已安排：必须出现在每日行程里。"""
    itinerary = {
        "notes": "本行程参考雷峰塔夜景攻略",
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "09:00-12:00", "title": "西湖"}
                ],
            }
        ],
    }
    issues = validate_itinerary(itinerary, {"must_see": ["雷峰塔"]})
    assert [issue["code"] for issue in issues] == ["must_see_missing"], issues
    print("✓ 必去项只核对每日安排")


def test_validate_passes_for_consistent_plan():
    """天数、时间、预算、必去项、费用一致时无问题。"""
    itinerary = {
        "estimated_budget": 900,
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "09:00-12:00", "title": "西湖", "cost": 600},
                    {"time": "13:00-17:00", "title": "灵隐寺", "cost": 300},
                ],
            }
        ],
    }
    requirements = {
        "duration_days": 1,
        "budget": 1000,
        "must_see": ["西湖", "灵隐寺"],
    }
    assert validate_itinerary(itinerary, requirements) == []
    print("✓ 合规行程五项校验通过")


def test_validate_detects_all_five_checks():
    """天数 / 时间冲突 / 预算 / 必去项 / 费用异常都能被检出。"""
    itinerary = {
        "estimated_budget": 5000,
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "09:00-12:00", "title": "西湖", "cost": 1000},
                    {"time": "11:00-13:00", "title": "灵隐寺", "cost": -5},
                    {"time": "15:00-09:00", "title": "夜游", "cost": 100},
                ],
            }
        ],
    }
    requirements = {
        "duration_days": 2,
        "budget": 1000,
        "must_see": ["雷峰塔"],
    }
    issues = validate_itinerary(itinerary, requirements)
    codes = {issue["code"] for issue in issues}
    assert {
        "day_count_mismatch",
        "time_conflict",
        "invalid_time_range",
        "budget_exceeded",
        "must_see_missing",
        "cost_anomaly",
        "cost_mismatch",
    } <= codes, issues
    assert "雷峰塔" in format_issues(issues)
    print("✓ 五项校验：天数 / 时间 / 预算 / 必去项 / 费用")


def test_validate_handles_empty_and_unknown_shapes():
    """空行程 / 非对象输入返回明确问题而不是抛异常。"""
    assert validate_itinerary(None) [0]["code"] == "missing_itinerary"
    assert validate_itinerary({})[0]["code"] == "missing_daily_plans"
    assert validate_itinerary({"daily_plans": []})[0]["code"] == "missing_daily_plans"
    print("✓ 空行程 / 非法形状的兜底")


def test_must_see_enumeration_with_separators():
    """顿号 / 逗号枚举的必去项全部捕获（此前只取第一个）。"""
    requirements = extract_requirements(
        "去杭州玩3天，必去西湖、灵隐寺、雷峰塔，预算5000元"
    )
    assert requirements["budget"] == 5000, requirements
    assert requirements["must_see"] == ["西湖", "灵隐寺", "雷峰塔"], requirements
    # 同一句里的千分位预算不能把「10,000」拆成幽灵必去项「000元」
    mixed = extract_requirements(
        "去杭州玩3天，必去西湖、灵隐寺和雷峰塔，预算10,000元"
    )
    assert mixed["budget"] == 10000, mixed
    assert mixed["must_see"] == ["西湖", "灵隐寺", "雷峰塔"], mixed
    plan = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "09:00-11:00", "title": "西湖", "cost": 1000}
                ],
                "estimated_budget": 1000,
            }
        ]
    }
    issues = validate_itinerary(plan, requirements)
    assert any(issue["code"] == "must_see_missing" for issue in issues), issues
    print("✓ 顿号枚举的必去项全部参与校验")


def test_must_see_ignores_negated_places():
    """「不想去 / 不太想去 / 不一定要去」里的地点不是必去项。"""
    assert extract_requirements("我不想去西湖，想去灵隐寺")["must_see"] == ["灵隐寺"]
    assert "must_see" not in extract_requirements("不太想去西湖")
    assert "must_see" not in extract_requirements("不一定要去西湖")
    # 正向的强烈意愿不能被否定词误伤
    assert extract_requirements("我太想去西湖了")["must_see"] == ["西湖"]
    print("✓ 否定语境的地点不算必去项")


def test_budget_supports_thousands_separators():
    """预算支持千分位（逗号 / 空格 / 全角逗号），且不跨并列数字拼接。"""
    assert extract_requirements("预算10,000元")["budget"] == 10000
    assert extract_requirements("预算 10 000 元")["budget"] == 10000
    assert extract_requirements("预算1，500元")["budget"] == 1500
    assert extract_requirements("预算5000，住宿另算3000")["budget"] == 5000
    print("✓ 预算支持千分位且不跨并列数字")


def test_fee_number_supports_wan_and_thousands():
    """费用字段的数值支持万单位与千分位。"""
    from utils.itinerary_validation import _number

    assert _number("约1.5万元") == 15000
    assert _number("10,000元") == 10000
    assert _number("1.2万") == 12000
    # k / w 单位与用户输入侧同口径：不能被静默缩小 1000~10000 倍
    assert _number("5k元") == 5000
    assert _number("约1.5k元") == 1500
    assert _number("2w元") == 20000
    assert _number("1.2w") == 12000
    # 科学计数法整体识别：5e3 不能被拆成 5 与 3
    assert _number("5e3元") == 5000
    assert _number("1E4元") == 10000
    assert _number(None) is None
    print("✓ 费用数值支持万 / k / w / 科学计数法")


def test_activities_accepts_mapping_and_schedule_key():
    """键→活动字典与 schedule 键的安排同样参与时间冲突检查。"""
    requirements = {"duration_days": 1}
    mapping_plan = {
        "daily_plans": [
            {
                "day": 1,
                "activities": {
                    "morning": {"time": "09:00-11:00", "title": "西湖"},
                    "late": {"time": "10:00-12:00", "title": "灵隐寺"},
                },
            }
        ]
    }
    issues = validate_itinerary(mapping_plan, requirements)
    assert any(issue["code"] == "time_conflict" for issue in issues), issues
    schedule_plan = {
        "daily_plans": [
            {
                "day": 1,
                "schedule": [
                    {"time": "09:00-11:00", "title": "A", "cost": 1000},
                    {"time": "10:00-12:00", "title": "B", "cost": 1000},
                ],
            }
        ]
    }
    issues = validate_itinerary(schedule_plan, requirements)
    assert any(issue["code"] == "time_conflict" for issue in issues), issues
    print("✓ activities 字典 / schedule 键参与校验")


def test_must_see_strips_admin_suffix_and_leading_particles():
    """杭州市 + 西湖 / 杭州市西湖：按行政后缀归一；疑问助词不当地名。"""
    req = extract_requirements(
        "去杭州市出差3天，必去杭州市西湖", {"destination": "杭州市"}
    )
    assert req.get("must_see") == ["西湖"], req
    req = extract_requirements(
        "去杭州玩3天，必去西湖的哪些景点", {"destination": "杭州"}
    )
    assert req.get("must_see") == ["西湖"], req
    # 整座城市不是景点
    assert "must_see" not in extract_requirements(
        "去北京市出差2天，必去北京市", {"destination": "北京市"}
    )
    print("✓ 行政后缀归一与前置助词清洗")


def test_text_duration_skips_ordinals_and_ranges():
    """「第一天」「5日到7日」不是行程总天数。"""
    from utils.itinerary_validation import _text_duration

    assert _text_duration("第一天去西湖，第二天去灵隐寺") is None
    assert _text_duration("5日到7日去杭州") is None
    assert _text_duration("玩3天") == 3
    print("✓ 序数 / 日期区间不算行程天数")


def test_negation_lookalikes_are_positive():
    """「特别 / 分别 / 别人 / 迫不及待」里的别 / 不是否定词。"""
    assert extract_requirements("特别想去西湖")["must_see"] == ["西湖"]
    assert extract_requirements("分别想去西湖和故宫")["must_see"] == ["西湖", "故宫"]
    assert extract_requirements("别人都想去西湖")["must_see"] == ["西湖"]
    assert extract_requirements("我迫不及待想去西湖")["must_see"] == ["西湖"]
    assert extract_requirements("特别别错过西湖")["must_see"] == ["西湖"]
    # 否定契约不能被放宽
    assert "must_see" not in extract_requirements("不想去西湖")
    assert "must_see" not in extract_requirements("不太想去西湖")
    assert "must_see" not in extract_requirements("不一定要去西湖")
    assert extract_requirements("不想去西湖，特别想去故宫")["must_see"] == ["故宫"]
    print("✓ 否定词近似词不再误杀必去项")


def test_budget_prefers_total_and_handles_units():
    """显式预算优先于分项费用；小数 / 千 / k / 中文数字 / 区间按上限。"""
    assert extract_requirements("去杭州玩2天，酒店费用800，预算3000")["budget"] == 3000
    assert (
        extract_requirements("去杭州玩2天，路上花费2小时，预算3000")["budget"]
        == 3000
    )
    assert extract_requirements("预算1.5万元")["budget"] == 15000
    assert extract_requirements("预算0.8万")["budget"] == 8000
    assert extract_requirements("预算3千")["budget"] == 3000
    assert extract_requirements("预算5k")["budget"] == 5000
    assert extract_requirements("预算一万")["budget"] == 10000
    assert extract_requirements("预算三千元")["budget"] == 3000
    assert extract_requirements("预算5000-8000元")["budget"] == 8000
    # 区间第二段与第一段同一单位口径：k / w 单位不能丢上限
    assert extract_requirements("预算5k-8k")["budget"] == 8000
    assert extract_requirements("预算1w-2w")["budget"] == 20000
    assert extract_requirements("预算5-8k")["budget"] == 8000
    assert extract_requirements("预算3人分摊5000元")["budget"] == 5000
    assert "budget" not in extract_requirements("花费2小时")
    assert "budget" not in extract_requirements("费用：交通500，住宿600")
    print("✓ 预算：总量优先、单位 / 小数 / 区间")


def test_must_see_suffix_triggers_and_connectors():
    """后置触发词（都要去 / 必须去）与「或」连接词都能提取。"""
    assert extract_requirements("想去西湖或者故宫")["must_see"] == ["西湖", "故宫"]
    assert extract_requirements("去杭州玩3天，西湖、灵隐寺都要去")[
        "must_see"
    ] == ["西湖", "灵隐寺"]
    assert extract_requirements("西湖和灵隐寺一定要去")["must_see"] == [
        "西湖",
        "灵隐寺",
    ]
    assert extract_requirements("故宫必须去")["must_see"] == ["故宫"]
    assert extract_requirements("去杭州玩3天，必去外滩不能错过")[
        "must_see"
    ] == ["外滩"]
    # 后置触发词只在地名与句读之间成立
    assert "must_see" not in extract_requirements("周末都要去爬山")
    assert "must_see" not in extract_requirements("西湖、灵隐寺不一定要去")
    assert "must_see" not in extract_requirements("北京必去景点有哪些")
    # 「不一定都要去」命中的是「都要去」、捕获段以「不一定」结尾：整句是
    # 否定语境，不能产出「西湖灵隐寺不一定」这类假必去项
    assert "must_see" not in extract_requirements("去杭州，西湖灵隐寺不一定都要去")
    assert "must_see" not in extract_requirements("这些景点不一定都要去")
    assert "must_see" not in extract_requirements("去杭州，西湖、灵隐寺不一定都要去")
    # 「到X后」前缀按已知目的地剥离，不把城市与介词收进景点名
    assert extract_requirements("到杭州后西湖、灵隐寺都要去", {"destination": "杭州"})[
        "must_see"
    ] == ["西湖", "灵隐寺"]
    # 守卫只锚定结尾：「大唐不夜城」这类真实地名不能被当成否定
    assert extract_requirements("大唐不夜城都要去")["must_see"] == ["大唐不夜城"]
    print("✓ 后置触发词 /「或」连接词提取")


def test_must_see_cleans_fillers_and_action_suffixes():
    """「顺便去 / 再去 / 也不」与「看夜景」等动作不进入必去项。"""
    assert extract_requirements(
        "我想去北京出差，顺便去故宫", {"destination": "北京"}
    )["must_see"] == ["故宫"]
    assert extract_requirements("想去西湖，再去故宫")["must_see"] == ["西湖", "故宫"]
    assert extract_requirements("必去外滩看夜景")["must_see"] == ["外滩"]
    assert extract_requirements("我想去西湖也不想去灵隐寺")["must_see"] == ["西湖"]
    assert extract_requirements("必须去故宫，别的随意")["must_see"] == ["故宫"]
    print("✓ 必去项清洗分句连接词与动作后缀")


def test_must_see_long_enumeration_not_truncated():
    """超过 24 字的枚举不能截断成半个地名。"""
    requirements = extract_requirements(
        "去杭州玩3天，必去西湖、灵隐寺、雷峰塔、千岛湖、宋城、西溪湿地、河坊街",
        {"destination": "杭州"},
    )
    assert requirements["must_see"] == [
        "西湖",
        "灵隐寺",
        "雷峰塔",
        "千岛湖",
        "宋城",
        "西溪湿地",
        "河坊街",
    ], requirements
    print("✓ 长枚举的必去项完整保留")


def test_duration_fraction_week_and_play_prefix():
    """小数天数向上取整；周单位换算；优先「玩 N 天」。"""
    assert extract_requirements("去杭州出差1.5天")["duration_days"] == 2
    assert extract_requirements("玩一周")["duration_days"] == 7
    assert extract_requirements("玩两周")["duration_days"] == 14
    assert extract_requirements("往返路上2天，在杭州玩3天")["duration_days"] == 3
    assert extract_requirements("", {"duration_days": "7"})["duration_days"] == 7
    assert extract_requirements("", {"duration_days": "7天"})["duration_days"] == 7
    assert "duration_days" not in extract_requirements("", {"duration_days": True})
    assert "duration_days" not in extract_requirements("周末")
    print("✓ 小数 / 周 / 字符串天数")


def test_must_see_checks_activity_identity_only():
    """主题 / 备注 / 描述里提到的地名不算「已安排」。"""
    plan = {
        "daily_plans": [
            {
                "day": 1,
                "theme": "西湖一日游",
                "notes": "因闭馆未去灵隐寺",
                "activities": [],
            }
        ]
    }
    codes = {
        issue["code"]
        for issue in validate_itinerary(plan, {"must_see": ["西湖", "灵隐寺"]})
    }
    assert codes == {"must_see_missing"}, codes
    plan_ok = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "09:00-11:00", "location": "西湖", "description": "游览"}
                ],
            }
        ]
    }
    assert validate_itinerary(plan_ok, {"must_see": ["西湖"]}) == []
    plan_desc = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {
                        "time": "09:00-11:00",
                        "location": "某公园",
                        "description": "如时间充裕可去雷峰塔",
                    }
                ],
            }
        ]
    }
    assert any(
        issue["code"] == "must_see_missing"
        for issue in validate_itinerary(plan_desc, {"must_see": ["雷峰塔"]})
    )
    print("✓ 必去项只核对活动身份字段")


def test_time_range_cross_midnight_and_dashes():
    """跨午夜时间合法；次日 / 24:00 / 全角连接符可解析。"""
    from utils.itinerary_validation import _parse_time_range

    assert _parse_time_range("22:00-02:00") == (1320, 120)
    assert _parse_time_range("14:00-次日02:00") == (840, 1560)
    assert _parse_time_range("22:00-24:00") == (1320, 1440)
    assert _parse_time_range("09:00–12:00") == (540, 720)
    assert _parse_time_range("09:00～12:00") == (540, 720)
    plan = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "22:00-02:00", "title": "夜班火车"},
                    {"time": "09:00-10:00", "title": "早餐"},
                ],
            }
        ]
    }
    assert validate_itinerary(plan, {}) == []
    bad = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [{"time": "15:00-09:00", "title": "夜游"}],
            }
        ]
    }
    assert any(
        issue["code"] == "invalid_time_range"
        for issue in validate_itinerary(bad, {})
    )
    overlap = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "20:00-次日01:00", "title": "甲"},
                    {"time": "23:00-次日00:30", "title": "乙"},
                ],
            }
        ]
    }
    assert any(
        issue["code"] == "time_conflict"
        for issue in validate_itinerary(overlap, {})
    )
    print("✓ 跨午夜时间区间与连接符")


def test_number_prefers_amount_over_quantity():
    """「2人共500元」取金额而非人数；区间取上限。"""
    from utils.itinerary_validation import _number

    assert _number("2人共500元") == 500
    assert _number("门票2张共120元") == 120
    assert _number("人均300元共900元") == 900
    assert _number("约3000-5000元") == 5000
    assert _number("约1.5万元") == 15000
    assert _number("-5") == -5
    plan = {
        "estimated_budget": 500,
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "09:00-10:00", "title": "A", "cost": "2人共500元"}
                ],
            }
        ],
    }
    assert validate_itinerary(plan, {}) == []
    print("✓ 费用数字优先取带单位的金额")


def test_cn_number_place_value_semantics():
    """中文金额按位值解析：两千五=2500、一万五=15000、三千零五十=3050。"""
    from utils.itinerary_validation import _cn_number

    assert _cn_number("两千五") == 2500
    assert _cn_number("一千五") == 1500
    assert _cn_number("一万五") == 15000
    assert _cn_number("三千零五十") == 3050
    assert _cn_number("一百零五") == 105
    assert _cn_number("一万零五") == 10005
    assert _cn_number("十二") == 12
    assert _cn_number("一百二十三") == 123
    assert _cn_number("三千") == 3000
    assert _cn_number("一万") == 10000
    assert extract_requirements("去杭州出差3天，预算两千五")["budget"] == 2500
    assert extract_requirements("预算一万五千元")["budget"] == 15000
    assert extract_requirements("预算三千零五十元")["budget"] == 3050
    print("✓ 中文金额位值解析")


def test_itemized_cost_is_not_total_budget():
    """机票 / 酒店等分项花费不能被当成整趟预算上限。"""
    assert "budget" not in extract_requirements("机票花费2000，帮我规划3天杭州行程")
    assert "budget" not in extract_requirements("酒店花费800，预算还没定")
    assert "budget" not in extract_requirements("住宿费用800")
    assert "budget" not in extract_requirements("门票费用600")
    assert "budget" not in extract_requirements("人均花费800")
    assert extract_requirements("总花费5000，机票2000")["budget"] == 5000
    assert extract_requirements("全程费用5000")["budget"] == 5000
    # 显式预算仍优先于任何分项
    assert extract_requirements("酒店费用800，预算3000")["budget"] == 3000
    print("✓ 分项花费不当作总预算")


def test_activity_phrases_are_not_must_see():
    """「想去爬山 / 泡温泉 / 吃火锅」等动作诉求不是必去景点。"""
    for query in (
        "周末想去爬山",
        "想去泡温泉",
        "想去逛街",
        "想去滑雪",
        "想去看升旗",
        "想去吃火锅",
        "想去听演唱会",
    ):
        assert "must_see" not in extract_requirements(query), query
    # 真实地名仍保留，动作后缀从地名剥离
    assert extract_requirements("想去西湖")["must_see"] == ["西湖"]
    assert extract_requirements("想去颐和园爬山")["must_see"] == ["颐和园"]
    assert extract_requirements("必去外滩看夜景")["must_see"] == ["外滩"]
    print("✓ 动作诉求不进入必去项")


def test_long_must_see_enumeration_beyond_200_chars():
    """超过 200 字符的必去项枚举不能被静默截断。"""
    names = [f"甲{i:02d}园林" for i in range(1, 50)]
    query = "去北京玩5天，必去" + "、".join(names)
    assert len("、".join(names)) > 200
    assert extract_requirements(query)["must_see"] == names
    print("✓ 超长必去项枚举完整保留")


def test_extract_requirements_handles_numeric_overflow():
    """超长数字 / 中文数字串不能让约束提取抛异常。"""
    assert extract_requirements("玩" + "9" * 400 + ".5天") == {}
    assert extract_requirements("玩" + "十" * 2000 + "天") == {}
    assert extract_requirements("玩" + "9" * 5000 + "天") == {}
    # 正向回归：合法数字不受长度上限误杀
    assert extract_requirements("玩1.5天")["duration_days"] == 2
    assert extract_requirements("玩三天")["duration_days"] == 3
    assert extract_requirements("预算一万")["budget"] == 10000
    print("✓ 超长数字串不抛异常")


def test_out_of_range_time_reported_invalid():
    """25:00 / 10:99 等越界时刻要报 invalid_time_range，不能静默跳过。"""
    plan = {
        "daily_plans": [
            {
                "activities": [
                    {"time": "25:00-26:00", "title": "越界A"},
                    {"time": "10:99-11:99", "title": "越界B"},
                ]
            }
        ]
    }
    codes = [issue["code"] for issue in validate_itinerary(plan, {})]
    assert codes.count("invalid_time_range") == 2, codes
    # 22:00-24:00 仍是合法写法；无 time / 未支持写法不报
    assert validate_itinerary(
        {"daily_plans": [{"activities": [{"time": "22:00-24:00"}]}]}, {}
    ) == []
    assert validate_itinerary(
        {"daily_plans": [{"activities": [{"title": "上午自由活动"}]}]}, {}
    ) == []
    print("✓ 越界时刻报 invalid_time_range")


def test_cross_midnight_spill_compared_with_next_day():
    """前一天 22:00-02:00 与次日 01:00 起的活动真实重叠，必须报冲突。"""
    plan = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [{"time": "22:00-02:00", "title": "夜班火车"}],
            },
            {
                "day": 2,
                "activities": [{"time": "01:00-03:00", "title": "接驳车"}],
            },
        ]
    }
    issues = validate_itinerary(plan, {})
    assert any(
        issue["code"] == "time_conflict" and "跨午夜" in issue["message"]
        for issue in issues
    )
    # 次日 02:30 才开始：尾巴已结束，不报冲突
    plan_ok = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [{"time": "22:00-02:00", "title": "夜班火车"}],
            },
            {
                "day": 2,
                "activities": [{"time": "02:30-03:30", "title": "接驳车"}],
            },
        ]
    }
    assert not any(
        issue["code"] == "time_conflict"
        for issue in validate_itinerary(plan_ok, {})
    )
    print("✓ 跨午夜活动与次日比较")


def test_relative_offsets_are_not_duration():
    """「3天后 / 3天前 / 一周后」是出发偏移，不是行程天数。"""
    from utils.itinerary_validation import _text_duration

    assert _text_duration("3天后去杭州") is None
    assert _text_duration("3天前去过杭州") is None
    assert _text_duration("一周后去杭州") is None
    assert _text_duration("3天之后去杭州") is None
    assert _text_duration("3天后去杭州出差一周") == 7
    assert extract_requirements("3天后去杭州出差一周")["duration_days"] == 7
    print("✓ 相对偏移不被当成行程天数")


def test_item_budget_prefix_and_total_preference():
    """分项「酒店预算 / 机票预算」不是总预算；总预算压过普通预算。"""
    assert (
        extract_requirements("酒店预算800，总预算3000，去杭州玩3天")["budget"]
        == 3000
    )
    assert extract_requirements("住宿预算1000，预算5000")["budget"] == 5000
    assert extract_requirements("总预算3000，酒店预算800")["budget"] == 3000
    assert "budget" not in extract_requirements("机票预算2000，帮我规划3天杭州行程")
    assert "budget" not in extract_requirements("人均预算800")
    plan = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [{"time": "09:00-10:00", "title": "西湖", "cost": 3000}],
            }
        ],
        "estimated_budget": 3000,
    }
    requirements = extract_requirements("酒店预算800，总预算3000，去杭州玩3天")
    assert not any(
        issue["code"] == "budget_exceeded"
        for issue in validate_itinerary(plan, requirements)
    )
    print("✓ 分项预算不当总预算，总预算优先")


def test_must_see_strips_enumeration_tails():
    """「必去西湖、灵隐寺等」的枚举收尾词不是地名的一部分。"""
    assert extract_requirements("去杭州玩2天，必去西湖、灵隐寺等")[
        "must_see"
    ] == ["西湖", "灵隐寺"]
    assert extract_requirements("想去故宫、长城等景点")["must_see"] == [
        "故宫",
        "长城",
    ]
    assert extract_requirements("必去西湖、灵隐寺之类的地方")["must_see"] == [
        "西湖",
        "灵隐寺",
    ]
    assert extract_requirements("必去西湖、灵隐寺等等")["must_see"] == [
        "西湖",
        "灵隐寺",
    ]
    # 真实地名里的「地 / 基地」不能被枚举收尾词误伤
    assert extract_requirements("必去大熊猫繁育研究基地")["must_see"] == [
        "大熊猫繁育研究基地"
    ]
    plan = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "09:00-10:00", "title": "西湖"},
                    {"time": "10:00-11:00", "title": "灵隐寺"},
                ],
            },
            {"day": 2, "activities": [{"time": "09:00-10:00", "title": "返程"}]},
        ]
    }
    assert validate_itinerary(
        plan, extract_requirements("去杭州玩2天，必去西湖、灵隐寺等")
    ) == []
    print("✓ 必去项枚举收尾词剥离")


def test_activities_time_range_keys_participate():
    """「09:00-12:00 → 活动」字典把键上的时间补回，参与重叠检测。"""
    plan = {
        "daily_plans": [
            {
                "day": 1,
                "activities": {
                    "09:00-12:00": {"title": "西湖"},
                    "10:00-13:00": {"title": "灵隐寺"},
                },
            }
        ]
    }
    assert any(
        issue["code"] == "time_conflict"
        for issue in validate_itinerary(plan, {})
    )
    non_overlap = {
        "daily_plans": [
            {
                "day": 1,
                "activities": {
                    "09:00-10:00": {"title": "西湖"},
                    "11:00-12:00": {"title": "灵隐寺"},
                },
            }
        ]
    }
    assert validate_itinerary(non_overlap, {}) == []
    # 标签键（morning）不注入 time，原始字典不被写入
    source = {"09:00-12:00": {"title": "西湖"}}
    plan2 = {"daily_plans": [{"day": 1, "activities": source}]}
    validate_itinerary(plan2, {})
    assert "time" not in source["09:00-12:00"]
    print("✓ 时间区间键参与时间冲突校验")


def test_multi_segment_time_ranges_parse_all_segments():
    """一个活动含多段时间（午休拆段）时每段都参与校验。"""
    from utils.itinerary_validation import _parse_time_range, _parse_time_ranges

    assert _parse_time_ranges("09:00-12:00，14:00-18:00") == (
        [(540, 720), (840, 1080)],
        False,
    )
    assert _parse_time_range("09:00-12:00，14:00-18:00") == (540, 720)
    plan = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "09:00-12:00，14:00-18:00", "title": "A"},
                    {"time": "16:00-19:00", "title": "B"},
                ],
            }
        ]
    }
    assert any(
        issue["code"] == "time_conflict"
        for issue in validate_itinerary(plan, {})
    )
    only_a = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [{"time": "09:00-12:00，14:00-18:00", "title": "A"}],
            }
        ]
    }
    assert validate_itinerary(only_a, {}) == []
    bad = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [{"time": "09:00-12:00，25:00-26:00", "title": "A"}],
            }
        ]
    }
    assert any(
        issue["code"] == "invalid_time_range"
        for issue in validate_itinerary(bad, {})
    )
    print("✓ 多段时间区间完整解析")


def test_must_see_yiji_connector_and_destination_de():
    """「以及」是并列连接词；「杭州的西湖」剥掉已知目的地与「的」。"""
    # 之前「西湖以及灵隐寺」被拆成「西湖以」+「灵隐寺」，误报 must_see_missing
    assert extract_requirements(
        "去杭州玩3天，必去西湖以及灵隐寺", {"destination": "杭州"}
    )["must_see"] == ["西湖", "灵隐寺"]
    assert extract_requirements("必去故宫以及长城")["must_see"] == [
        "故宫",
        "长城",
    ]
    assert extract_requirements("必去西湖、灵隐寺以及雷峰塔")["must_see"] == [
        "西湖",
        "灵隐寺",
        "雷峰塔",
    ]
    assert extract_requirements("西湖以及灵隐寺都要去")["must_see"] == [
        "西湖",
        "灵隐寺",
    ]
    # 「杭州的西湖必须去」此前归一成「的西湖」：正确行程被误判缺失
    assert extract_requirements(
        "杭州的西湖必须去", {"destination": "杭州"}
    )["must_see"] == ["西湖"]
    assert extract_requirements(
        "北京的故宫一定要去", {"destination": "北京市"}
    )["must_see"] == ["故宫"]
    assert extract_requirements("想去杭州的西湖游玩", {"destination": "杭州"})[
        "must_see"
    ] == ["西湖"]
    requirements = extract_requirements("杭州的西湖必须去", {"destination": "杭州"})
    plan = {
        "daily_plans": [
            {"day": 1, "activities": [{"time": "09:00-12:00", "title": "西湖"}]}
        ]
    }
    assert "must_see_missing" not in {issue["code"] for issue in validate_itinerary(plan, requirements)}
    # 「颐和园 / 和平饭店」里的连接字不是拆分点（保护既有语义）
    assert extract_requirements("必去颐和园和和平饭店")["must_see"] == [
        "颐和园",
        "和平饭店",
    ]
    print("✓ 必去项：「以及」连接词与「X的Y」目的地剥离")


def test_must_see_suffix_ghost_items_and_biqu():
    """前置触发词的捕获不能吞入后置触发词；「X必去 / 必打卡」能提取。"""
    expected = ["西湖", "灵隐寺"]
    for trigger in ("都要去", "都得去", "都必须去", "必须都要去", "都去"):
        query = f"我想去杭州玩3天，西湖、灵隐寺{trigger}"
        assert extract_requirements(query, {"destination": "杭州"})[
            "must_see"
        ] == expected, trigger
    # 之前「我想去…」前缀让捕获吃到句末，产出「灵隐寺都要去」幽灵项
    requirements = {
        "must_see": extract_requirements(
            "我想去杭州玩3天，西湖、灵隐寺都要去", {"destination": "杭州"}
        )["must_see"]
    }
    plan = {
        "daily_plans": [
            {
                "day": 1,
                "activities": [
                    {"time": "09:00-12:00", "title": "西湖"},
                    {"time": "14:00-17:00", "title": "灵隐寺"},
                ],
            }
        ]
    }
    assert "must_see_missing" not in {
        issue["code"] for issue in validate_itinerary(plan, requirements)
    }
    # 「X必去 / 必打卡」后置句式此前整句丢失，静默绕过必去项校验
    assert extract_requirements("故宫必去")["must_see"] == ["故宫"]
    assert sorted(
        extract_requirements("西湖必去，灵隐寺也必须去")["must_see"]
    ) == ["灵隐寺", "西湖"]
    assert extract_requirements(
        "来北京，故宫必去", {"destination": "北京"}
    )["must_see"] == ["故宫"]
    assert extract_requirements("外滩必打卡")["must_see"] == ["外滩"]
    assert "must_see" not in extract_requirements("这个景点必去吗")
    print("✓ 后置触发词边界与「X必去 / 必打卡」")


def test_item_fee_budget_and_per_person_not_total():
    """「X费预算」是人次 / 分项开销，不是整趟总预算。"""
    for query in (
        "去杭州玩3天，机票费预算2000元",
        "住宿费预算1000",
        "交通费预算500",
        "门票费预算800",
        "餐饮费预算600",
    ):
        assert "budget" not in extract_requirements(query), query
    for query in (
        "两人出行，预算2000/人",
        "预算2000每人",
        "预算2000元/人",
        "预算每人2000",
        "预算2000元左右/人",
    ):
        assert "budget" not in extract_requirements(query), query
    assert extract_requirements("总预算5000，机票费预算2000，去杭州玩3天")[
        "budget"
    ] == 5000
    assert extract_requirements("预算2000/人，总预算5000")["budget"] == 5000
    assert extract_requirements("酒店费用800，预算3000")["budget"] == 3000
    assert extract_requirements("预算3人分摊5000元")["budget"] == 5000
    # 单人总预算校验不能被削弱
    requirements = extract_requirements("预算2000")
    plan = {"estimated_budget": 3500, "daily_plans": [{"day": 1, "activities": []}]}
    assert "budget_exceeded" in {
        issue["code"] for issue in validate_itinerary(plan, requirements)
    }
    print("✓ 分项「X费预算」与人均预算不当作总预算")


def test_numeric_duration_rounds_up_and_rejects_non_finite():
    """数值天数向上取整（与落库 _trip_duration_days 同口径），NaN/inf 不炸。"""
    assert extract_requirements("", {"duration_days": 1.5})["duration_days"] == 2
    assert extract_requirements("", {"duration_days": 2.5})["duration_days"] == 3
    assert extract_requirements("", {"duration_days": 0.5})["duration_days"] == 1
    assert "duration_days" not in extract_requirements("", {"duration_days": True})
    assert extract_requirements("", {"duration_days": float("nan")}) == {}
    assert extract_requirements("", {"duration_days": float("inf")}) == {}
    # 起止日期完整时日期优先，ceil 不覆盖
    requirements = extract_requirements(
        "",
        {
            "duration_days": 1.5,
            "start_date": "2026-11-30",
            "end_date": "2026-12-01",
        },
    )
    assert requirements["duration_days"] == 2
    print("✓ 数值天数向上取整 / 非有限值")


def test_budget_arabic_wan_tail_digit():
    """「1万5 / 2万3 / 2千5」尾数按中文数字口径补齐。"""
    assert extract_requirements("预算1万5")["budget"] == 15000
    assert extract_requirements("预算1万5千元")["budget"] == 15000
    assert extract_requirements("预算1万5元")["budget"] == 15000
    assert extract_requirements("预算2万3")["budget"] == 23000
    assert extract_requirements("预算2万3千")["budget"] == 23000
    assert extract_requirements("预算2千5")["budget"] == 2500
    assert extract_requirements("预算1w5")["budget"] == 15000
    assert extract_requirements("预算1万5到2万3")["budget"] == 23000
    assert extract_requirements("预算一万五")["budget"] == 15000
    # 万 / 千后混写的 3~4 位余数按元累加：「1万2000」是 12000 不是 10000
    assert extract_requirements("预算1万2000元")["budget"] == 12000
    assert extract_requirements("预算1万5000")["budget"] == 15000
    assert extract_requirements("预算1万零500元")["budget"] == 10500
    assert extract_requirements("预算1万零5元")["budget"] == 10005
    assert extract_requirements("预算2千500元")["budget"] == 2500
    # 尾数后接多位数字 / 时长语时保持原值，不误吞
    assert extract_requirements("预算1万50")["budget"] == 10000
    assert extract_requirements("预算1万5天")["budget"] == 10000
    assert extract_requirements("预算5000-8000元")["budget"] == 8000
    print("✓ 「1万5」尾数预算")


def test_negation_not_only_words_are_positive():
    """「不但 / 不光 / 不单 / 不止 / 不仅 / 不只」是否定？不是。"""
    assert extract_requirements("我不但想去西湖，还想去灵隐寺")["must_see"] == [
        "西湖",
        "灵隐寺",
    ]
    for word in ("不光", "不仅", "不单", "不止", "不只"):
        assert extract_requirements(f"我{word}想去西湖")["must_see"] == [
            "西湖"
        ], word
    assert "must_see" not in extract_requirements("我不仅不想去西湖")
    assert extract_requirements("我不但不想去西湖，还想去灵隐寺")["must_see"] == [
        "灵隐寺"
    ]
    print("✓ not-only 连词是肯定语义")


def test_return_date_is_not_duration():
    """「3月4日出发，5日返回」的「5日」是返程日期，不是 5 天。"""
    assert "duration_days" not in extract_requirements("3月4日出发，5日返回")
    requirements = extract_requirements(
        "3月4日出发，5日返回",
        {"start_date": "2027-03-04", "end_date": "2027-03-05"},
    )
    assert requirements["duration_days"] == 2
    # 时长语仍需识别
    assert extract_requirements("去杭州3日游")["duration_days"] == 3
    assert extract_requirements("3月4日出发，往返5日")["duration_days"] == 5
    assert extract_requirements("3月4日出发，共2日")["duration_days"] == 2
    assert extract_requirements("3月4日出发，待3日")["duration_days"] == 3
    print("✓ 返程日期不当作行程天数")


def test_bare_departure_day_is_not_duration():
    """无「N月」前置的裸「N日」在日期位置（20日左右出发）不是行程天数。"""
    assert "duration_days" not in extract_requirements(
        "20日左右出发去北京", {"destination": "北京"}
    )
    assert "duration_days" not in extract_requirements(
        "我5日出发去杭州出差",
        {"destination": "杭州", "start_date": "2026-12-05"},
    )
    assert "duration_days" not in extract_requirements(
        "5日返回北京"
    )
    # 时长写法必须保持原判
    assert extract_requirements("去杭州3日游")["duration_days"] == 3
    assert extract_requirements("共2日")["duration_days"] == 2
    assert extract_requirements("往返5日")["duration_days"] == 5
    assert extract_requirements("玩3日")["duration_days"] == 3
    assert extract_requirements("停留5日左右")["duration_days"] == 5
    assert extract_requirements("出差5日回北京")["duration_days"] == 5
    assert "duration_days" not in extract_requirements("3月4日出发，5日返回")
    assert "duration_days" not in extract_requirements("5日到7日")
    assert "duration_days" not in extract_requirements("第一天")
    assert extract_requirements("我5日出发，玩3天")["duration_days"] == 3
    print("✓ 裸出发日号不误判为行程天数")


def test_daily_plans_dict_sorted_by_day_number():
    """字典形态 daily_plans 按数值日序校验（10 不排在 2 前面）。"""
    from utils.itinerary_validation import _daily_plans

    plans = {str(i): {"day": i} for i in range(1, 13)}
    assert [plan["day"] for plan in _daily_plans({"daily_plans": plans})] == list(
        range(1, 13)
    )
    labelled = {f"Day {i}": {"day": i} for i in range(1, 13)}
    assert [
        plan["day"] for plan in _daily_plans({"daily_plans": labelled})
    ] == list(range(1, 13))
    # 12 天字典行程：day12 夜游与 day2 早班机实际相隔 10 天，不能误报
    itinerary = {"daily_plans": {}}
    for i in range(1, 13):
        activities = [{"time": "10:00-12:00", "title": f"观光{i}"}]
        if i == 12:
            activities = [{"time": "23:00-次日01:00", "title": "夜游"}]
        if i == 2:
            activities = [{"time": "00:30-02:00", "title": "早班机"}]
        itinerary["daily_plans"][str(i)] = {"day": i, "activities": activities}
    assert validate_itinerary(itinerary) == []
    # 真正的相邻跨午夜仍要报出正确的日号
    adjacent = {
        "daily_plans": {
            "1": {"day": 1, "activities": [{"time": "23:00-次日01:00", "title": "夜游"}]},
            "2": {"day": 2, "activities": [{"time": "00:30-02:00", "title": "早班机"}]},
        }
    }
    issues = validate_itinerary(adjacent)
    assert [issue["code"] for issue in issues] == ["time_conflict"]
    assert "第 1 天" in issues[0]["message"] and "第 2 天" in issues[0]["message"]
    print("✓ 字典 daily_plans 按数值日序")


def test_render_activity_keys_shared_with_validation():
    """渲染层复用校验层的活动键归一（schedule / 时间区间键字典）。"""
    from utils.itinerary_validation import (
        RENDER_ACTIVITY_KEYS,
        _ACTIVITY_KEYS,
        day_activities,
    )

    schedule_plan = {
        "schedule": [{"time": "09:00-12:00", "title": "西湖"}]
    }
    rendered = day_activities(schedule_plan, RENDER_ACTIVITY_KEYS, keep_raw=True)
    assert rendered[0]["title"] == "西湖"
    keyed_plan = {"activities": {"09:00-12:00": {"title": "西湖"}}}
    keyed = day_activities(keyed_plan, RENDER_ACTIVITY_KEYS)
    assert keyed[0]["time"] == "09:00-12:00"
    # 校验键集保持原样：time_slots 不属于校验口径
    assert "time_slots" not in _ACTIVITY_KEYS
    print("✓ 渲染活动键与校验归一")


def test_scientific_notation_and_huge_int_costs():
    """科学计数法金额按整体解析；超大整数费用不能让整份行程崩溃。"""
    from utils.itinerary_validation import _number, validate_itinerary

    assert extract_requirements("预算1e4")["budget"] == 10000
    assert extract_requirements("预算5e3元")["budget"] == 5000
    assert _number(10**400) is None
    assert _number({"x": 1}) is None
    plan = {
        "daily_plans": [
            {"activities": [{"title": "x", "cost": 10**400}]},
        ]
    }
    assert validate_itinerary(plan) == []
    print("✓ 科学计数法与超大整数金额")


def test_regex_matching_hardening_regressions():
    """正则边界：人均语序、中文数字时长、必去项标点/口语触发、「不得不」。"""
    # 「一人500 / 一位500」是人均金额，不是整趟总预算
    for query in (
        "预算一人500",
        "预算一人一千",
        "预算一个人500",
        "费用一人500",
        "预算一位500",
        "预算500一位",
    ):
        assert "budget" not in extract_requirements(query), query
    # 月 / 星期是时长不是金额
    for query in ("预算一个月", "预算两个月", "预算一个星期"):
        assert "budget" not in extract_requirements(query), query
    assert extract_requirements("预算一个星期")["duration_days"] == 7
    # 合法金额不能被人均规则误伤
    for query, expected in (
        ("预算一千", 1000),
        ("预算一万元", 10000),
        ("预算一万五", 15000),
        ("预算一千人民币", 1000),
    ):
        assert extract_requirements(query)["budget"] == expected, query
    # 中文数字时长：无单位连写按概数取首位；含位值单位整段解析
    for query, expected in (
        ("玩两三天", 2),
        ("玩一两天", 1),
        ("玩三五天", 3),
        ("玩两三个星期", 14),
        ("玩十二天", 12),
        ("玩二十天", 20),
        ("玩一百天", 100),
        ("玩三百六十五天", 365),
    ):
        assert extract_requirements(query)["duration_days"] == expected, query
    # 必去项：括注 / 冒号 / 方括号是条目边界，不能整项静默丢失
    assert extract_requirements("想去西湖（杭州）")["must_see"] == ["西湖"]
    assert extract_requirements("必去西湖（含夜游）")["must_see"] == ["西湖"]
    assert extract_requirements("想去西湖：灵隐寺也必须去")["must_see"] == [
        "西湖",
        "灵隐寺",
    ]
    assert extract_requirements("去杭州（西湖、灵隐寺都要去）")["must_see"] == [
        "西湖",
        "灵隐寺",
    ]
    assert "must_see" not in extract_requirements("不想去西湖（杭州）")
    # 「也要去 / 也想去 / 也是必去」口语后置触发
    assert extract_requirements("灵隐寺也要去")["must_see"] == ["灵隐寺"]
    assert extract_requirements("西湖和灵隐寺都想去")["must_see"] == [
        "西湖",
        "灵隐寺",
    ]
    assert extract_requirements("外滩也想去看看")["must_see"] == ["外滩"]
    assert extract_requirements("灵隐寺也是必去")["must_see"] == ["灵隐寺"]
    assert "must_see" not in extract_requirements("西湖也不用去")
    # 「不得不 / 不得已」是肯定，紧邻触发词也不得被判否定
    for query in ("我不得不想去西湖", "不得不打卡西湖", "不得已想去西湖"):
        assert extract_requirements(query)["must_see"] == ["西湖"], query
    assert "must_see" not in extract_requirements("不得打卡西湖")
    print("✓ 正则匹配边界回归（人均 / 时长 / 必去项 / 否定）")


def test_text_duration_half_night_month_year_units():
    """「两天半 / 住3晚 / 一个月 / 366天」与写入层同口径。"""
    from utils.itinerary_validation import _date_range_days, _text_duration

    assert _text_duration("两天半") == 3
    assert _text_duration("玩两天半") == 3
    assert _text_duration("一周半") == 11
    assert _text_duration("住3晚") == 4
    assert _text_duration("两晚") == 3
    assert _text_duration("3天2晚") == 3
    assert _text_duration("今晚吃饭") is None
    assert _text_duration("晚餐后去西湖") is None
    assert _text_duration("一个月") == 30
    assert _text_duration("出差一个月") == 30
    assert _text_duration("1个月") == 30
    assert _text_duration("三个月") == 90
    assert _text_duration("一年") == 365
    assert _text_duration("两年") is None
    assert _text_duration("3月4日去杭州") is None
    assert _text_duration("三周年") is None
    assert _text_duration("3个月后") is None
    assert _text_duration("一年后") is None
    assert _text_duration("玩3天，住一个月") == 3
    assert _text_duration("玩366天") == 366
    assert _text_duration("玩367天") is None
    assert extract_requirements("去杭州玩两天半")["duration_days"] == 3
    assert extract_requirements("去杭州住3晚", {})["duration_days"] == 4
    assert extract_requirements("", {"duration_days": "两晚"})["duration_days"] == 3
    assert "duration_days" not in extract_requirements("今晚吃饭", {})
    plan = {"daily_plans": [{"day": d, "activities": []} for d in (1, 2, 3)]}
    assert validate_itinerary(plan, {"duration_days": 3}) == []
    # 上限统一到闰年 366 天
    assert _date_range_days(
        {"start_date": "2024-01-01", "end_date": "2024-12-31"}
    ) == 366
    assert _date_range_days(
        {"start_date": "2024-01-01", "end_date": "2025-01-01"}
    ) is None
    print("✓ 半天 / 晚数 / 月年时长 / 366 天口径")


def test_expense_number_matches_budget_forms():
    """费用侧金额与预算侧同口径：中文数字 / 万千米尾数 / 时间量词排除。"""
    from utils.itinerary_validation import _number

    assert _number("一万五") == 15000
    assert _number("约一万五千元") == 15000
    assert _number("一万五千元") == 15000
    assert _number("1万5") == 15000
    assert _number("1万5千") == 15000
    assert _number("1万5千元") == 15000
    assert _number("1万5元") == 15000
    assert _number("1万2000元") == 12000
    assert _number("1万零500元") == 10500
    assert _number("1万5000元") == 15000
    assert _number("1万50") == 10000
    assert _number("1万5天") == 10000
    assert _number("免费") is None
    assert _number("两人") is None
    assert _number("2人共500元") == 500
    daily = [
        {"day": 1, "activities": [{"title": "a", "time": "09:00-10:00"}]},
        {"day": 2, "activities": [{"title": "b", "time": "09:00-10:00"}]},
    ]
    codes = {
        issue["code"]
        for issue in validate_itinerary(
            {"estimated_budget": "1万5千元", "daily_plans": daily},
            {"duration_days": 2, "budget": 12000},
        )
    }
    assert "budget_exceeded" in codes
    codes = {
        issue["code"]
        for issue in validate_itinerary(
            {"estimated_budget": "约一万五千元", "daily_plans": daily},
            {"duration_days": 2, "budget": 10000},
        )
    }
    assert "budget_exceeded" in codes
    mixed = {
        "estimated_budget": "1万5",
        "daily_plans": [
            {"day": 1, "activities": [{"title": "a", "cost": 10000}]},
            {"day": 2, "activities": [{"title": "b", "cost": 5000}]},
        ],
    }
    codes = {
        issue["code"]
        for issue in validate_itinerary(mixed, {"duration_days": 2})
    }
    assert "cost_mismatch" not in codes
    print("✓ 费用侧中文 / 万千尾数")


def test_budget_colon_fuzzy_and_daily_scope():
    """冒号后模糊词仍识别；「每天预算」不是整趟总预算。"""
    assert extract_requirements("预算：约5000元")["budget"] == 5000
    assert extract_requirements("预算：大概5000")["budget"] == 5000
    assert extract_requirements("总预算：大约 5000 元")["budget"] == 5000
    assert extract_requirements("预算：约5000-8000元")["budget"] == 8000
    assert "budget" not in extract_requirements("费用：交通500，住宿600")
    assert "budget" not in extract_requirements("预算：约2小时")
    for query in (
        "去杭州玩3天，每天预算5000元",
        "去杭州玩3天，预算5000元/天",
        "去杭州玩3天，预算每天5000元",
        "去杭州玩3天，每日预算5000",
        "去杭州玩3天，日均预算5000元",
        "去杭州玩3天，每晚预算500元",
        "去杭州玩3天，每天花费5000元",
    ):
        assert "budget" not in extract_requirements(query), query
    assert extract_requirements("每天预算5000元，总预算15000")["budget"] == 15000
    assert extract_requirements("去杭州玩3天，预算5000元")["budget"] == 5000
    assert (
        extract_requirements("去杭州玩3天，预算5000元，每天玩8小时")["budget"]
        == 5000
    )
    requirements = extract_requirements("去杭州玩3天，每天预算5000元")
    plan = {
        "estimated_budget": 12000,
        "daily_plans": [
            {"day": day, "activities": [{"title": f"安排{day}", "cost": 4000}]}
            for day in (1, 2, 3)
        ],
    }
    codes = {issue["code"] for issue in validate_itinerary(plan, requirements)}
    assert "budget_exceeded" not in codes
    print("✓ 冒号模糊词 / 按天预算口径")


def test_daily_plans_shapes_and_activities_scalar_mapping():
    """daily_plans 字典列表值与 null 槽位；标量活动映射参与校验。"""
    from utils.itinerary_validation import _daily_plans, day_activities

    itinerary = {
        "daily_plans": {
            "Day 1": [{"time": "09:00-10:00", "title": "西湖"}],
            "Day 2": [{"time": "09:00-10:00", "title": "灵隐寺"}],
        }
    }
    assert len(_daily_plans(itinerary)) == 2
    assert validate_itinerary(itinerary, {"duration_days": 2}) == []
    none_plans = {
        "daily_plans": [{"day": 1, "activities": []}, None, {"day": 2, "activities": []}]
    }
    assert len(_daily_plans(none_plans)) == 2
    assert validate_itinerary(none_plans, {"duration_days": 2}) == []
    mapping = {
        "daily_plans": [
            {
                "day": 1,
                "activities": {"09:00-12:00": "西湖", "10:00-11:00": "灵隐寺"},
            }
        ]
    }
    codes = {issue["code"] for issue in validate_itinerary(mapping, {})}
    assert "time_conflict" in codes
    codes = {
        issue["code"]
        for issue in validate_itinerary(mapping, {"must_see": ["西湖"]})
    }
    assert "must_see_missing" not in codes
    activities = day_activities(mapping["daily_plans"][0])
    assert len(activities) == 2
    assert activities[0]["time"] == "09:00-12:00"
    assert activities[0]["activity"] == "西湖"
    no_overlap = {
        "daily_plans": [
            {"day": 1, "activities": {"09:00-10:00": "西湖", "11:00-12:00": "灵隐寺"}}
        ]
    }
    assert validate_itinerary(no_overlap, {}) == []
    print("✓ daily_plans 形态与标量活动映射")


def test_budget_uses_item_total_when_higher():
    """申报总额低于分项合计时，预算上限按分项较大者比较。"""

    def plan(estimated, costs):
        return {
            "estimated_budget": estimated,
            "daily_plans": [
                {
                    "day": 1,
                    "activities": [
                        {"title": "a", "cost": cost} for cost in costs
                    ],
                }
            ],
        }

    issues = validate_itinerary(
        plan(4800, [2700, 3100]), {"duration_days": 1, "budget": 5000}
    )
    codes = {issue["code"] for issue in issues}
    assert "budget_exceeded" in codes and "cost_mismatch" not in codes
    issues = validate_itinerary(
        plan(4800, [3000, 3000]), {"duration_days": 1, "budget": 5000}
    )
    codes = {issue["code"] for issue in issues}
    assert "budget_exceeded" in codes and "cost_mismatch" not in codes
    issues = validate_itinerary(
        plan(4900, [2900, 3000]), {"duration_days": 1, "budget": 5000}
    )
    assert "budget_exceeded" in {issue["code"] for issue in issues}
    issues = validate_itinerary(
        plan(4000, [1500, 1500]), {"duration_days": 1, "budget": 5000}
    )
    assert "budget_exceeded" not in {issue["code"] for issue in issues}
    issues = validate_itinerary(
        {"daily_plans": [{"day": 1, "activities": [{"title": "a", "cost": 5800}]}]},
        {"duration_days": 1, "budget": 5000},
    )
    assert "budget_exceeded" in {issue["code"] for issue in issues}
    issues = validate_itinerary(
        plan(5600, [2800, 3000]), {"duration_days": 1, "budget": 5000}
    )
    assert "budget_exceeded" in {issue["code"] for issue in issues}
    print("✓ 预算取申报/分项较大者")


def test_cross_midnight_spill_skips_date_gaps():
    """跨午夜尾巴只与真实的次日比较，日期缺口不误报。"""
    gap = {
        "daily_plans": {
            "2026-03-01": {
                "activities": [{"title": "夜车", "time": "23:00-01:00"}]
            },
            "2026-03-05": {
                "activities": [{"title": "早班机", "time": "00:30-02:00"}]
            },
        }
    }
    assert validate_itinerary(gap, {}) == []
    listed = {
        "daily_plans": [
            {
                "day": 1,
                "date": "2026-03-01",
                "activities": [{"title": "夜车", "time": "23:00-01:00"}],
            },
            {
                "day": 5,
                "date": "2026-03-05",
                "activities": [{"title": "早班机", "time": "00:30-02:00"}],
            },
        ]
    }
    assert validate_itinerary(listed, {}) == []
    contiguous = {
        "daily_plans": {
            "2026-03-01": {
                "activities": [{"title": "夜车", "time": "23:00-01:00"}]
            },
            "2026-03-02": {
                "activities": [{"title": "早班机", "time": "00:30-02:00"}]
            },
        }
    }
    issues = validate_itinerary(contiguous, {})
    assert [issue["code"] for issue in issues] == ["time_conflict"]
    assert "第 1 天" in issues[0]["message"]
    assert "第 2 天" in issues[0]["message"]
    numbered = {
        "daily_plans": [
            {"day": 4, "activities": [{"title": "夜车", "time": "23:00-01:00"}]},
            {"day": 5, "activities": [{"title": "早班机", "time": "00:30-02:00"}]},
        ]
    }
    issues = validate_itinerary(numbered, {})
    assert [issue["code"] for issue in issues] == ["time_conflict"]
    assert "第 4 天" in issues[0]["message"]
    assert "第 5 天" in issues[0]["message"]
    print("✓ 跨午夜尾巴按真实日期/日号比较")


if __name__ == "__main__":
    import _stdio

    _stdio.ensure_utf8()
    test_extract_requirements_budget_must_see_duration()
    test_extract_requirements_wan_and_chinese_duration()
    test_date_day_is_not_duration_and_dates_drive_day_count()
    test_budget_does_not_cross_clause_punctuation()
    test_must_see_trims_duration_and_budget_fragments()
    test_must_see_skips_narrative_and_preserves_connector_names()
    test_must_see_strips_destination_and_purpose()
    test_budget_does_not_cross_enumeration_punctuation()
    test_must_see_only_checks_daily_plans()
    test_validate_passes_for_consistent_plan()
    test_validate_detects_all_five_checks()
    test_validate_handles_empty_and_unknown_shapes()
    test_must_see_enumeration_with_separators()
    test_must_see_ignores_negated_places()
    test_budget_supports_thousands_separators()
    test_fee_number_supports_wan_and_thousands()
    test_activities_accepts_mapping_and_schedule_key()
    test_must_see_strips_admin_suffix_and_leading_particles()
    test_text_duration_skips_ordinals_and_ranges()
    test_negation_lookalikes_are_positive()
    test_budget_prefers_total_and_handles_units()
    test_must_see_suffix_triggers_and_connectors()
    test_must_see_cleans_fillers_and_action_suffixes()
    test_must_see_long_enumeration_not_truncated()
    test_duration_fraction_week_and_play_prefix()
    test_must_see_checks_activity_identity_only()
    test_time_range_cross_midnight_and_dashes()
    test_number_prefers_amount_over_quantity()
    test_cn_number_place_value_semantics()
    test_itemized_cost_is_not_total_budget()
    test_activity_phrases_are_not_must_see()
    test_long_must_see_enumeration_beyond_200_chars()
    test_extract_requirements_handles_numeric_overflow()
    test_scientific_notation_and_huge_int_costs()
    test_out_of_range_time_reported_invalid()
    test_cross_midnight_spill_compared_with_next_day()
    test_relative_offsets_are_not_duration()
    test_item_budget_prefix_and_total_preference()
    test_must_see_strips_enumeration_tails()
    test_activities_time_range_keys_participate()
    test_multi_segment_time_ranges_parse_all_segments()
    test_must_see_yiji_connector_and_destination_de()
    test_must_see_suffix_ghost_items_and_biqu()
    test_item_fee_budget_and_per_person_not_total()
    test_numeric_duration_rounds_up_and_rejects_non_finite()
    test_budget_arabic_wan_tail_digit()
    test_negation_not_only_words_are_positive()
    test_return_date_is_not_duration()
    test_bare_departure_day_is_not_duration()
    test_daily_plans_dict_sorted_by_day_number()
    test_render_activity_keys_shared_with_validation()
    test_regex_matching_hardening_regressions()
    test_text_duration_half_night_month_year_units()
    test_expense_number_matches_budget_forms()
    test_budget_colon_fuzzy_and_daily_scope()
    test_daily_plans_shapes_and_activities_scalar_mapping()
    test_budget_uses_item_total_when_higher()
    test_cross_midnight_spill_skips_date_gaps()
    print("\n全部通过")
