"""Web 静态外壳契约回归（无需 Node / 浏览器 / 网络）。

防止三类「测试全绿但浏览器坏掉」的漂移：

- app.js 通过 ``byId("...")`` 引用的 id 必须在 index.html 中存在：缺一个
  就会让 bindEvents 在首个 null 上抛错，其后的绑定全部中止；
- index.html 里静态资源的 ``?v=`` 必须等于 ``APP_VERSION``（发版漏改会
  让旧 CSS / app.js 继续被缓存）；
- theme.js 与 app.js 必须共用同一个主题存储键（改单侧会让主题选择失效，
  首屏闪烁复发），且启动脚本同步 color-scheme。

运行：python -m pytest tests/test_static_shell_contract.py -q
"""
import os
import re
import sys
from pathlib import Path

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from utils.version import APP_VERSION  # noqa: E402

STATIC_DIR = Path(project_root, "webapp", "static")


def _read(name: str) -> str:
    return (STATIC_DIR / name).read_text(encoding="utf-8")


def _literal_ids(source: str) -> set[str]:
    return set(re.findall(r'byId\(\s*"([^"]+)"', source))


def test_app_js_by_id_targets_exist_in_index():
    wanted = _literal_ids(_read("app.js"))
    defined = set(re.findall(r'\bid="([^"]+)"', _read("index.html")))
    assert wanted, "未从 app.js 提取到任何 byId 字面量，契约测试失效"
    missing = sorted(wanted - defined)
    assert not missing, f"app.js 引用了 index.html 中不存在的 id：{missing}"


def test_static_asset_versions_match_app_version():
    html = _read("index.html")
    versions = set(
        re.findall(r'/static/[A-Za-z0-9_.-]+\.(?:js|css)\?v=([^"&\s]+)', html)
    )
    assert versions == {APP_VERSION}, (
        f"index.html 的 ?v= 为 {sorted(versions)}，APP_VERSION 为 {APP_VERSION}"
    )
    for name in ("theme.js", "style.css", "app.js"):
        assert f"/static/{name}?v={APP_VERSION}" in html, name


def test_send_button_disabled_until_scripts_ready():
    """app.js 就绪前发送按钮必须禁用：避免原生表单提交整页刷新并丢草稿。"""
    html = _read("index.html")
    send = re.search(r'<button[^>]*id="sendBtn"[^>]*>', html)
    assert send, "未找到 #sendBtn"
    assert "disabled" in send.group(0), "发送按钮应默认 disabled"
    assert "<noscript>" in html, "缺少脚本禁用提示"
    app_js = _read("app.js")
    assert "els.sendBtn.disabled = state.busy;" in app_js
    assert "missingIds" in app_js, "init 必须有 DOM 契约守卫"
    assert "APP_BUILD_VERSION" in app_js, "缺少页面构建版本比对"
    theme = _read("theme.js")
    assert "healthText" in theme and '"error"' in theme, (
        "theme.js 需兜底 app.js 加载失败提示"
    )


def test_theme_storage_key_shared_and_color_scheme_synced():
    theme_js = _read("theme.js")
    app_js = _read("app.js")
    assert '"aligo.theme"' in theme_js
    assert '"aligo.theme"' in app_js
    # 首帧 color-scheme 必须由 theme.js 写入，否则深色系统 + 浅色偏好闪帧
    assert "style.colorScheme" in theme_js
    assert "style.colorScheme" in app_js


def test_trip_actions_revealed_on_row_focus():
    """可点击行程行获焦时操作按钮必须可见（键盘用户不能盲按 Tab）。"""
    normalized = re.sub(r"\s+", " ", _read("style.css"))
    assert re.search(
        r"\.trip\.clickable:focus-within\s+\.trip-actions\s*\{[^}]*opacity:\s*1",
        normalized,
    ), "缺少可点击行 :focus-within 时显示操作按钮的规则"
    baseline = normalized.find(".trip-actions { opacity: 0;")
    focus_rule = normalized.find(".trip.clickable:focus-within .trip-actions")
    assert baseline >= 0 and focus_rule > baseline, (
        "焦点规则必须位于 opacity:0 基线之后，否则会被源顺序覆盖"
    )
    assert re.search(
        r"@media \(hover: none\)\s*\{\s*\.trip-actions\s*\{\s*opacity:\s*1;\s*\}\s*\}",
        normalized,
    ), "触屏常显兜底不能丢"
    print("✓ 行程行获焦时操作按钮可见")


def _relative_luminance(hex_color: str) -> float:
    value = hex_color.lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    channels = []
    for index in (0, 2, 4):
        channel = int(value[index : index + 2], 16) / 255
        channels.append(
            channel / 12.92
            if channel <= 0.03928
            else ((channel + 0.055) / 1.055) ** 2.4
        )
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def _contrast(foreground: str, background: str) -> float:
    first = _relative_luminance(foreground)
    second = _relative_luminance(background)
    lighter, darker = max(first, second), min(first, second)
    return (lighter + 0.05) / (darker + 0.05)


def _theme_block(css: str, header: str) -> str:
    pattern = re.escape(header) + r"\s*\{(.*?)\}"
    match = re.search(pattern, css, re.S)
    assert match, f"缺少主题块 {header}"
    return match.group(1)


def _theme_token(block: str, token: str) -> str:
    match = re.search(re.escape(token) + r":\s*(#[0-9a-fA-F]{3,6});", block)
    assert match, f"缺少颜色变量 {token}"
    return match.group(1)


def test_form_control_border_contrast_meets_nontext_minimum():
    """表单控件边框对底色 ≥3:1（WCAG 1.4.11）。"""
    css = _read("style.css")
    light = _theme_block(css, ":root")
    dark = _theme_block(css, '[data-theme="dark"]')
    light_line = _theme_token(light, "--field-line")
    dark_line = _theme_token(dark, "--field-line")
    assert _contrast(light_line, "#f2f5f4") >= 3.0, light_line
    assert _contrast(light_line, "#ffffff") >= 3.0, light_line
    assert _contrast(dark_line, "#101f24") >= 3.0, dark_line
    assert _contrast(dark_line, "#0a161a") >= 3.0, dark_line
    normalized = re.sub(r"\s+", " ", css)
    for selector in (
        r"\.field input",
        r"\.trip-filter \.trip-status-filter",
        r"\.kb-form textarea",
        r"\.kb-form-row input",
        r"\.kb-search",
        r"\.kb-filter",
        r"\.trip-form-row input",
        r"\.trip-form-row select",
    ):
        assert re.search(
            selector + r"\s*\{[^}]*border:\s*1px solid var\(--field-line\)",
            normalized,
        ), f"{selector} 未使用 --field-line"


def test_health_dot_contrast_and_forced_colors():
    """健康圆点对底色 ≥3:1，且强制色模式有系统色兜底。"""
    css = _read("style.css")
    normalized = re.sub(r"\s+", " ", css)
    assert re.search(r"\.health i\s*\{[^}]*background:\s*var\(--ink-3\)", normalized)
    assert "var(--line-strong)" not in re.search(
        r"\.health i\s*\{[^}]*\}", normalized
    ).group(0)
    warn = re.search(r"\.health\.warn i\s*\{[^}]*background:\s*(#[0-9a-fA-F]{6})", normalized)
    assert warn, "warn 态缺少底色"
    assert _contrast(warn.group(1), "#ffffff") >= 3.0, warn.group(1)
    match = re.search(r"@media \(forced-colors: active\) \{", normalized)
    assert match, "缺少 forced-colors 适配块"
    block = normalized[match.start() :]
    assert re.search(r"\.health\.ok i[^}]*background:\s*Highlight", block)
    assert re.search(r"\.health\.err i[^}]*background:\s*LinkText", block)
    assert re.search(r"\.trace\.error \.trace-status[^}]*background:\s*LinkText", block)
    assert re.search(r"\.stop\.error \.stop-dot[^}]*background:\s*LinkText", block)
    assert re.search(r"\.msg-flash \.bubble[^}]*outline:\s*2px solid Highlight", block)
    assert "forced-color-adjust: none" not in block


def test_stop_pending_uses_shape_not_opacity():
    """执行路线待执行态用虚线圆点，不再整项压低透明度。"""
    normalized = re.sub(r"\s+", " ", _read("style.css"))
    assert not re.search(r"\.stop\.pending\s*\{[^}]*opacity\s*:", normalized)
    assert re.search(
        r"\.stop\.pending \.stop-dot\s*\{[^}]*border-style:\s*dashed", normalized
    )
    assert re.search(r'\.stop\.done \.stop-dot::before\s*\{[^}]*content:\s*"✓"', normalized)
    assert re.search(r'\.stop\.error \.stop-dot::before\s*\{[^}]*content:\s*"×"', normalized)


def test_mark_highlight_has_non_color_cue():
    normalized = re.sub(r"\s+", " ", _read("style.css"))
    assert re.search(r"mark\s*\{[^}]*text-decoration:\s*underline", normalized)


def test_sidebar_search_focus_ring_uses_sidebar_ink():
    normalized = re.sub(r"\s+", " ", _read("style.css"))
    assert re.search(
        r"\.search input:focus-visible\s*\{[^}]*outline[^}]*var\(--sidebar-ink\)",
        normalized,
    )


def test_skip_link_is_first_focusable():
    html = _read("index.html")
    match = re.search(r'<a class="skip-link" href="#input">', html)
    assert match, "缺少跳到输入框的 skip link"
    assert html.index(match.group(0)) < html.index("<aside"), "skip link 必须排在侧栏之前"
    assert 'id="input"' in html
    normalized = re.sub(r"\s+", " ", _read("style.css"))
    assert re.search(r"\.skip-link\s*\{[^}]*position:\s*fixed", normalized)
    assert re.search(r"\.skip-link:focus-visible\s*\{[^}]*top:\s*8px", normalized)


def test_history_status_and_doctor_list_live_regions():
    html = _read("index.html")
    history_tag = re.search(r'<nav[^>]*id="history"[^>]*>', html).group(0)
    assert "aria-live" not in history_tag and 'role="status"' not in history_tag
    status_tag = re.search(r'<div[^>]*id="historyStatus"[^>]*>', html).group(0)
    assert 'role="status"' in status_tag and "sr-only" in status_tag
    assert "hidden" not in status_tag
    assert html.index(status_tag) > html.index("</nav>")
    doctor_tag = re.search(r'<div[^>]*id="doctorList"[^>]*>', html).group(0)
    assert 'role="group"' in doctor_tag and "aria-live" not in doctor_tag
    doctor_status = re.search(r'<div[^>]*id="doctorStatus"[^>]*>', html).group(0)
    assert 'role="status"' in doctor_status and "sr-only" in doctor_status
    import_status = re.search(r'<div[^>]*id="importStatus"[^>]*>', html).group(0)
    assert 'role="status"' in import_status and "sr-only" in import_status


def test_health_status_announced_and_not_hidden_on_narrow_screen():
    html = _read("index.html")
    assert re.search(r'id="healthText"[^>]*role="status"', html)
    normalized = re.sub(r"\s+", " ", _read("style.css"))
    assert re.search(r"\.health span\s*\{[^}]*clip: rect\(0, 0, 0, 0\)", normalized), (
        "窄屏健康文案必须视觉隐藏而非移出无障碍树"
    )


def test_interactive_rows_have_no_nested_buttons():
    source = _read("app.js")
    assert 'setAttribute("role", "button")' not in source
    assert 'row.tabIndex = 0' not in source
    assert re.search(
        r'const title = document\.createElement\("button"\);', source
    )
    assert re.search(
        r'createElement\(tripClickable \? "button" : "div"\)', source
    )
    assert 'calendar.setAttribute("aria-label", `加入日历 ${path.textContent}`)' in source


def test_collapse_buttons_expose_expanded_state():
    html = _read("index.html")
    pref = re.search(r'<button[^>]*id="addPrefBtn"[^>]*>', html).group(0)
    trip = re.search(r'<button[^>]*id="addTripBtn"[^>]*>', html).group(0)
    assert 'aria-controls="prefForm"' in pref and 'aria-expanded="false"' in pref
    assert 'aria-controls="tripForm"' in trip and 'aria-expanded="false"' in trip
    defined = set(re.findall(r'\bid="([^"]+)"', html))
    for target in re.findall(r'aria-controls="([^"]+)"', html):
        assert target in defined, f"aria-controls 指向不存在的 id：{target}"


def test_textarea_maxlength_uses_utf16_double_bound():
    """maxlength 按 UTF-16 码元计：静态与动态上限均为服务端码点上限的 2 倍。"""
    html = _read("index.html")
    source = _read("app.js")
    input_tag = re.search(r'<textarea[^>]*id="input"[^>]*>', html).group(0)
    kb_tag = re.search(
        r'<textarea[^>]*id="kbContent"[^>]*>', html, re.S
    ).group(0)
    assert 'maxlength="8000"' in input_tag, input_tag
    assert 'maxlength="4000"' in kb_tag, kb_tag
    assert "input.maxLength = CHAT_MESSAGE_MAX * 2" in source
    assert "els.kbContent.maxLength = KB_JOINED_MAX_CHARS * 2" in source
    print("✓ textarea maxlength 按 UTF-16 码元放大 2 倍")


def test_user_id_input_maxlength_uses_utf16_double_bound():
    """用户 ID 上限 64 码点：input maxlength 同样按 UTF-16 码元放大 2 倍。"""
    html = _read("index.html")
    tag = re.search(r'<input[^>]*id="userId"[^>]*>', html).group(0)
    assert 'maxlength="128"' in tag, tag
    print("✓ 用户 ID maxlength 按 UTF-16 码元放大 2 倍")


def test_rename_input_has_accessible_name():
    source = _read("app.js")
    assert "重命名会话：${session.title || \"新对话\"}（回车保存，Esc 取消）" in source

