"""
知识库状态测试（无需 API Key；本地已初始化知识库时验证片段数）

运行：python tests/test_knowledge_stats.py
"""
import os
import sys
import tempfile
from pathlib import Path

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.knowledge_stats import DEFAULT_COLLECTION, knowledge_status


def test_status_options_mask_path_and_details(monkeypatch):
    """include_path=False / detail_errors=False：不返回绝对路径与异常原文。"""
    import utils.knowledge_stats as module

    def boom(path):
        raise RuntimeError("pymilvus failed at /tmp/secret/milvus_lite.db")

    monkeypatch.setattr(module, "get_milvus_client", boom)
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.mkdir()
        status = module.knowledge_status(
            db, include_path=False, detail_errors=False
        )
        assert "path" not in status
        assert status["available"] is False
        assert "milvus_lite.db" not in status["reason"]
        # 默认（CLI / doctor）仍带路径与错误细节
        status = module.knowledge_status(db)
        assert status["path"] == str(db)


def test_status_lock_timeout_reports_busy(monkeypatch):
    """导入持写锁期间：带 lock_timeout 的状态查询快速返回「正在写入」。"""
    import threading

    import utils.knowledge_admin as admin_module

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.mkdir()
        holder = threading.Thread(target=lambda: admin_module._WRITE_LOCK.acquire())
        holder.start()
        holder.join()
        try:
            import utils.knowledge_stats as module

            monkeypatch.setattr(
                module, "get_milvus_client", lambda path: object()
            )
            status = module.knowledge_status(db, lock_timeout=0.2)
        finally:
            admin_module._WRITE_LOCK.release()
        assert status["available"] is False
        assert "正在写入" in status["reason"]


def test_missing_database():
    with tempfile.TemporaryDirectory() as tmp:
        status = knowledge_status(Path(tmp) / "missing.db")
    assert status["available"] is False
    assert status["reason"] == "知识库未初始化"
    assert status["collection"] == DEFAULT_COLLECTION
    assert status["path"].endswith("missing.db")
    print("✓ 知识库缺失时返回不可用")


def test_default_knowledge_base_if_present():
    status = knowledge_status()
    # 空集合是合法状态（available=True、documents=0）：面板 / CLI 删空后
    # 本用例是对本地环境的断言，不能变成假失败
    if not status["available"] or int(status.get("documents") or 0) <= 0:
        pytest.skip(
            f"本地知识库为空或不可用：{status.get('reason', '知识集合为空')}"
        )
    assert status["documents"] > 0
    print(f"✓ 本地知识库：{status['documents']} 片段")


def test_default_knowledge_base_skips_empty_collection(monkeypatch):
    """已初始化但空集合：本地环境用例应跳过而不是断言失败。"""
    module = sys.modules[__name__]
    monkeypatch.setattr(
        module,
        "knowledge_status",
        lambda: {"available": True, "documents": 0, "collection": "c"},
    )
    with pytest.raises(pytest.skip.Exception):
        test_default_knowledge_base_if_present()
    monkeypatch.setattr(
        module,
        "knowledge_status",
        lambda: {"available": True, "documents": 5, "collection": "c"},
    )
    test_default_knowledge_base_if_present()
    print("✓ 空知识库按跳过处理，非空仍断言")


def test_dimension_mismatch_best_effort(monkeypatch):
    """状态附带集合维度；与已加载嵌入模型不一致时标记 mismatch。"""
    import utils.knowledge_stats as stats_module

    class _Client:
        def has_collection(self, name):
            return True

        def get_collection_stats(self, name):
            return {"row_count": 3}

        def describe_collection(self, name):
            return {
                "fields": [
                    {"name": "id", "params": {}},
                    {"name": "embedding", "params": {"dim": 1024}},
                ]
            }

    monkeypatch.setattr(stats_module, "get_milvus_client", lambda path: _Client())
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.write_bytes(b"x")

        monkeypatch.setattr(stats_module, "_loaded_embedding_dim", lambda: 512)
        status = knowledge_status(db)
        assert status["available"] and status["documents"] == 3
        assert status["dimension"] == 1024
        assert status["dimension_mismatch"] is True, "换嵌入模型后状态必须标记不一致"

        monkeypatch.setattr(stats_module, "_loaded_embedding_dim", lambda: 1024)
        status = knowledge_status(db)
        assert status["dimension_mismatch"] is False

        monkeypatch.setattr(stats_module, "_loaded_embedding_dim", lambda: None)
        status = knowledge_status(db)
        assert "dimension_mismatch" not in status, "模型未加载时不做判断"
    print("✓ 状态维度与嵌入模型 mismatch（best-effort）")


def test_configured_dimension_check_opt_in(monkeypatch):
    """冷进程（模型未加载）按模型目录配置推断维度；默认不判定。"""
    import utils.knowledge_stats as stats_module

    class _Client:
        def has_collection(self, name):
            return True

        def get_collection_stats(self, name):
            return {"row_count": 3}

        def describe_collection(self, name):
            return {"fields": [{"name": "vector", "params": {"dim": 512}}]}

    monkeypatch.setattr(stats_module, "get_milvus_client", lambda path: _Client())
    monkeypatch.setattr(stats_module, "_loaded_embedding_dim", lambda: None)
    monkeypatch.setattr(stats_module, "_configured_embedding_dim", lambda: 1024)
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.write_bytes(b"x")

        # 默认（doctor 之外的旧调用方）：模型未加载时保持不判定
        status = knowledge_status(db)
        assert "dimension_mismatch" not in status

        status = knowledge_status(db, check_configured_dim=True)
        assert status["available"] and status["dimension"] == 512
        assert status["dimension_mismatch"] is True, (
            "冷进程按配置维度发现不一致，避免 /api/knowledge 与 cli kb 假绿"
        )

        # 独立 CLI 用的 helper：返回配置维度 / 一致时 None
        assert stats_module.configured_dimension_mismatch(512) == 1024
        monkeypatch.setattr(
            stats_module, "_configured_embedding_dim", lambda: 512
        )
        assert stats_module.configured_dimension_mismatch(512) is None
        assert stats_module.configured_dimension_mismatch(None) is None
    print("✓ 冷进程按配置维度判定 mismatch（opt-in）")

def test_configured_embedding_problem_marks_unavailable(monkeypatch):
    """显式本地模型缺失：维度推不出也不能报 available（RAG 构造必失败）。"""
    import utils.knowledge_stats as stats_module

    class _Client:
        def has_collection(self, name):
            return True

        def get_collection_stats(self, name):
            return {"row_count": 3}

        def describe_collection(self, name):
            return {"fields": [{"name": "vector", "params": {"dim": 512}}]}

    monkeypatch.setattr(stats_module, "get_milvus_client", lambda path: _Client())
    monkeypatch.setattr(stats_module, "_loaded_embedding_dim", lambda: None)
    monkeypatch.setattr(stats_module, "_configured_embedding_dim", lambda: None)
    monkeypatch.setattr(
        stats_module,
        "_configured_embedding_problem",
        lambda: "配置的本地嵌入模型路径不存在：/missing/model",
    )
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.write_bytes(b"x")
        status = knowledge_status(db)
        assert status["available"], "默认调用方保持既有 best-effort 契约"
        status = knowledge_status(db, check_configured_dim=True)
        assert status["available"] is False
        assert "路径不存在" in status["reason"]
    print("✓ 显式本地模型缺失 → 状态不可用（不假绿）")


def test_configured_embedding_problem_path_masked_for_web(monkeypatch):
    """/api/knowledge 契约不返回本机绝对路径：detail_errors=False 时遮蔽配置路径。"""
    import utils.knowledge_stats as stats_module

    class _Client:
        def has_collection(self, name):
            return True

        def get_collection_stats(self, name):
            return {"row_count": 3}

        def describe_collection(self, name):
            return {"fields": [{"name": "vector", "params": {"dim": 512}}]}

    monkeypatch.setattr(stats_module, "get_milvus_client", lambda path: _Client())
    monkeypatch.setattr(stats_module, "_loaded_embedding_dim", lambda: None)
    monkeypatch.setattr(stats_module, "_configured_embedding_dim", lambda: None)
    monkeypatch.setattr(
        stats_module,
        "_configured_embedding_problem",
        lambda: "配置的本地嵌入模型路径不存在：/opt/secret/models/bge",
    )
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.write_bytes(b"x")
        masked = knowledge_status(db, detail_errors=False, check_configured_dim=True)
        assert masked["available"] is False
        assert "/opt/secret/models/bge" not in masked["reason"], masked
        assert "嵌入模型" in masked["reason"]
        # CLI / doctor（默认 detail_errors=True）仍给完整原因
        detailed = knowledge_status(db, check_configured_dim=True)
        assert "/opt/secret/models/bge" in detailed["reason"]
    print("✓ Web 状态遮蔽嵌入模型本机路径，CLI 保留完整原因")


def test_unverifiable_configured_dimension_marked(monkeypatch):
    """HF 模型 ID 等无法推断维度时显式标记未校验，不再与 doctor 口径相反。"""
    import utils.knowledge_stats as stats_module

    class _Client:
        def has_collection(self, name):
            return True

        def get_collection_stats(self, name):
            return {"row_count": 3}

        def describe_collection(self, name):
            return {"fields": [{"name": "vector", "params": {"dim": 512}}]}

    monkeypatch.setattr(stats_module, "get_milvus_client", lambda path: _Client())
    monkeypatch.setattr(stats_module, "_loaded_embedding_dim", lambda: None)
    monkeypatch.setattr(stats_module, "_configured_embedding_dim", lambda: None)
    monkeypatch.setattr(stats_module, "_configured_embedding_problem", lambda: None)
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.write_bytes(b"x")
        status = knowledge_status(db, check_configured_dim=True)
        assert status["available"], "合法配置（HF ID）不能判不可用"
        assert status["dimension_unverified"] is True
        assert "dimension_mismatch" not in status

        monkeypatch.setattr(stats_module, "_configured_embedding_dim", lambda: 512)
        status = knowledge_status(db, check_configured_dim=True)
        assert "dimension_unverified" not in status, "可推断且一致时不标记"

        monkeypatch.setattr(stats_module, "_configured_embedding_dim", lambda: None)
        assert stats_module.configured_dimension_unverified(512) is True
        assert stats_module.configured_dimension_unverified(None) is False
        monkeypatch.setattr(stats_module, "_configured_embedding_dim", lambda: 512)
        assert stats_module.configured_dimension_unverified(512) is False
    print("✓ 维度不可推断时状态标记未校验（与 doctor 同口径）")


def test_dimension_probe_and_collection_errors(monkeypatch):
    """维度探测失败 / 集合不存在 / 统计失败都按可用性语义返回，不抛异常。"""
    import utils.knowledge_stats as stats_module

    class _NoDim:
        def has_collection(self, name):
            return True

        def get_collection_stats(self, name):
            return {"row_count": 2}

        def describe_collection(self, name):
            raise RuntimeError("old client")

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.write_bytes(b"x")

        monkeypatch.setattr(
            stats_module, "get_milvus_client", lambda path: _NoDim()
        )
        status = knowledge_status(db)
        assert status["available"] and status["documents"] == 2
        assert "dimension" not in status, "维度读不到时状态照常返回"

        class _NoCollection(_NoDim):
            def has_collection(self, name):
                return False

        monkeypatch.setattr(
            stats_module, "get_milvus_client", lambda path: _NoCollection()
        )
        status = knowledge_status(db)
        assert status["available"] is False
        assert status["reason"] == "集合不存在"

        class _Boom(_NoDim):
            def get_collection_stats(self, name):
                raise RuntimeError("boom")

        monkeypatch.setattr(
            stats_module, "get_milvus_client", lambda path: _Boom()
        )
        status = knowledge_status(db)
        assert status["available"] is False
        assert "boom" in status["reason"]
    print("✓ 维度探测 / 集合缺失 / 统计失败的状态语义")


def test_write_lock_import_failure_falls_back(monkeypatch):
    """维护模块不可用时状态查询退回无锁路径（不抛 ImportError）。"""
    import sys

    import utils.knowledge_stats as stats_module

    class _Client:
        def has_collection(self, name):
            return True

        def get_collection_stats(self, name):
            return {"row_count": 1}

        def describe_collection(self, name):
            return {"fields": []}

    monkeypatch.setattr(stats_module, "get_milvus_client", lambda path: _Client())
    monkeypatch.setitem(sys.modules, "utils.knowledge_admin", None)
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.write_bytes(b"x")
        status = knowledge_status(db)
    assert status["available"] is True and status["documents"] == 1
    print("✓ 维护模块不可用时退回无锁状态查询")


def test_loaded_dimension_probe_failure(monkeypatch):
    """已加载嵌入模型维度探测失败时按未知处理（不影响状态主体）。"""
    import utils.embedding_model as embedding_module
    import utils.knowledge_stats as stats_module

    def boom():
        raise RuntimeError("model probe failed")

    monkeypatch.setattr(embedding_module, "peek_embedding_dim", boom)
    assert stats_module._loaded_embedding_dim() is None
    print("✓ 嵌入维度探测失败按未知处理")



def test_status_reports_unavailable_when_collection_cannot_load(tmp_path):
    """元数据可读但集合加载失败时状态必须报不可用（不能显示绿色）。"""

    class _BrokenClient:
        def has_collection(self, name):
            return True

        def load_collection(self, name):
            raise ValueError("This file contains pickled (object) data")

        def get_collection_stats(self, name):
            return {"row_count": 165}

    import utils.knowledge_stats as stats_module

    db = tmp_path / "milvus_lite.db"
    db.write_text("x", encoding="utf-8")
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(
            stats_module, "get_milvus_client", lambda path: _BrokenClient()
        )
        status = knowledge_status(
            db_path=str(db), include_path=False, detail_errors=False
        )
    finally:
        monkeypatch.undo()
    assert status["available"] is False, status
    assert "无法加载" in status["reason"], status


def test_status_load_failure_appends_non_ascii_hint(monkeypatch, tmp_path):
    """加载失败时把 Windows 非 ASCII 路径的真实原因带进 reason。"""

    class _BrokenClient:
        def has_collection(self, name):
            return True

        def load_collection(self, name):
            raise ValueError("This file contains pickled (object) data")

        def get_collection_stats(self, name):
            return {"row_count": 1}

    import utils.knowledge_stats as stats_module

    db = tmp_path / "milvus_lite.db"
    db.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        stats_module, "get_milvus_client", lambda path: _BrokenClient()
    )
    monkeypatch.setattr(
        stats_module,
        "knowledge_path_encoding_hint",
        lambda path: "路径含非 ASCII 字符，请设置 ALIGO_DATA_DIR",
    )
    status = knowledge_status(
        db_path=str(db), include_path=False, detail_errors=False
    )
    assert status["available"] is False
    assert "ALIGO_DATA_DIR" in status["reason"], status
    print("✓ 加载失败 reason 附带非 ASCII 路径提示")


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_status_reports_unavailable_when_collection_cannot_load": "需要 tmp_path 夹具",
    "test_status_load_failure_appends_non_ascii_hint": "需要 tmp_path 夹具",
}

def test_status_load_probe_does_not_hold_read_lock(monkeypatch):
    """冷加载在锁外完成：并发写锁不被状态查询的加载探测顶到超时。"""
    import threading

    import utils.knowledge_admin as admin_module
    import utils.knowledge_stats as module

    entered = threading.Event()
    release_evt = threading.Event()

    class _Client:
        def has_collection(self, name):
            return True

        def load_collection(self, name):
            entered.set()
            release_evt.wait(timeout=5)

        def get_collection_stats(self, name):
            return {"row_count": 1}

    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "milvus_lite.db"
        db.mkdir()
        monkeypatch.setattr(module, "get_milvus_client", lambda path: _Client())
        monkeypatch.setattr(
            module, "_collection_dimension", lambda client, name: 384
        )
        monkeypatch.setattr(module, "_loaded_embedding_dim", lambda: None)
        result: dict = {}
        worker = threading.Thread(
            target=lambda: result.update(
                status=module.knowledge_status(db, lock_timeout=0.5)
            )
        )
        worker.start()
        try:
            assert entered.wait(timeout=5), "加载探测应开始"
            acquired = admin_module._WRITE_LOCK.acquire_write(timeout=0.3)
            try:
                assert acquired, "加载探测不得占用知识库读锁"
            finally:
                if acquired:
                    admin_module._WRITE_LOCK.release_write()
        finally:
            release_evt.set()
            worker.join(timeout=5)
        assert not worker.is_alive()
        assert result["status"]["available"] is True
    print("✓ 状态查询的加载探测在知识库读锁之外")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_missing_database()
    for case in (
        test_dimension_mismatch_best_effort,
        test_configured_dimension_check_opt_in,
        test_configured_embedding_problem_marks_unavailable,
        test_dimension_probe_and_collection_errors,
        test_write_lock_import_failure_falls_back,
        test_loaded_dimension_probe_failure,
        test_status_options_mask_path_and_details,
        test_status_lock_timeout_reports_busy,
        test_status_load_probe_does_not_hold_read_lock,
        test_default_knowledge_base_skips_empty_collection,

        test_configured_embedding_problem_path_masked_for_web,
        test_unverifiable_configured_dimension_marked,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    # 本地未初始化知识库时该用例 pytest.skip；Skipped 不是 Exception，
    # 直跑必须按 pytest 语义转成跳过提示（否则 traceback + 退出码 1）
    try:
        test_default_knowledge_base_if_present()
    except pytest.skip.Exception as exc:
        print(f"直跑跳过 test_default_knowledge_base_if_present（{exc}）")
    status = knowledge_status()
    if status["available"] and int(status.get("documents") or 0) > 0:
        print(f"✓ 本地知识库：{status['documents']} 片段")
    elif status["available"]:
        print("（本地知识集合为空）")
    else:
        print(f"（本地知识库不可用：{status.get('reason')}）")
    if _DIRECT_RUN_SKIP:
        print(f"直跑未纳入 {len(_DIRECT_RUN_SKIP)} 个用例（需 pytest 专用夹具或真实服务）")
    print("\n全部通过")
