"""CLI `eval-cases` 评测用例生成测试（无需模型 / 网络）。

运行：python tests/test_cli_eval_cases.py
"""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import cli
from utils.eval_cases import build_cases


def test_parse_eval_cases_args():
    """默认值、等号形式与非法参数。"""
    assert cli._parse_eval_cases_args([]) == (500, 7, None, False, False)
    assert cli._parse_eval_cases_args(
        ["--count", "12", "--seed=3", "--out", "cases.jsonl", "--json"]
    ) == (12, 3, "cases.jsonl", True, False)
    assert cli._parse_eval_cases_args(
        ["--out", "cases.jsonl", "--force"]
    ) == (500, 7, "cases.jsonl", False, True)
    assert cli._parse_eval_cases_args(["--count", "abc"]) is None
    assert cli._parse_eval_cases_args(["--count", "5001"]) is None
    # 0 条用例会产出空数据集却报成功（同族 eval-agent 的合法域是 1..5000）
    assert cli._parse_eval_cases_args(["--count", "0"]) is None
    assert cli._parse_eval_cases_args(["--count=0000"]) is None
    # 前导零不影响数值：05000 即 5000（合法范围内）
    assert cli._parse_eval_cases_args(["--count", "05000"]) == (
        5000, 7, None, False, False
    )
    assert cli._parse_eval_cases_args(["--seed", "-1"]) is None
    assert cli._parse_eval_cases_args(["--out"]) is None
    # 仅不可见字符的输出路径与空白同口径按用法错误拒绝
    assert cli._parse_eval_cases_args(["--out", "​"]) is None
    assert cli._parse_eval_cases_args(["--unknown"]) is None
    print("✓ eval-cases 参数解析")


def test_run_eval_cases_writes_jsonl():
    """生成 12 条用例并写入 JSONL，内容与确定性生成器一致。"""
    root = tempfile.mkdtemp(prefix="chailv_eval_cases_")
    try:
        path = os.path.join(root, "cases.jsonl")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.run_eval_cases_standalone(12, 7, path)
        assert code == 0, output.getvalue()
        assert "已生成 12 条评测用例" in output.getvalue()
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        assert len(lines) == 12, lines
        rows = [json.loads(line) for line in lines]
        assert len({row["category"] for row in rows}) == 12
        assert rows == build_cases(12, 7), "落盘内容必须与生成器一致"
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("✓ eval-cases 写入 JSONL")


def test_run_eval_cases_write_failure_is_error():
    """输出路径不可写时返回 1 并给出原因。"""
    root = tempfile.mkdtemp(prefix="chailv_eval_cases_dir_")
    try:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.run_eval_cases_standalone(3, 7, root)
        assert code == 1
        # 目录目标明确报「目标是一个目录」，而不是误导用户加 --force
        assert "目标是一个目录" in output.getvalue(), output.getvalue()
        assert "生成评测用例失败" in output.getvalue(), output.getvalue()
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("✓ eval-cases 写入失败返回错误")


def test_build_cases_rejects_zero():
    """0 条不是有效评测集：CLI 与程序化调用同一口径拒绝。"""
    with pytest.raises(ValueError):
        build_cases(0, 7)
    root = tempfile.mkdtemp(prefix="chailv_eval_cases_zero_")
    try:
        path = os.path.join(root, "cases.jsonl")
        Path(path).write_text("{}\n", encoding="utf-8")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.run_eval_cases_standalone(0, 7, path, force=True)
        assert code == 1, output.getvalue()
        # 既有文件不能被「0 条成功」截断
        assert Path(path).read_text(encoding="utf-8") == "{}\n"
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("✓ build_cases(0) 拒绝且不截断既有文件")


def test_run_eval_cases_json_contract_and_overwrite_guard():
    """--json 负载、文件已存在 / --force 出口与独立问题数。"""
    root = tempfile.mkdtemp(prefix="chailv_eval_cases_json_")
    try:
        path = os.path.join(root, "cases.jsonl")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.run_eval_cases_standalone(12, 7, path, as_json=True)
        assert code == 0, output.getvalue()
        payload = json.loads(output.getvalue())
        assert payload["ok"] is True and payload["count"] == 12
        assert payload["seed"] == 7 and payload["path"] == str(Path(path))
        assert isinstance(payload["categories"], dict)
        # 独立问题数：去掉「（第 N 次确认）」后缀后的自然问句数量
        assert 1 <= payload["unique_queries"] <= 12

        # 已存在且未加 --force：JSON 失败对象 / 文本提示，都不截断原文件
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.run_eval_cases_standalone(3, 7, path, as_json=True)
        assert code == 1
        payload = json.loads(output.getvalue())
        assert payload["ok"] is False and "文件已存在" in payload["error"]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.run_eval_cases_standalone(3, 7, path)
        assert code == 1 and "文件已存在" in output.getvalue()
        assert len(Path(path).read_text(encoding="utf-8").splitlines()) == 12

        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.run_eval_cases_standalone(3, 7, path, force=True)
        assert code == 0 and "已写入" in output.getvalue()
        assert len(Path(path).read_text(encoding="utf-8").splitlines()) == 3
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("✓ eval-cases --json 契约、已存在守卫与 --force 覆盖")


def test_eval_cases_strips_terminal_controls_from_output():
    """--out 路径回显必须剥离终端控制 / 双向格式符（RLO 可伪装文件名）。"""
    root = tempfile.mkdtemp(prefix="chailv_eval_cases_safe_")
    try:
        path = os.path.join(root, "a‮b.jsonl")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.run_eval_cases_standalone(1, 7, path)
        assert code == 0, output.getvalue()
        text = output.getvalue()
        assert "‮" not in text and "\x1b" not in text, repr(text)
        assert "已写入" in text
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("✓ eval-cases 回显剥离控制字符")


def test_eval_cases_dispatch(monkeypatch):
    """CLI dispatch 把参数传给生成函数。"""
    calls: dict = {}
    monkeypatch.setattr(
        cli,
        "run_eval_cases_standalone",
        lambda **kwargs: calls.update(kwargs) or 0,
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["cli.py", "eval-cases", "--count", "12", "--json"],
    )
    output = io.StringIO()
    with contextlib.redirect_stdout(output), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls == {
        "count": 12,
        "seed": 7,
        "out_path": None,
        "as_json": True,
        "force": False,
    }
    monkeypatch.setattr(
        sys,
        "argv",
        ["cli.py", "eval-cases", "--count", "12", "--out", "x.jsonl", "--force"],
    )
    with contextlib.redirect_stdout(output), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls["force"] is True and calls["out_path"] == "x.jsonl"
    print("✓ eval-cases dispatch")


def test_eval_cases_dispatch_invalid_args(monkeypatch):
    """非法参数退出 2 并打印用法。"""
    monkeypatch.setattr(
        sys, "argv", ["cli.py", "eval-cases", "--count", "abc"]
    )
    output = io.StringIO()
    with contextlib.redirect_stdout(output), pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "用法：python cli.py eval-cases" in output.getvalue()
    print("✓ eval-cases 非法参数退出 2")


def test_dump_cases_cleans_stale_orphan_temp_files():
    """一次性输出名的硬崩溃残留：dump_cases 按完整临时名形状清扫。"""
    from utils.atomic_write import _temp_prefix
    from utils.eval_cases import dump_cases

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        stale = root / f"{_temp_prefix(root / 'batch_a.jsonl')}deadbeef.tmp"
        stale.write_text("old", encoding="utf-8")
        os.utime(stale, (1_000_000.0, 1_000_000.0))
        fresh = root / f"{_temp_prefix(root / 'batch_b.jsonl')}cafebabe.tmp"
        fresh.write_text("active", encoding="utf-8")
        foreign = root / ".tmp-deadbeef.tmp"
        foreign.write_text("other", encoding="utf-8")
        os.utime(foreign, (1_000_000.0, 1_000_000.0))

        dump_cases(root / "batch_b.jsonl", [{"id": "case_0001"}], force=True)

        assert not stale.exists(), "旧目标的硬崩溃残留应被清扫"
        assert fresh.exists(), "新鲜临时文件可能是活跃写者，不能删"
        assert foreign.exists(), "异形文件不能删"
        data = (root / "batch_b.jsonl").read_text(encoding="utf-8")
        assert json.loads(data.strip()) == {"id": "case_0001"}
    print("✓ eval-cases 导出清扫旧目标硬崩溃残留")


if __name__ == "__main__":
    import _stdio

    _stdio.ensure_utf8()
    test_parse_eval_cases_args()
    test_run_eval_cases_writes_jsonl()
    test_run_eval_cases_write_failure_is_error()
    test_run_eval_cases_json_contract_and_overwrite_guard()
    test_eval_cases_strips_terminal_controls_from_output()
    test_build_cases_rejects_zero()
    test_dump_cases_cleans_stale_orphan_temp_files()
    mp = pytest.MonkeyPatch()
    try:
        test_eval_cases_dispatch(mp)
    finally:
        mp.undo()
    mp = pytest.MonkeyPatch()
    try:
        test_eval_cases_dispatch_invalid_args(mp)
    finally:
        mp.undo()
    print("\n全部通过")
