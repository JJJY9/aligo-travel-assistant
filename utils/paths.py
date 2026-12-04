"""运行期数据目录（源码 checkout 与 wheel 安装的行为差异）。

源码运行时 ``data/`` 就在仓库根；wheel 安装后包目录是 site-packages，
把用户记忆 / 知识库写进安装前缀会在重建 venv / pipx reinstall 时整体
丢失，root 属主安装还会让普通用户拿到只读目录（长期记忆 503）。这里
按运行形态选择可写的用户数据目录，并允许 ``ALIGO_DATA_DIR`` 覆盖。
"""
import os
from pathlib import Path


def clean_env_path(name: str) -> str:
    """读取路径类环境变量并清洗文件注入残留（BOM / 成对引号 / 空白）。

    K8s ConfigMap ``--from-file`` 会带 BOM 与尾随换行，docker ``--env-file``
    / Windows ``set VAR="D:\\data"`` 会把引号连值一起注入：Windows 路径
    含引号 / BOM 时 ``Path`` 操作直接 WinError 123，且没有任何提示。
    与 config.py 的字符串型环境变量同一清洗口径。
    """
    value = os.environ.get(name, "").replace("\ufeff", "").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def clean_env_abs_path(name: str) -> Path | None:
    """读取路径类环境变量并归一为绝对路径（未设置 / 清洗后为空返回 None）。

    相对值按进程 CWD 归一：同一个 ``ALIGO_DATA_DIR=data`` 在不同消费方
    有的锚 package_root（LongTermMemory）、有的锚 CWD（检查点 / 知识库 /
    导出预检），不归一会让同一配置的记忆与检查点落到不同目录（wheel 下
    记忆甚至写回 site-packages，重建安装即丢失）。
    """
    raw = clean_env_path(name)
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    return path


def package_root() -> Path:
    """仓库根（源码运行）或 site-packages（wheel 安装）。"""
    return Path(__file__).resolve().parent.parent


def is_source_checkout(root: Path | None = None) -> bool:
    """包目录是否位于源码仓库。

    ``pyproject.toml`` 不随 wheel 安装，是唯一可靠标记；不能用 ``webapp/``
    辅助判定——wheel 与 ``build/lib`` 都带 webapp 目录，而裁剪掉 webapp 的
    CLI-only 源码部署会把 ``<仓库>/data`` 静默切到用户数据目录（既有账号
    与知识库在面板里「消失」）。非标准部署（例如源码 COPY 进镜像后再
    pip 安装）请用 ``ALIGO_DATA_DIR`` 钉住数据根。
    """
    base = root if root is not None else package_root()
    return (base / "pyproject.toml").is_file()


def default_data_root() -> Path:
    """长期数据根目录。

    - ``ALIGO_DATA_DIR`` 优先（任意部署形态都可用）；
    - 源码 checkout：``<仓库根>/data``（与既有行为一致）；
    - wheel 安装：site-packages 不可作为数据目录，改用用户数据目录
      （Windows: ``%LOCALAPPDATA%\\aligo\\data``；其它:
      ``$XDG_DATA_HOME/aligo/data`` 或 ``~/.local/share/aligo/data``）。
    """
    override = clean_env_abs_path("ALIGO_DATA_DIR")
    if override is not None:
        return override
    root = package_root()
    if is_source_checkout(root):
        return root / "data"
    if os.name == "nt":
        base = clean_env_path("LOCALAPPDATA")
        base_path = Path(base) if base else Path.home() / "AppData" / "Local"
        if not base_path.is_absolute():
            # 带引号 / BOM / 相对值按默认位置处理：原样拼接会在 mkdir
            # 时抛 WinError 123，所有存储操作统一 503 且没有指向根因的线索
            base_path = Path.home() / "AppData" / "Local"
        return base_path / "aligo" / "data"
    xdg = clean_env_path("XDG_DATA_HOME")
    base_path = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    if not base_path.is_absolute():
        # XDG Base Directory 规范：非绝对路径的 XDG_DATA_HOME 应被忽略
        base_path = Path.home() / ".local" / "share"
    return base_path / "aligo" / "data"


def ensure_private_dir(
    path: str | os.PathLike[str], *, tighten_existing: bool = False
) -> Path:
    """创建应用自有的敏感目录，POSIX 下叶子目录以 0700 落盘。

    - 新建目录以 ``mode=0o700`` 创建（umask 只会进一步收紧，不会放宽）；
      中间父目录由 ``parents=True`` 按默认 mode 创建，但不影响叶子目录
      对其他本地用户不可遍历；
    - 已存在目录默认保持原状：可能是用户有意共享的部署，不能静默改掉；
    - ``tighten_existing=True`` 仅用于应用自有的知识库目录，对已存在目录
      best-effort 收紧到 0700（失败静默，如只读挂载 / 非属主）；
    - Windows 的访问控制由 ACL 继承决定、POSIX mode 位不生效，这里与普通
      ``mkdir`` 等价（Windows 隔离请使用按用户目录，见 SECURITY.md）。
    """
    target = Path(path)
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.name == "posix" and tighten_existing:
        try:
            if not target.is_symlink():
                os.chmod(target, 0o700)
        except OSError:
            pass
    return target
