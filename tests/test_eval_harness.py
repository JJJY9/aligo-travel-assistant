"""Personal Agent 评测骨架与用例生成测试（纯 Python）。

覆盖：规则验收（意图 / 关键词 / 禁用词）、Judge 分数、总体与分类汇总、
预测异常、500 条分层用例生成与 JSONL 导出。

运行：python tests/test_eval_harness.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.eval_cases import _TEMPLATES, build_cases, dump_cases
from utils.eval_harness import evaluate_case, run_eval


def _case(**overrides):
    base = {
        "id": "c1",
        "category": "plan_trip",
        "query": "帮我规划杭州 3 天行程",
        "expected_intents": ["itinerary_planning"],
        "required_keywords": ["杭州"],
        "forbidden_keywords": ["无法安排"],
    }
    base.update(overrides)
    return base


def test_evaluate_case_passes():
    result = evaluate_case(
        _case(),
        {"intents": ["itinerary_planning"], "answer": "杭州三天行程如下"},
    )
    assert result["passed"] is True
    assert result["reasons"] == []
    print("✓ 合规回答通过规则验收")


def test_evaluate_case_reports_reasons():
    mismatch = evaluate_case(
        _case(),
        {"intents": ["information_query"], "answer": "无法安排"},
    )
    assert mismatch["passed"] is False
    text = " ".join(mismatch["reasons"])
    assert "意图不匹配" in text
    assert "缺少关键词" in text
    assert "禁用内容" in text
    print("✓ 意图 / 关键词 / 禁用词原因")


def test_judge_score_and_failure():
    case = _case(required_keywords=[], forbidden_keywords=[])
    good = evaluate_case(
        case,
        {"intents": ["itinerary_planning"], "answer": "ok"},
        judge=lambda case, answer: 0.8,
    )
    assert good["passed"] is True and good["judge_score"] == 0.8

    bad = evaluate_case(
        case,
        {"intents": ["itinerary_planning"], "answer": "ok"},
        judge=lambda case, answer: 0.2,
    )
    assert bad["passed"] is False
    assert "Judge 分数" in " ".join(bad["reasons"])

    def _boom(case, answer):
        raise RuntimeError("judge down")

    fallback = evaluate_case(
        case,
        {"intents": ["itinerary_planning"], "answer": "ok"},
        judge=_boom,
    )
    assert fallback["passed"] is True, "Judge 故障不应一票否决规则通过"
    assert "Judge 调用失败" in " ".join(fallback["reasons"])
    print("✓ Judge 分数与故障兜底")


def test_judge_invalid_scores_are_unscored_not_crash():
    """非数字 / NaN 分数按未评分处理：不能崩溃，也不能静默算通过后污染均值。"""
    case = _case(required_keywords=[], forbidden_keywords=[])

    def _text_judge(case, answer):
        return "oops"

    result = evaluate_case(
        case, {"intents": ["itinerary_planning"], "answer": "ok"}, judge=_text_judge
    )
    assert result["judge_score"] is None
    assert "Judge 调用失败" in " ".join(result["reasons"])

    def _nan_judge(case, answer):
        return float("nan")

    result = evaluate_case(
        case, {"intents": ["itinerary_planning"], "answer": "ok"}, judge=_nan_judge
    )
    assert result["judge_score"] is None
    assert "Judge 调用失败" in " ".join(result["reasons"])

    # 0–100 分制的越界分数不能按 ≥0.6 静默判通过，也不能污染 judge_mean
    def _out_of_range_judge(case, answer):
        return 85

    result = evaluate_case(
        case,
        {"intents": ["itinerary_planning"], "answer": "ok"},
        judge=_out_of_range_judge,
    )
    assert result["judge_score"] is None
    assert "Judge 调用失败" in " ".join(result["reasons"])
    summary = run_eval([case], lambda c: {"intents": ["itinerary_planning"]}, judge=_out_of_range_judge)
    assert summary["passed"] == 1
    assert summary["judge_mean"] is None
    print("✓ 非法 Judge 分数按未评分处理")


def test_prediction_error_is_failure_even_for_empty_expectations():
    """带 error 标记的预测必须失败：空意图集合与问候类期望相等，不能白送通过。"""
    case = _case(
        category="greeting",
        expected_intents=[],
        required_keywords=[],
        forbidden_keywords=[],
    )
    result = evaluate_case(
        case, {"intents": [], "answer": "", "error": "预测异常：TimeoutError"}
    )
    assert result["passed"] is False
    assert "预测不可用" in " ".join(result["reasons"])
    print("✓ 预测 error 标记按失败计分")


def test_empty_expected_intents_still_checked():
    """空期望意图（问候）也必须完全匹配，不能被跳过。"""
    case = _case(
        category="greeting",
        expected_intents=[],
        required_keywords=[],
        forbidden_keywords=[],
    )
    wrong = evaluate_case(
        case, {"intents": ["itinerary_planning"], "answer": ""}
    )
    assert wrong["passed"] is False
    assert "意图不匹配" in " ".join(wrong["reasons"])
    right = evaluate_case(case, {"intents": [], "answer": ""})
    assert right["passed"] is True
    print("✓ 空期望意图仍严格匹配")


def test_run_eval_aggregates_and_handles_errors():
    cases = [
        _case(id="ok", required_keywords=[], forbidden_keywords=[]),
        _case(id="bad", required_keywords=["灵隐寺"], forbidden_keywords=[]),
        _case(id="boom", required_keywords=[], forbidden_keywords=[]),
    ]

    def predict(case):
        if case["id"] == "boom":
            raise RuntimeError("model down")
        answer = "杭州行程" if case["id"] == "ok" else "杭州行程"
        return {"intents": ["itinerary_planning"], "answer": answer}

    summary = run_eval(cases, predict)
    assert summary["total"] == 3
    assert summary["passed"] == 1
    assert summary["pass_at_1"] == 1 / 3
    bucket = summary["by_category"]["plan_trip"]
    assert bucket == {"total": 3, "passed": 1}
    failure_ids = {item["id"] for item in summary["failures"]}
    assert failure_ids == {"bad", "boom"}
    print("✓ 总体 / 分类汇总与预测异常")


def test_build_cases_covers_all_categories():
    cases = build_cases(count=500)
    assert len(cases) == 500
    categories = {case["category"] for case in cases}
    assert len(categories) == len(_TEMPLATES), categories
    assert len({case["id"] for case in cases}) == 500
    assert len({case["query"] for case in cases}) == 500
    for case in cases:
        assert isinstance(case["expected_intents"], list)
        # greeting / other 按「不调度任何智能体」计分
        if case["category"] not in {"greeting", "other"}:
            assert case["expected_intents"], case
        assert isinstance(case["required_keywords"], list)
        assert isinstance(case["forbidden_keywords"], list)
        # 唯一化后缀只用于标识，自然问句另存 base_query
        assert "（第" not in case["base_query"]
        assert case["base_query"] in case["query"]
    assert build_cases(count=500) == cases, "同参数生成必须确定性一致"
    print("✓ 500 条分层用例：全部类别、唯一 id / query、确定性")


def test_policy_rag_keywords_follow_template_wording():
    """「报销…上限」用例必须要求「上限」：模板参数漏传时恒为「标准」。"""
    policy = [c for c in build_cases(500) if c["category"] == "policy_rag"]
    assert policy
    upper = [c for c in policy if "上限" in c["query"]]
    assert upper, "默认题库应含「上限」措辞的 policy_rag 用例"
    for case in policy:
        expected = ["上限"] if "上限" in case["query"] else ["标准"]
        assert case["required_keywords"] == expected, case
    answer = {"intents": ["rag_knowledge"], "answer": "餐饮报销上限为每人100元"}
    upper_case = dict(upper[0], required_keywords=upper[0]["required_keywords"])
    assert evaluate_case(upper_case, answer)["passed"] is True, upper_case
    print("✓ policy_rag 关键词随模板措辞（上限 / 标准）")


def test_build_cases_avoid_same_origin_and_destination():
    """出发地 / 目的地的槽位独立抽样：同城出行不是有效评测问题。"""
    for case in build_cases(500):
        if case["category"] in {"event_collection", "multi_intent"}:
            keywords = case["required_keywords"]
            assert len(set(keywords)) == len(keywords), case
    print("✓ 出行用例不出现出发地=目的地")


def test_run_eval_falsy_prediction_is_invalid_not_pass():
    """预测返回假值非对象（None / "" / 0 / [] / False）不能按空预测白送通过。"""
    case = _case(
        category="greeting",
        expected_intents=[],
        required_keywords=[],
        forbidden_keywords=[],
    )
    for value in (None, "", 0, [], False):
        summary = run_eval([case], lambda c, v=value: v)
        assert summary["passed"] == 0, value
        assert "预测返回类型非法" in " ".join(summary["failures"][0]["reasons"])
    # 空 dict 仍是合法预测（无意图），问候用例照常通过
    assert run_eval([case], lambda c: {})["passed"] == 1
    print("✓ 假值预测判失败，空 dict 仍按合法空预测计分")


def test_intent_names_are_trimmed_before_compare():
    """意图名带首尾空白时按同一标准归一，纯空白项仍视为空集合。"""
    padded = _case(
        expected_intents=[" itinerary_planning "],
        required_keywords=[],
        forbidden_keywords=[],
    )
    assert evaluate_case(
        padded, {"intents": ["itinerary_planning"], "answer": ""}
    )["passed"] is True
    blank = _case(
        category="greeting",
        expected_intents=["   "],
        required_keywords=[],
        forbidden_keywords=[],
    )
    assert evaluate_case(blank, {"intents": [], "answer": ""})["passed"] is True
    print("✓ 意图名首尾空白归一")


def test_build_cases_cover_every_runnable_skill():
    """评测标注必须能被真实技能清单产出：新增 / 改名技能后题库不能悄悄漏测。"""
    from utils.agent_names import canonical_agent_name
    from utils.skill_paths import resolve_skills_root, skill_scripts

    expected: set[str] = set()
    for case in build_cases(count=500):
        expected.update(case["expected_intents"])
    skills = {
        canonical_agent_name(name)
        for name in skill_scripts(resolve_skills_root())
    }
    missing = skills - expected
    assert not missing, f"评测用例未覆盖以下技能：{sorted(missing)}"
    print("✓ 评测用例覆盖全部可调度技能")


def test_dump_cases_jsonl_roundtrip():
    cases = build_cases(count=12)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cases.jsonl"
        dump_cases(path, cases)
        lines = path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 12
        assert json.loads(lines[0])["id"] == cases[0]["id"]
        # 覆盖守卫：已存在文件默认拒绝（与其它导出命令一致），--force 才覆盖
        with pytest.raises(FileExistsError):
            dump_cases(path, build_cases(count=3))
        assert len(path.read_text(encoding="utf-8").splitlines()) == 12
        dump_cases(path, build_cases(count=3), force=True)
        assert len(path.read_text(encoding="utf-8").splitlines()) == 3
    print("✓ 评测用例 JSONL 导出（默认拒绝覆盖，--force 覆盖）")


def test_invalid_case_is_failure_not_pass():
    """缺字段 / 字段类型错误的用例必须判失败，不能按空值白送通过。"""
    missing = evaluate_case({"id": "x"}, {"intents": [], "answer": ""})
    assert missing["passed"] is False
    assert "用例无效" in " ".join(missing["reasons"])

    bad_type = evaluate_case(
        {"expected_intents": [], "required_keywords": 5},
        {"intents": [], "answer": ""},
    )
    assert bad_type["passed"] is False
    assert "required_keywords" in " ".join(bad_type["reasons"])

    # 关键词写成字符串会被拆成单字匹配，同样按无效用例拒绝
    bad_str = evaluate_case(
        {"expected_intents": [], "forbidden_keywords": "无法"},
        {"intents": [], "answer": ""},
    )
    assert bad_str["passed"] is False

    bad_prediction = evaluate_case(
        _case(required_keywords=[], forbidden_keywords=[]), "oops"
    )
    assert bad_prediction["passed"] is False
    assert "预测返回类型非法" in " ".join(bad_prediction["reasons"])
    print("✓ 坏用例 / 坏预测判失败而非崩溃或白送通过")


def test_run_eval_isolates_invalid_case():
    """一条坏用例只让自己失败，其余照常计分。"""
    cases = [
        _case(id="ok1"),
        {"id": "bad", "category": "x"},
        _case(id="ok2"),
    ]

    def predict(case):
        return {"intents": ["itinerary_planning"], "answer": "杭州三天"}

    summary = run_eval(cases, predict)
    assert summary["total"] == 3
    assert summary["passed"] == 2
    assert [item["id"] for item in summary["failures"]] == ["bad"]
    print("✓ 坏用例隔离：整批不再因 TypeError 中止")


if __name__ == "__main__":
    import _stdio

    _stdio.ensure_utf8()
    test_evaluate_case_passes()
    test_evaluate_case_reports_reasons()
    test_judge_score_and_failure()
    test_judge_invalid_scores_are_unscored_not_crash()
    test_run_eval_falsy_prediction_is_invalid_not_pass()
    test_intent_names_are_trimmed_before_compare()
    test_prediction_error_is_failure_even_for_empty_expectations()
    test_empty_expected_intents_still_checked()
    test_invalid_case_is_failure_not_pass()
    test_run_eval_isolates_invalid_case()
    test_run_eval_aggregates_and_handles_errors()
    test_build_cases_covers_all_categories()
    test_policy_rag_keywords_follow_template_wording()
    test_build_cases_avoid_same_origin_and_destination()
    test_build_cases_cover_every_runnable_skill()
    test_dump_cases_jsonl_roundtrip()
    print("\n全部通过")
