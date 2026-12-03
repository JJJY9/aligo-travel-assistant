"""技能目录解析（源码运行 / 安装 wheel / 自定义目录）。

优先级：
1. ``ALIGO_SKILLS_DIR`` 环境变量（自定义技能目录）；
2. 仓库或 site-packages 旁的 ``.claude/skills``（源码运行）；
3. ``sys.prefix/.claude/skills``（wheel 的 data-files 安装位置，虚拟环境根目录）；
4. ``site.getuserbase()/.claude/skills``（``pip install --user`` 的 data-files 位置）；
5. 已安装 distribution 的 RECORD 中的 data-files 位置（``pip --prefix`` 等
   自定义前缀安装，前三项只描述解释器、覆盖不到）。

wheel 中的技能文件通过 ``[tool.setuptools.data-files]`` 安装到 ``sys.prefix``
（普通安装）或用户目录（``--user`` 安装），因此安装后也能像源码运行一样动态加载技能。
"""
import sys
from pathlib import Path

from utils.paths import clean_env_abs_path

ENV_SKILLS_DIR = "ALIGO_SKILLS_DIR"


def _is_dir(path: Path) -> bool:
    """``Path.is_dir`` 的容错版本：权限不足等 OSError 按「不存在」处理。"""
    try:
        return path.is_dir()
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    """``Path.is_file`` 的容错版本：权限不足等 OSError 按「不存在」处理。"""
    try:
        return path.is_file()
    except OSError:
        return False


def _data_scheme_skills() -> Path | None:
    """pip 的 data-files 安装位置（按 sysconfig 的 data scheme）。

    pip 把 ``[tool.setuptools.data-files]`` 安装到 sysconfig 的 data 路径：
    Debian/Ubuntu 系统级 Python 的 data 是 ``/usr/local`` 而 ``sys.prefix``
    是 ``/usr``，Red Hat 系同理——只用 ``sys.prefix`` 会在安装后解析不到技能。
    """
    try:
        import sysconfig

        data = sysconfig.get_paths().get("data")
    except Exception:  # noqa: BLE001 - 可选路径，环境不支持时忽略
        return None
    if not data:
        return None
    return Path(data) / ".claude" / "skills"


def _user_base_skills() -> Path | None:
    """返回 ``pip install --user`` 对应的技能目录；取不到用户目录时返回 None。"""
    try:
        import site

        base = site.getuserbase()
    except Exception:  # noqa: BLE001 - 可选路径，环境不支持时忽略
        return None
    if not base:
        return None
    return Path(base) / ".claude" / "skills"


def _distribution_data_skills() -> Path | None:
    """通过已安装 distribution 的 RECORD 定位 data-files 技能目录。

    wheel 的 ``[tool.setuptools.data-files]`` 在 RECORD 中记为相对
    site-packages 的路径（venv 下形如 ``../../.claude/skills/...``），
    据此可还原 ``pip install --prefix`` / ``--root`` 等自定义前缀的
    安装位置；sys.prefix / sysconfig / userbase 只描述解释器，覆盖不到。
    """
    try:
        from importlib.metadata import distribution

        dist = distribution("aligo-travel-assistant")
        files = dist.files or []
    except Exception:  # noqa: BLE001 - 未安装 / 元数据缺失时忽略
        return None
    for entry in files:
        parts = entry.parts
        for index in range(len(parts) - 1):
            if parts[index] == ".claude" and parts[index + 1] == "skills":
                try:
                    root = Path(
                        str(dist.locate_file(Path(*parts[: index + 2])))
                    ).resolve()
                except Exception:  # noqa: BLE001 - 损坏路径按不存在处理
                    return None
                return root if _is_dir(root) else None
    return None


def skill_roots() -> list[Path]:
    """按优先级返回候选技能目录列表（去重，保持顺序）。"""
    candidates: list[Path] = []
    override = clean_env_abs_path(ENV_SKILLS_DIR)
    if override is not None:
        candidates.append(override)
    candidates.append(Path(__file__).resolve().parent.parent / ".claude" / "skills")
    candidates.append(Path(sys.prefix) / ".claude" / "skills")
    data_scheme = _data_scheme_skills()
    if data_scheme is not None:
        candidates.append(data_scheme)
    user_base = _user_base_skills()
    if user_base is not None:
        candidates.append(user_base)
    distribution_data = _distribution_data_skills()
    if distribution_data is not None:
        candidates.append(distribution_data)

    roots: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        roots.append(candidate)
    return roots


def resolve_skills_root() -> Path:
    """返回实际存在的技能目录；都不存在时返回最高优先级路径。"""
    roots = skill_roots()
    for root in roots:
        if _is_dir(root):
            return root
    return roots[0]


def knowledge_init_command() -> str:
    """知识库初始化命令提示（源码 checkout 与 wheel 安装给出各自可执行的形式）。

    源码运行沿用仓库相对脚本路径；wheel 安装后技能脚本位于安装前缀、
    内置文档目录不随包分发，改用 ``aligo kb-init --documents <目录>``。
    """
    try:
        from utils.paths import is_source_checkout

        if is_source_checkout():
            return "python .claude/skills/ask-question/script/init_knowledge_base.py"
    except Exception:  # noqa: BLE001 - 旧版本无 utils.paths
        pass
    return "aligo kb-init --documents <文档目录>"


def cli_command_prefix() -> str:
    """当前安装形态下调用 CLI 的命令前缀。

    源码 checkout 用 ``python cli.py``；wheel 安装后源码入口不存在，
    用法提示与排障指引必须指向 ``aligo`` 入口（README 以 ``aligo`` 为
    安装后的入口）。解析失败时按 wheel 形态回退。
    """
    try:
        from utils.paths import is_source_checkout

        if is_source_checkout():
            return "python cli.py"
    except Exception:  # noqa: BLE001 - 旧版本无 utils.paths
        pass
    return "aligo"


def _wheel_reinstall_target() -> str | None:
    """从 PEP 610 ``direct_url.json`` 还原本地 wheel 的安装来源。

    发行包未发布到 PyPI，``pip install --force-reinstall
    aligo-travel-assistant`` 在索引上永远找不到包：能用时必须还原用户
    当初安装的那个 wheel（Releases 下载的本地文件或归档 URL），否则给出
    可操作的通用提示。源码 / 可编辑安装由 ``is_source_checkout`` 先行
    拦截，不会走到这里。
    """
    try:
        import importlib.metadata as metadata
        import json
        from urllib.parse import unquote, urlparse
        from urllib.request import url2pathname

        dist = metadata.distribution("aligo-travel-assistant")
        raw = dist.read_text("direct_url.json")
        if not raw:
            return None
        info = json.loads(raw)
        url = info.get("url") if isinstance(info, dict) else None
        if not isinstance(url, str) or not url:
            return None
        parsed = urlparse(url)
        if parsed.scheme == "file":
            path = url2pathname(unquote(parsed.path))
            return path or None
        if parsed.scheme in ("http", "https"):
            return url
    except Exception:  # noqa: BLE001 - 元数据缺失 / 损坏按未知处理
        return None
    return None


def dependency_install_command(force: bool = False) -> str:
    """当前安装形态下（重新）安装依赖的命令提示。

    源码 checkout 指向仓库的 requirements.txt；wheel 安装没有随包分发
    requirements.txt，按 ``direct_url.json`` 还原安装来源重装同一个 wheel
    （``--force-reinstall`` 才能真正修复已安装但损坏的依赖）。来源不可知
    时提示从 Releases 下载——发行包不在 PyPI，指向 PyPI 的提示恒失败。
    解析失败时按 wheel 形态回退。
    """
    try:
        from utils.paths import is_source_checkout

        if is_source_checkout():
            if force:
                return "pip install --force-reinstall -r requirements.txt"
            return "pip install -r requirements.txt"
    except Exception:  # noqa: BLE001 - 旧版本无 utils.paths
        pass
    target = _wheel_reinstall_target()
    if target:
        return f'pip install --force-reinstall "{target}"'
    return (
        "pip install --force-reinstall <wheel 路径>"
        "（发行包未发布到 PyPI，请从 Releases 下载）"
    )


def skill_scripts(root: Path | None = None) -> dict[str, Path]:
    """返回技能名 → ``script/agent.py`` 路径（目录不存在或没有技能时为空）。"""
    base = root if root is not None else resolve_skills_root()
    scripts: dict[str, Path] = {}
    if not _is_dir(base):
        return scripts
    try:
        entries = list(base.iterdir())
    except OSError:  # 权限不足等文件系统问题：按「没有技能」处理，避免健康检查 500
        return scripts
    for skill_dir in entries:
        if not _is_dir(skill_dir):
            continue
        script = skill_dir / "script" / "agent.py"
        if _is_file(script):
            scripts[skill_dir.name] = script
    return scripts
