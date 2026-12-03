"""嵌入模型维度探测的版本兼容（无网络 / 不加载真实模型）。

sentence-transformers 6.x 把 ``get_sentence_embedding_dimension`` 更名为
``get_embedding_dimension``（旧名仍可用但会告警）：helper 必须新名优先、
旧名回退，升级依赖后不产生 FutureWarning。
运行：python tests/test_embedding_model.py
"""
import os
import sys
import types

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils import embedding_model


def test_dimension_prefers_new_method():
    """同时存在新旧方法时用新名（6.x），不再触发旧名告警。"""

    class Both:
        def get_embedding_dimension(self):
            return 512

        def get_sentence_embedding_dimension(self):
            return 999

    assert embedding_model.embedding_dimension(Both()) == 512
    print("✓ 维度探测优先新方法名")


def test_dimension_falls_back_to_old_method():
    """只有旧方法（sentence-transformers 5.x / 历史假件）时回退。"""

    class OldOnly:
        def get_sentence_embedding_dimension(self):
            return 512

    assert embedding_model.embedding_dimension(OldOnly()) == 512
    print("✓ 旧方法名回退")


def test_dimension_unknown_or_broken_returns_none():
    """方法缺失 / 抛异常 / 返回值不可转 int 都按未知处理。"""

    class Neither:
        pass

    class Boom:
        def get_embedding_dimension(self):
            raise RuntimeError("boom")

    class BadValue:
        def get_embedding_dimension(self):
            return "not-a-number"

    assert embedding_model.embedding_dimension(Neither()) is None
    assert embedding_model.embedding_dimension(Boom()) is None
    assert embedding_model.embedding_dimension(BadValue()) is None
    print("✓ 缺失 / 异常 / 非法返回值按未知处理")


def test_cache_key_unifies_hf_id_and_local_path(monkeypatch):
    """同一配置身份先解析到 HF ID、后解析到本地路径时只加载一份模型。"""
    embedding_model.reset_embedding_models()
    constructed = []

    class Fake:
        def __init__(self, path):
            constructed.append(path)

        def get_embedding_dimension(self):
            return 512

    fake_module = types.ModuleType("sentence_transformers")
    fake_module.SentenceTransformer = Fake  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)
    try:
        first = embedding_model.get_embedding_model(
            "BAAI/bge-small-zh-v1.5", cache_key="data/models/bge-small-zh-v1.5"
        )
        second = embedding_model.get_embedding_model(
            "D:/models/bge-small-zh-v1.5",
            cache_key="data/models/bge-small-zh-v1.5",
        )
        assert first is second, "同一配置身份必须命中同一缓存项"
        assert constructed == ["BAAI/bge-small-zh-v1.5"], constructed
        assert embedding_model.peek_embedding_dim() == 512
    finally:
        embedding_model.reset_embedding_models()
    print("✓ 同一配置身份只加载一份嵌入模型")


def test_peek_uses_new_method(monkeypatch):
    """peek_embedding_dim 同样走兼容 helper（只提供新名也能探测）。"""
    embedding_model.reset_embedding_models()

    class NewStyle:
        def __init__(self, path):
            self.path = path

        def get_embedding_dimension(self):
            return 384

    fake_module = types.ModuleType("sentence_transformers")
    fake_module.SentenceTransformer = NewStyle  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)
    try:
        embedding_model.get_embedding_model("new-style-model")
        assert embedding_model.peek_embedding_dim() == 384
    finally:
        embedding_model.reset_embedding_models()
    print("✓ peek_embedding_dim 兼容新方法名")


def test_load_failure_is_remembered_with_cooldown(monkeypatch):
    """加载失败冷却：窗口内直接快速失败，不再重跑完整加载 / 下载。"""
    embedding_model.reset_embedding_models()
    calls = {"n": 0}

    class Boom:
        def __init__(self, key):
            calls["n"] += 1
            raise OSError("网络不可达")

    fake_module = types.ModuleType("sentence_transformers")
    fake_module.SentenceTransformer = Boom  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)
    try:
        with pytest.raises(OSError):
            embedding_model.get_embedding_model("fake/model")
        assert calls["n"] == 1
        with pytest.raises(RuntimeError) as excinfo:
            embedding_model.get_embedding_model("fake/model")
        assert "请稍后重试" in str(excinfo.value)
        assert calls["n"] == 1, "冷却期内不得重试加载"

        # 冷却过期后允许重试（仍失败说明确实在重新加载）
        failed_at, error, permanent = embedding_model._FAILURES["fake/model"]
        assert isinstance(error, str), "失败冷却只存文本，不钉住异常/traceback"
        assert permanent is False, "OSError 是瞬时失败，不按永久配置错误处理"
        embedding_model._FAILURES["fake/model"] = (
            failed_at - embedding_model._LOAD_FAILURE_COOLDOWN_SEC - 1,
            error,
            permanent,
        )
        with pytest.raises(OSError):
            embedding_model.get_embedding_model("fake/model")
        assert calls["n"] == 2
    finally:
        embedding_model.reset_embedding_models()
    print("✓ 加载失败在冷却窗口内快速失败")


def test_model_config_valueerror_maps_to_permanent_error(monkeypatch):
    """本地模型目录文件不完整时 transformers 抛 ValueError（含绝对路径）：
    转成固定文案的 EmbeddingModelError，不当作「稍后重试」，也不回显路径。"""
    embedding_model.reset_embedding_models()
    calls = {"n": 0}

    class BadConfig:
        def __init__(self, path):
            calls["n"] += 1
            raise ValueError(
                "Unrecognized model in C:\\Users\\someone\\models\\empty. "
                "Should have a `model_type` key in its config.json."
            )

    fake_module = types.ModuleType("sentence_transformers")
    fake_module.SentenceTransformer = BadConfig  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)
    try:
        with pytest.raises(embedding_model.EmbeddingModelError) as excinfo:
            embedding_model.get_embedding_model("bad/model")
        message = str(excinfo.value)
        assert "嵌入模型不可用" in message
        assert "C:\\Users" not in message, "异常文案不得回显本机路径"
        assert isinstance(excinfo.value.__cause__, ValueError)
        # 冷却期内保持同一永久语义（不再引导「稍后重试」）
        with pytest.raises(embedding_model.EmbeddingModelError):
            embedding_model.get_embedding_model("bad/model")
        assert calls["n"] == 1, "冷却期内不得重试加载"
        assert embedding_model._FAILURES["bad/model"][2] is True
    finally:
        embedding_model.reset_embedding_models()
    print("✓ 永久配置错误映射为 EmbeddingModelError")


def test_loading_wait_is_bounded(monkeypatch):
    """首次加载期间的第二调用方有界等待：超时抛「加载中」，不写失败冷却。"""
    import threading
    import time

    embedding_model.reset_embedding_models()
    monkeypatch.setattr(embedding_model, "_LOAD_WAIT_SEC", 0.05)
    release = threading.Event()
    started = threading.Event()

    class Slow:
        def __init__(self, key):
            started.set()
            release.wait(3.0)

    fake_module = types.ModuleType("sentence_transformers")
    fake_module.SentenceTransformer = Slow  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_module)
    loaded: dict[str, object] = {}

    def loader():
        loaded["model"] = embedding_model.get_embedding_model("slow/model")

    thread = threading.Thread(target=loader)
    thread.start()
    try:
        assert started.wait(1.0), "加载线程应开始构造模型"
        start = time.monotonic()
        with pytest.raises(embedding_model.EmbeddingLoadingError) as excinfo:
            embedding_model.get_embedding_model("slow/model")
        elapsed = time.monotonic() - start
        assert elapsed < 1.0, f"有界等待未生效：{elapsed:.2f}s"
        assert "正在加载" in str(excinfo.value)
        assert "slow/model" not in embedding_model._FAILURES, (
            "加载中不是失败，不能写冷却"
        )
    finally:
        release.set()
        thread.join(3.0)
        embedding_model.reset_embedding_models()
    assert loaded.get("model") is not None
    print("✓ 并发首载有界等待（超时按「加载中」快速失败）")


def test_configured_embedding_problem(monkeypatch, tmp_path):
    """显式配置的本地模型缺失才报问题；HF ID / 默认模型回退不误伤。"""
    import config

    missing = tmp_path / "no-such-model"
    monkeypatch.setattr(
        embedding_model, "default_embedding_model_dir", lambda: missing
    )
    monkeypatch.setitem(config.RAG_CONFIG, "embedding_model", str(missing))
    problem = embedding_model.configured_embedding_problem()
    assert problem is not None and str(missing) in problem

    # HuggingFace 模型 ID（组织/名称）会联网下载，不是缺失
    monkeypatch.setitem(config.RAG_CONFIG, "embedding_model", "BAAI/bge-small-zh-v1.5")
    assert embedding_model.configured_embedding_problem() is None
    # 默认本地模型未下载时 RAG 会回退同名 HF 模型，同样不报
    monkeypatch.setitem(
        config.RAG_CONFIG, "embedding_model", embedding_model.DEFAULT_LOCAL_MODEL
    )
    assert embedding_model.configured_embedding_problem() is None
    # 模型目录存在（已下载到任一候选位置）不报
    monkeypatch.setitem(config.RAG_CONFIG, "embedding_model", str(missing))
    monkeypatch.setattr(
        embedding_model, "default_embedding_model_dir", lambda: tmp_path
    )
    assert embedding_model.configured_embedding_problem() is None
    print("✓ 显式本地模型缺失判定（HF ID / 默认回退不误伤）")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_dimension_prefers_new_method()
    test_dimension_falls_back_to_old_method()
    test_dimension_unknown_or_broken_returns_none()
    mp = pytest.MonkeyPatch()
    try:
        test_cache_key_unifies_hf_id_and_local_path(mp)
    finally:
        mp.undo()
    mp = pytest.MonkeyPatch()
    try:
        test_peek_uses_new_method(mp)
    finally:
        mp.undo()
    mp2 = pytest.MonkeyPatch()
    try:
        test_load_failure_is_remembered_with_cooldown(mp2)
    finally:
        mp2.undo()
    mp2b = pytest.MonkeyPatch()
    try:
        test_model_config_valueerror_maps_to_permanent_error(mp2b)
    finally:
        mp2b.undo()
    mp3 = pytest.MonkeyPatch()
    try:
        test_loading_wait_is_bounded(mp3)
    finally:
        mp3.undo()
    import tempfile
    from pathlib import Path

    mp4 = pytest.MonkeyPatch()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            test_configured_embedding_problem(mp4, Path(tmp))
    finally:
        mp4.undo()
    print("\n全部通过")
