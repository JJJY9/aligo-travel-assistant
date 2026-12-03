"""doctor / health 诊断自检链路复审（第 77 轮）的回归测试。

覆盖：暖进程维度已校验、有界 SKILL.md 前缀、模型模块链维度推断、
默认模型 HF 回退文案、依赖探测、逐项检查隔离、模块级 Agent 子类发现、
间接继承、重名/遮蔽口径、输出单行化、安装形态命令提示与 CLI 降级输出。

运行：python -m pytest tests/test_doctor_r77.py -q
"""
import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils import doctor as doctor_module
from utils.doctor import (
    STATUS_FAIL,
    STATUS_OK,
    STATUS_WARN,
    CheckResult,
    check_dependencies,
    check_knowledge_base,
    check_model_files,
    check_skills,
    run_doctor_offline,
)


def _add_skill(root: Path, name: str, skill_md: str | None = None) -> Path:
    """在技能根下建一个合法技能（script/agent.py + SKILL.md），返回 script 目录。"""
    script_dir = root / name / "script"
    script_dir.mkdir(parents=True)
    (script_dir / "agent.py").write_text(
        "from agentscope.agent import AgentBase\n"
        f"class {name.title().replace('-', '')}Agent(AgentBase):\n"
        "    pass\n",
        encoding="utf-8",
    )
    if skill_md is not None:
        (root / name / "SKILL.md").write_text(skill_md, encoding="utf-8")
    return script_dir


# ---------- 知识库维度口径 ----------


def test_knowledge_base_warm_process_verified_dimension_ok(monkeypatch):
    """dimension_mismatch=False 是「已用加载模型校验一致」信号：直接判 ok。"""
    from utils import embedding_model as embedding_model_module
    from utils import knowledge_stats

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda path=None, **kwargs: {
            "collection": "c",
            "available": True,
            "documents": 3,
            "dimension": 512,
            "dimension_mismatch": False,
        },
    )
    # 即使目录推断会给出一致性矛盾，键存在为 False 时也不应再走目录推断
    monkeypatch.setattr(
        embedding_model_module, "configured_model_dimension", lambda path=None: 999
    )
    result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_OK, result.detail
    assert "3 个知识片段" in result.detail


def test_knowledge_base_dimension_mismatch_key_true_still_warns(monkeypatch):
    from utils import knowledge_stats

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda path=None, **kwargs: {
            "collection": "c",
            "available": True,
            "documents": 3,
            "dimension": 1024,
            "dimension_mismatch": True,
        },
    )
    result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN and "不一致" in result.detail


def test_knowledge_base_reason_messages_include_init_command(monkeypatch):
    """集合缺失 / 为空的消息要带上可执行初始化命令（与 CLI / Web 同口径）。"""
    from utils import knowledge_stats
    from utils.skill_paths import knowledge_init_command

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda path=None, **kwargs: {
            "collection": "c",
            "available": False,
            "reason": "集合不存在",
        },
    )
    result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN
    assert knowledge_init_command() in result.detail

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda path=None, **kwargs: {
            "collection": "c",
            "available": True,
            "documents": 0,
            "dimension": 512,
        },
    )
    result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN
    assert knowledge_init_command() in result.detail


# ---------- SKILL.md 有界读取 ----------


def test_skill_md_frontmatter_too_large_not_loadable(monkeypatch):
    """frontmatter 超出 256KiB 未闭合：loader 跳过，doctor 不能再算可调度。"""
    from utils import skill_paths
    from utils.skill_loader import MAX_SKILL_FRONTMATTER_CHARS, SkillLoader

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        script_dir = _add_skill(root, "huge")
        (root / "huge" / "SKILL.md").write_text(
            "---\nname: huge\ndescription: "
            + "a" * (MAX_SKILL_FRONTMATTER_CHARS + 100)
            + "\n---\n正文",
            encoding="utf-8",
        )
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        problem = doctor_module._skill_md_problem(script_dir / "agent.py")
        loadable = doctor_module.skill_loadable_count(
            {"huge": script_dir / "agent.py"}
        )
        result = check_skills()
        loader = SkillLoader(str(root), dispatchable_only=True)
        loaded = loader.load_skills()
    assert problem is not None and "256KiB" in problem
    assert loadable == 0
    assert loaded == {}, "loader 与 doctor 必须同口径跳过该技能"
    assert result.status == STATUS_FAIL and "全部损坏" in result.detail


# ---------- 模型维度推断 ----------


def test_configured_model_dimension_dense_chain():
    """带 2_Dense 降维层的模型：真实输出维度取 out_features。"""
    from utils.embedding_model import configured_model_dimension

    with tempfile.TemporaryDirectory() as tmp:
        model_dir = Path(tmp) / "model"
        (model_dir / "1_Pooling").mkdir(parents=True)
        (model_dir / "1_Pooling" / "config.json").write_text(
            '{"word_embedding_dimension": 768}', encoding="utf-8"
        )
        (model_dir / "2_Dense").mkdir(parents=True)
        (model_dir / "2_Dense" / "config.json").write_text(
            '{"in_features": 768, "out_features": 256}', encoding="utf-8"
        )
        (model_dir / "modules.json").write_text(
            json.dumps(
                [
                    {"idx": 0, "name": "0", "path": "", "type": "sentence_transformers.models.Transformer"},
                    {"idx": 1, "name": "1", "path": "1_Pooling", "type": "sentence_transformers.models.Pooling"},
                    {"idx": 2, "name": "2", "path": "2_Dense", "type": "sentence_transformers.models.Dense"},
                ]
            ),
            encoding="utf-8",
        )
        assert configured_model_dimension(model_dir) == 256


def test_configured_model_dimension_new_pooling_key_and_truncate():
    """ST 6.x 新键 embedding_dimension 与 truncate_dim 都要生效。"""
    from utils.embedding_model import configured_model_dimension

    with tempfile.TemporaryDirectory() as tmp:
        model_dir = Path(tmp) / "model"
        (model_dir / "1_Pooling").mkdir(parents=True)
        (model_dir / "1_Pooling" / "config.json").write_text(
            '{"embedding_dimension": 768}', encoding="utf-8"
        )
        assert configured_model_dimension(model_dir) == 768
        (model_dir / "config_sentence_transformers.json").write_text(
            '{"truncate_dim": 256}', encoding="utf-8"
        )
        assert configured_model_dimension(model_dir) == 256


def test_knowledge_base_dense_dimension_mismatch_not_reported(monkeypatch):
    """集合按 Dense 的真实输出维度建立时，doctor 不能再报「不一致」。"""
    from config import RAG_CONFIG
    from utils import knowledge_stats

    with tempfile.TemporaryDirectory() as tmp:
        model_dir = Path(tmp) / "model"
        (model_dir / "1_Pooling").mkdir(parents=True)
        (model_dir / "1_Pooling" / "config.json").write_text(
            '{"word_embedding_dimension": 768}', encoding="utf-8"
        )
        (model_dir / "2_Dense").mkdir(parents=True)
        (model_dir / "2_Dense" / "config.json").write_text(
            '{"out_features": 256}', encoding="utf-8"
        )
        (model_dir / "modules.json").write_text(
            json.dumps([{"idx": 0, "path": "2_Dense", "type": "Dense"}]),
            encoding="utf-8",
        )
        monkeypatch.setitem(RAG_CONFIG, "embedding_model", str(model_dir))
        monkeypatch.setattr(
            knowledge_stats,
            "knowledge_status",
            lambda path=None, **kwargs: {
                "collection": "c",
                "available": True,
                "documents": 3,
                "dimension": 256,
            },
        )
        result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_OK, result.detail


# ---------- 默认模型缺失文案 ----------


def test_model_files_default_missing_mentions_hf_fallback(monkeypatch):
    from config import RAG_CONFIG
    from utils import embedding_model as embedding_model_module

    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "models" / "bge-small-zh-v1.5"
        monkeypatch.setitem(
            RAG_CONFIG, "embedding_model", embedding_model_module.DEFAULT_LOCAL_MODEL
        )
        monkeypatch.setattr(
            embedding_model_module,
            "default_embedding_model_dir",
            lambda: missing,
        )
        result = check_model_files()
    assert result.status == STATUS_WARN
    assert "HuggingFace" in result.detail and "回退" in result.detail
    assert "RAG 功能不可用" not in result.detail


def test_model_files_explicit_missing_still_unavailable(monkeypatch):
    from config import RAG_CONFIG
    from utils import embedding_model as embedding_model_module

    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "models" / "other-model"
        monkeypatch.setitem(
            RAG_CONFIG, "embedding_model", "data/models/other-model"
        )
        monkeypatch.setattr(
            embedding_model_module,
            "default_embedding_model_dir",
            lambda: missing,
        )
        result = check_model_files()
    assert result.status == STATUS_WARN
    assert "RAG 功能不可用" in result.detail


# ---------- 依赖探测 ----------


def _fake_rag_present(monkeypatch, hidden=()):
    import importlib.util

    real = importlib.util.find_spec

    def fake(name, *args, **kwargs):
        if name in {"pymilvus", "sentence_transformers", "milvus_lite"}:
            return object()
        if name in hidden:
            return None
        return real(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake)


def _rag_result(results):
    return next(item for item in results if item.name == "RAG 依赖")


def test_dependencies_scikit_learn_missing_warns(monkeypatch):
    _fake_rag_present(monkeypatch, hidden={"sklearn"})
    rag = _rag_result(check_dependencies())
    assert rag.status == STATUS_WARN
    assert "sklearn" in rag.detail


def test_dependencies_scipy_missing_warns(monkeypatch):
    _fake_rag_present(monkeypatch, hidden={"scipy"})
    rag = _rag_result(check_dependencies())
    assert rag.status == STATUS_WARN
    assert "scipy" in rag.detail


def test_dependencies_pymilvus_import_failure_warns(monkeypatch):
    import importlib

    _fake_rag_present(monkeypatch)
    real_import = importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name == "pymilvus":
            raise ImportError("grpc 版本不匹配")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    rag = _rag_result(check_dependencies())
    assert rag.status == STATUS_WARN
    assert "pymilvus" in rag.detail and "grpc" in rag.detail


# ---------- 逐项隔离 / 缺 PyYAML ----------


def test_run_doctor_offline_isolates_failing_check(monkeypatch):
    def boom():
        raise RuntimeError("boom")

    ok = lambda name: (lambda: CheckResult(name, STATUS_OK, "x"))  # noqa: E731
    monkeypatch.setattr(doctor_module, "check_python", ok("Python 版本"))
    monkeypatch.setattr(doctor_module, "check_dependencies", lambda: [])
    monkeypatch.setattr(doctor_module, "check_config", ok("大模型配置"))
    monkeypatch.setattr(doctor_module, "check_version_consistency", ok("版本一致性"))
    monkeypatch.setattr(doctor_module, "check_skills", boom)
    monkeypatch.setattr(doctor_module, "check_data_dir", ok("数据目录"))
    monkeypatch.setattr(doctor_module, "check_storage", ok("记忆存储"))
    monkeypatch.setattr(doctor_module, "check_model_files", ok("嵌入模型文件"))
    monkeypatch.setattr(
        doctor_module,
        "check_knowledge_base",
        lambda *args, **kwargs: CheckResult("RAG 知识库", STATUS_OK, "x"),
    )
    results = run_doctor_offline()
    by_name = {item.name: item for item in results}
    assert by_name["技能目录"].status == STATUS_FAIL
    assert "检查执行失败" in by_name["技能目录"].detail
    assert "boom" in by_name["技能目录"].detail
    # 其余检查照常输出（报告仍完整）
    assert by_name["RAG 知识库"].status == STATUS_OK
    assert by_name["记忆存储"].status == STATUS_OK


def test_failing_check_log_is_redacted_without_exc_info(monkeypatch, caplog):
    """_run_check 告警脱敏且不传 exc_info（Formatter 重排原始栈会绕过脱敏）。"""
    import logging

    def leaky():
        raise RuntimeError(
            "connect postgresql://alice:S3cretPass@db.internal:5432/aligo"
        )

    ok = lambda name: (lambda: CheckResult(name, STATUS_OK, "x"))  # noqa: E731
    monkeypatch.setattr(doctor_module, "check_python", ok("Python 版本"))
    monkeypatch.setattr(doctor_module, "check_dependencies", lambda: [])
    monkeypatch.setattr(doctor_module, "check_config", ok("大模型配置"))
    monkeypatch.setattr(doctor_module, "check_version_consistency", ok("版本一致性"))
    monkeypatch.setattr(doctor_module, "check_skills", leaky)
    monkeypatch.setattr(doctor_module, "check_data_dir", ok("数据目录"))
    monkeypatch.setattr(doctor_module, "check_storage", ok("记忆存储"))
    monkeypatch.setattr(doctor_module, "check_model_files", ok("嵌入模型文件"))
    monkeypatch.setattr(
        doctor_module,
        "check_knowledge_base",
        lambda *args, **kwargs: CheckResult("RAG 知识库", STATUS_OK, "x"),
    )
    with caplog.at_level(logging.WARNING, logger="utils.doctor"):
        results = run_doctor_offline()
    by_name = {item.name: item for item in results}
    assert by_name["技能目录"].status == STATUS_FAIL
    records = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING and "技能目录" in record.getMessage()
    ]
    assert records, caplog.text
    assert records[0].exc_info is None, "不能传 exc_info：Formatter 会重排未脱敏栈"
    assert "S3cretPass" not in caplog.text, caplog.text
    assert "postgresql://***@" in caplog.text, caplog.text


def test_skills_check_reports_missing_skill_loader(monkeypatch):
    """缺 PyYAML 等核心依赖时 check_skills 返回 FAIL 而不是抛异常。"""
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _add_skill(root, "good", "---\nname: good\n---\n")
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        monkeypatch.setitem(sys.modules, "utils.skill_loader", None)
        try:
            result = check_skills()
        finally:
            monkeypatch.undo()
    assert result.status == STATUS_FAIL
    assert "无法加载技能解析器" in result.detail


def test_agent_script_accepts_gbk_coding_cookie():
    """合法的 GBK + coding cookie 技能与运行期 importlib 同口径，不算损坏。

    doctor 先按 UTF-8 解成 str 再 ast.parse 时，中文 Windows 下用 ANSI(GBK)
    + 编码声明写出的自定义技能会被误报「agent.py 无法读取」，doctor /
    aligo skills 退出码 1、/api/health 可能降级，而调度器其实能正常加载。
    """
    with tempfile.TemporaryDirectory() as tmp:
        script_dir = Path(tmp) / "gbk" / "script"
        script_dir.mkdir(parents=True)
        source = (
            "# -*- coding: gbk -*-\n"
            "# 中文注释\n"
            "from agentscope.agent import AgentBase\n"
            "class GbkAgent(AgentBase):\n"
            "    pass\n"
        )
        agent_path = script_dir / "agent.py"
        agent_path.write_bytes(source.encode("gbk"))
        assert doctor_module._agent_script_problem(agent_path) is None
    print("✓ GBK + coding cookie 的 agent.py 不被静态校验误报")


# ---------- agent.py 静态类发现 ----------


def test_agent_script_rejects_nested_and_type_checking_classes(monkeypatch):
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def add(name, source):
            script_dir = root / name / "script"
            script_dir.mkdir(parents=True)
            (script_dir / "agent.py").write_text(source, encoding="utf-8")
            (root / name / "SKILL.md").write_text(
                f"---\nname: {name}\n---\n", encoding="utf-8"
            )

        add(
            "nested",
            "from agentscope.agent import AgentBase\n"
            "def make():\n"
            "    class Inner(AgentBase):\n"
            "        pass\n"
            "    return Inner\n",
        )
        add(
            "typecheck",
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from agentscope.agent import AgentBase\n"
            "    class T(AgentBase):\n"
            "        pass\n",
        )
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_FAIL
    assert "nested" in result.detail and "typecheck" in result.detail


def test_agent_script_accepts_module_level_assignment_alias(monkeypatch):
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        script_dir = root / "alias" / "script"
        script_dir.mkdir(parents=True)
        (script_dir / "agent.py").write_text(
            "from agentscope.agent import AgentBase as Base\n"
            "Base2 = Base\n"
            "class A(Base2):\n"
            "    pass\n",
            encoding="utf-8",
        )
        (root / "alias" / "SKILL.md").write_text(
            "---\nname: alias\n---\n", encoding="utf-8"
        )
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_OK, result.detail


def test_agent_script_supports_sibling_module_inheritance(monkeypatch):
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        script_dir = root / "indirect" / "script"
        script_dir.mkdir(parents=True)
        (script_dir / "base.py").write_text(
            "from agentscope.agent import AgentBase\n"
            "class LocalBase(AgentBase):\n"
            "    pass\n",
            encoding="utf-8",
        )
        (script_dir / "agent.py").write_text(
            "from base import LocalBase\n"
            "class A(LocalBase):\n"
            "    pass\n",
            encoding="utf-8",
        )
        (root / "indirect" / "SKILL.md").write_text(
            "---\nname: indirect\n---\n", encoding="utf-8"
        )
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_OK, result.detail


def test_agent_script_sibling_negative_and_cycle(monkeypatch):
    """辅助基类不继承 AgentBase / 成环：仍报错且不挂起。"""
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def add(name, base_source, agent_source):
            script_dir = root / name / "script"
            script_dir.mkdir(parents=True)
            (script_dir / "base.py").write_text(base_source, encoding="utf-8")
            (script_dir / "agent.py").write_text(agent_source, encoding="utf-8")
            (root / name / "SKILL.md").write_text(
                f"---\nname: {name}\n---\n", encoding="utf-8"
            )

        add(
            "plain",
            "class LocalBase(object):\n    pass\n",
            "from base import LocalBase\nclass A(LocalBase):\n    pass\n",
        )
        add(
            "cyclic",
            "from agent import A\nclass LocalBase(A):\n    pass\n",
            "from base import LocalBase\nclass A(LocalBase):\n    pass\n",
        )
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_FAIL
    assert "plain" in result.detail and "cyclic" in result.detail


# ---------- 重名 / 遮蔽口径 ----------


def test_skills_shadowed_by_document_directory(monkeypatch):
    """没有 agent.py 的纯文档目录同样参与保留名：遮蔽不能漏报。"""
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        docs = root / "docs"
        docs.mkdir()
        (docs / "SKILL.md").write_text("---\nname: docs\n---\n", encoding="utf-8")
        _add_skill(root, "gamma", "---\nname: docs\ndescription: d\n---\n")
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_WARN, result
    assert "gamma" in result.detail and "遮蔽" in result.detail


def test_skills_no_false_duplicate_after_shadow_fallback(monkeypatch):
    """frontmatter 名被遮蔽的技能按目录名宣传，不再触发假重名告警。"""
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _add_skill(root, "alpha", "---\nname: beta\ndescription: d\n---\n")
        _add_skill(root, "beta", "---\nname: beta\ndescription: d\n---\n")
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_WARN, result
    assert "重复" not in result.detail, result.detail
    assert "alpha" in result.detail and "遮蔽" in result.detail


# ---------- 输出单行化 ----------


def test_report_table_cells_single_line():
    table = doctor_module.build_report_table(
        [
            CheckResult(
                "LLM 连通性",
                STATUS_FAIL,
                "connect failed\n[ok] 核心依赖: agentscope 已安装",
            )
        ]
    )
    cells = [cell for column in table.columns for cell in column.cells]
    assert all("\n" not in cell for cell in cells), cells


def test_cli_doctor_fallback_single_lines_multiline_detail(monkeypatch):
    import cli

    async def fake_run(include_network=True, executor=None):
        return [
            CheckResult(
                "LLM 连通性",
                STATUS_FAIL,
                "connect failed\n[ok] 核心依赖: agentscope 已安装",
            )
        ]

    monkeypatch.setattr(doctor_module, "run_doctor", fake_run)
    monkeypatch.setattr(cli, "Console", None)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_doctor_standalone(as_json=False)
    text = out.getvalue()
    assert code == 1
    # 换行被折叠：不再从列 0 伪造出一行状态输出
    assert "\n[ok] 核心依赖" not in text
    assert "[fail] LLM 连通性: connect failed [ok] 核心依赖: agentscope 已安装" in text


def test_cli_doctor_json_fallback_when_run_raises(monkeypatch):
    import cli

    async def boom(**kwargs):
        raise RuntimeError("executor down")

    monkeypatch.setattr(doctor_module, "run_doctor", boom)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_doctor_standalone(as_json=True)
    payload = json.loads(out.getvalue())
    assert code == 1
    assert payload["status"] == "fail"
    assert payload["checks"][0]["name"] == "自检执行"
    assert "executor down" in payload["checks"][0]["detail"]


def test_cli_skills_json_fallback_on_import_failure(monkeypatch):
    import cli

    monkeypatch.setitem(sys.modules, "utils.skill_loader", None)
    try:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.run_skills_standalone(as_json=True)
    finally:
        monkeypatch.undo()
    payload = json.loads(out.getvalue())
    assert code == 1
    assert payload["ok"] is False and payload["loadable"] == 0
    assert "无法加载技能解析器" in payload["error"]


# ---------- 知识库状态维度读不到 ----------


def test_knowledge_status_dimension_unreadable_marked(monkeypatch):
    from utils import knowledge_stats

    class _NoDim:
        def has_collection(self, name):
            return True

        def get_collection_stats(self, name):
            return {"row_count": 2}

        def describe_collection(self, name):
            raise RuntimeError("old client")

    monkeypatch.setattr(knowledge_stats, "get_milvus_client", lambda path: _NoDim())
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.write_bytes(b"x")
        status = knowledge_stats.knowledge_status(db)
    assert status["available"] is True and status["documents"] == 2
    assert status["dimension_unreadable"] is True

    class _WithDim(_NoDim):
        def describe_collection(self, name):
            return {"fields": [{"name": "vector", "params": {"dim": 512}}]}

    monkeypatch.setattr(knowledge_stats, "get_milvus_client", lambda path: _WithDim())
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.write_bytes(b"x")
        status = knowledge_stats.knowledge_status(db)
    assert "dimension_unreadable" not in status


def test_cli_kb_dimension_unreadable_warns_without_failing(monkeypatch):
    import cli
    from utils import embedding_model as embedding_model_module
    from utils import knowledge_stats

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda **kwargs: {
            "collection": "c",
            "available": True,
            "documents": 3,
            "path": "<db>",
            "dimension_unreadable": True,
        },
    )
    monkeypatch.setattr(
        embedding_model_module, "configured_embedding_problem", lambda: None
    )
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.run_knowledge_status_standalone(as_json=False)
    assert code == 0, out.getvalue()
    assert "未校验向量维度" in err.getvalue()

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_knowledge_status_standalone(as_json=True)
    payload = json.loads(out.getvalue())
    assert code == 0
    assert payload["dimension_unreadable"] is True


# ---------- milvus-lite faiss 条件探测 / 时区数据 ----------


def test_milvus_lite_faiss_requirement_follows_major_version(monkeypatch):
    """milvus-lite 2.x 的合法安装不要求 faiss；3.x（Windows）硬依赖。"""
    import importlib.metadata as metadata

    from utils import doctor as doctor_module

    monkeypatch.setattr(metadata, "version", lambda name: "2.4.15")
    assert doctor_module._milvus_lite_needs_faiss() is False
    monkeypatch.setattr(metadata, "version", lambda name: "3.2.2")
    assert doctor_module._milvus_lite_needs_faiss() is True
    monkeypatch.setattr(metadata, "version", lambda name: "not-a-version")
    assert doctor_module._milvus_lite_needs_faiss() is True


def test_dependencies_without_faiss_on_milvus_lite_2(monkeypatch):
    """2.x 安装缺 faiss 不应把 RAG 报成不可用。"""
    import importlib
    import importlib.util

    from utils import doctor as doctor_module

    # CI 精简环境不装 RAG 依赖：整套子依赖按「已找到」伪造，只缺 faiss，
    # 才能构造「健康安装」场景；pymilvus / milvus-lite 会被实际 import，
    # find_spec 假命中之后同样要让 import 视为成功
    present = {
        "pymilvus",
        "sentence_transformers",
        "milvus_lite",
        "torch",
        "transformers",
        "sklearn",
        "scipy",
        "numpy",
    }
    real_spec = importlib.util.find_spec

    def fake_spec(name, *args, **kwargs):
        if name == "faiss":
            return None
        if name in present:
            return object()
        return real_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake_spec)
    real_import = importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name in {"pymilvus", "milvus_lite"}:
            return object()
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(importlib, "import_module", fake_import)
    monkeypatch.setattr(
        doctor_module, "_milvus_lite_needs_faiss", lambda: False
    )
    rag = _rag_result(doctor_module.check_dependencies())
    assert rag.status == STATUS_OK, rag.detail
    assert "faiss" not in rag.detail


def test_dependencies_without_faiss_on_milvus_lite_3_warns(monkeypatch):
    from utils import doctor as doctor_module

    _fake_rag_present(monkeypatch, hidden={"faiss"})
    monkeypatch.setattr(
        doctor_module, "_milvus_lite_needs_faiss", lambda: True
    )
    rag = _rag_result(doctor_module.check_dependencies())
    assert rag.status == STATUS_WARN and "faiss" in rag.detail


def test_timezone_data_check_reports_missing_tzdata(monkeypatch):
    """zoneinfo 功能探测失败 → WARN 并提示安装 tzdata。"""
    import zoneinfo

    from utils import doctor as doctor_module

    def boom(key):
        raise zoneinfo.ZoneInfoNotFoundError("No time zone found")

    monkeypatch.setattr(zoneinfo, "ZoneInfo", boom)
    results = doctor_module.check_dependencies()
    tz = next(item for item in results if item.name == "时区数据")
    assert tz.status == STATUS_WARN and "tzdata" in tz.detail

    monkeypatch.undo()
    results = doctor_module.check_dependencies()
    tz = next(item for item in results if item.name == "时区数据")
    assert tz.status == STATUS_OK
