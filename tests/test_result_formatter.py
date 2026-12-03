"""
结果格式化器测试（无需 API Key、不访问网络）

运行：python tests/test_result_formatter.py
"""
import os
import sys

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.result_formatter import result_to_markdown


def _wrap(results):
    return {"status": "completed", "results": results}


def test_itinerary():
    data = _wrap([
        {
            "agent_name": "itinerary_planning",
            "priority": 2,
            "status": "success",
            "data": {
                "itinerary": {
                    "title": "北京—杭州3天行程",
                    "duration": "3天",
                    "daily_plans": [
                        {
                            "day": 1,
                            "activities": [
                                {"time": "09:00", "activity": "出发", "description": "高铁", "transport": "地铁"}
                            ],
                            "meals": {"lunch": "简餐"},
                        }
                    ],
                    "notes": ["提前订票"],
                }
            },
        }
    ])
    md = result_to_markdown(data)
    assert "北京—杭州3天行程" in md
    assert "第 1 天" in md
    assert "09:00" in md and "高铁" in md
    assert "提前订票" in md
    print("✓ 行程渲染正常")


def test_itinerary_daily_plan_none_slots_and_dict_lists():
    """daily_plans 列表 null 槽位不渲染成一天；字典列表值正常展示。"""
    data = _wrap([
        {
            "agent_name": "itinerary_planning",
            "priority": 2,
            "status": "success",
            "data": {
                "itinerary": {
                    "title": "含空槽行程",
                    "daily_plans": [
                        {"day": 1, "activities": []},
                        None,
                        {"day": 2, "activities": []},
                    ],
                }
            },
        }
    ])
    md = result_to_markdown(data)
    assert "### None" not in md
    assert md.count("### 第") == 2
    data = _wrap([
        {
            "agent_name": "itinerary_planning",
            "priority": 2,
            "status": "success",
            "data": {
                "itinerary": {
                    "title": "字典列表行程",
                    "daily_plans": {
                        "Day 1": [{"time": "09:00-10:00", "title": "西湖"}],
                        "Day 2": [{"time": "09:00-10:00", "title": "灵隐寺"}],
                    },
                }
            },
        }
    ])
    md = result_to_markdown(data)
    assert "西湖" in md and "灵隐寺" in md
    print("✓ 行程渲染：null 槽位与字典列表值")


def test_preference():
    data = _wrap([
        {
            "agent_name": "preference",
            "priority": 1,
            "status": "success",
            "data": {"preferences": [{"type": "hotel_brands", "value": "汉庭", "action": "replace"}]},
        }
    ])
    md = result_to_markdown(data)
    assert "已更新偏好" in md
    assert "酒店偏好" in md and "汉庭" in md
    print("✓ 偏好更新渲染正常")


def test_rag_answer_with_sources():
    data = _wrap([
        {
            "agent_name": "rag_knowledge",
            "priority": 1,
            "status": "success",
            "data": {
                "answer": "一线城市住宿标准为 500 元/晚。",
                "retrieved_documents": [
                    {
                        "content": "一线城市住宿标准：500 元/晚，凭发票报销。",
                        "metadata": {"parent_doc": "01_travel_standards.txt"},
                    },
                    {
                        "content": "其他城市住宿标准：350 元/晚。",
                        "metadata": {"parent_doc": "01_travel_standards.txt"},
                    },
                ],
            },
        }
    ])
    md = result_to_markdown(data)
    assert "500 元/晚" in md
    assert "参考来源" in md and "01_travel_standards.txt" in md
    assert "参考片段" in md
    assert "凭发票报销" in md and "其他城市" in md
    assert "> " in md
    print("✓ RAG 回答与来源 / 参考片段渲染正常")


def test_rag_malformed_documents():
    data = _wrap([
        {
            "agent_name": "rag_knowledge",
            "status": "success",
            "data": {"answer": "答案", "retrieved_documents": {"oops": 1}},
        }
    ])
    assert result_to_markdown(data) == "答案"
    print("✓ RAG 非列表检索结果安全兜底")


def test_rag_sources_align_with_snippets_per_document():
    """来源与片段按文档序号一一对应；面板知识（仅分类）也有来源标识。"""
    # 面板新增形态：只有内容与分类，没有文件名 / 标题
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "rag_knowledge",
                    "status": "success",
                    "data": {
                        "answer": "答案为 600 元。",
                        "retrieved_documents": [
                            {
                                "id": 7,
                                "content": "面板知识",
                                "metadata": {"category": "住宿"},
                            }
                        ],
                    },
                }
            ]
        )
    )
    assert "参考来源" in md and "住宿" in md, md
    assert "参考片段" in md and "面板知识" in md, md

    # 首条无来源信息：来源只列第 2 条，片段序号仍与来源序号对齐
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "rag_knowledge",
                    "status": "success",
                    "data": {
                        "answer": "答案",
                        "retrieved_documents": [
                            {"content": "片段零", "metadata": {}},
                            {
                                "content": "片段一",
                                "metadata": {"title": "文档A"},
                            },
                        ],
                    },
                }
            ]
        )
    )
    assert "2. 文档A" in md, md
    assert "1. 片段零" in md and "2. 片段一" in md, md

    # 第 4 条才有标题：来源不得出现片段里没有的「幽灵来源」
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "rag_knowledge",
                    "status": "success",
                    "data": {
                        "answer": "答案",
                        "retrieved_documents": [
                            {"content": "片段0", "metadata": {}},
                            {"content": "片段1", "metadata": {}},
                            {"content": "片段2", "metadata": {}},
                            {
                                "content": "片段3",
                                "metadata": {"title": "文档D"},
                            },
                        ],
                    },
                }
            ]
        )
    )
    assert "文档D" not in md, md
    print("✓ RAG 参考来源与参考片段按文档序号对齐")


def test_rag_duplicate_source_names_not_merged():
    """同名来源（同一分类下多条片段）逐条列出：片段序号都能找到来源行。"""
    from utils.result_formatter import rag_source_extracts

    data = {
        "retrieved_documents": [
            {"id": 1, "content": "片段一", "metadata": {"category": "差旅规定"}},
            {"id": 2, "content": "片段二", "metadata": {"title": "文档B"}},
            {"id": 3, "content": "片段三", "metadata": {"category": "差旅规定"}},
        ]
    }
    names, snippets = rag_source_extracts(data)
    assert names == ["1. 差旅规定", "2. 文档B", "3. 差旅规定"], names
    assert len(snippets) == 3 and len(names) == len(snippets), (names, snippets)

    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "rag_knowledge",
                    "status": "success",
                    "data": {"answer": "答案", **data},
                }
            ]
        )
    )
    assert "3. 差旅规定" in md and "3. 片段三" in md, md
    print("✓ 同名来源逐条列出，片段与来源序号一一对应")


def test_information_query_sources():
    data = _wrap([
        {
            "agent_name": "information_query",
            "priority": 1,
            "status": "success",
            "data": {"results": {"summary": "杭州多云 18℃", "sources": [{"url": "https://open-meteo.com"}]}},
        }
    ])
    md = result_to_markdown(data)
    assert "杭州多云" in md
    assert "open-meteo.com" in md
    print("✓ 信息查询渲染正常")


def test_error_result():
    data = _wrap([
        {"agent_name": "memory_query", "priority": 1, "status": "error", "data": {"error": "服务不可用"}}
    ])
    md = result_to_markdown(data)
    assert "执行失败" in md and "服务不可用" in md
    print("✓ 错误渲染正常")


def test_no_agents():
    md = result_to_markdown({"status": "no_agents", "results": []})
    assert "已记录" in md
    print("✓ 无智能体调度时的提示正常")


def test_itinerary_malformed_shapes_do_not_crash():
    """模型返回非标准行程结构时渲染不能抛异常（否则整轮回答 500）。"""
    payloads = [
        {"itinerary": "以下是为您规划的行程：北京出发，高铁前往杭州。"},
        {"itinerary": ["北京", "上海"]},
        {"itinerary": {"daily_plans": {"第1天": [{"time": "09:00", "activity": "出发"}]}}},
        {
            "itinerary": {
                "daily_plans": [
                    "不是字典的一天",
                    {"day": 1, "activities": "不是列表", "meals": "不是字典"},
                    {"day": 2, "activities": [{"time": "10:00", "activity": "会议"}]},
                ],
                "notes": "带伞",
            }
        },
    ]
    for payload in payloads:
        md = result_to_markdown(
            _wrap(
                [
                    {
                        "agent_name": "itinerary_planning",
                        "priority": 1,
                        "status": "success",
                        "data": payload,
                    }
                ]
            )
        )
        assert md.strip(), payload

    # data 不是对象、status=error 且 data 为字符串
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "priority": 1,
                    "status": "success",
                    "data": ["a", "b"],
                }
            ]
        )
    )
    assert md
    md = result_to_markdown(
        _wrap(
            [{"agent_name": "x", "priority": 1, "status": "error", "data": "服务不可用"}]
        )
    )
    assert "执行失败" in md
    print("✓ 非标准行程结构 / 非对象 data 不崩溃")


def test_event_collection_and_memory_query():
    """事项收集（字段 / 缺失提示）与记忆查询的渲染。"""
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "event_collection",
                    "priority": 1,
                    "status": "success",
                    "data": {
                        "origin": "北京",
                        "destination": "杭州",
                        "start_date": "2026-12-01",
                        "missing_info": ["返程日期", "出行目的"],
                    },
                },
                {
                    "agent_name": "memory_query",
                    "priority": 1,
                    "status": "success",
                    "data": {"answer": "你上次去过上海"},
                },
            ]
        )
    )
    assert "已收集行程信息" in md
    assert "出发地：北京" in md and "目的地：杭州" in md
    assert "还需要补充：返程日期、出行目的" in md
    assert "你上次去过上海" in md

    # 只有缺失提示、没有已收集字段
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "event_collection",
                    "priority": 1,
                    "status": "success",
                    "data": {"missing_info": ["出发地"]},
                }
            ]
        )
    )
    assert md == "💡 还需要补充：出发地"
    print("✓ 事项收集 / 记忆查询渲染")


def test_information_query_variants_and_fallback_agent():
    """信息查询的字符串来源 / 扁平结果，以及未知智能体的通用兜底。"""
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "information_query",
                    "priority": 1,
                    "status": "success",
                    "data": {
                        "summary": "杭州明天小雨",
                        "sources": ["https://example.com/a", {"url": "https://example.com/b"}],
                    },
                },
                {
                    "agent_name": "travel_tips",
                    "priority": 1,
                    "status": "success",
                    "data": {"summary": "建议提前订票"},
                },
            ]
        )
    )
    assert "杭州明天小雨" in md
    assert "1. https://example.com/a" in md
    assert "2. https://example.com/b" in md
    assert "建议提前订票" in md

    # preferences 被包成 {"preferences": [...]} 的形态
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "preference",
                    "priority": 1,
                    "status": "success",
                    "data": {"preferences": {"preferences": [{"type": "home_location", "value": "上海", "action": "append"}]}},
                }
            ]
        )
    )
    assert "常驻地 **追加** 上海" in md
    print("✓ 信息查询来源变体 / 未知智能体兜底 / 偏好包一层")


def test_empty_and_malformed_results():
    """空 / 脏结果：占位提示、非字典条目跳过、无可渲染内容占位。"""
    assert result_to_markdown({"results": []}) == "未能获取有效结果，请重新描述您的需求。"
    assert (
        result_to_markdown({"status": "completed"})
        == "未能获取有效结果，请重新描述您的需求。"
    )
    md = result_to_markdown(
        _wrap(
            [
                None,
                "bad",
                {
                    "agent_name": "memory_query",
                    "status": "success",
                    "data": {"answer": "记起来了"},
                },
            ]
        )
    )
    assert md == "记起来了"
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "preference",
                    "status": "success",
                    "data": {"preferences": []},
                }
            ]
        )
    )
    assert md == "已处理您的请求。"
    print("✓ 空结果 / 非字典条目 / 无可渲染内容")


def test_render_failure_falls_back_to_text():
    """渲染器抛错时兜底提取文本；兜底无文本时返回占位。"""
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "preference",
                    "status": "success",
                    "data": {
                        # 不可哈希的 type 让 preference_label 抛 TypeError
                        "preferences": [{"type": {"bad": 1}}],
                        "message": "已更新偏好（降级展示）",
                    },
                }
            ]
        )
    )
    assert md == "已更新偏好（降级展示）"

    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "preference",
                    "status": "success",
                    "data": {"preferences": [{"type": {"bad": 1}}]},
                }
            ]
        )
    )
    assert md == "已处理您的请求。"

    from utils.result_formatter import _fallback_text

    assert _fallback_text("  文本  ") == "文本"
    assert _fallback_text({"summary": "S"}) == "S"
    assert _fallback_text({}) == ""
    print("✓ 渲染失败兜底文本")


def test_itinerary_string_and_notes_variants():
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "status": "success",
                    "data": {"itinerary": " 北京三日游 "},
                }
            ]
        )
    )
    assert "北京三日游" in md

    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "status": "success",
                    "data": {
                        "itinerary": {
                            "notes": "带伞",
                            "daily_plans": [{"day": 1, "meals": {"dinner": "火锅"}}],
                        }
                    },
                }
            ]
        )
    )
    assert "带伞" in md and "火锅" in md

    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "status": "success",
                    "data": {"error": "缺少目的地"},
                }
            ]
        )
    )
    assert "缺少目的地" in md
    print("✓ 行程字符串 / 字符串 notes / 行程 error 渲染")


def test_agent_specific_empty_payloads_render_placeholder():
    cases = [
        {"agent_name": "event_collection", "status": "success", "data": {}},
        {"agent_name": "information_query", "status": "success", "data": {}},
        {"agent_name": "rag_knowledge", "status": "success", "data": {"answer": ""}},
        {"agent_name": "memory_query", "status": "success", "data": {}},
    ]
    assert result_to_markdown(_wrap(cases)) == "已处理您的请求。"
    # 空偏好条目（非 dict / value 为 null）不会落库，回显也不能假装「已更新」
    for empty_prefs in ([None], [{"type": "hotel_brands", "value": None}]):
        md = result_to_markdown(
            _wrap(
                [
                    {
                        "agent_name": "preference",
                        "status": "success",
                        "data": {"preferences": empty_prefs},
                    }
                ]
            )
        )
        assert md == "已处理您的请求。", (empty_prefs, md)
    print("✓ 各智能体空载荷渲染占位")


def test_renderer_empty_result_falls_back_to_text():
    """渲染器对不认识的载荷返回空串时用 _fallback_text 兜底，不丢内容。"""
    payload = _wrap(
        [
            {
                "agent_name": "itinerary_planning",
                "status": "success",
                "data": {"output": "模型返回的纯文本行程说明"},
            }
        ]
    )
    md = result_to_markdown(payload)
    assert "模型返回的纯文本行程说明" in md, md
    assert md != "已处理您的请求。"
    print("✓ 渲染器空结果兜底为可读文本")


def test_rag_snippet_truncation_and_skip_non_dict():
    long_text = "标准" * 100  # 200 字，超过 140 字截断阈值
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "rag_knowledge",
                    "status": "success",
                    "data": {
                        "answer": "答案",
                        "retrieved_documents": [
                            "坏文档",
                            {"content": ""},
                            {"content": long_text, "metadata": {"title": "制度.txt"}},
                        ],
                    },
                }
            ]
        )
    )
    assert "制度.txt" in md
    assert "…" in md, "超长片段应截断并加省略号"
    assert "坏文档" not in md, "非字典文档不参与渲染"
    print("✓ RAG 片段截断 / 非字典文档跳过")


def test_preference_append_variants_and_legacy_dict():
    """Append / add / 追加 都渲染为「追加」；旧格式 {type: value} 字典不再渲染为空。"""
    for action in ("Append", "add", "追加", "append"):
        data = _wrap([
            {
                "agent_name": "preference",
                "priority": 1,
                "status": "success",
                "data": {
                    "preferences": [
                        {"type": "hotel_brands", "value": ["如家"], "action": action}
                    ]
                },
            }
        ])
        md = result_to_markdown(data)
        assert "追加" in md, f"action={action} 应渲染为追加"
        assert "['如家']" not in md and "如家" in md

    legacy = _wrap([
        {
            "agent_name": "preference",
            "priority": 1,
            "status": "success",
            "data": {
                "preferences": {
                    "hotel_brands": ["汉庭", "如家"],
                    "home_location": "上海",
                }
            },
        }
    ])
    md = result_to_markdown(legacy)
    assert "汉庭" in md and "如家" in md and "上海" in md
    assert "['汉庭'" not in md
    print("✓ 偏好追加变体与旧格式字典渲染")


def test_event_collection_type_tolerance():
    """missing_info 为字符串不能拆成单字；列表字段不输出 Python repr。"""
    data = _wrap([
        {
            "agent_name": "event_collection",
            "priority": 1,
            "status": "success",
            "data": {"destination": ["上海", "杭州"], "missing_info": "出发日期"},
        }
    ])
    md = result_to_markdown(data)
    assert "上海、杭州" in md
    assert "['上海'" not in md
    assert "出发日期" in md and "出、发、日、期" not in md

    nested_bad = _wrap([
        {
            "agent_name": "event_collection",
            "priority": 1,
            "status": "success",
            "data": {"data": "not-a-dict", "origin": "北京"},
        }
    ])
    assert "北京" in result_to_markdown(nested_bad)
    print("✓ 事项收集字段类型容错")


def test_null_values_render_defaults_not_none():
    """模型输出显式 null：偏好跳过（不会落库）、行程回退默认文案，不出现字面量 None。"""
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "preference",
                    "status": "success",
                    "data": {
                        "preferences": [
                            {"type": "hotel_brands", "value": ["汉庭", None]},
                            {"type": "budget_level", "value": None},
                        ]
                    },
                }
            ]
        )
    )
    assert "汉庭" in md and "None" not in md, md

    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "status": "success",
                    "data": {
                        "itinerary": {
                            "title": None,
                            "daily_plans": [
                                {
                                    "day": None,
                                    "activities": [{"time": None, "activity": "出发"}],
                                }
                            ],
                        }
                    },
                }
            ]
        )
    )
    assert "## ✈️ 行程规划" in md, md
    assert "第 ? 天" in md, md
    assert "None" not in md, md
    print("✓ 显式 null 渲染回退（偏好跳过 / 行程默认文案）")


def test_preference_nested_data_and_empty_legacy_values():
    """data.data 嵌套要回显；旧格式空值不能宣称已更新（与落库同口径）。"""
    nested = _wrap(
        [
            {
                "agent_name": "preference",
                "priority": 1,
                "status": "success",
                "data": {
                    "data": {
                        "preferences": [{"type": "airlines", "value": "东航"}]
                    }
                },
            }
        ]
    )
    md = result_to_markdown(nested)
    assert "东航" in md, md
    assert "已处理您的请求" not in md, md

    legacy = _wrap(
        [
            {
                "agent_name": "preference",
                "priority": 1,
                "status": "success",
                "data": {
                    "preferences": {"airlines": "东航", "seat_preference": ""}
                },
            }
        ]
    )
    md = result_to_markdown(legacy)
    assert "东航" in md, md
    assert "座位偏好" not in md, "空值不落库，回显也不能宣称已更新"
    print("✓ 偏好嵌套与空值回显（与落库同口径）")


def test_preference_dict_value_and_legacy_message_fallback():
    """偏好值为字典时逐键渲染；旧格式全部被过滤时用兜底 message。"""
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "preference",
                    "status": "success",
                    "data": {
                        "preferences": [
                            {
                                "type": "hotel_brands",
                                "value": {"brand": "汉庭", "level": "舒适"},
                            }
                        ]
                    },
                }
            ]
        )
    )
    assert "汉庭" in md and "舒适" in md, md

    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "preference",
                    "status": "success",
                    "data": {
                        "preferences": {"home_location": ""},
                        "message": "已更新偏好（降级展示）",
                    },
                }
            ]
        )
    )
    assert md == "已更新偏好（降级展示）"
    print("✓ 偏好字典值渲染与旧格式 message 兜底")


def test_render_agent_exception_falls_back(monkeypatch):
    """单个智能体渲染抛异常：整轮回答降级为兜底文本，而不是 500。"""
    from utils import result_formatter as module

    def boom(agent_name, data):
        raise RuntimeError("render blew up")

    monkeypatch.setattr(module, "_render_agent", boom)
    md = module.result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "status": "success",
                    "data": {"summary": "兜底行程文本"},
                }
            ]
        )
    )
    assert md == "兜底行程文本"
    print("✓ 渲染异常走兜底文本")


def test_itinerary_tolerant_shapes_extra():
    """daily_plans 非列表 / activities 字典 / 非字典环节 / notes 非列表都容错。"""
    for payload in (
        {"itinerary": {"daily_plans": "不是列表", "notes": 123}},
        {},
    ):
        md = result_to_markdown(
            _wrap(
                [
                    {
                        "agent_name": "itinerary_planning",
                        "status": "success",
                        "data": payload,
                    }
                ]
            )
        )
        assert isinstance(md, str), payload
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "status": "success",
                    "data": {
                        "itinerary": {
                            "daily_plans": [
                                {
                                    "day": 1,
                                    "activities": {
                                        "上午": {
                                            "time": "09:00",
                                            "activity": "出发",
                                        }
                                    },
                                }
                            ]
                        }
                    },
                }
            ]
        )
    )
    assert "09:00" in md and "出发" in md, md
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "status": "success",
                    "data": {
                        "itinerary": {
                            "daily_plans": [
                                {"day": 2, "activities": ["直接字符串环节", 3]}
                            ]
                        }
                    },
                }
            ]
        )
    )
    assert "直接字符串环节" in md, md
    print("✓ 行程容错形状（非列表 / 字典 activities / 非字典环节）")


def test_object_results_are_normalized():
    """results 为对象 / 标量时按单条结果或无结果渲染，不迭代 dict 键。"""
    from utils.result_formatter import normalize_results

    item = {
        "agent_name": "information_query",
        "status": "success",
        "data": {"answer": "北京明天晴"},
    }
    assert result_to_markdown(_wrap(item)) == result_to_markdown(_wrap([item]))
    assert "北京明天晴" in result_to_markdown(_wrap(item))
    empty = {"status": "no_agents", "results": {}}
    assert result_to_markdown(empty) == result_to_markdown(
        {"status": "no_agents", "results": []}
    )
    assert normalize_results({"results": item}) == [item]
    assert normalize_results({"results": ["oops", 3, item]}) == [item]
    assert normalize_results({"results": "oops"}) == []
    assert normalize_results({"results": 5}) == []
    print("✓ results 对象 / 标量归一")


def test_event_collection_missing_non_list():
    """missing_info 非列表（数字）按空处理，其余字段照常渲染。"""
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "event_collection",
                    "status": "success",
                    "data": {"origin": "北京", "missing_info": 123},
                }
            ]
        )
    )
    assert "北京" in md and "还需要补充" not in md, md
    print("✓ event_collection missing_info 非列表容错")


def test_event_collection_missing_items_drop_non_strings():
    """missing_info 里的 null / 数字条目不能被 str() 成 None / 123 展示。"""
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "event_collection",
                    "status": "success",
                    "data": {
                        "origin": "北京",
                        "missing_info": ["出发日期", None, 123, {"field": "预算"}],
                    },
                }
            ]
        )
    )
    assert "出发日期" in md and "预算" in md, md
    assert "None" not in md and "123" not in md, md
    print("✓ event_collection missing_info 非字符串条目被丢弃")


def test_preference_single_object_renders_one_preference():
    """模型单对象偏差 {"type","value","action"} 按落库口径渲染为一条偏好。"""
    data = _wrap(
        [
            {
                "agent_name": "preference",
                "priority": 1,
                "status": "success",
                "data": {
                    "preferences": {
                        "type": "hotel_brands",
                        "value": ["汉庭"],
                        "action": "append",
                    }
                },
            }
        ]
    )
    md = result_to_markdown(data)
    assert "酒店偏好" in md and "汉庭" in md, md
    assert "type **设置为**" not in md, md
    assert "value **设置为**" not in md, md
    assert "action **设置为**" not in md, md
    print("✓ 单对象偏好偏差按一条偏好渲染")


def test_preference_legacy_explanatory_keys_not_rendered():
    """旧格式字典里的 note / message 等说明键不能回显为已更新偏好。"""
    data = _wrap(
        [
            {
                "agent_name": "preference",
                "priority": 1,
                "status": "success",
                "data": {
                    "preferences": {
                        "hotel_brands": ["汉庭"],
                        "note": "用户还提到下周去上海",
                        "message": "已记录",
                    }
                },
            }
        ]
    )
    md = result_to_markdown(data)
    assert "酒店偏好" in md and "汉庭" in md, md
    assert "note **设置为**" not in md, md
    assert "message **设置为**" not in md, md
    print("✓ 旧格式说明性键不回显为偏好")

def test_itinerary_renders_schedule_and_time_keyed_activities():
    """校验层接受的 schedule / 安排 / 时间区间键字典在 Markdown 里也可见。"""
    cases = [
        {"schedule": [{"time": "09:00-12:00", "title": "西湖"}]},
        {"安排": [{"time": "09:00-12:00", "name": "西湖"}]},
        {"activities": {"09:00-12:00": {"title": "西湖"}}},
        {"activities": [{"time": "09:00-12:00", "title": "西湖"}]},
        {"time_slots": [{"time": "09:00-12:00", "activity": "西湖"}]},
    ]
    for plan in cases:
        md = result_to_markdown(
            _wrap(
                [
                    {
                        "agent_name": "itinerary_planning",
                        "status": "success",
                        "data": {
                            "itinerary": {
                                "title": "杭州行",
                                "daily_plans": [{"day": 1, **plan}],
                            }
                        },
                    }
                ]
            )
        )
        assert "西湖" in md, plan
        assert "- ****" not in md, plan
    print("✓ schedule / 时间键字典活动在渲染层可见")


def test_itinerary_validation_warning_rendered():
    """validation.passed=false 时用户能看到未通过原因（实时 / CLI / 历史同一路径）。"""
    data = _wrap([
        {
            "agent_name": "itinerary_planning",
            "priority": 2,
            "status": "success",
            "data": {
                "itinerary": {
                    "title": "杭州二日",
                    "duration": "2天",
                    "daily_plans": [
                        {
                            "day": 1,
                            "activities": [
                                {"time": "09:00-11:00", "location": "西湖"}
                            ],
                        }
                    ],
                },
                "validation": {
                    "passed": False,
                    "issues": [
                        {"code": "budget_exceeded", "message": "预计费用 2000 元超出预算 1000 元"}
                    ],
                },
            },
        }
    ])
    text = result_to_markdown(data)
    assert "未通过行程校验" in text
    assert "超出预算" in text
    # 通过时不出现警告
    passed = _wrap([
        {
            "agent_name": "itinerary_planning",
            "priority": 2,
            "status": "success",
            "data": {
                "itinerary": {"title": "杭州一日", "daily_plans": []},
                "validation": {"passed": True, "issues": []},
            },
        }
    ])
    assert "未通过行程校验" not in result_to_markdown(passed)
    print("✓ 行程校验未通过时渲染警告")


def test_extra_skills_have_chinese_display_names():
    """六个 v2.0 simple 技能在失败块 / 历史渲染里显示中文名而不是目录名。"""
    from utils.result_formatter import display_name

    for skill in (
        "trip-budget",
        "packing-list",
        "travel-checklist",
        "local-transport",
        "safety-tips",
        "trip-notes",
    ):
        assert display_name(skill) != skill, skill
        # 历史 _meta 可能保存模型输出的混合大小写变体：显示名查找不敏感
        assert display_name(skill.title().replace("-", " ").replace(" ", "-")) != skill
        assert display_name(skill.upper()) != skill
    # 未知名称保持原样
    assert display_name("unknown_agent") == "unknown_agent"
    print("✓ 扩展技能具备中文显示名（大小写变体同样命中）")


def test_preference_over_limit_value_not_rendered():
    """序列化超限的偏好值不会落库：回显不能宣称「已更新」。"""
    from utils.result_formatter import result_to_markdown

    huge = "x" * 12000
    data = {
        "results": [
            {
                "agent_name": "preference",
                "status": "success",
                "data": {
                    "preferences": [
                        {"type": "hotel_brands", "value": huge, "action": "replace"}
                    ]
                },
            }
        ]
    }
    rendered = result_to_markdown(data)
    assert "已更新偏好" not in rendered, rendered[:200]
    assert huge[:50] not in rendered

    ok = {
        "results": [
            {
                "agent_name": "preference",
                "status": "success",
                "data": {
                    "preferences": [
                        {"type": "hotel_brands", "value": "汉庭", "action": "replace"}
                    ]
                },
            }
        ]
    }
    assert "已更新偏好" in result_to_markdown(ok)
    print("✓ 超限偏好值不渲染「已更新」")


def test_preference_list_explanatory_not_rendered():
    """列表格式的 note / summary / status 说明性条目不能回显为「已更新」。"""
    data = _wrap([
        {
            "agent_name": "preference",
            "priority": 1,
            "status": "success",
            "data": {
                "preferences": [
                    {"type": "hotel_brands", "value": "汉庭"},
                    {"type": "note", "value": "用户还提到下周去上海"},
                    {"type": "summary", "value": "已记录"},
                    {"type": "status", "value": "ok"},
                ]
            },
        }
    ])
    md = result_to_markdown(data)
    assert "已更新偏好" in md
    assert "酒店偏好" in md and "汉庭" in md
    assert "用户还提到下周去上海" not in md
    assert "已记录" not in md
    print("✓ 列表格式说明性 type 不回显")


def test_information_query_nested_data_fallback():
    """information_query 结果再包一层 data.data 时仍能渲染（与 CLI 同口径）。"""
    data = _wrap([
        {
            "agent_name": "information_query",
            "priority": 1,
            "status": "success",
            "data": {
                "data": {
                    "results": {
                        "summary": "天气晴，25 度",
                        "sources": [{"url": "https://example.com/a"}],
                    }
                }
            },
        }
    ])
    md = result_to_markdown(data)
    assert "天气晴，25 度" in md
    assert "https://example.com/a" in md
    print("✓ information_query 嵌套 data.data 渲染")


def test_rag_nested_data_fallback():
    """rag_knowledge 结果再包一层 data.data 时仍能渲染（与 CLI 同口径）。"""
    data = _wrap([
        {
            "agent_name": "rag_knowledge",
            "priority": 1,
            "status": "success",
            "data": {
                "data": {
                    "answer": "住宿标准 500 元",
                    "retrieved_documents": [
                        {
                            "content": "一线城市住宿标准 500 元。",
                            "metadata": {"parent_doc": "差旅制度.txt"},
                        }
                    ],
                }
            },
        }
    ])
    md = result_to_markdown(data)
    assert "住宿标准 500 元" in md
    assert "差旅制度.txt" in md
    print("✓ rag_knowledge 嵌套 data.data 渲染")


def test_unclosed_code_fence_does_not_swallow_next_result():
    """某个技能答案里未闭合的围栏不能把后续技能结果吞进同一个代码块。"""
    data = _wrap([
        {
            "agent_name": "packing-list",
            "status": "success",
            "data": {"answer": "清单：\n```python\nprint(1)"},
        },
        {
            "agent_name": "trip-budget",
            "status": "success",
            "data": {"answer": "预算约 2500 元"},
        },
    ])
    md = result_to_markdown(data)
    assert md.count("```") % 2 == 0, md
    assert md.rstrip().endswith("预算约 2500 元"), md
    print("✓ 未闭合围栏按块补齐，不吞并后续结果")


def test_error_block_unclosed_fence_does_not_swallow_next_result():
    """失败原因里的换行 + 未闭合围栏同样要平衡，后续结果不能进代码块。"""
    data = _wrap([
        {
            "agent_name": "plan-trip",
            "status": "error",
            "data": {},
            "message": "上游 502\n```json\n{\"error\": ",
        },
        {
            "agent_name": "trip-budget",
            "status": "success",
            "data": {"answer": "预算约 2500 元"},
        },
    ])
    md = result_to_markdown(data)
    assert md.count("```") % 2 == 0, md
    assert md.rstrip().endswith("预算约 2500 元"), md
    print("✓ 失败块未闭合围栏按块补齐")


def test_mixed_case_and_directory_names_render_structured_payloads():
    """历史 / 导入结果的混合大小写或目录名 agent_name 不能退化成占位。"""
    itinerary = {
        "itinerary": {
            "title": "北京三日行程",
            "daily_plans": [{"day": 1, "activities": [{"time": "09:00", "activity": "出发"}]}],
        }
    }
    for name in ("Itinerary_Planning", "Plan-Trip", "itinerary-planning"):
        md = result_to_markdown(
            _wrap([
                {
                    "agent_name": name,
                    "status": "success",
                    "data": itinerary,
                }
            ])
        )
        assert "北京三日行程" in md, (name, md)
        assert md != "已处理您的请求。", (name, md)
    md = result_to_markdown(
        _wrap([
            {
                "agent_name": "Event_Collection",
                "status": "success",
                "data": {"destination": "上海"},
            }
        ])
    )
    assert "上海" in md and "上海" in md.split("已收集行程信息")[1], md
    print("✓ 混合大小写 / 目录名 agent_name 正确渲染")


def test_simple_skill_result_key_without_answer_still_renders():
    """外部 / 人工记录只有六技能 result_key、缺 answer 时正文不被丢弃。"""
    for agent, key in (
        ("trip-budget", "budget_advice"),
        ("packing-list", "packing_list"),
        ("travel-checklist", "checklist"),
        ("local-transport", "transport_advice"),
        ("safety-tips", "safety_tips"),
        ("trip-notes", "trip_notes"),
    ):
        data = _wrap([
            {"agent_name": agent, "status": "success", "data": {key: "建议正文"}}
        ])
        md = result_to_markdown(data)
        assert "建议正文" in md, (agent, md)
    print("✓ 六技能 result_key 缺 answer 时仍渲染正文")


def test_information_query_non_list_sources_not_crash():
    """sources 为 dict / 字符串 / 标量时不能让整段答案被兜底成占位。"""
    for bad in ({"url": "https://x"}, "https://x", 5):
        data = _wrap(
            [
                {
                    "agent_name": "information_query",
                    "status": "success",
                    "data": {"results": {"summary": "北京晴 25C", "sources": bad}},
                }
            ]
        )
        md = result_to_markdown(data)
        assert "北京晴 25C" in md, (bad, md)
        assert md != "已处理您的请求。", (bad, md)
        assert "1. h" not in md  # 字符串不再按字符生成假来源
    print("✓ information_query 非列表 sources 不再崩坏整段答案")


def test_normalize_missing_items_bare_dict():
    """missing_info 为裸 dict 时仍取出 field/name/description。"""
    from utils.result_formatter import normalize_missing_items

    assert normalize_missing_items({"field": "出发日期"}) == ["出发日期"]
    assert normalize_missing_items({"x": 1}) == []
    assert normalize_missing_items("出发日期") == ["出发日期"]
    # 完整渲染路径同样出现「还需要补充」
    data = _wrap(
        [
            {
                "agent_name": "event_collection",
                "status": "success",
                "data": {
                    "destination": "上海",
                    "start_date": "2026-12-01",
                    "missing_info": {"field": "出发日期"},
                },
            }
        ]
    )
    assert "出发日期" in result_to_markdown(data)
    print("✓ normalize_missing_items 兼容裸 dict")


def test_event_collection_nested_missing_info_rendered():
    """嵌套 data 里的 missing_info 与 CLI / 聚合同口径渲染。"""
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "event_collection",
                    "priority": 1,
                    "status": "success",
                    "data": {
                        "data": {
                            "origin": "北京",
                            "destination": "杭州",
                            "missing_info": ["返程日期"],
                        }
                    },
                }
            ]
        )
    )
    assert "目的地：杭州" in md
    assert "还需要补充：返程日期" in md
    # 外层优先（不把两层列表混在一起）
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "event_collection",
                    "priority": 1,
                    "status": "success",
                    "data": {
                        "missing_info": ["出发日期"],
                        "data": {"destination": "杭州", "missing_info": ["返程日期"]},
                    },
                }
            ]
        )
    )
    assert "出发日期" in md and "返程日期" not in md, md
    print("✓ 事项嵌套 missing_info 被渲染")


def test_itinerary_missing_info_rendered():
    """行程规划顶层 / 嵌套的 missing_info 在行程渲染后提示。"""
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "priority": 2,
                    "status": "success",
                    "data": {
                        "itinerary": {"title": "北京三日", "duration": "3天"},
                        "missing_info": ["具体出发日期", "出发地"],
                    },
                }
            ]
        )
    )
    assert "北京三日" in md
    assert "还需要补充：具体出发日期、出发地" in md
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "priority": 2,
                    "status": "success",
                    "data": {
                        "data": {
                            "itinerary": {"title": "杭州两日", "duration": "2天"},
                            "missing_info": ["返程日期"],
                        }
                    },
                }
            ]
        )
    )
    assert "杭州两日" in md and "还需要补充：返程日期" in md
    # 无缺失时行为不变
    md = result_to_markdown(
        _wrap(
            [
                {
                    "agent_name": "itinerary_planning",
                    "priority": 2,
                    "status": "success",
                    "data": {"itinerary": {"title": "上海一日", "duration": "1天"}},
                }
            ]
        )
    )
    assert "还需要补充" not in md
    print("✓ 行程 missing_info 被渲染")


def test_balance_code_fences_skips_oversized_line_counts():
    """超长消息跳过逐行围栏平衡（与 session_markdown 的行数口径一致）。"""
    import utils.result_formatter as formatter
    from utils import session_markdown

    assert formatter._MAX_FENCE_SCAN_LINES == session_markdown._MAX_BODY_LINES

    class _NoSplit(str):
        def split(self, *args, **kwargs):
            raise AssertionError("超长文本不应逐行 split")

    big = _NoSplit("ab\n" * (formatter._MAX_FENCE_SCAN_LINES + 1))
    assert formatter._balance_code_fences(big) is big

    # 恰在上限内仍执行平衡（未闭合围栏被补齐）
    at_limit = "```\n" + "ab\n" * (formatter._MAX_FENCE_SCAN_LINES - 1)
    assert formatter._balance_code_fences(at_limit).endswith("\n```")
    print("✓ 超长消息跳过围栏平衡")


def test_itinerary_dict_plans_keep_keys_and_order():
    """字典形态 daily_plans：保留日键、按日历序渲染，不出现「第 ? 天」/ repr。"""
    data = _wrap([
        {
            "agent_name": "itinerary_planning",
            "status": "success",
            "data": {
                "itinerary": {
                    "title": "长途行程",
                    "daily_plans": {
                        "第10天": {"activities": [{"time": "09:00", "activity": "返程"}]},
                        "Day 2": [{"time": "09:00", "activity": "灵隐寺"}],
                        "第1天": {"date": "2026-01-10", "activities": [{"time": "09:00", "activity": "西湖"}]},
                    },
                }
            },
        }
    ])
    md = result_to_markdown(data)
    assert md.index("第 1 天") < md.index("第 2 天") < md.index("第 10 天"), md
    assert "第 ? 天" not in md, md
    assert "[{" not in md and "{'" not in md, "字典值不能渲染成 Python repr"
    assert "西湖" in md and "灵隐寺" in md and "返程" in md, md
    assert "2026-01-10" in md, md
    print("✓ 字典形态每日计划保留日键与顺序")


def test_itinerary_contract_fields_rendered():
    """plan-trip schema 的 route / estimated_budget / date·city·theme 必须展示。"""
    data = _wrap([
        {
            "agent_name": "itinerary_planning",
            "status": "success",
            "data": {
                "itinerary": {
                    "title": "杭州两日",
                    "duration": "2天",
                    "route": "上海 -> 杭州",
                    "estimated_budget": "约 800 元",
                    "daily_plans": [
                        {
                            "day": 1,
                            "date": "2026-01-10",
                            "city": "杭州",
                            "theme": "西湖漫步",
                            "activities": [{"time": "09:00", "activity": "西湖"}],
                        }
                    ],
                    "notes": ["带伞"],
                }
            },
        }
    ])
    md = result_to_markdown(data)
    assert "**路线**：上海 -> 杭州" in md, md
    assert "**预估预算**：约 800 元" in md, md
    assert "第 1 天（2026-01-10 · 杭州）" in md, md
    assert "**主题**：西湖漫步" in md, md
    print("✓ 行程契约字段 route/预算/日期/城市/主题 均渲染")


def test_itinerary_string_activity_and_scalar_dict_rendered():
    """activities 为字符串 / 键→标量字典时要展示原文，不能空标题或空 bullet。"""
    data = _wrap([
        {
            "agent_name": "itinerary_planning",
            "status": "success",
            "data": {
                "itinerary": {
                    "title": "轻松行",
                    "daily_plans": [
                        {"day": 1, "activities": "逛西湖"},
                        {"day": 2, "activities": {"morning": "散步", "afternoon": "喝茶"}},
                        {"day": 3, "activities": [], "meals": ["面", "茶"]},
                    ],
                    "notes": {"天气": "带伞"},
                }
            },
        }
    ])
    md = result_to_markdown(data)
    assert "- 逛西湖" in md, md
    assert "morning" in md and "散步" in md, md
    assert "afternoon" in md and "喝茶" in md, md
    assert "面" in md and "🍽️" in md, md
    assert "带伞" in md, md
    assert "- ****" not in md, md
    print("✓ 字符串 / 标量活动与列表餐食、字典注意事项均展示")


def test_inline_triple_backtick_not_treated_as_fence():
    """行首内联三反引号（info string 含反引号）不是 CommonMark 开围栏。"""
    from utils.result_formatter import _balance_code_fences

    text = "```json``` 是示例"
    assert _balance_code_fences(text) == text
    print("✓ 内联三反引号不补闭合围栏")


def test_preference_wrapped_legacy_dict_rendered():
    """包裹层 + 旧格式 {type: value} 字典：落库成功的偏好必须回显。"""
    data = _wrap([
        {
            "agent_name": "preference",
            "status": "success",
            "data": {"preferences": {"preferences": {"hotel_brands": "汉庭"}}},
        }
    ])
    md = result_to_markdown(data)
    assert "已更新偏好" in md and "酒店偏好" in md and "汉庭" in md, md
    print("✓ 包裹层 + 旧字典偏好可回显")


def test_food_preference_display_name():
    """SKILL.md 文档化的 food_preference 显示中文名。"""
    data = _wrap([
        {
            "agent_name": "preference",
            "status": "success",
            "data": {"preferences": [{"type": "food_preference", "value": "火锅"}]},
        }
    ])
    md = result_to_markdown(data)
    assert "美食偏好" in md and "火锅" in md, md
    print("✓ 美食偏好显示中文名")


def test_error_with_string_data_keeps_reason():
    """error 条目的 data 是字符串时按失败原因展示，不退化成「未知错误」。"""
    data = _wrap([
        {"agent_name": "trip-budget", "status": "error", "data": "模型返回被截断"}
    ])
    md = result_to_markdown(data)
    assert "模型返回被截断" in md, md
    assert "未知错误" not in md, md
    print("✓ 错误条目字符串 data 作为失败原因")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_itinerary()
    test_preference()
    test_rag_answer_with_sources()
    test_rag_malformed_documents()
    test_information_query_sources()
    test_error_result()
    test_no_agents()
    test_itinerary_malformed_shapes_do_not_crash()
    test_event_collection_and_memory_query()
    test_information_query_variants_and_fallback_agent()
    test_empty_and_malformed_results()
    test_render_failure_falls_back_to_text()
    test_itinerary_string_and_notes_variants()
    test_agent_specific_empty_payloads_render_placeholder()
    test_renderer_empty_result_falls_back_to_text()
    test_rag_snippet_truncation_and_skip_non_dict()
    test_rag_sources_align_with_snippets_per_document()
    test_preference_append_variants_and_legacy_dict()
    test_preference_nested_data_and_empty_legacy_values()
    test_event_collection_type_tolerance()
    test_null_values_render_defaults_not_none()
    test_preference_dict_value_and_legacy_message_fallback()
    test_preference_single_object_renders_one_preference()
    test_preference_legacy_explanatory_keys_not_rendered()
    test_itinerary_tolerant_shapes_extra()
    test_itinerary_renders_schedule_and_time_keyed_activities()
    test_event_collection_missing_non_list()
    test_event_collection_missing_items_drop_non_strings()
    test_object_results_are_normalized()
    test_itinerary_validation_warning_rendered()
    test_extra_skills_have_chinese_display_names()
    test_preference_over_limit_value_not_rendered()
    test_preference_list_explanatory_not_rendered()
    test_information_query_nested_data_fallback()
    test_information_query_non_list_sources_not_crash()
    test_normalize_missing_items_bare_dict()
    test_event_collection_nested_missing_info_rendered()
    test_itinerary_missing_info_rendered()
    test_rag_nested_data_fallback()
    test_rag_duplicate_source_names_not_merged()
    test_unclosed_code_fence_does_not_swallow_next_result()
    test_error_block_unclosed_fence_does_not_swallow_next_result()
    test_mixed_case_and_directory_names_render_structured_payloads()
    test_simple_skill_result_key_without_answer_still_renders()
    _mp = __import__("pytest").MonkeyPatch()
    try:
        test_render_agent_exception_falls_back(_mp)
    finally:
        _mp.undo()
    test_balance_code_fences_skips_oversized_line_counts()
    test_itinerary_dict_plans_keep_keys_and_order()
    test_itinerary_contract_fields_rendered()
    test_itinerary_string_activity_and_scalar_dict_rendered()
    test_inline_triple_backtick_not_treated_as_fence()
    test_preference_wrapped_legacy_dict_rendered()
    test_food_preference_display_name()
    test_error_with_string_data_keeps_reason()
    test_itinerary_daily_plan_none_slots_and_dict_lists()
    print("\n全部通过")
