"""测试基础设施自身的隔离回归（验证 conftest 夹具与清理 helper 生效）。

这些用例保护的不是业务行为，而是「跑测试不会污染仓库 / 真实用户数据」：
记忆目录、知识库默认路径必须被重定向到临时目录，临时目录回收必须
在 Windows 文件占用后仍能重试删除。
"""
import os
import shutil
import tempfile
from pathlib import Path

from utils import knowledge_stats
from webapp import server as server_module
from webapp.server import MEMORY_DIR


def test_memory_dir_redirected_to_tmp():
    """webapp 记忆目录必须被 autouse 夹具重定向到用例临时目录。"""
    data_root = Path(os.environ["ALIGO_DATA_DIR"])
    expected = data_root / "memory"
    assert Path(server_module.MEMORY_DIR) == expected, server_module.MEMORY_DIR
    assert server_module.memory_dir() == expected
    assert Path(MEMORY_DIR) == expected, "测试模块导入期绑定的 MEMORY_DIR 也要同步"
    assert expected.is_dir()


def test_knowledge_stats_default_db_is_hermetic():
    """knowledge_stats.default_db_path 不得指向真实 Milvus 库。"""
    path = knowledge_stats.default_db_path()
    assert path.name == "milvus_lite.db"
    assert path.parent.name.startswith("hermetic_kb"), path
    assert not path.exists()


def test_remove_tree_quiet_deletes_directory():
    """_tmp_registry.remove_tree_quiet 正常删除目录（重试路径的基线）。"""
    from _tmp_registry import remove_tree_quiet

    root = Path(tempfile.mkdtemp(prefix="chailv_rmtree_test_"))
    (root / "user.json").write_text("{}", encoding="utf-8")
    remove_tree_quiet(str(root))
    assert not root.exists()
    shutil.rmtree(root, ignore_errors=True)
