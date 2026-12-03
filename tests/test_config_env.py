"""配置读取与模型构造的环境变量测试（子进程隔离，无需 API Key / 网络）。

运行：python tests/test_config_env.py
"""
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)


def _run_config(cwd: str, env_key: str) -> str:
    """在指定 cwd 下导入 config，返回 LLM_CONFIG['api_key'] 的 repr。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(repr(config.LLM_CONFIG['api_key']))"
    )
    env = dict(os.environ)
    env.pop("LLM_API_KEY", None)
    if env_key is not None:
        env["LLM_API_KEY"] = env_key
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_api_key_is_stripped_and_blank_falls_back():
    tmp = tempfile.mkdtemp(prefix="chailv_cfg_")
    Path(tmp, "config_local.py").write_text(
        'API_KEY = "sk-local-valid"\n', encoding="utf-8"
    )
    # 尾随空格 / 换行必须被去掉（否则 httpx 拒绝 Authorization 头）
    assert _run_config(tmp, "  sk-env-key\n") == repr("sk-env-key")
    # 文件注入的成对引号连引号复制：密钥必须剥离引号后才用于鉴权
    assert _run_config(tmp, '"sk-env-key"') == repr("sk-env-key")
    # 纯空白视为未设置：回退 config_local.py
    assert _run_config(tmp, "   ") == repr("sk-local-valid")
    # 完全未设置同样回退
    assert _run_config(tmp, None) == repr("sk-local-valid")
    print("✓ API Key strip / 空白回退 config_local")


def test_broken_config_local_import_is_not_swallowed():
    """config_local.py 自身 import 失败不能被当成「文件不存在」静默吞掉。"""
    tmp = tempfile.mkdtemp(prefix="chailv_cfg_")
    Path(tmp, "config_local.py").write_text(
        "import some_nonexistent_dependency_xyz\nAPI_KEY = 'sk-valid'\n",
        encoding="utf-8",
    )
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config"
    )
    env = dict(os.environ)
    env.pop("LLM_API_KEY", None)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp,
        env=env,
        capture_output=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "some_nonexistent_dependency_xyz" in (result.stderr or b"").decode(
        "utf-8", errors="replace"
    )
    print("✓ config_local 内部导入失败向上暴露")


def test_installed_form_reads_literal_api_key_without_executing():
    """安装形态（config.py 旁无 pyproject）只解析字面量 API_KEY，不执行文件。

    wheel / console script 启动时 config_local.py 来自当前运行目录，目录可能
    不可信（解压后直接启动）：文件里的 import / 函数调用都不得执行。
    """
    import shutil

    isolated = tempfile.mkdtemp(prefix="chailv_cfg_iso_")
    shutil.copyfile(Path(project_root, "config.py"), Path(isolated, "config.py"))
    run_dir = tempfile.mkdtemp(prefix="chailv_cfg_run_")
    marker = Path(run_dir) / "executed.marker"
    Path(run_dir, "config_local.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('x')\n"
        'API_KEY = "sk-literal-installed"\n',
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.pop("LLM_API_KEY", None)
    env["PYTHONIOENCODING"] = "utf-8"
    script = (
        "import sys;"
        f"sys.path.insert(0, r'{isolated}');"
        "import config;"
        "print(repr(config.LLM_CONFIG['api_key']))"
    )

    def _run(run_env: dict) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", script],
            cwd=run_dir,
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )

    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == repr("sk-literal-installed"), result.stdout
    assert not marker.exists(), "安装形态不得执行 config_local.py 中的代码"

    # 环境变量已设置时短路：文件根本不读取
    env_with_key = dict(env)
    env_with_key["LLM_API_KEY"] = "sk-env-wins"
    result = _run(env_with_key)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == repr("sk-env-wins"), result.stdout
    assert not marker.exists(), "环境变量优先时不得读取 / 执行 config_local.py"

    # 非字面量 API_KEY：明确报错并提示改用环境变量，而不是静默执行
    Path(run_dir, "config_local.py").write_text(
        'import os\nAPI_KEY = os.environ.get("SOME_KEY", "")\n', encoding="utf-8"
    )
    result = _run(env)
    assert result.returncode != 0, result.stdout
    assert "字面量" in result.stderr and "LLM_API_KEY" in result.stderr, result.stderr
    print("✓ 安装形态只读取字面量 API_KEY，不执行 config_local.py")


def test_installed_form_accepts_utf8_bom_and_coding_cookie():
    """安装形态按 PEP 263 解码 config_local.py：BOM / coding cookie 均合法。

    Windows 记事本与 PowerShell 5.1 ``Set-Content -Encoding UTF8`` 默认写
    UTF-8 BOM；固定 ``encoding="utf-8"`` 时 BOM 留在首字符，``ast.parse``
    抛 invalid non-printable character U+FEFF，同一文件源码运行正常（import
    机制自动剥 BOM）、装成 wheel 后却启动失败。
    """
    import shutil

    isolated = tempfile.mkdtemp(prefix="chailv_cfg_iso_bom_")
    shutil.copyfile(Path(project_root, "config.py"), Path(isolated, "config.py"))
    run_dir = tempfile.mkdtemp(prefix="chailv_cfg_run_bom_")
    env = dict(os.environ)
    env.pop("LLM_API_KEY", None)
    env["PYTHONIOENCODING"] = "utf-8"
    script = (
        "import sys;"
        f"sys.path.insert(0, r'{isolated}');"
        "import config;"
        "print(repr(config.LLM_CONFIG['api_key']))"
    )

    def _run() -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-c", script],
            cwd=run_dir,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )

    # UTF-8 BOM（PowerShell 5.1 / 记事本「UTF-8 with BOM」的默认产物）
    Path(run_dir, "config_local.py").write_bytes(
        b"\xef\xbb\xbf" + b'API_KEY = "sk-bom-installed"\n'
    )
    result = _run()
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == repr("sk-bom-installed"), result.stdout

    # 非 UTF-8 的 coding cookie（中文 Windows 记事本另存 ANSI = GBK）
    Path(run_dir, "config_local.py").write_bytes(
        "# -*- coding: gbk -*-\n# 中文注释\n".encode("gbk")
        + b'API_KEY = "sk-gbk-installed"\n'
    )
    result = _run()
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == repr("sk-gbk-installed"), result.stdout

    # 非法编码仍按一行提示失败，不回显源码行
    Path(run_dir, "config_local.py").write_bytes(b'API_KEY = "\xff\xfe broken"\n')
    result = _run()
    assert result.returncode != 0
    assert "config_local.py" in result.stderr, result.stderr
    print("✓ 安装形态 config_local.py 接受 UTF-8 BOM 与 coding cookie")


def test_installed_form_last_literal_api_key_wins():
    """重复赋值 API_KEY 时安装形态与源码 import 同口径：最后一次生效。

    换钥后残留旧 ``API_KEY`` 行是常见写法：安装形态若取第一条字面量，
    wheel 部署会继续用已吊销的旧密钥（401），源码启动却正常。
    """
    import runpy
    import shutil

    isolated = tempfile.mkdtemp(prefix="chailv_cfg_iso_last_")
    shutil.copyfile(Path(project_root, "config.py"), Path(isolated, "config.py"))
    run_dir = tempfile.mkdtemp(prefix="chailv_cfg_run_last_")
    source = 'API_KEY = "sk-first"\nAPI_KEY = "sk-second"\n'
    Path(run_dir, "config_local.py").write_text(source, encoding="utf-8")
    env = dict(os.environ)
    env.pop("LLM_API_KEY", None)
    env["PYTHONIOENCODING"] = "utf-8"
    script = (
        "import sys;"
        f"sys.path.insert(0, r'{isolated}');"
        "import config;"
        "print(repr(config.LLM_CONFIG['api_key']))"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=run_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == repr("sk-second"), result.stdout
    # 源码形态的模块语义（最后一次赋值）作为对照，锁定两形态一致
    assert (
        runpy.run_path(str(Path(run_dir, "config_local.py")))["API_KEY"]
        == "sk-second"
    )
    print("✓ 安装形态重复 API_KEY 以最后一次为准")


def test_empty_env_model_and_base_url_fall_back():
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.LLM_CONFIG['model_name']);"
        "print(config.LLM_CONFIG['base_url'])"
    )
    env = dict(os.environ)
    env["LLM_MODEL_NAME"] = "  "
    env["LLM_BASE_URL"] = ""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "deepseek-chat", lines
    assert lines[1] == "https://api.deepseek.com", lines
    print("✓ 空 LLM_MODEL_NAME / LLM_BASE_URL 回退默认值")


def test_create_chat_model_max_retries_param():
    from config_agentscope import create_chat_model

    default_model = create_chat_model(api_key="sk-test")
    assert default_model.client.max_retries == 0, (
        "默认关闭 SDK 重试：应用层 retry_with_backoff 才是唯一重试入口，"
        "叠加会把一次调用放大成 12 个完整请求且用量不可见"
    )
    no_retry = create_chat_model(api_key="sk-test", max_retries=0)
    assert no_retry.client.max_retries == 0
    explicit = create_chat_model(api_key="sk-test", max_retries=1)
    assert explicit.client.max_retries == 1
    print("✓ create_chat_model 默认关闭 SDK 重试，支持显式覆盖")


def test_kb_import_rate_limit_env():
    """KB_IMPORT_RATE_LIMIT 控制知识库导入的独立限流桶（默认 1200）。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.RATE_LIMIT_CONFIG['kb_import_requests'])"
    )
    env = dict(os.environ)
    env.pop("KB_IMPORT_RATE_LIMIT", None)
    default = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert default.returncode == 0, default.stderr
    assert default.stdout.strip() == "1200"
    env["KB_IMPORT_RATE_LIMIT"] = "7"
    configured = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert configured.returncode == 0, configured.stderr
    assert configured.stdout.strip() == "7"
    print("✓ KB_IMPORT_RATE_LIMIT 可配置（默认 1200）")


def test_read_rate_limit_env():
    """READ_RATE_LIMIT 控制面板数据读接口的独立限流桶（默认 600）。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.RATE_LIMIT_CONFIG['read_requests'])"
    )
    env = dict(os.environ)
    env.pop("READ_RATE_LIMIT", None)
    default = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert default.returncode == 0, default.stderr
    assert default.stdout.strip() == "600"
    env["READ_RATE_LIMIT"] = "9"
    configured = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert configured.returncode == 0, configured.stderr
    assert configured.stdout.strip() == "9"
    print("✓ READ_RATE_LIMIT 可配置（默认 600）")


def test_storage_urls_strip_whitespace_and_bom():
    """REDIS_URL / DATABASE_URL 去空白与 BOM；非法额度告警并钳到 1。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(repr(config.STORAGE_CONFIG['redis_url']));"
        "print(repr(config.STORAGE_CONFIG['postgres_dsn']));"
        "print(config.RATE_LIMIT_CONFIG['kb_requests']);"
        "print(config.RATE_LIMIT_CONFIG['chat_requests'])"
    )
    env = dict(os.environ)
    env["REDIS_URL"] = "  redis://localhost:6379/0\n"
    env["DATABASE_URL"] = "\ufeffpostgresql://u:p@h/db\n"
    env["KB_RATE_LIMIT"] = "0"
    env["CHAT_RATE_LIMIT"] = "2,000"
    # Windows \u975e\u63a7\u5236\u53f0\u7ba1\u9053\u9ed8\u8ba4\u7528 ANSI \u4ee3\u7801\u9875\u5199 stderr\uff08GBK\uff09\uff0c\u4e0b\u9762\u6309 UTF-8
    # \u89e3\u7801\u65ad\u8a00\u4e2d\u6587\u544a\u8b66\u4f1a\u5931\u8d25\uff1b\u5f3a\u5236\u5b50\u8fdb\u7a0b stdio \u7f16\u7801\uff0c\u4fdd\u8bc1\u6d4b\u8bd5\u8de8\u5e73\u53f0\u786e\u5b9a
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().split("\n")
    assert lines[0] == repr("redis://localhost:6379/0"), lines
    assert lines[1] == repr("postgresql://u:p@h/db"), lines
    assert lines[2] == "1", "0 额度应被钳到 1"
    assert lines[3] == "30", "非法整数回退默认值"
    assert "2,000" in result.stderr and "不是整数" in result.stderr, result.stderr
    print("✓ 存储 URL 去空白 / BOM，非法额度告警并钳制")


def test_early_config_warnings_deferred_until_logging_configured():
    """导入期配置告警不能在 handler 安装前裸写：重放后带时间 / 级别 / logger。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "import logging;"
        "logging.basicConfig(level=logging.WARNING, "
        "format='%(asctime)s %(levelname)s %(name)s %(message)s');"
        "config.flush_early_warnings()"
    )
    env = dict(os.environ)
    env["CHAT_RATE_LIMIT"] = "2,000"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    warning_lines = [
        line for line in result.stderr.splitlines() if "不是整数" in line
    ]
    assert warning_lines, result.stderr
    assert re.match(
        r"^\d{4}-\d{2}-\d{2} [\d:,]+ WARNING config 环境变量", warning_lines[0]
    ), warning_lines[0]
    # 裸 import 的脚本由 atexit 兜底：退出时同样带时间 / 级别 / logger
    bare = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config"
    )
    result = subprocess.run(
        [sys.executable, "-c", bare],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    warning_lines = [
        line for line in result.stderr.splitlines() if "不是整数" in line
    ]
    assert warning_lines, result.stderr
    assert re.match(
        r"^\d{4}-\d{2}-\d{2} [\d:,]+ WARNING config ", warning_lines[0]
    ), warning_lines[0]
    print("✓ 导入期配置告警延后到日志配置完成（含 atexit 兜底）")


def test_import_time_agent_timeout_warning_deferred():
    """agents 导入期的超时上限告警同样不得裸写（LOG_FORMAT=json 逐行契约）。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import agents.orchestration_agent;"
        "import logging, config;"
        "logging.basicConfig(level=logging.WARNING, "
        "format='%(asctime)s %(levelname)s %(name)s %(message)s');"
        "config.flush_early_warnings()"
    )
    env = dict(os.environ)
    env["LLM_REQUEST_TIMEOUT_SEC"] = "600"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stderr.splitlines() if line.strip()]
    assert lines, result.stderr
    for line in lines:
        # 每条都带时间 / 级别 / 来源：不再有 lastResort 的裸行
        assert re.match(
            r"^\d{4}-\d{2}-\d{2} [\d:,]+ WARNING ", line
        ), line
    assert any("LLM_REQUEST_TIMEOUT_SEC" in line for line in lines), lines
    print("✓ 编排模块导入期告警延后到日志配置完成")


def test_llm_request_timeout_env():
    """模型 read 超时默认 120s，可用 LLM_REQUEST_TIMEOUT_SEC 覆盖。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.SYSTEM_CONFIG['timeout'])"
    )
    env = dict(os.environ)
    env.pop("LLM_REQUEST_TIMEOUT_SEC", None)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "120", result.stdout

    env["LLM_REQUEST_TIMEOUT_SEC"] = "45"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "45", result.stdout
    print("✓ 模型超时默认 120s 且可用环境变量覆盖")


def test_numeric_and_bool_envs_strip_bom_and_strip_quotes():
    """数值 / 布尔 / 字符串配置统一去 BOM；带引号的文件注入值连引号剥离。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.STORAGE_CONFIG['redis_ttl_sec']);"
        "print(config.LLM_CONFIG['base_url']);"
        "print(int(config.RATE_LIMIT_CONFIG['trust_proxy_headers']));"
        "print(config.SYSTEM_CONFIG['timeout'])"
    )
    env = dict(os.environ)
    env["REDIS_TTL_SEC"] = '"﻿90"'
    env["LLM_BASE_URL"] = '"https://api.example.com/v1"'
    env["TRUST_PROXY_HEADERS"] = "'﻿1'"
    env["LLM_REQUEST_TIMEOUT_SEC"] = "0"
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().split("\n")
    assert lines[0] == "90", lines
    assert lines[1] == "https://api.example.com/v1", lines
    assert lines[2] == "1", lines
    assert lines[3] == "120", lines
    assert "非法" in result.stderr, result.stderr
    print("✓ BOM / 引号清洗（字符串 / 整数 / 布尔）与超时钳制")

    # 未识别的布尔值：告警并使用默认值
    env["TRUST_PROXY_HEADERS"] = "enabled"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().split("\n")[2] == "0"
    assert "不是布尔值" in result.stderr, result.stderr
    print("✓ 未知布尔值告警并用默认值")


def test_oversized_timeout_clamped_and_factory_survives():
    """数百位的超时值被钳制到上限，模型工厂不再 OverflowError。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config, config_agentscope as ca;"
        "m = ca.create_chat_model(api_key='sk-test');"
        "print(config.SYSTEM_CONFIG['timeout']);"
        "print('OK')"
    )
    env = dict(os.environ)
    env["LLM_REQUEST_TIMEOUT_SEC"] = "9" * 400
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().split("\n")
    assert lines[0] == "3600", lines
    assert lines[1] == "OK", lines
    print("✓ 超大超时值钳制到上限且工厂不崩溃")


def test_init_agentscope_survives_gbk_print_failure(monkeypatch):
    """Windows GBK 控制台不支持勾号：状态日志失败不能让初始化崩溃。"""
    import builtins

    from utils import console as console_module  # noqa: F401 - 确保导入顺序

    import config_agentscope as module

    init_calls = {"n": 0}

    def fake_init(**kwargs):
        init_calls["n"] += 1

    printed = []

    def fake_print(text="", *args, **kwargs):
        if "✓" in str(text):
            raise UnicodeEncodeError("gbk", str(text), 0, 1, "illegal")
        printed.append(str(text))

    monkeypatch.setattr(module.agentscope, "init", fake_init)
    monkeypatch.setattr(builtins, "print", fake_print)
    module.init_agentscope()
    assert init_calls["n"] == 1
    assert printed and printed[-1].startswith("[OK] AgentScope"), printed
    monkeypatch.undo()


def test_init_agentscope_json_mode_logs_instead_of_print(monkeypatch, caplog, capsys):
    """JSON 模式 stdout 保持结构化：初始化状态行走 logger 而不是 print。"""
    import logging

    import config_agentscope as module

    monkeypatch.setenv("LOG_FORMAT", "json")
    monkeypatch.setattr(module.agentscope, "init", lambda **kwargs: None)
    as_logger = logging.getLogger("as")
    saved_handlers = list(as_logger.handlers)
    saved_propagate = as_logger.propagate
    try:
        with caplog.at_level(logging.INFO, logger="config_agentscope"):
            module.init_agentscope()
    finally:
        as_logger.handlers[:] = saved_handlers
        as_logger.propagate = saved_propagate
    assert any(
        "AgentScope initialized" in record.getMessage()
        for record in caplog.records
    ), caplog.text
    assert capsys.readouterr().out == "", "JSON 模式不能往 stdout 打纯文本"
    print("✓ GBK 打印失败时初始化降级为 ASCII")


def test_config_local_loaded_without_cwd_on_sys_path():
    """console script / wheel 启动（sys.path 不含 CWD）仍加载运行目录的 config_local.py。"""
    tmp = tempfile.mkdtemp(prefix="chailv_cfg_")
    Path(tmp, "config_local.py").write_text(
        'API_KEY = "sk-file-local"\n', encoding="utf-8"
    )
    script = (
        "import importlib.util, os, sys;"
        "cwd = os.getcwd();"
        "sys.path = [p for p in sys.path if p not in ('', cwd)];"
        f"spec = importlib.util.spec_from_file_location('config', r'{project_root}/config.py');"
        "config = importlib.util.module_from_spec(spec);"
        "spec.loader.exec_module(config);"
        "print(repr(config.LLM_CONFIG['api_key']))"
    )
    env = dict(os.environ)
    env.pop("LLM_API_KEY", None)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=tmp,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == repr("sk-file-local"), result.stdout
    print("✓ sys.path 无 CWD 时按显式路径加载 config_local.py")


_DIRECT_RUN_SKIP: dict[str, str] = {
    "test_init_agentscope_json_mode_logs_instead_of_print": "需要 capsys / caplog 夹具",
}

def test_rag_config_env_overrides():
    """RAG 嵌入模型与检索阈值可用环境变量覆盖，非法值告警回退。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.RAG_CONFIG['embedding_model']);"
        "print(config.RAG_CONFIG['min_score'])"
    )
    base_env = dict(os.environ)
    for key in ("RAG_EMBEDDING_MODEL", "RAG_MIN_SCORE"):
        base_env.pop(key, None)
    base_env["PYTHONIOENCODING"] = "utf-8"

    def _run(env: dict) -> tuple[list[str], str]:
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=project_root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip().split("\n"), result.stderr

    lines, _ = _run(base_env)
    assert lines == ["data/models/bge-small-zh-v1.5", "0.5"], lines

    env = dict(base_env)
    env["RAG_EMBEDDING_MODEL"] = "D:/models/bge-m3"
    env["RAG_MIN_SCORE"] = "0.62"
    lines, _ = _run(env)
    assert lines == ["D:/models/bge-m3", "0.62"], lines

    env["RAG_MIN_SCORE"] = "1.5"
    lines, _ = _run(env)
    assert lines[1] == "1.0", "阈值需钳制到 0–1"

    env["RAG_MIN_SCORE"] = "0,5"
    lines, stderr = _run(env)
    assert lines[1] == "0.5", lines
    assert "不是数字" in stderr, stderr
    print("✓ RAG 嵌入模型 / 检索阈值环境变量覆盖")


def test_rag_bm25_ttl_invalid_value_clamped():
    """RAG_BM25_TTL_SEC 的 0 / 负值会让缓存永不命中：告警并按 60 秒处理。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.RAG_CONFIG['bm25_ttl_sec'])"
    )
    base_env = dict(os.environ)
    base_env.pop("RAG_BM25_TTL_SEC", None)
    base_env["PYTHONIOENCODING"] = "utf-8"

    def _run(value):
        env = dict(base_env)
        if value is not None:
            env["RAG_BM25_TTL_SEC"] = value
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=project_root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip(), result.stderr

    assert _run(None)[0] == "60"
    assert _run("120")[0] == "120"
    out, stderr = _run("0")
    assert out == "60", out
    assert "RAG_BM25_TTL_SEC" in stderr, stderr
    out, stderr = _run("-5")
    assert out == "60", out
    assert "非法" in stderr, stderr
    print("✓ RAG_BM25_TTL_SEC 0 / 负值告警并按 60 秒处理")


def test_rate_limit_max_keys_and_ipv6_prefix_env():
    """RATE_LIMIT_MAX_KEYS / RATE_IPV6_PREFIX_LEN 读取与越界钳制。"""
    tmp = tempfile.mkdtemp(prefix="chailv_cfg_")
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.RATE_LIMIT_CONFIG['max_keys']);"
        "print(config.RATE_LIMIT_CONFIG['ipv6_prefix_len'])"
    )

    def _run(values: dict[str, str]) -> list[str]:
        env = dict(os.environ)
        env.pop("RATE_LIMIT_MAX_KEYS", None)
        env.pop("RATE_IPV6_PREFIX_LEN", None)
        env.update(values)
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip().splitlines()

    assert _run({}) == ["10000", "64"]
    assert _run(
        {"RATE_LIMIT_MAX_KEYS": "50000", "RATE_IPV6_PREFIX_LEN": "56"}
    ) == ["50000", "56"]
    # 越界钳制：max_keys < 100 按 100；非法前缀长度按 64
    assert _run(
        {"RATE_LIMIT_MAX_KEYS": "5", "RATE_IPV6_PREFIX_LEN": "129"}
    ) == ["100", "64"]
    print("✓ RATE_LIMIT_MAX_KEYS / RATE_IPV6_PREFIX_LEN（含越界钳制）")


def test_resolved_timeout_rejects_non_finite():
    """模型超时参数 NaN / ±inf 回退 120 秒（NaN 会绕过 <= 0 检查）。"""
    from config_agentscope import _resolved_timeout_seconds

    assert _resolved_timeout_seconds(float("nan")) == 120.0
    assert _resolved_timeout_seconds(float("inf")) == 120.0
    assert _resolved_timeout_seconds(float("-inf")) == 120.0
    # 合法有限值原样返回（含整数与字符串形态）
    assert _resolved_timeout_seconds(30) == 30.0
    assert _resolved_timeout_seconds("45") == 45.0
    print("✓ 模型超时非有限值回退 120 秒")


def test_oversized_rate_window_clamped():
    """数百位的限流窗口被钳到 1 年上限：限流器 float() 不再 OverflowError。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "from utils.rate_limit import create_rate_limiter;"
        "ws = config.RATE_LIMIT_CONFIG['window_sec'];"
        "create_rate_limiter('user', 30, ws);"
        "print(ws);"
        "print('OK')"
    )
    env = dict(os.environ)
    env["CHAT_RATE_WINDOW_SEC"] = "9" * 400
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().split("\n")
    assert lines[0] == str(366 * 86400), lines
    assert lines[1] == "OK", lines
    assert "超出合理上限" in result.stderr, result.stderr
    print("✓ 超大限流窗口钳制到 1 年且限流器不崩溃")


def test_oversized_redis_ttl_clamped():
    """超过 int64 的 REDIS_TTL_SEC 被钳到 10 年上限：EXPIRE 不再报错。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.STORAGE_CONFIG['redis_ttl_sec'])"
    )
    env = dict(os.environ)
    env["REDIS_TTL_SEC"] = "9" * 400
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(10 * 365 * 86400), result.stdout
    assert "REDIS_TTL_SEC" in result.stderr, result.stderr
    print("✓ 超大 Redis TTL 钳制到 10 年上限")


def test_oversized_rrf_k_clamped():
    """数百位的 RAG_RRF_K 被钳到上限：混合检索融合不再 OverflowError。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "from utils.hybrid_retrieval import rrf_fuse;"
        "k = config.RAG_CONFIG['rrf_k'];"
        "fused = rrf_fuse([[{'id': 'a'}]], k=k);"
        "print(k);"
        "print(len(fused));"
        "print('OK')"
    )
    env = dict(os.environ)
    env["RAG_RRF_K"] = "9" * 400
    env["PYTHONIOENCODING"] = "utf-8"
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().split("\n")
    assert lines[0] == "10000", lines
    assert lines[1] == "1", lines
    assert lines[2] == "OK", lines
    assert "RAG_RRF_K" in result.stderr and "超出范围" in result.stderr, result.stderr
    print("✓ 超大 RRF_K 钳制到上限且融合不崩溃")


def test_system_config_only_has_consumed_keys():
    """SYSTEM_CONFIG 只保留真正被消费的键：死配置会让排障误判已生效。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(sorted(config.SYSTEM_CONFIG));"
        "print(config.RESILIENCE_CONFIG['max_retries'])"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=dict(os.environ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines[-2] == "['timeout']", lines
    assert lines[-1] == "3", lines


def _run_script_with_env(env_overrides: dict, script: str):
    """子进程跑内联脚本（UTF-8 输出），env_overrides 中 None 表示移除。"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    for key, value in env_overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return subprocess.run(
        [sys.executable, "-c", script],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )


def test_rag_numeric_config_out_of_range_warns():
    """RAG / PLAN 数值项的越界钳制必须告警（含 RAG_MIN_SCORE 全拒答提示）。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.RAG_CONFIG['min_score']);"
        "print(config.RAG_CONFIG['hybrid_candidates']);"
        "print(config.RAG_CONFIG['rerank_candidates']);"
        "print(config.RAG_CONFIG['bm25_over_limit_ttl_sec']);"
        "print(config.PLAN_CONFIG['max_repair_attempts'])"
    )
    base = {
        "RAG_MIN_SCORE": None,
        "RAG_HYBRID_CANDIDATES": None,
        "RAG_RERANK_CANDIDATES": None,
        "RAG_BM25_OVER_LIMIT_TTL_SEC": None,
        "PLAN_REPAIR_ATTEMPTS": None,
    }
    result = _run_script_with_env(base, script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines() == ["0.5", "20", "20", "600", "1"]
    for name in base:
        assert name not in result.stderr, (name, result.stderr)

    env = dict(base)
    env.update(
        {
            "RAG_MIN_SCORE": "50",
            "RAG_HYBRID_CANDIDATES": "0",
            "RAG_RERANK_CANDIDATES": "999",
            "RAG_BM25_OVER_LIMIT_TTL_SEC": "9999",
            "PLAN_REPAIR_ATTEMPTS": "9",
        }
    )
    result = _run_script_with_env(env, script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines() == ["1.0", "1", "200", "3600", "3"]
    for name in env:
        assert name in result.stderr, (name, result.stderr)
    # 百分比写法被钳到 1.0 时必须提示「全部拒答」，否则排障会误判成空库
    assert "拒答" in result.stderr, result.stderr

    env["RAG_MIN_SCORE"] = "-2"
    result = _run_script_with_env(env, script)
    assert result.stdout.strip().splitlines()[0] == "0.0"
    assert "不过滤" in result.stderr, result.stderr
    print("✓ RAG / PLAN 数值越界钳制告警")


def test_empty_numeric_env_treated_as_unset():
    """空字符串数值注入按未设置处理，不再打出误导性的「不是整数」告警。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.RAG_CONFIG['bm25_ttl_sec']);"
        "print(config.RATE_LIMIT_CONFIG['window_sec']);"
        "print(config.RAG_CONFIG['min_score']);"
        "print(config.RAG_CONFIG['rrf_k'])"
    )
    env = {
        "RAG_BM25_TTL_SEC": "",
        "CHAT_RATE_WINDOW_SEC": "",
        "RAG_MIN_SCORE": "",
        "RAG_RRF_K": "",
    }
    result = _run_script_with_env(env, script)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines() == ["60", "60", "0.5", "60"]
    assert "不是整数" not in result.stderr, result.stderr
    assert "不是数字" not in result.stderr, result.stderr
    print("✓ 空数值环境变量按未设置处理")


def test_trusted_proxy_cidrs_validated_at_startup():
    """TRUSTED_PROXY_CIDRS 非法项在启动期告警，且不改写配置值。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.RATE_LIMIT_CONFIG['trusted_proxy_cidrs'])"
    )
    result = _run_script_with_env(
        {
            "TRUST_PROXY_HEADERS": "1",
            "TRUSTED_PROXY_CIDRS": "10.0.0.0/33,a-b",
        },
        script,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "10.0.0.0/33,a-b"
    assert "TRUSTED_PROXY_CIDRS" in result.stderr, result.stderr
    assert "非法" in result.stderr, result.stderr
    assert "没有有效网段" in result.stderr, result.stderr

    result = _run_script_with_env(
        {
            "TRUST_PROXY_HEADERS": "1",
            "TRUSTED_PROXY_CIDRS": "127.0.0.1/32,10.0.0.0/8",
        },
        script,
    )
    assert result.returncode == 0, result.stderr
    assert "TRUSTED_PROXY_CIDRS" not in result.stderr, result.stderr
    assert "没有有效网段" not in result.stderr, result.stderr

    # 未开启代理信任时非法项仍逐项告警，但不打「没有有效网段」
    result = _run_script_with_env(
        {
            "TRUST_PROXY_HEADERS": "0",
            "TRUSTED_PROXY_CIDRS": "10.0.0.0/33",
        },
        script,
    )
    assert "非法" in result.stderr, result.stderr
    assert "没有有效网段" not in result.stderr, result.stderr
    print("✓ TRUSTED_PROXY_CIDRS 启动期校验")


def test_trust_all_cidr_and_unix_socket_switch_warn():
    """信任全部对端的 CIDR 与未搭配 TRUST_PROXY_HEADERS 的 UDS 开关都告警。"""
    script = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config;"
        "print(config.RATE_LIMIT_CONFIG['trust_proxy_unix_socket'])"
    )
    result = _run_script_with_env(
        {"TRUST_PROXY_HEADERS": "1", "TRUSTED_PROXY_CIDRS": "0.0.0.0/0"},
        script,
    )
    assert result.returncode == 0, result.stderr
    assert "信任所有对端" in result.stderr, result.stderr
    assert "0.0.0.0/0" in result.stderr

    result = _run_script_with_env(
        {
            "TRUST_PROXY_HEADERS": "1",
            "TRUSTED_PROXY_CIDRS": "::ffff:0:0/96",
        },
        script,
    )
    assert "信任所有对端" in result.stderr, result.stderr

    result = _run_script_with_env(
        {"TRUST_PROXY_HEADERS": "1", "TRUSTED_PROXY_CIDRS": "127.0.0.1/32"},
        script,
    )
    assert "信任所有对端" not in result.stderr, result.stderr

    result = _run_script_with_env(
        {
            "TRUST_PROXY_HEADERS": "0",
            "TRUST_PROXY_UNIX_SOCKET": "1",
            "TRUSTED_PROXY_CIDRS": "0.0.0.0/0",
        },
        script,
    )
    assert result.stdout.strip() == "True"
    assert "TRUST_PROXY_UNIX_SOCKET=1 仅在" in result.stderr, result.stderr
    assert "信任所有对端" not in result.stderr, (
        "未开启 TRUST_PROXY_HEADERS 时 /0 不参与信任判断，不告警"
    )
    print("✓ 全信任 CIDR 与 UDS 开关启动期告警")


def test_broken_config_local_syntax_error_does_not_echo_source():
    """config_local.py 语法错误 / NameError 的 traceback 不得回显密钥源码行。"""
    secret = "sk-regression-secret-1234567890"
    env = dict(os.environ)
    env.pop("LLM_API_KEY", None)
    env["PYTHONIOENCODING"] = "utf-8"
    script_with_cwd = (
        "import sys;"
        f"sys.path.append(r'{project_root}');"
        "import config"
    )
    cases = [
        # 语法错误：提示带行号
        ('API_KEY = "' + secret + "\n", script_with_cwd, True),
        # 缺引号 → NameError：不带行号，但同样不得回显源码行
        ("API_KEY = " + secret + "\n", script_with_cwd, False),
    ]
    for content, script, expect_lineno in cases:
        tmp = tempfile.mkdtemp(prefix="chailv_cfg_")
        Path(tmp, "config_local.py").write_text(content, encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        assert result.returncode != 0, result.stdout
        combined = result.stdout + result.stderr
        assert secret not in combined, combined
        assert "config_local.py" in result.stderr, result.stderr
        if expect_lineno:
            assert "第 1 行" in result.stderr, result.stderr

    # console script 回退路径：sys.path 中没有 config_local 时按 cwd 显式
    # 加载。单独拷一份 config.py 到隔离目录，避免命中仓库根的 config_local
    import shutil

    isolated = tempfile.mkdtemp(prefix="chailv_cfg_iso_")
    shutil.copyfile(Path(project_root, "config.py"), Path(isolated, "config.py"))
    run_dir = tempfile.mkdtemp(prefix="chailv_cfg_run_")
    Path(run_dir, "config_local.py").write_text(
        'API_KEY = "' + secret + "\n", encoding="utf-8"
    )
    script_fallback = (
        "import sys;"
        f"sys.path.insert(0, r'{isolated}');"
        "import config"
    )
    result = subprocess.run(
        [sys.executable, "-c", script_fallback],
        cwd=run_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert result.returncode != 0, result.stdout
    combined = result.stdout + result.stderr
    assert secret not in combined, combined
    assert "config_local.py" in result.stderr, result.stderr
    assert "第 1 行" in result.stderr, result.stderr
    print("✓ config_local.py 加载失败不回显源码行")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    import pytest
    test_api_key_is_stripped_and_blank_falls_back()
    test_storage_urls_strip_whitespace_and_bom()
    test_llm_request_timeout_env()
    test_config_local_loaded_without_cwd_on_sys_path()
    test_broken_config_local_import_is_not_swallowed()
    test_installed_form_reads_literal_api_key_without_executing()
    test_installed_form_accepts_utf8_bom_and_coding_cookie()
    test_installed_form_last_literal_api_key_wins()
    test_empty_env_model_and_base_url_fall_back()
    test_create_chat_model_max_retries_param()
    test_kb_import_rate_limit_env()
    test_read_rate_limit_env()
    test_rag_bm25_ttl_invalid_value_clamped()
    test_rate_limit_max_keys_and_ipv6_prefix_env()
    _mp = pytest.MonkeyPatch()
    try:
        test_init_agentscope_survives_gbk_print_failure(_mp)
    finally:
        _mp.undo()
    test_numeric_and_bool_envs_strip_bom_and_strip_quotes()
    test_oversized_timeout_clamped_and_factory_survives()
    test_oversized_rate_window_clamped()
    test_oversized_redis_ttl_clamped()
    test_oversized_rrf_k_clamped()
    test_resolved_timeout_rejects_non_finite()
    test_rag_config_env_overrides()
    test_rag_numeric_config_out_of_range_warns()
    test_empty_numeric_env_treated_as_unset()
    test_trusted_proxy_cidrs_validated_at_startup()
    test_trust_all_cidr_and_unix_socket_switch_warn()
    test_broken_config_local_syntax_error_does_not_echo_source()
    test_system_config_only_has_consumed_keys()
    test_early_config_warnings_deferred_until_logging_configured()
    test_import_time_agent_timeout_warning_deferred()
    print("\n全部通过")
