"""knowledge_paths 默认目录解析测试（无需 API Key、不访问网络）。

运行：python tests/test_knowledge_paths.py
"""
import os
import sys

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils import knowledge_paths


def test_default_knowledge_dir_prefers_skill_then_legacy(monkeypatch, tmp_path):
    """Skill 数据目录优先；都不存在时回退 Skill 目录；legacy 有库时取 legacy。"""
    skill = tmp_path / "skill-rag"
    legacy = tmp_path / "legacy-rag"
    monkeypatch.setattr(knowledge_paths, "SKILL_KNOWLEDGE_DIR", skill)
    monkeypatch.setattr(knowledge_paths, "LEGACY_KNOWLEDGE_DIR", legacy)
    knowledge_paths.reset_default_knowledge_dir()

    # 两处都没有库文件：回退 Skill 数据目录（doctor 会提示先初始化）
    assert knowledge_paths.default_knowledge_dir() == skill

    # 只有项目根的兼容路径有库：返回 legacy
    legacy.mkdir()
    (legacy / "milvus_lite.db").mkdir()
    assert knowledge_paths.default_knowledge_dir() == legacy

    # 两处都有：Skill 数据目录优先（需先丢弃上一阶段的快照）
    skill.mkdir()
    (skill / "milvus_lite.db").mkdir()
    knowledge_paths.reset_default_knowledge_dir()
    assert knowledge_paths.default_knowledge_dir() == skill
    print("✓ 默认知识库目录解析（Skill 优先 / legacy 回退）")
    knowledge_paths.reset_default_knowledge_dir()


def test_default_dir_is_pinned_for_process(monkeypatch, tmp_path):
    """首次解析后固定在进程内：运行期新建库不会让面板与已缓存智能体分裂。"""
    skill = tmp_path / "skill-pin"
    legacy = tmp_path / "legacy-pin"
    legacy.mkdir()
    (legacy / "milvus_lite.db").mkdir()
    monkeypatch.setattr(knowledge_paths, "SKILL_KNOWLEDGE_DIR", skill)
    monkeypatch.setattr(knowledge_paths, "LEGACY_KNOWLEDGE_DIR", legacy)
    knowledge_paths.reset_default_knowledge_dir()
    try:
        assert knowledge_paths.default_knowledge_dir() == legacy
        # 服务运行期间新建 skill 库：同一进程仍使用启动时解析的库
        skill.mkdir()
        (skill / "milvus_lite.db").mkdir()
        assert knowledge_paths.default_knowledge_dir() == legacy
        # 显式重置后才切换（等价于重启进程）
        knowledge_paths.reset_default_knowledge_dir()
        assert knowledge_paths.default_knowledge_dir() == skill
        print("✓ 默认知识库目录进程内固定与显式重置")
    finally:
        knowledge_paths.reset_default_knowledge_dir()


def test_knowledge_db_path_explicit_directory(tmp_path):
    """显式目录（str / Path）直接拼接 milvus_lite.db，不触发默认解析。"""
    assert knowledge_paths.knowledge_db_path(str(tmp_path)) == (
        tmp_path / "milvus_lite.db"
    )
    assert knowledge_paths.knowledge_db_path(tmp_path) == (
        tmp_path / "milvus_lite.db"
    )
    print("✓ 显式目录的库路径拼接")




def test_wheel_install_prefers_user_data_dir(monkeypatch, tmp_path):
    """wheel 安装：知识库跟随用户数据目录（不写安装前缀的技能目录）。"""
    skill = tmp_path / "site-skills"
    legacy = tmp_path / "legacy"
    data_root = tmp_path / "userdata"
    monkeypatch.setattr(knowledge_paths, "SKILL_KNOWLEDGE_DIR", skill)
    monkeypatch.setattr(knowledge_paths, "LEGACY_KNOWLEDGE_DIR", legacy)
    monkeypatch.setattr(knowledge_paths, "is_source_checkout", lambda: False)
    monkeypatch.setattr(knowledge_paths, "default_data_root", lambda: data_root)
    knowledge_paths.reset_default_knowledge_dir()
    try:
        expected = data_root / "rag_knowledge"
        assert knowledge_paths.default_knowledge_dir() == expected

        # 用户数据目录已有库：仍取它（优先于已存在的 skill 库）
        skill.mkdir()
        (skill / "milvus_lite.db").mkdir()
        expected.mkdir(parents=True)
        (expected / "milvus_lite.db").mkdir()
        knowledge_paths.reset_default_knowledge_dir()
        assert knowledge_paths.default_knowledge_dir() == expected
    finally:
        knowledge_paths.reset_default_knowledge_dir()
    print("✓ wheel 安装知识库跟随用户数据目录")


def test_discard_pending_library_is_ignored(monkeypatch, tmp_path):
    """初始化清理失败留下的空库（待清理标记）不能当作已初始化的来源。"""
    skill = tmp_path / "skill-marked"
    legacy = tmp_path / "legacy-marked"
    legacy.mkdir()
    (legacy / "milvus_lite.db").mkdir()
    skill.mkdir()
    (skill / "milvus_lite.db").mkdir()
    (skill / ".discard-pending").write_text("x", encoding="utf-8")
    monkeypatch.setattr(knowledge_paths, "SKILL_KNOWLEDGE_DIR", skill)
    monkeypatch.setattr(knowledge_paths, "LEGACY_KNOWLEDGE_DIR", legacy)
    knowledge_paths.reset_default_knowledge_dir()
    try:
        assert knowledge_paths.default_knowledge_dir() == legacy
        print("✓ 待清理的空知识库被来源解析忽略")
    finally:
        knowledge_paths.reset_default_knowledge_dir()


def test_knowledge_path_encoding_hint_detects_windows_ansi_paths():
    """Windows 非 ASCII 路径给出规避提示；ASCII / UTF-8 ACP / 非 Windows 不提示。"""
    from utils.knowledge_paths import knowledge_path_encoding_hint

    hint = knowledge_path_encoding_hint(
        r"C:\Users\张三\aligo\rag_knowledge",
        windows=True,
        acp=936,
        source_checkout=False,
    )
    assert hint and "ALIGO_DATA_DIR" in hint, hint
    # wheel 安装下 ALIGO_SKILLS_DIR 不移动知识库：文案必须写成「不移动」，
    # 不能再把它列为规避方式（照着设置后重跑仍会失败）
    assert "ALIGO_SKILLS_DIR 不移动" in hint, hint
    assert knowledge_path_encoding_hint(
        r"C:\Users\alice\aligo", windows=True, acp=936
    ) is None
    # 已启用 UTF-8 代码页的系统按 ANSI 解释也是 UTF-8，可正常写索引
    assert knowledge_path_encoding_hint(
        r"C:\Users\张三\aligo", windows=True, acp=65001
    ) is None
    assert knowledge_path_encoding_hint(
        r"/home/张三/aligo", windows=False
    ) is None
    print("✓ 非 ASCII 知识库路径提示按平台 / 代码页判定")


def test_knowledge_path_encoding_hint_source_checkout_wording():
    """源码 checkout 下不能建议 ALIGO_DATA_DIR（它不会移动知识库目录）。"""
    from utils.knowledge_paths import knowledge_path_encoding_hint

    hint = knowledge_path_encoding_hint(
        r"D:\Code\张三\chailv",
        windows=True,
        acp=936,
        source_checkout=True,
    )
    assert hint is not None
    assert "纯英文路径" in hint
    assert "ALIGO_SKILLS_DIR" in hint
    assert "ALIGO_DATA_DIR 不会移动知识库" in hint
    assert knowledge_path_encoding_hint(
        r"D:\Code\张三\chailv", windows=True, acp=65001, source_checkout=True
    ) is None
    print("✓ 源码 checkout 的知识库路径提示给出可执行规避方式")


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_default_dir_is_pinned_for_process": "需要 tmp_path 夹具",
    "test_default_knowledge_dir_prefers_skill_then_legacy": "需要 tmp_path 夹具",
    "test_discard_pending_library_is_ignored": "需要 tmp_path 夹具",
    "test_knowledge_db_path_explicit_directory": "需要 tmp_path 夹具",
    "test_wheel_install_prefers_user_data_dir": "需要 tmp_path 夹具",
}

if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_knowledge_path_encoding_hint_detects_windows_ansi_paths()
    test_knowledge_path_encoding_hint_source_checkout_wording()
    print("monkeypatch 用例需 pytest 运行")
    if _DIRECT_RUN_SKIP:
        print(f"直跑未纳入 {len(_DIRECT_RUN_SKIP)} 个用例（需 pytest 专用夹具或真实服务）")
