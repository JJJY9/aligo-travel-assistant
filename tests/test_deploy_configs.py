"""
部署与运维配置回归（无需 API Key、不访问网络）

- docker-compose：Postgres 健康检查走 TCP（避开 initdb 临时 unix socket），
  Redis 开启 AOF 并挂卷（删除墓碑 / 会话纪元跨重启仍有保护）；
- 依赖：PyYAML 显式声明，tzdata 不再只限 Windows（Linux 容器同样需要）；
- README：手动安装版本与 requirements.txt 一致、compose 命令带 --wait、
  健康检查按 body 的 status 判断降级、wheel 初始化入口可执行。

运行：python tests/test_deploy_configs.py
"""
import os
import re
import sys
from pathlib import Path

import pytest
import yaml

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 没有 tomllib
    tomllib = None  # type: ignore[assignment]

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)


def _read(rel: str) -> str:
    return Path(project_root, rel).read_text(encoding="utf-8")


def _yaml(rel: str):
    return yaml.safe_load(_read(rel))


def _requirement_pins(text: str) -> set[tuple[str, str]]:
    pins: set[tuple[str, str]] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(
            r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?==([0-9][A-Za-z0-9_.\-]*)", line
        )
        if match:
            pins.add((match.group(1).lower(), match.group(2)))
    return pins


_SPECIFIER = (
    r"(?:(?:==|>=|<=|>|<|~=|!=)[0-9A-Za-z_.*\-]+"
    r"(?:,(?:==|>=|<=|>|<|~=|!=)[0-9A-Za-z_.*\-]+)*)"
)
_REQ_TOKEN_RE = re.compile(
    r"^([A-Za-z0-9_.\-]+)(?:\[[^\]]*\])?(" + _SPECIFIER + r")$"
)


def _spec_of(token: str) -> tuple[str, str] | None:
    match = _REQ_TOKEN_RE.match(token)
    if not match:
        return None
    return match.group(1).lower(), match.group(2).replace(" ", "")


def _requirements_specs(text: str) -> dict[str, str]:
    """requirements 文本 → 包名 -> 版本约束（忽略 marker / 注释 / 选项）。"""
    specs: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        token = line.split("#", 1)[0].split(";", 1)[0].strip()
        parsed = _spec_of(token)
        if parsed:
            specs[parsed[0]] = parsed[1]
    return specs


def _pip_install_specs(text: str) -> dict[str, str]:
    """README 手动安装块 → 包名 -> 版本约束（忽略 marker / 注释）。"""
    specs: dict[str, str] = {}
    for line in text.splitlines():
        if "pip install" not in line:
            continue
        body = line.split("pip install", 1)[1].split("#", 1)[0]
        for token in body.split():
            parsed = _spec_of(token.strip("\"'"))
            if parsed:
                specs[parsed[0]] = parsed[1]
    return specs


def test_compose_postgres_healthcheck_uses_tcp():
    compose = _yaml("docker-compose.yml")
    command = compose["services"]["postgres"]["healthcheck"]["test"]
    joined = " ".join(str(part) for part in command)
    # 不带 -h 的 pg_isready 走镜像默认 unix socket：initdb 的临时 server
    # （listen_addresses=''）也会让它返回 0，--wait 在真实 5432 就绪前返回
    assert "-h 127.0.0.1" in joined, joined
    assert "-U aligo" in joined and "-d aligo" in joined, joined
    print("✓ compose Postgres 健康检查走 TCP + 账号 / 库")


def test_compose_redis_keeps_tombstones_across_restarts():
    compose = _yaml("docker-compose.yml")
    redis = compose["services"]["redis"]
    command = [str(part) for part in redis["command"]]
    assert "--appendonly" in command, command
    assert command[command.index("--appendonly") + 1] == "yes", command
    volumes = [str(item) for item in redis.get("volumes") or []]
    assert "aligo_redisdata:/data" in volumes, volumes
    assert "aligo_redisdata" in (compose.get("volumes") or {}), compose.get("volumes")
    print("✓ compose Redis 开启 AOF 并挂卷")


def test_pyproject_declares_runtime_dependencies():
    if tomllib is None:
        pytest.skip("Python 3.10 无 tomllib；依赖清单在 Python 3.12 CI 校验")
    data = tomllib.loads(_read("pyproject.toml"))
    deps = data["project"]["dependencies"]
    names = {re.split(r"[<>=!;\[]", dep, maxsplit=1)[0].strip().lower() for dep in deps}
    assert "pyyaml" in names, "utils/skill_loader.py 顶层 import yaml，必须显式声明"
    tzdata = [dep for dep in deps if dep.lower().startswith("tzdata")]
    assert tzdata, "tzdata 必须声明"
    assert "sys_platform" not in tzdata[0], (
        "tzdata 只限 win32 会让 Linux 容器（无系统时区库）丢时区"
    )
    print("✓ pyproject 显式声明 PyYAML，tzdata 覆盖所有平台")


def test_readme_manual_pins_match_requirements():
    readme = _read("README.md")
    block = re.search(r"或者手动安装核心依赖(.*?)```", readme, re.S)
    assert block is not None, "README 缺少手动安装核心依赖代码块"
    pins = re.findall(
        r"([A-Za-z0-9_.\-]+)==([0-9][A-Za-z0-9_.\-]*)", block.group(1)
    )
    assert pins, block.group(1)
    known = _requirement_pins(_read("requirements.txt"))
    missing = [
        (name, version)
        for name, version in pins
        if (name.lower(), version) not in known
    ]
    assert not missing, f"README 手动安装版本与 requirements.txt 不一致：{missing}"

    # 非 == 约束（>= / < / 组合）同样必须一致：README 曾长期写 setuptools<82
    # 而 requirements.txt 已放宽到 <85，只比对 == 的旧断言抓不到
    readme_specs = _pip_install_specs(block.group(1))
    file_specs = _requirements_specs(_read("requirements.txt"))
    mismatched = [
        (name, spec, file_specs[name])
        for name, spec in readme_specs.items()
        if name in file_specs and file_specs[name] != spec
    ]
    assert not mismatched, (
        f"README 手动安装约束与 requirements.txt 不一致（包名, README, requirements）：{mismatched}"
    )
    print("✓ README 手动安装版本与 requirements.txt 一致（含非 == 约束）")


def test_readme_ops_instructions_are_current():
    readme = _read("README.md")
    assert "docker compose up -d --wait" in readme, "compose 用法必须等健康检查"
    assert not re.search(r"docker compose up -d(?! --wait)", readme), (
        "存在不带 --wait 的 compose 启动命令"
    )
    assert "HTTP 状态恒为 200" in readme, "降级探测必须提示读取 body 的 status"
    assert "aligo kb-init --documents" in readme, "wheel 用户需要可执行的初始化入口"
    # Windows 没有 export：Redis / PostgreSQL 与集成测试的变量必须同时给出
    # PowerShell 写法（按变量名断言，不能只查 $env:）
    for name in (
        "REDIS_URL",
        "DATABASE_URL",
        "TEST_REDIS_URL",
        "TEST_POSTGRES_DSN",
    ):
        assert f"$env:{name}" in readme, f"README 缺少 {name} 的 PowerShell 写法"
    print("✓ README 部署 / 健康检查 / 初始化口径一致")


def test_readme_wheel_filename_not_stale():
    readme = _read("README.md")
    from utils.version import APP_VERSION

    versions = re.findall(
        r"aligo_travel_assistant-(\d+\.\d+\.\d+(?:\.dev\d+)?)-py3-none-any\.whl", readme
    )
    for version in versions:
        assert version == APP_VERSION, (
            f"README 硬编码的 wheel 版本 {version} 与 APP_VERSION {APP_VERSION} 不一致"
        )
    print("✓ README 不含过期 wheel 文件名")


def test_ci_postgres_healthcheck_uses_tcp():
    ci = _yaml(".github/workflows/ci.yml")
    options = str(ci["jobs"]["quality"]["services"]["postgres"]["options"])
    # 与 docker-compose 同口径：不带 -h 的 pg_isready 走 initdb 临时 socket，
    # 服务真实监听 5432 前就会返回 0；不带 -d 也不校验目标库存在
    assert "-h 127.0.0.1" in options, options
    assert "-U aligo" in options and "-d aligo" in options, options
    print("✓ CI Postgres 健康检查走 TCP + 账号 / 库（与 compose 一致）")


def test_ci_wheel_check_runs_outside_checkout():
    text = _read(".github/workflows/ci.yml")
    # `python -c` 会把当前目录放进 sys.path[0]：在仓库根执行只会导入
    # checkout 里的源码，wheel 缺 cli.py / static / 技能时仍然全绿
    assert 'cd "$(mktemp -d)"' in text, "打包检查必须在仓库外目录导入安装产物"
    assert "aligo --help" in text, "cli 入口需要在 CI 中执行一次"
    print("✓ CI 打包检查在仓库外验证安装产物")


def test_release_artifact_check_matches_sdist_name():
    text = _read(".github/workflows/release.yml")
    # sdist 名是 <name>-<version>.tar.gz（版本后直接 .tar.gz），与 wheel 的
    # <name>-<version>-py3-none-any.whl 不能共用带尾随连字符的前缀
    assert 'wheel_prefix = f"aligo_travel_assistant-{tag}-"' in text, text
    assert 'sdist_name = f"aligo_travel_assistant-{tag}.tar.gz"' in text, text
    print("✓ Release 产物校验区分 wheel / sdist 文件名")


def test_readme_manual_block_covers_storage_backends():
    readme = _read("README.md")
    block = re.search(r"或者手动安装核心依赖(.*?)```", readme, re.S)
    assert block is not None, "README 缺少手动安装核心依赖代码块"
    assert "redis==8.1.0" in block.group(1), (
        "手动安装清单缺 redis：启用 REDIS_URL 后会静默回退进程内实现"
    )
    assert "psycopg[binary]==3.3.9" in block.group(1), (
        "手动安装清单缺 psycopg：启用 DATABASE_URL 后会静默回退 JSON"
    )
    print("✓ README 手动安装清单覆盖生产存储后端")


def test_tzdata_lower_bound_covers_requirements_pin():
    """wheel 元数据的 tzdata 下限不得低于 requirements.txt 的钉版。"""
    if tomllib is None:
        pytest.skip("Python 3.10 无 tomllib；依赖清单在 Python 3.12 CI 校验")
    data = tomllib.loads(_read("pyproject.toml"))
    tz = [
        dep
        for dep in data["project"]["dependencies"]
        if dep.lower().startswith("tzdata")
    ]
    assert tz, "tzdata 必须声明"
    match = re.search(r">=\s*([0-9][0-9A-Za-z_.\-]*)", tz[0])
    assert match, tz[0]
    pinned = dict(_requirement_pins(_read("requirements.txt")))["tzdata"]

    def _ver(value: str) -> tuple[int, ...]:
        return tuple(int(part) for part in re.findall(r"\d+", value))

    assert _ver(match.group(1)) >= _ver(pinned), (
        f"pyproject tzdata 下限 {match.group(1)} 低于 requirements 钉版 {pinned}："
        "wheel 安装可能沿用旧时区库"
    )
    print("✓ pyproject tzdata 下限覆盖 requirements 钉版")


def test_pre_commit_ruff_matches_ci_requirements():
    """pre-commit 的 ruff rev 必须与 requirements-ci.txt 的 ruff 钉版同步。"""
    cfg = _yaml(".pre-commit-config.yaml")
    revs = [
        str(repo.get("rev", ""))
        for repo in (cfg.get("repos") or [])
        if "ruff-pre-commit" in str(repo.get("repo", ""))
    ]
    assert revs, ".pre-commit-config.yaml 缺少 ruff-pre-commit"
    pins = dict(_requirement_pins(_read("requirements-ci.txt")))
    assert pins.get("ruff"), "requirements-ci.txt 缺少 ruff 钉版"
    assert revs[0].lstrip("v") == pins["ruff"], (
        f"pre-commit ruff rev {revs[0]} 与 CI ruff {pins['ruff']} 漂移"
    )
    print("✓ pre-commit ruff rev 与 CI requirements 一致")


def test_release_pins_build_frontend_like_ci():
    """Release 构建前端固定为 CI 验证过的 build 版本，并显式指定产物集。"""
    text = _read(".github/workflows/release.yml")
    pins = dict(_requirement_pins(_read("requirements-ci.txt")))
    assert pins.get("build"), "requirements-ci.txt 缺少 build 钉版"
    assert f"pip install build=={pins['build']}" in text, (
        "release.yml 未固定 build 版本（与 requirements-ci.txt 同步）"
    )
    assert not re.search(r"(?m)^\s*pip install build\s*$", text), (
        "release.yml 存在无约束的 pip install build"
    )
    assert "python -m build --sdist --wheel" in text, (
        "release 应显式指定 --sdist --wheel，避免前端默认产物集变化"
    )
    print("✓ Release 构建前端与 CI 固定版本一致")


def test_static_check_target_matches_requires_python():
    """ruff / mypy / CI 矩阵必须与 requires-python 下限口径一致。"""
    if tomllib is None:
        pytest.skip("Python 3.10 无 tomllib；目标版本在 Python 3.12 CI 校验")
    data = tomllib.loads(_read("pyproject.toml"))
    floor_match = re.search(r">=\s*(\d+\.\d+)", data["project"]["requires-python"])
    assert floor_match, data["project"]["requires-python"]
    floor = floor_match.group(1)
    assert data["tool"]["mypy"]["python_version"] == floor, (
        f"mypy python_version 与 requires-python 下限 {floor} 不一致"
    )
    assert data["tool"]["ruff"]["target-version"] == "py" + floor.replace(".", ""), (
        f"ruff target-version 与 requires-python 下限 {floor} 不一致"
    )
    ci = _yaml(".github/workflows/ci.yml")
    matrix = ci["jobs"]["quality"]["strategy"]["matrix"]["python-version"]
    assert floor in [str(version) for version in matrix], (
        f"CI 矩阵未覆盖 requires-python 下限 {floor}"
    )
    print("✓ ruff / mypy / CI 矩阵与 requires-python 下限一致")


def test_env_example_lists_supported_tuning_vars():
    """README 指向的 .env.example 必须列出 RAG / 天气的可调项（防模板再漂移）。"""
    text = _read(".env.example")
    for name in (
        "RAG_BM25_LOCK_WAIT_SEC",
        "WEATHER_UPSTREAM_MAX_IN_FLIGHT",
        "WEATHER_UPSTREAM_MAX_PER_MINUTE",
    ):
        assert name in text, f".env.example 缺少 {name}"
    # 与代码默认值对照：模板注释里的示例值不得与之漂移
    assert "RAG_BM25_LOCK_WAIT_SEC=2.0" in text
    assert "WEATHER_UPSTREAM_MAX_IN_FLIGHT=5" in text
    assert "WEATHER_UPSTREAM_MAX_PER_MINUTE=120" in text
    print("✓ .env.example 覆盖 RAG / 天气调优项")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    for _name, _func in sorted(globals().items()):
        if _name.startswith("test_") and callable(_func):
            _func()
    print("\n全部通过")
