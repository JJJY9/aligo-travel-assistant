"""
doctor 环境自检测试（无需 API Key、不访问网络）

运行：python tests/test_doctor.py
"""
import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.doctor import (
    STATUS_FAIL,
    STATUS_OK,
    STATUS_SKIP,
    STATUS_WARN,
    check_dependencies,
    check_knowledge_base,
    check_model_files,
    check_python,
    check_skills,
    check_storage,
    check_version_consistency,
    run_doctor,
)


def test_storage_defaults(monkeypatch):
    from config import STORAGE_CONFIG
    from context import storage as storage_module

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "")
    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_module.reset_failure_cache()
    try:
        result = check_storage()
    finally:
        storage_module.reset_failure_cache()
    assert result.status == STATUS_OK, result.detail
    assert "进程内" in result.detail and "JSON" in result.detail
    print("✓ 存储后端未配置 → 本地默认实现")


def test_storage_unreachable_warns(monkeypatch):
    from config import STORAGE_CONFIG
    from context import storage as storage_module

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "redis://127.0.0.1:1/0")
    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    storage_module.reset_failure_cache()
    try:
        result = check_storage()
    finally:
        storage_module.reset_failure_cache()
    assert result.status == STATUS_WARN
    assert "Redis" in result.detail and "回退" in result.detail
    print("✓ Redis 不可达 → 警告并提示回退")


def test_storage_runtime_degraded_warns(monkeypatch):
    """Redis 运行中故障回退进程内时，doctor 要明确提示而不是报告可用。"""
    from config import STORAGE_CONFIG
    from context import storage as storage_module

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "redis://127.0.0.1:1/0")
    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    monkeypatch.setattr(
        storage_module,
        "describe_backends",
        lambda: {
            "short_term": "redis",
            "long_term": "json",
            "short_term_configured": True,
            "long_term_configured": False,
            "short_term_degraded": True,
        },
    )
    result = check_storage()
    assert result.status == STATUS_WARN
    assert "回退进程内" in result.detail
    print("✓ Redis 运行中故障 → doctor 警告回退")


def test_python_ok():
    assert check_python().status == STATUS_OK
    print("✓ Python 版本检查")


def test_version_compare_normalizes_pep440():
    """版本比较按 PEP 440：1.6.0-rc1 与 1.6.0rc1、1.6 与 1.6.0 视为一致。"""
    from utils.doctor import _versions_equal

    assert _versions_equal("1.6.0-rc1", "1.6.0rc1") is True
    assert _versions_equal("1.6", "1.6.0") is True
    assert _versions_equal("1.6.1", "1.6.0") is False
    assert _versions_equal("自定义版本", "自定义版本") is True
    assert _versions_equal("自定义版本", "1.6.0") is False
    print("✓ 版本一致性按 PEP 440 规范化比较")


def test_model_dir_follows_rag_config(monkeypatch):
    """doctor 的嵌入模型目录与 RAG 同一口径（技能根上一级 + RAG_CONFIG）。"""
    from config import RAG_CONFIG
    from utils.doctor import _default_model_dir
    from utils.skill_paths import resolve_skills_root

    # 断言源码 checkout 的仓库内路径：清除测试夹具注入的数据根
    monkeypatch.delenv("ALIGO_DATA_DIR", raising=False)

    # 用与 doctor 硬编码 fallback 不同的值：删掉「读取 RAG_CONFIG」分支
    # 后回退到默认目录，断言必然失败
    monkeypatch.setitem(
        RAG_CONFIG, "embedding_model", "data/models/custom-test-embed"
    )
    expected = Path(resolve_skills_root()).parent.parent / "data/models/custom-test-embed"
    assert _default_model_dir() == expected
    print("✓ 嵌入模型目录与 RAG 技能同一解析口径")


def test_model_dir_follows_runtime_data_root(monkeypatch, tmp_path):
    """wheel / ALIGO_DATA_DIR 部署：模型放在运行期数据目录下时 doctor 也能找到。"""
    from config import RAG_CONFIG
    from utils import paths as paths_module
    from utils.doctor import _default_model_dir

    monkeypatch.setitem(
        RAG_CONFIG, "embedding_model", "data/models/custom-test-embed"
    )
    monkeypatch.setattr(paths_module, "default_data_root", lambda: tmp_path)
    runtime = tmp_path / "data" / "models" / "custom-test-embed"
    runtime.mkdir(parents=True)
    assert _default_model_dir() == runtime
    print("✓ 嵌入模型目录跟随运行期数据目录")


def test_model_dir_accepts_models_without_data_prefix(monkeypatch, tmp_path):
    """ALIGO_DATA_DIR / wheel 数据根本身即 .../data：<数据根>/models 也应命中。"""
    from config import RAG_CONFIG
    from utils import paths as paths_module
    from utils.doctor import _default_model_dir

    monkeypatch.setitem(
        RAG_CONFIG, "embedding_model", "data/models/custom-test-embed"
    )
    monkeypatch.setattr(paths_module, "default_data_root", lambda: tmp_path)
    runtime = tmp_path / "models" / "custom-test-embed"
    runtime.mkdir(parents=True)
    assert _default_model_dir() == runtime
    print("✓ 嵌入模型目录不再重复拼接 data 前缀")


def test_model_dir_fallback_outside_checkout_uses_runtime_root(monkeypatch, tmp_path):
    """模型不存在时提示路径也应是用户该放置的位置（数据根，无 data/）。"""
    from config import RAG_CONFIG
    from utils import paths as paths_module
    from utils.doctor import _default_model_dir

    monkeypatch.setitem(
        RAG_CONFIG, "embedding_model", "data/models/custom-test-embed"
    )
    monkeypatch.setattr(paths_module, "default_data_root", lambda: tmp_path)
    monkeypatch.setattr(paths_module, "is_source_checkout", lambda *a, **k: False)
    assert _default_model_dir() == tmp_path / "models" / "custom-test-embed"
    print("✓ wheel / ALIGO_DATA_DIR 下回退路径为数据根口径")


def test_model_dir_fallback_accepts_any_relative_outside_checkout(
    monkeypatch, tmp_path
):
    """任意相对路径（如 ./models/x）在 wheel / 数据根部署下也回退到数据根。"""
    from config import RAG_CONFIG
    from utils import paths as paths_module
    from utils.doctor import _default_model_dir
    from utils.skill_paths import resolve_skills_root

    # 后半段断言源码 checkout 的仓库内路径：清除测试夹具注入的数据根
    monkeypatch.delenv("ALIGO_DATA_DIR", raising=False)

    monkeypatch.setattr(paths_module, "default_data_root", lambda: tmp_path)
    monkeypatch.setattr(paths_module, "is_source_checkout", lambda *a, **k: False)
    monkeypatch.setitem(
        RAG_CONFIG, "embedding_model", "./models/custom-test-embed"
    )
    assert _default_model_dir() == tmp_path / "models" / "custom-test-embed"

    # 源码 checkout 下保持历史回退（技能安装根），不受本改动影响
    monkeypatch.setattr(paths_module, "is_source_checkout", lambda *a, **k: True)
    monkeypatch.setitem(
        RAG_CONFIG, "embedding_model", "data/models/custom-test-embed"
    )
    expected = (
        Path(resolve_skills_root()).parent.parent
        / "data/models/custom-test-embed"
    )
    assert _default_model_dir() == expected
    print("✓ 非 data/ 前缀相对路径同样回退数据根")


def test_version_consistency(monkeypatch):
    from utils import version as version_module

    assert check_version_consistency().status == STATUS_OK
    monkeypatch.setattr(version_module, "APP_VERSION", "0.0.0")
    result = check_version_consistency()
    assert result.status == STATUS_WARN
    assert "0.0.0" in result.detail and "pyproject" in result.detail
    print("✓ 版本一致性检查（不一致时警告）")


def test_version_check_skips_without_pyproject(monkeypatch, tmp_path):
    import importlib.metadata

    from utils import doctor as doctor_module

    monkeypatch.setattr(doctor_module, "PROJECT_ROOT", tmp_path)

    def missing(name):
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", missing)
    result = check_version_consistency()
    assert result.status == STATUS_SKIP
    print("✓ 无 pyproject / 安装元数据 / 静态资源时跳过版本一致性检查")


def test_version_check_wheel_mode_checks_static(monkeypatch, tmp_path):
    """wheel 安装没有 pyproject：仍校验 dist-info 元数据与静态资源版本。"""
    import importlib.metadata

    from utils import doctor as doctor_module
    from utils.version import APP_VERSION

    static = tmp_path / "webapp" / "static"
    static.mkdir(parents=True)
    (static / "index.html").write_text(
        f'<script src="/static/app.js?v={APP_VERSION}"></script>', encoding="utf-8"
    )
    monkeypatch.setattr(doctor_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(importlib.metadata, "version", lambda name: APP_VERSION)

    result = check_version_consistency()
    assert result.status == STATUS_OK
    assert "wheel 元数据" in result.detail and "静态资源" in result.detail
    assert "pyproject" not in result.detail

    monkeypatch.setattr(importlib.metadata, "version", lambda name: "0.0.0")
    result = check_version_consistency()
    assert result.status == STATUS_WARN
    assert "wheel 元数据为 0.0.0" in result.detail
    print("✓ wheel 模式校验安装元数据与静态资源版本")


def test_version_check_handles_non_utf8_files(monkeypatch, tmp_path):
    from utils import doctor as doctor_module

    (tmp_path / "pyproject.toml").write_bytes(b'version = "1.4.1"\n# \xd6\xd0\xce\xc4\n')
    monkeypatch.setattr(doctor_module, "PROJECT_ROOT", tmp_path)
    result = check_version_consistency()
    assert result.status == STATUS_WARN
    assert "无法读取 pyproject.toml" in result.detail
    print("✓ 非 UTF-8 文件不会让 doctor 崩溃")


def test_version_check_detects_static_version_mismatch(monkeypatch, tmp_path):
    from utils import doctor as doctor_module
    from utils.version import APP_VERSION

    (tmp_path / "pyproject.toml").write_text(
        f'version = "{APP_VERSION}"', encoding="utf-8"
    )
    static = tmp_path / "webapp" / "static"
    static.mkdir(parents=True)
    (static / "index.html").write_text(
        '<script src="/static/app.js?v=1.3.0"></script>', encoding="utf-8"
    )
    monkeypatch.setattr(doctor_module, "PROJECT_ROOT", tmp_path)
    result = check_version_consistency()
    assert result.status == STATUS_WARN
    assert "1.3.0" in result.detail and "静态资源" in result.detail
    print("✓ index.html 静态资源版本不一致时警告")


def test_version_check_reports_missing_static_shell(monkeypatch, tmp_path):
    from utils import doctor as doctor_module
    from utils.version import APP_VERSION

    (tmp_path / "pyproject.toml").write_text(
        f'version = "{APP_VERSION}"', encoding="utf-8"
    )
    monkeypatch.setattr(doctor_module, "PROJECT_ROOT", tmp_path)
    result = check_version_consistency()
    assert result.status == STATUS_WARN
    assert "webapp/static/index.html 缺失" in result.detail
    print("✓ 静态外壳缺失时版本一致性检查警告")


def test_skills_check_reports_repo_skills():
    result = check_skills()
    assert result.status == STATUS_OK, result.detail
    assert "个技能" in result.detail
    print("✓ 技能目录检查（源码运行）")


def test_skills_check_missing_root(monkeypatch):
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(
            skill_paths, "resolve_skills_root", lambda: Path(tmp) / "missing"
        )
        result = check_skills()
    assert result.status == STATUS_FAIL
    assert "ALIGO_SKILLS_DIR" in result.detail
    print("✓ 技能目录缺失 → 失败并提示 ALIGO_SKILLS_DIR")


def test_model_files_missing_dir():
    result = check_model_files(Path(tempfile.mkdtemp()) / "not-exist")
    assert result.status == STATUS_WARN
    print("✓ 模型目录缺失 → 警告")


def test_model_files_complete():
    d = Path(tempfile.mkdtemp())
    for f in [
        "config.json",
        "model.safetensors",
        "tokenizer.json",
        "modules.json",
        "1_Pooling/config.json",
        "vocab.txt",
    ]:
        p = d / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    result = check_model_files(d)
    assert result.status == STATUS_OK, result.detail
    print("✓ 模型文件完整 → 通过")


def test_model_files_missing_metadata_warns():
    """只复制权重文件（缺 modules.json）时应给出 mean pooling 回退警告"""
    d = Path(tempfile.mkdtemp())
    for f in ["config.json", "model.safetensors", "tokenizer.json"]:
        (d / f).write_text("x", encoding="utf-8")
    result = check_model_files(d)
    assert result.status == STATUS_WARN
    assert "modules.json" in result.detail
    print("✓ 缺少 modules.json → 警告（提示 mean pooling 回退）")


def test_model_files_fast_tokenizer_without_vocab_is_ok():
    """fast tokenizer 模型不需要 vocab.txt，不能误报 mean pooling 回退。"""
    d = Path(tempfile.mkdtemp())
    for f in [
        "config.json",
        "model.safetensors",
        "tokenizer.json",
        "modules.json",
        "1_Pooling/config.json",
    ]:
        p = d / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    result = check_model_files(d)
    assert result.status == STATUS_OK, result.detail
    print("✓ 仅有 fast tokenizer 的模型 → 通过")


def test_knowledge_base_missing():
    result = check_knowledge_base(Path(tempfile.mkdtemp()) / "milvus_lite.db")
    assert result.status == STATUS_WARN
    print("✓ 知识库未初始化 → 警告")


def test_knowledge_base_reason_variants(monkeypatch):
    """知识库检查的各类 reason / 空集合 / 正常分支。"""
    from utils import knowledge_stats

    def _status(reason=None, documents=None, dimension=8):
        data = {"collection": "c", "available": reason is None}
        if reason is not None:
            data["reason"] = reason
        if documents is not None:
            data["documents"] = documents
        if reason is None and dimension is not None:
            data["dimension"] = dimension
        return data

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda path=None, **kwargs: _status("集合不存在"),
    )
    result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN and "缺少知识集合" in result.detail

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda path=None, **kwargs: _status("连接被拒绝" * 60),
    )
    result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN
    assert result.detail.startswith("无法读取知识库:")
    assert len(result.detail) <= len("无法读取知识库: ") + 120

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda path=None, **kwargs: _status(None, 0),
    )
    result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN and "知识集合为空" in result.detail

    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda path=None, **kwargs: _status(None, 3),
    )
    # 维度可读时 doctor 会进一步按模型目录推断配置维度：测试环境不依赖
    # 本机模型缓存，固定为与集合一致的 8 维
    from utils import embedding_model as embedding_model_module

    monkeypatch.setattr(
        embedding_model_module, "configured_model_dimension", lambda path=None: 8
    )
    result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_OK and "3 个知识片段" in result.detail

    # 集合维度读不到（describe_collection 失败 / 旧客户端）不能判 ok：
    # 否则换模型未重建等维度问题在该环境下完全不可见
    monkeypatch.setattr(
        knowledge_stats,
        "knowledge_status",
        lambda path=None, **kwargs: _status(None, 3, dimension=None),
    )
    result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN
    assert "无法读取集合维度" in result.detail
    assert "无法校验向量维度" in result.detail


def test_redact_secret_masks_passwords():
    """doctor 输出里的连接串密码必须被遮蔽（psycopg 异常会回显 DSN）。"""
    from utils.doctor import _redact_secret

    masked = _redact_secret("postgresql://aligo:s3cret@db:5432/aligo")
    assert "s3cret" not in masked and "://***@" in masked
    # 缺 scheme 的粘贴错误（DATABASE_URL 少了 postgresql://）同样遮蔽
    bare = _redact_secret("missing \"=\" after \"aligo:S3cretPw@db.internal:5432/aligo\"")
    assert "S3cretPw" not in bare, bare
    bare_only_pw = _redact_secret("redis://:S3cret@127.0.0.1:6379/0")
    assert "S3cret" not in bare_only_pw
    keyword = _redact_secret("host=db password=s3cret user=aligo")
    assert "s3cret" not in keyword and "password=***" in keyword
    token = _redact_secret("call https://gw/v1?api_key=SECRET&x=1")
    assert "SECRET" not in token and "?x=1" not in token
    print("✓ doctor 遮蔽连接串密码（URI / 无 scheme / 关键字 / 查询串）")


def test_check_config_key_source_strips_env(monkeypatch):
    """LLM_API_KEY 为纯空白 / 仅 BOM 时按回退 config_local.py 报告来源。"""
    from config import LLM_CONFIG
    from utils import doctor as doctor_module

    monkeypatch.setitem(LLM_CONFIG, "api_key", "sk-test")
    monkeypatch.setenv("LLM_API_KEY", "   ")
    result = doctor_module.check_config()
    assert "config_local.py" in result.detail, result.detail
    # PowerShell / 记事本存出的 BOM 值：config 会回退，doctor 必须同口径
    for blank in ("\ufeff", " \ufeff", "\ufeff \ufeff", '""', "''", ' "  " '):
        monkeypatch.setenv("LLM_API_KEY", blank)
        result = doctor_module.check_config()
        assert "config_local.py" in result.detail, (repr(blank), result.detail)
    # 成对引号包裹的非空值仍按环境变量来源
    monkeypatch.setenv("LLM_API_KEY", '"sk-quoted-env"')
    result = doctor_module.check_config()
    assert "环境变量" in result.detail, result.detail
    monkeypatch.setenv("LLM_API_KEY", "  sk-env  ")
    result = doctor_module.check_config()
    assert "环境变量" in result.detail, result.detail
    monkeypatch.setenv("LLM_API_KEY", "sk-\ufeff" + "env")
    result = doctor_module.check_config()
    assert "环境变量" in result.detail, result.detail
    print("✓ check_config 按去 BOM / strip 后判断密钥来源")


def test_check_config_warns_on_world_readable_local_file(monkeypatch):
    """config_local.py 权限过宽时 doctor 告警（含 API Key，源码形态会执行）。"""
    import shutil
    import stat as stat_module

    from config import LLM_CONFIG
    from utils import doctor as doctor_module

    if os.name != "posix":
        pytest.skip("POSIX 权限位断言仅 POSIX 有意义")
    tmp_dir = Path(tempfile.mkdtemp())
    old_cwd = os.getcwd()
    try:
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        monkeypatch.setitem(LLM_CONFIG, "api_key", "sk-test")
        monkeypatch.delitem(sys.modules, "config_local", raising=False)
        monkeypatch.chdir(tmp_dir)
        path = tmp_dir / "config_local.py"
        path.write_text('API_KEY = "sk-test"\n', encoding="utf-8")
        os.chmod(path, 0o644)

        result = doctor_module.check_config()
        assert result.status == STATUS_WARN, result
        assert "chmod 600" in result.detail, result.detail

        os.chmod(path, 0o600)
        result = doctor_module.check_config()
        assert result.status == STATUS_OK, result
        assert stat_module.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        # 先离开临时目录再删除：conftest 的 mkdtemp 回收夹具会在 teardown
        # 读 cwd，cwd 指向已删除目录会让整个用例报 FileNotFoundError
        os.chdir(old_cwd)
        shutil.rmtree(tmp_dir, ignore_errors=True)
    print("✓ doctor 对 config_local.py 权限告警")


def test_parse_doctor_args_case_insensitive():
    """doctor / weather 的 flag 与其他命令同一口径：大小写不敏感。"""
    from cli import _parse_doctor_args

    assert _parse_doctor_args(["--JSON", "--Offline"]) == (True, False)
    assert _parse_doctor_args(["--NO-NETWORK"]) == (False, False)
    assert _parse_doctor_args(["--bogus"]) is None
    print("✓ doctor 参数大小写不敏感")


def test_model_files_accepts_huggingface_id(monkeypatch):
    """配置为 HuggingFace 模型 ID（BAAI/xxx）时不误报「未下载」。"""
    from config import RAG_CONFIG
    from utils import doctor as doctor_module

    monkeypatch.setitem(RAG_CONFIG, "embedding_model", "BAAI/bge-small-zh-v1.5")
    result = doctor_module.check_model_files()
    assert result.status == STATUS_OK, result.detail
    assert "HuggingFace" in result.detail
    print("✓ 嵌入模型 HF ID 不误报未下载")


def test_knowledge_base_dimension_mismatch_warns(monkeypatch):
    """集合维度与当前嵌入模型不一致时报警告（检索会静默返回空）。"""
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
    assert result.status == STATUS_WARN
    assert "不一致" in result.detail and "1024" in result.detail
    print("✓ 知识库维度不一致 → 警告")


def test_configured_model_dimension_reads_pooling_config(monkeypatch):
    """模型目录 1_Pooling 配置可推出维度（不加载 torch）；缺失/损坏返回 None。"""
    from utils.embedding_model import configured_model_dimension

    with tempfile.TemporaryDirectory() as tmp:
        model_dir = Path(tmp) / "model"
        (model_dir / "1_Pooling").mkdir(parents=True)
        (model_dir / "1_Pooling" / "config.json").write_text(
            '{"word_embedding_dimension": 768}', encoding="utf-8"
        )
        assert configured_model_dimension(model_dir) == 768
        assert configured_model_dimension(Path(tmp) / "missing") is None
        broken = Path(tmp) / "broken"
        (broken / "1_Pooling").mkdir(parents=True)
        (broken / "1_Pooling" / "config.json").write_text("not-json", encoding="utf-8")
        assert configured_model_dimension(broken) is None
    print("✓ 模型目录配置维度推断（不加载模型）")


def test_knowledge_base_config_dimension_mismatch_warns(monkeypatch):
    """未加载嵌入模型的进程：按模型目录配置推断维度，换模型后 doctor 不假绿。"""
    from config import RAG_CONFIG
    from utils import knowledge_stats

    with tempfile.TemporaryDirectory() as tmp:
        model_dir = Path(tmp) / "model"
        (model_dir / "1_Pooling").mkdir(parents=True)
        (model_dir / "1_Pooling" / "config.json").write_text(
            '{"word_embedding_dimension": 768}', encoding="utf-8"
        )
        monkeypatch.setitem(RAG_CONFIG, "embedding_model", str(model_dir))
        monkeypatch.setattr(
            knowledge_stats,
            "knowledge_status",
            lambda path=None, **kwargs: {
                "collection": "c",
                "available": True,
                "documents": 3,
                "dimension": 512,
            },
        )
        result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN, result
    assert "768" in result.detail and "不一致" in result.detail, result.detail
    print("✓ 未加载模型时按配置维度发现不一致")


def test_storage_probe_sets_statement_timeout(monkeypatch):
    """PostgreSQL 自检探测必须只读（SELECT）且给语句设 statement_timeout。"""
    import psycopg

    from config import STORAGE_CONFIG
    from context import storage as storage_module
    from utils import doctor as doctor_module

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "")
    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "postgresql://u:p@h/db")
    monkeypatch.setattr(
        storage_module,
        "describe_backends",
        lambda: {
            "short_term": "memory",
            "long_term": "postgres",
            "short_term_configured": False,
            "long_term_configured": True,
            "short_term_degraded": False,
        },
    )
    captured = {}

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql):
            captured["sql"] = sql

        def fetchone(self):
            return ("aligo_trips",)

    class _Conn:
        def cursor(self):
            return _Cursor()

        def close(self):
            captured["closed"] = True

    def _connect(dsn, **kwargs):
        captured["dsn"] = dsn
        captured["kwargs"] = kwargs
        return _Conn()

    monkeypatch.setattr(psycopg, "connect", _connect)
    result = doctor_module.check_storage()
    assert captured["kwargs"].get("connect_timeout") == 3
    assert "statement_timeout=3000" in captured["kwargs"].get("options", "")
    # doctor 只做只读探测：不建表 / 不建索引 / 不取 advisory lock
    assert captured["sql"].lstrip().upper().startswith("SELECT"), captured["sql"]
    assert captured["closed"] is True
    assert result.status == STATUS_OK, result.detail
    print("✓ PostgreSQL 探测只读且设置语句超时")


def test_config_and_dependencies_branches(monkeypatch):
    """缺少 API Key / 核心依赖 import 失败时的失败分支。"""
    from config import LLM_CONFIG
    from utils import doctor as doctor_module

    monkeypatch.setitem(LLM_CONFIG, "api_key", "")
    result = doctor_module.check_config()
    assert result.status == STATUS_FAIL and "未配置 API Key" in result.detail

    real_import = doctor_module.importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name == "agentscope":
            raise ImportError("broken install")
        return real_import(name, *args, **kwargs)

    # find_spec 只证明找得到包：装坏（缺子依赖 / 二进制不匹配）必须实际
    # import 才发现，这里直接让 agentscope 导入失败
    monkeypatch.setattr(doctor_module.importlib, "import_module", fake_import)
    results = doctor_module.check_dependencies()
    core = next(item for item in results if item.name == "核心依赖")
    assert core.status == STATUS_FAIL and "agentscope" in core.detail


def test_llm_connectivity_branches(monkeypatch):
    """无密钥跳过 / 连通 / 失败三种状态。"""
    from config import LLM_CONFIG
    from utils import doctor as doctor_module
    from utils import llm_resilience

    monkeypatch.setitem(LLM_CONFIG, "api_key", "")
    skipped = asyncio.run(doctor_module.check_llm_connectivity())
    assert skipped.status == STATUS_SKIP and "未配置 API Key" in skipped.detail

    monkeypatch.setitem(LLM_CONFIG, "api_key", "sk-test")

    async def fake_health(**kwargs):
        return True, "ok"

    monkeypatch.setattr(llm_resilience, "run_health_check", fake_health)
    ok = asyncio.run(doctor_module.check_llm_connectivity())
    assert ok.status == STATUS_OK and "可用" in ok.detail

    async def fake_fail(**kwargs):
        return False, "连接超时" * 40

    monkeypatch.setattr(llm_resilience, "run_health_check", fake_fail)
    failed = asyncio.run(doctor_module.check_llm_connectivity())
    assert failed.status == STATUS_FAIL
    assert len(failed.detail) <= 150


def test_report_and_summary_statuses():
    """汇总结论与表格覆盖全部状态（含未知状态）。"""
    from utils.doctor import (
        CheckResult,
        build_report_table,
        has_failures,
        summarize,
    )

    ok = CheckResult("A", STATUS_OK, "d")
    warn = CheckResult("B", STATUS_WARN, "d")
    fail = CheckResult("C", STATUS_FAIL, "d")
    skip = CheckResult("D", STATUS_SKIP, "d")
    unknown = CheckResult("E", "weird", "d")

    assert has_failures([ok, warn, skip]) is False
    assert has_failures([ok, fail]) is True
    # 有跳过项时不能宣称「全部通过」（--offline 的 LLM 连通性即 SKIP）
    assert summarize([ok, skip]) == ("✓ 检查通过（1 项跳过，未验证）", "green")
    assert summarize([ok]) == ("✓ 环境检查全部通过", "green")
    text, style = summarize([ok, warn])
    assert style == "yellow" and "警告" in text
    text, style = summarize([fail, warn])
    assert style == "red" and "必须处理" in text

    table = build_report_table([ok, warn, fail, skip, unknown])
    assert table.row_count == 5


def test_doctor_redacts_base_url_credentials(monkeypatch):
    """大模型配置与连通性详情不回显 base_url 的凭据 / 查询串。"""
    import asyncio

    import utils.doctor as doctor_module
    import utils.llm_resilience as resilience_module
    from config import LLM_CONFIG

    monkeypatch.setitem(
        LLM_CONFIG,
        "base_url",
        "https://user:sk-secret@gw.example.com/v1?api_key=sk-secret",
    )
    monkeypatch.setitem(LLM_CONFIG, "api_key", "sk-test")
    config_result = doctor_module.check_config()
    assert "sk-secret" not in config_result.detail, config_result.detail
    assert "user:" not in config_result.detail, config_result.detail

    # 含空白字符的 base_url（未编码密码）无法用通用正则安全脱敏：整段隐藏
    monkeypatch.setitem(
        LLM_CONFIG, "base_url", "https://user:Pa ss@gw.example.com/v1"
    )
    spaced_result = doctor_module.check_config()
    assert "Pa ss" not in spaced_result.detail, spaced_result.detail
    assert "user:" not in spaced_result.detail, spaced_result.detail
    assert "已隐藏" in spaced_result.detail, spaced_result.detail

    async def _fail(**kwargs):
        return False, "connect https://user:sk-secret@gw.example.com/v1?x=1 failed"

    monkeypatch.setattr(resilience_module, "run_health_check", _fail)
    result = asyncio.run(doctor_module.check_llm_connectivity())
    assert "sk-secret" not in result.detail, result.detail
    print("✓ doctor 的 base_url / 连通性错误已脱敏")


def test_report_table_escapes_markup_and_controls():
    """详情里的 [/red] 与 ESC 序列不能让整张表渲染失败或注入终端。"""
    from rich.console import Console

    from utils.doctor import CheckResult, build_report_table

    poisoned = CheckResult(
        "LLM", STATUS_FAIL, "网关错误 [/red] \x1b]52;c;ZWNobyBwd25lZA==\x1b\\"
    )
    bidi = CheckResult(
        "LLM",
        STATUS_FAIL,
        "详情 "
        + chr(0x202E)
        + "gnp.exe"
        + chr(0x202C)
        + chr(0x200B)
        + chr(0x2028)
        + "next "
        + chr(0x200D),
    )
    buffer = io.StringIO()
    Console(file=buffer, force_terminal=False, width=160).print(
        build_report_table([poisoned, bidi])
    )
    text = buffer.getvalue()
    assert "[/red]" in text
    assert "\x1b]" not in text, "OSC 序列必须被剥离"
    # 双向覆盖 / 零宽空格 / 行分隔符可做视觉欺骗；ZWJ 属于正常渲染必须保留
    assert chr(0x202E) not in text and chr(0x200B) not in text, text
    assert chr(0x2028) not in text, text
    assert chr(0x200D) in text, "零宽连接符不应被剥除"
    print("✓ doctor 表格转义标记并剥离终端控制序列")


def test_data_dir_unwritable_fails(monkeypatch, tmp_path):
    """ALIGO_DATA_DIR 指向不可用路径时 doctor 必须 FAIL（此前全绿）。"""
    from utils import doctor as doctor_module

    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr("utils.paths.default_data_root", lambda: blocker)
    result = doctor_module.check_data_dir()
    assert result.status == STATUS_FAIL, result
    assert "ALIGO_DATA_DIR" in result.detail, result.detail
    print("✓ doctor 数据目录不可用 FAIL")


def test_data_dir_writable_ok(monkeypatch, tmp_path):
    """可写数据根：创建 memory 目录并清理写探测临时文件。"""
    from utils import doctor as doctor_module

    monkeypatch.setattr("utils.paths.default_data_root", lambda: tmp_path)
    result = doctor_module.check_data_dir()
    assert result.status == STATUS_OK, result
    assert (tmp_path / "memory").is_dir()
    assert not list((tmp_path / "memory").glob(".doctor-*"))
    print("✓ doctor 数据目录可写 OK")


def test_data_dir_problem_echoes_cleaned_env():
    """不可写诊断回显清洗后的 ALIGO_DATA_DIR：无引号 / BOM / 换行。

    原始 env 的成对引号与换行会让显示值与实际生效路径不一致，换行还会
    把默认文本格式的单行日志 / doctor 输出切断。
    """
    from utils import doctor as doctor_module

    old = os.environ.get("ALIGO_DATA_DIR")
    with tempfile.TemporaryDirectory() as tmp:
        blocker = Path(tmp, "blocker")
        blocker.write_text("x", encoding="utf-8")
        os.environ["ALIGO_DATA_DIR"] = '"Z:/nope\nline"'
        try:
            problem = doctor_module.probe_data_dir(target=blocker)
        finally:
            if old is None:
                os.environ.pop("ALIGO_DATA_DIR", None)
            else:
                os.environ["ALIGO_DATA_DIR"] = old
        assert problem, "目标是普通文件时应返回不可写原因"
        assert "\n" not in problem and "\r" not in problem, problem
        segment = problem.split("ALIGO_DATA_DIR=")[1].split("）")[0]
        assert '"' not in segment, problem
        assert "Z:/nope" in segment, problem
    print("✓ doctor 数据目录诊断回显清洗后的配置值")


def test_run_doctor_without_network():
    results = asyncio.run(run_doctor(include_network=False))
    names = [r.name for r in results]
    assert "Python 版本" in names
    assert "核心依赖" in names
    assert "大模型配置" in names
    assert "版本一致性" in names
    assert "技能目录" in names
    assert "数据目录" in names
    assert "记忆存储" in names
    assert "嵌入模型文件" in names
    assert "RAG 知识库" in names
    assert "LLM 连通性" in names
    print(f"✓ run_doctor 汇总正常（共 {len(results)} 项，跳过网络）")


def test_doctor_json_output(monkeypatch):
    """doctor --json 输出机器可读结果；存在 fail 时退出码 1。"""
    import cli
    from utils import doctor as doctor_module
    from utils.doctor import CheckResult

    async def fake_ok(include_network=True):
        return [CheckResult("Python 版本", STATUS_OK, "3.12.10")]

    monkeypatch.setattr(doctor_module, "run_doctor", fake_ok)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_doctor_standalone(as_json=True)
    payload = json.loads(buf.getvalue())
    assert code == 0
    assert payload["status"] == "ok"
    assert payload["checks"] == [
        {"name": "Python 版本", "status": STATUS_OK, "detail": "3.12.10"}
    ]

    async def fake_fail(include_network=True):
        return [CheckResult("故障项", STATUS_FAIL, "boom")]

    monkeypatch.setattr(doctor_module, "run_doctor", fake_fail)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = cli.run_doctor_standalone(as_json=True)
    payload = json.loads(buf.getvalue())
    assert code == 1
    assert payload["status"] == "fail"
    assert payload["checks"][0]["name"] == "故障项"
    print("✓ doctor --json 输出与退出码")


def test_doctor_offline_flag(monkeypatch):
    import cli

    calls = {}

    def fake_standalone(**kwargs):
        calls.update(kwargs)
        return 0

    monkeypatch.setattr(cli, "run_doctor_standalone", fake_standalone)
    monkeypatch.setattr(sys, "argv", ["cli.py", "doctor", "--json", "--offline"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls == {"as_json": True, "include_network": False}
    print("✓ doctor --offline 跳过网络检查")


def test_doctor_rejects_unknown_flag(monkeypatch, capsys):
    import cli

    monkeypatch.setattr(sys, "argv", ["cli.py", "doctor", "--bogus"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    assert "用法" in capsys.readouterr().out
    print("✓ doctor 未知参数退出码 2")


def test_python_version_below_requirement(monkeypatch):
    class _OldVersion(tuple):
        major = 3
        minor = 9
        micro = 5

    monkeypatch.setattr(sys, "version_info", _OldVersion((3, 9, 5)))
    result = check_python()
    assert result.status == STATUS_FAIL and ">= 3.10" in result.detail
    print("✓ Python 版本低于要求 → 失败")


def test_dependencies_missing_rag(monkeypatch):
    import importlib.util

    real = importlib.util.find_spec

    def fake(name, *args, **kwargs):
        if name in {"pymilvus", "sentence_transformers", "milvus_lite"}:
            return None
        return real(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake)
    results = check_dependencies()
    rag = next(item for item in results if item.name == "RAG 依赖")
    assert rag.status == STATUS_WARN and "缺少" in rag.detail
    print("✓ RAG 依赖缺失 → 警告")


def test_dependencies_rag_subdependency_missing(monkeypatch):
    """RAG 包在但子依赖（torch）缺失 → 警告「已找到但无法加载」。"""
    import importlib.util

    real = importlib.util.find_spec

    def fake(name, *args, **kwargs):
        if name in {"pymilvus", "sentence_transformers", "milvus_lite"}:
            return object()
        if name in {"torch", "transformers", "numpy", "faiss"}:
            return None if name == "torch" else object()
        return real(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", fake)
    results = check_dependencies()
    rag = next(item for item in results if item.name == "RAG 依赖")
    assert rag.status == STATUS_WARN
    assert "无法加载" in rag.detail and "torch" in rag.detail
    print("✓ RAG 子依赖缺失 → 警告")


def test_storage_redis_ping_failure(monkeypatch):
    """describe_backends 报告 Redis 后端但 ping 失败 → 警告（不是静默可用）。"""
    from config import STORAGE_CONFIG
    from context import storage as storage_module

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "redis://127.0.0.1:1/0")
    monkeypatch.setitem(STORAGE_CONFIG, "postgres_dsn", "")
    monkeypatch.setattr(
        storage_module,
        "describe_backends",
        lambda: {
            "short_term": "redis",
            "long_term": "json",
            "short_term_degraded": False,
        },
    )
    result = check_storage()
    assert result.status == STATUS_WARN and "Redis 不可用" in result.detail
    print("✓ Redis 后端 ping 失败 → 警告")


def test_storage_postgres_probe_failure(monkeypatch):
    """describe_backends 报告 PostgreSQL 后端但连接探测失败 → 警告。"""
    import psycopg

    from config import STORAGE_CONFIG
    from context import storage as storage_module

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "")
    monkeypatch.setitem(
        STORAGE_CONFIG, "postgres_dsn", "postgresql://u:p@127.0.0.1:1/db"
    )
    monkeypatch.setattr(
        storage_module,
        "describe_backends",
        lambda: {
            "short_term": "memory",
            "long_term": "postgres",
            "short_term_degraded": False,
        },
    )

    def _boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(psycopg, "connect", _boom)
    result = check_storage()
    assert result.status == STATUS_WARN and "PostgreSQL 不可用" in result.detail
    print("✓ PostgreSQL 探测失败 → 警告")


def test_skills_root_without_scripts(monkeypatch):
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: Path(tmp))
        monkeypatch.setattr(skill_paths, "skill_scripts", lambda root: [])
        result = check_skills()
    assert result.status == STATUS_FAIL and "没有可加载的技能" in result.detail
    assert "ALIGO_SKILLS_DIR" in result.detail, result.detail
    print("✓ 技能目录为空 → 失败并说明缺少 agent.py / 检查 ALIGO_SKILLS_DIR")


def test_version_check_missing_version_and_static_tag(monkeypatch):
    from utils import doctor as doctor_module

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "pyproject.toml").write_text(
            "[project]" + chr(10) + 'name = "x"' + chr(10), encoding="utf-8"
        )
        static = root / "webapp" / "static"
        static.mkdir(parents=True)
        (static / "index.html").write_text("<html></html>", encoding="utf-8")
        monkeypatch.setattr(doctor_module, "PROJECT_ROOT", root)
        result = check_version_consistency()
    assert result.status == STATUS_WARN
    assert "未找到 version" in result.detail and "?v=" in result.detail
    print("✓ pyproject 缺 version / index.html 缺静态版本 → 警告")


def test_model_files_missing_required_fail():
    with tempfile.TemporaryDirectory() as tmp:
        # 只有推荐文件、缺必需文件（config/model/tokenizer）
        (Path(tmp) / "modules.json").write_text("[]", encoding="utf-8")
        result = check_model_files(Path(tmp))
    assert result.status == STATUS_FAIL and "缺少关键文件" in result.detail
    print("✓ 模型目录缺必需文件 → 失败")


def test_model_files_alternative_formats_ok():
    """pytorch_model.bin + vocab.txt 也是合法模型形态，不能误报缺 safetensors。"""
    with tempfile.TemporaryDirectory() as tmp:
        for f in [
            "config.json",
            "pytorch_model.bin",
            "vocab.txt",
            "modules.json",
            "1_Pooling/config.json",
        ]:
            path = Path(tmp) / f
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
        result = check_model_files(Path(tmp))
    assert result.status == STATUS_OK, result.detail
    print("✓ pytorch_model.bin / vocab.txt 形态不误报缺失")

    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "config.json").write_text("x", encoding="utf-8")
        (Path(tmp) / "tokenizer.json").write_text("x", encoding="utf-8")
        result = check_model_files(Path(tmp))
    assert result.status == STATUS_FAIL and "缺少关键文件" in result.detail
    assert "pytorch_model.bin" in result.detail, result.detail
    print("✓ 缺全部权重变体时才失败，且提示可接受的候选")


def test_model_files_sharded_weights_ok():
    """分片权重（index.json + shards）是合法形态，不能被报成缺少关键文件。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in [
            "config.json",
            "tokenizer.json",
            "modules.json",
            "1_Pooling/config.json",
        ]:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
        (root / "model.safetensors.index.json").write_text(
            json.dumps(
                {
                    "weight_map": {
                        "a": "model-00001-of-00002.safetensors",
                        "b": "model-00002-of-00002.safetensors",
                    }
                }
            ),
            encoding="utf-8",
        )
        shards = (
            "model-00001-of-00002.safetensors",
            "model-00002-of-00002.safetensors",
        )
        for shard in shards:
            (root / shard).write_text("x", encoding="utf-8")
        result = check_model_files(root)
        assert result.status == STATUS_OK, result.detail

        (root / shards[1]).unlink()
        result = check_model_files(root)
    assert result.status == STATUS_FAIL
    assert "分片权重" in result.detail, result.detail
    print("✓ 分片权重形态通过；缺分片时失败")


def test_model_files_zero_byte_fails():
    """0 字节权重 / 配置是下载中断的典型形态，不能判 ok。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name in [
            "config.json",
            "tokenizer.json",
            "modules.json",
            "1_Pooling/config.json",
        ]:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x", encoding="utf-8")
        (root / "model.safetensors").write_bytes(b"")
        result = check_model_files(root)
    assert result.status == STATUS_FAIL
    assert "为空" in result.detail, result.detail
    print("✓ 0 字节权重文件 → 失败")


def test_knowledge_base_hf_model_unverified_warns(monkeypatch):
    """HuggingFace 模型未缓存时无法校验维度：必须 warn 而不是假绿。"""
    from config import RAG_CONFIG
    from utils import embedding_model as embedding_module
    from utils import knowledge_stats
    from utils.doctor import check_knowledge_base

    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "no-model"
        monkeypatch.setattr(
            embedding_module, "default_embedding_model_dir", lambda: missing
        )
        monkeypatch.setitem(
            RAG_CONFIG, "embedding_model", "BAAI/bge-small-zh-v1.5"
        )
        monkeypatch.setattr(
            knowledge_stats,
            "knowledge_status",
            lambda path=None, **kwargs: {
                "collection": "c",
                "available": True,
                "documents": 5,
                "dimension": 512,
            },
        )
        result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN, result
    assert "无法校验向量维度" in result.detail, result.detail
    print("✓ HF 模型未缓存 → 维度未校验警告")


def test_knowledge_base_unverified_config_dimension_warns(monkeypatch):
    """本地模型目录在但缺 1_Pooling 配置：维度无法推断也必须 warn。"""
    from config import RAG_CONFIG
    from utils import knowledge_stats
    from utils.doctor import check_knowledge_base

    with tempfile.TemporaryDirectory() as tmp:
        model_dir = Path(tmp) / "model"
        model_dir.mkdir()
        (model_dir / "config.json").write_text("{}", encoding="utf-8")
        monkeypatch.setitem(RAG_CONFIG, "embedding_model", str(model_dir))
        monkeypatch.setattr(
            knowledge_stats,
            "knowledge_status",
            lambda path=None, **kwargs: {
                "collection": "c",
                "available": True,
                "documents": 5,
                "dimension": 512,
            },
        )
        result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN, result
    assert "无法从嵌入模型目录推断维度" in result.detail, result.detail
    print("✓ 目录缺 1_Pooling 配置 → 维度未校验警告")


def test_knowledge_base_missing_local_model_warns(monkeypatch):
    """显式配置的本地模型不存在：RAG 必失败，doctor 不能只报「无法校验」。"""
    from config import RAG_CONFIG
    from utils import knowledge_stats
    from utils.doctor import check_knowledge_base

    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "no-model"
        monkeypatch.setitem(RAG_CONFIG, "embedding_model", str(missing))
        monkeypatch.setattr(
            knowledge_stats,
            "knowledge_status",
            lambda path=None, **kwargs: {
                "collection": "c",
                "available": True,
                "documents": 5,
                "dimension": 512,
            },
        )
        result = check_knowledge_base(Path("x"))
    assert result.status == STATUS_WARN, result
    assert "路径不存在" in result.detail and str(missing) in result.detail, result.detail
    print("✓ 显式本地模型缺失 → 知识库告警")


def test_skills_check_duplicate_frontmatter_names(monkeypatch):
    """两个 SKILL.md 写同名时加载互相覆盖，doctor 必须报出来。"""
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for directory in ("skill-a", "skill-b"):
            script = root / directory / "script" / "agent.py"
            script.parent.mkdir(parents=True)
            script.write_text(
                "from agentscope.agent import AgentBase\n"
                "class DuplicateAgent(AgentBase):\n"
                "    pass\n",
                encoding="utf-8",
            )
            (root / directory / "SKILL.md").write_text(
                "---\nname: 同名技能\ndescription: d\n---\n",
                encoding="utf-8",
            )
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_WARN, result.detail
    assert "frontmatter name 重复" in result.detail, result.detail
    assert "skill-a" in result.detail and "skill-b" in result.detail, result.detail
    print("✓ 技能 frontmatter name 重复 → 警告")


def test_run_doctor_includes_network_check(monkeypatch):
    from utils import doctor as doctor_module
    from utils.doctor import CheckResult

    async def fake_connectivity():
        return CheckResult("LLM 连通性", STATUS_SKIP, "测试跳过")

    monkeypatch.setattr(doctor_module, "check_llm_connectivity", fake_connectivity)
    results = asyncio.run(run_doctor(include_network=True))
    llm = next(item for item in results if item.name == "LLM 连通性")
    assert llm.detail == "测试跳过"
    print("✓ include_network=True 时执行连通性检查")


def test_storage_postgres_configured_but_json(monkeypatch):
    """PostgreSQL 配置了但后端已回退 JSON → 明确提示，不假装可用。"""
    from config import STORAGE_CONFIG
    from context import storage as storage_module

    monkeypatch.setitem(STORAGE_CONFIG, "redis_url", "")
    monkeypatch.setitem(
        STORAGE_CONFIG, "postgres_dsn", "postgresql://u:p@127.0.0.1:1/db"
    )
    monkeypatch.setattr(
        storage_module,
        "describe_backends",
        lambda: {
            "short_term": "memory",
            "long_term": "json",
            "short_term_degraded": False,
        },
    )
    result = check_storage()
    assert result.status == STATUS_WARN and "已回退 JSON" in result.detail
    print("✓ PostgreSQL 配置但回退 JSON → 警告")


def test_version_check_unreadable_index(monkeypatch):
    """index.html 无法解码时提示具体文件，而不是崩溃。"""
    from utils import doctor as doctor_module
    from utils.version import APP_VERSION

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "pyproject.toml").write_text(
            f'version = "{APP_VERSION}"', encoding="utf-8"
        )
        static = root / "webapp" / "static"
        static.mkdir(parents=True)
        (static / "index.html").write_bytes(b"<html>" + bytes([255]) + b"</html>")
        monkeypatch.setattr(doctor_module, "PROJECT_ROOT", root)
        result = check_version_consistency()
    assert result.status == STATUS_WARN and "无法读取 index.html" in result.detail
    print("✓ index.html 无法读取 → 警告")


def test_default_model_dir_falls_back(monkeypatch):
    """未配置嵌入模型目录时使用默认的 bge-small-zh-v1.5。"""
    from config import RAG_CONFIG
    from utils import doctor as doctor_module

    monkeypatch.setitem(RAG_CONFIG, "embedding_model", "")
    path = doctor_module._default_model_dir()
    assert path.name == "bge-small-zh-v1.5", path
    print("✓ 默认嵌入模型目录回退")


def test_skills_check_warns_on_broken_skill_md(monkeypatch):
    """SKILL.md 缺失 / frontmatter 无效的技能会从意图提示消失：doctor 要警告。"""
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def add_skill(name, skill_md):
            script_dir = root / name / "script"
            script_dir.mkdir(parents=True)
            (script_dir / "agent.py").write_text(
                "from agentscope.agent import AgentBase\n"
                f"class {name.title()}Agent(AgentBase):\n"
                "    pass\n",
                encoding="utf-8",
            )
            if skill_md is not None:
                (root / name / "SKILL.md").write_text(skill_md, encoding="utf-8")

        add_skill("good", "---\nname: good\ndescription: d\n---\n")
        add_skill("missing", None)
        add_skill("empty", "---\n---\n")
        add_skill("badyaml", "---\nname: [\n---\n")
        # 只有 name 的 frontmatter 在 SkillLoader 里仍可加载（按目录名展示），
        # 不应被误报
        add_skill("nameonly", "---\nname: nameonly\n---\n")
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_WARN, result
    assert "missing（缺少 SKILL.md）" in result.detail, result.detail
    assert "empty（SKILL.md frontmatter 为空）" in result.detail, result.detail
    assert "badyaml（SKILL.md frontmatter 不是合法 YAML）" in result.detail, result.detail
    assert "good" not in result.detail
    assert "nameonly" not in result.detail
    print("✓ 技能 SKILL.md 校验（缺失 / 空 / 非法 frontmatter）")


def test_skills_check_warns_on_broken_agent_script(monkeypatch):
    """agent.py 语法错误 / 缺少 Agent 子类时 doctor 必须警告。

    运行期 LazyAgentRegistry 才会 exec_module 并要求 AgentBase 子类，
    doctor 只数文件会让这类技能通过自检、故障推迟到首次调度。
    """
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        def add_skill(name, source):
            script_dir = root / name / "script"
            script_dir.mkdir(parents=True)
            (script_dir / "agent.py").write_text(source, encoding="utf-8")
            (root / name / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: d\n---\n", encoding="utf-8"
            )

        add_skill(
            "good",
            "from agentscope.agent import AgentBase\n"
            "class A(AgentBase):\n    pass\n",
        )
        # import 别名同样要能识别
        add_skill(
            "aliased",
            "from utils.simple_skill import SimplePromptSkill as Base\n"
            "class B(Base):\n    pass\n",
        )
        add_skill("syntax", "class Broken(AgentBase:\n")
        add_skill("noclass", "VALUE = 1\n")
        add_skill("wrongbase", "class C(object):\n    pass\n")
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_WARN, result.detail
    assert "syntax（agent.py 语法错误" in result.detail, result.detail
    assert "noclass（agent.py 未定义任何类" in result.detail, result.detail
    assert "wrongbase（agent.py 未找到 AgentBase" in result.detail, result.detail
    assert "good（" not in result.detail and "aliased（" not in result.detail
    print("✓ agent.py 语法 / 子类校验")


def _make_skill_root(tmp: str):
    """构造技能目录夹具：返回 (root, add) 供技能自检用例复用。"""
    root = Path(tmp)

    def add(name, source, skill_md=None):
        script_dir = root / name / "script"
        script_dir.mkdir(parents=True)
        (script_dir / "agent.py").write_text(source, encoding="utf-8")
        if skill_md is None:
            skill_md = f"---\nname: {name}\ndescription: d\n---\n"
        if skill_md is not False:
            (root / name / "SKILL.md").write_text(skill_md, encoding="utf-8")

    return root, add


_GOOD_AGENT = (
    "from agentscope.agent import AgentBase\nclass A(AgentBase):\n    pass\n"
)


def test_skills_check_distinguishes_problem_sources(monkeypatch):
    """SKILL.md 问题 → 不会出现在意图提示；agent.py 问题 → 仍会宣传但调度失败。"""
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root, add = _make_skill_root(tmp)
        add("good", _GOOD_AGENT)
        add("syntax", "class Broken(AgentBase:\n")
        add("missingmd", _GOOD_AGENT, skill_md=False)
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_WARN, result.detail
    assert "missingmd（缺少 SKILL.md）" in result.detail
    assert "这些技能不会出现在意图提示中" in result.detail
    assert "syntax（agent.py 语法错误" in result.detail
    assert "仍会出现在意图提示中，首次调度会失败" in result.detail
    print("✓ 技能问题按来源分措辞")


def test_skills_check_reports_shadowed_frontmatter_name(monkeypatch):
    """frontmatter 名撞上其它目录名：doctor 与 SkillLoader 同口径告警。"""
    from utils import skill_paths

    with tempfile.TemporaryDirectory() as tmp:
        root, add = _make_skill_root(tmp)
        add(
            "memory-query",
            _GOOD_AGENT,
            skill_md="---\nname: memory-query\ndescription: a\n---\n",
        )
        add(
            "custom-mem",
            _GOOD_AGENT,
            skill_md="---\nname: memory_query\ndescription: b\n---\n",
        )
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_WARN, result.detail
    assert "与其它技能目录/标准名冲突" in result.detail, result.detail
    assert "custom-mem" in result.detail, result.detail
    print("✓ frontmatter 名称遮蔽在 doctor 可见")


def test_skills_check_fails_when_all_broken(monkeypatch):
    """脚本存在但全部损坏 = 无可调度技能：与零脚本同口径返回 FAIL。"""
    from utils import skill_paths
    from utils.doctor import has_failures

    with tempfile.TemporaryDirectory() as tmp:
        root, add = _make_skill_root(tmp)
        add("syntax", "class Broken(AgentBase:\n")
        add("noclass", "VALUE = 1\n")
        monkeypatch.setattr(skill_paths, "resolve_skills_root", lambda: root)
        result = check_skills()
    assert result.status == STATUS_FAIL, result
    assert "全部损坏" in result.detail, result.detail
    assert has_failures([result]), "全部损坏必须让 doctor 门禁失败"
    print("✓ 技能全部损坏 → FAIL")


def test_dependencies_include_web_stack(monkeypatch):
    """fastapi / uvicorn 是 Web 硬依赖，装坏时 doctor 不能报核心依赖 ok。"""
    from utils import doctor as doctor_module

    real_import = doctor_module.importlib.import_module

    def fake_import(name, *args, **kwargs):
        if name == "uvicorn":
            raise ImportError("broken uvicorn")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(doctor_module.importlib, "import_module", fake_import)
    results = doctor_module.check_dependencies()
    core = next(item for item in results if item.name == "核心依赖")
    assert core.status == STATUS_FAIL and "uvicorn" in core.detail
    print("✓ 核心依赖包含 fastapi / uvicorn")


def test_data_dir_warns_legacy_wheel_memory(monkeypatch):
    """wheel 升级后旧安装前缀里的账号记忆要被 doctor 提示，不能静默为空。"""
    from utils import doctor as doctor_module
    from utils import paths

    with tempfile.TemporaryDirectory() as tmp:
        new_root = Path(tmp) / "new"
        (new_root / "memory").mkdir(parents=True)
        pkg = Path(tmp) / "pkg"
        legacy = pkg / "data" / "memory"
        legacy.mkdir(parents=True)
        (legacy / "alice.json").write_text("{}", encoding="utf-8")
        monkeypatch.setattr(paths, "default_data_root", lambda: new_root)
        monkeypatch.setattr(
            paths, "is_source_checkout", lambda root=None: False
        )
        monkeypatch.setattr(paths, "package_root", lambda: pkg)
        result = doctor_module.check_data_dir()
    assert result.status == STATUS_WARN, result.detail
    assert "旧安装目录" in result.detail, result.detail
    print("✓ doctor 提示升级后未被识别的旧安装目录记忆")


def test_version_check_flags_installed_wheel_mismatch(monkeypatch):
    """源码树与已安装旧 wheel 并存时，版本漂移不能静默。"""
    import importlib.metadata

    from utils import doctor as doctor_module
    from utils.version import APP_VERSION

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "pyproject.toml").write_text(
            f'[project]\nversion = "{APP_VERSION}"\n', encoding="utf-8"
        )
        static = root / "webapp" / "static"
        static.mkdir(parents=True)
        (static / "index.html").write_text(
            f'<script src="/static/app.js?v={APP_VERSION}"></script>',
            encoding="utf-8",
        )
        monkeypatch.setattr(doctor_module, "PROJECT_ROOT", root)
        monkeypatch.setattr(importlib.metadata, "version", lambda name: "1.6.0")
        result = check_version_consistency()
    assert result.status == STATUS_WARN, result.detail
    assert "已安装 wheel 元数据为 1.6.0" in result.detail, result.detail
    print("✓ 版本一致性检查覆盖已安装 wheel 元数据")


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_version_check_skips_without_pyproject": "需要 tmp_path 夹具",
    "test_version_check_wheel_mode_checks_static": "需要 tmp_path 夹具",
    "test_version_check_handles_non_utf8_files": "需要 tmp_path 夹具",
    "test_version_check_detects_static_version_mismatch": "需要 tmp_path 夹具",
    "test_version_check_reports_missing_static_shell": "需要 tmp_path 夹具",
    "test_model_dir_follows_runtime_data_root": "需要 tmp_path 夹具",
    "test_model_dir_accepts_models_without_data_prefix": "需要 tmp_path 夹具",
    "test_model_dir_fallback_outside_checkout_uses_runtime_root": "需要 tmp_path 夹具",
    "test_model_dir_fallback_accepts_any_relative_outside_checkout": "需要 tmp_path 夹具",
    "test_data_dir_unwritable_fails": "需要 tmp_path 夹具",
    "test_data_dir_writable_ok": "需要 tmp_path 夹具",
    "test_doctor_rejects_unknown_flag": "需要 capsys 夹具",
}

if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_python_ok()
    test_model_files_missing_dir()
    test_model_files_complete()
    test_model_files_missing_metadata_warns()
    test_model_files_fast_tokenizer_without_vocab_is_ok()
    test_model_files_missing_required_fail()
    test_model_files_alternative_formats_ok()
    test_model_files_sharded_weights_ok()
    test_model_files_zero_byte_fails()
    test_knowledge_base_missing()
    test_redact_secret_masks_passwords()
    test_report_and_summary_statuses()
    for case in (
        test_storage_defaults,
        test_storage_unreachable_warns,
        test_storage_runtime_degraded_warns,
        test_knowledge_base_reason_variants,
        test_config_and_dependencies_branches,
        test_model_files_accepts_huggingface_id,
        test_knowledge_base_dimension_mismatch_warns,
        test_configured_model_dimension_reads_pooling_config,
        test_knowledge_base_config_dimension_mismatch_warns,
        test_knowledge_base_hf_model_unverified_warns,
        test_knowledge_base_unverified_config_dimension_warns,
        test_knowledge_base_missing_local_model_warns,
        test_skills_check_warns_on_broken_skill_md,
        test_skills_check_warns_on_broken_agent_script,
        test_skills_check_distinguishes_problem_sources,
        test_skills_check_fails_when_all_broken,
        test_dependencies_include_web_stack,
        test_skills_check_duplicate_frontmatter_names,
        test_storage_probe_sets_statement_timeout,
        test_llm_connectivity_branches,
        test_python_version_below_requirement,
        test_dependencies_missing_rag,
        test_dependencies_rag_subdependency_missing,
        test_storage_redis_ping_failure,
        test_storage_postgres_probe_failure,
        test_skills_root_without_scripts,
        test_version_check_missing_version_and_static_tag,
        test_run_doctor_includes_network_check,
        test_check_config_key_source_strips_env,
        test_check_config_warns_on_world_readable_local_file,
        test_storage_postgres_configured_but_json,
        test_version_check_unreadable_index,
        test_default_model_dir_falls_back,
        test_skills_check_missing_root,
        test_doctor_redacts_base_url_credentials,
        test_doctor_offline_flag,
        test_data_dir_warns_legacy_wheel_memory,
        test_version_check_flags_installed_wheel_mismatch,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    test_parse_doctor_args_case_insensitive()
    test_report_table_escapes_markup_and_controls()
    test_skills_check_reports_repo_skills()
    test_run_doctor_without_network()
    test_data_dir_problem_echoes_cleaned_env()
    test_version_compare_normalizes_pep440()
    mp = pytest.MonkeyPatch()
    try:
        test_model_dir_follows_rag_config(mp)
    finally:
        mp.undo()
    mp = pytest.MonkeyPatch()
    try:
        test_version_consistency(mp)
    finally:
        mp.undo()
    mp = pytest.MonkeyPatch()
    try:
        test_doctor_json_output(mp)
    finally:
        mp.undo()
    mp = pytest.MonkeyPatch()
    try:
        test_skills_check_reports_shadowed_frontmatter_name(mp)
    finally:
        mp.undo()
    print("\n全部通过")
    if _DIRECT_RUN_SKIP:
        print(f"直跑未纳入 {len(_DIRECT_RUN_SKIP)} 个用例（需 pytest 专用夹具或真实服务）")
