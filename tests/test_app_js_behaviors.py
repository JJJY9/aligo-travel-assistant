"""app.js 行为测试（Node 驱动，无需浏览器 / 网络）。

用 node:vm 加载 webapp/static/app.js（去掉末尾 init()，不启动页面），
直接调用 loadMoreSessions / openSession / knowledgePreview 验证：

- 已作废的会话分页 / 加载请求失败不弹提示、不清空当前会话；
- 未作废的失败仍按原语义提示 / 回退欢迎页；
- knowledgePreview 对 İ / emoji / 正则元字符的窗口定位。

node 缺失时跳过（CI ubuntu runner 自带 node）。
运行：python tests/test_app_js_behaviors.py
"""
import json
import os
import shutil
import subprocess
import sys

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

APP_JS = os.path.join(project_root, "webapp", "static", "app.js")
HARNESS = os.path.join(project_root, "tests", "app_js_harness.js")


def _run_harness(scenario: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("未安装 node，跳过前端行为测试")
    completed = subprocess.run(
        [node, HARNESS, APP_JS, scenario],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        cwd=project_root,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_retired_thread_reset_on_open_session():
    """persisted=false 后打开另一个会话：retiredThreadVisible 必须复位。"""
    results = _run_harness("retiredThreadOpenSession")
    after = results["afterOpen"]
    assert after["sessionId"] == "s2"
    assert after["retired"] is False
    print("✓ 打开会话后清除 retiredThreadVisible")


def test_session_request_race_guards():
    """作废的会话请求失败不打扰当前视图；未作废的失败保留原语义。"""
    results = _run_harness("race")
    assert results["stale_load_more_toasts"] == [], "作废的分页请求失败不能弹提示"
    stale_open = results["stale_open_session"]
    assert stale_open["sessionId"] == "B", "迟到的失败不能把当前会话清掉"
    assert stale_open["showWelcome"] == 0
    assert stale_open["toasts"] == []
    assert results["live_load_more_toasts"] == ["boom"], "未作废的分页失败仍要提示"
    live_open = results["live_silent_open"]
    assert live_open["sessionId"] is None, "静默恢复失败要丢弃旧会话 ID"
    assert live_open["showWelcome"] == 1
    assert live_open["toasts"] == []
    print("✓ 会话请求竞态守卫（作废静默 / 未作废照常提示）")


def test_knowledge_preview_locates_hits_in_original_text():
    """İ / emoji / 正则元字符查询都能把预览窗口定位到关键词。"""
    results = _run_harness("preview")
    assert results["dotted"]["contains"], results["dotted"]["text"]
    assert results["emoji"]["contains"], "emoji 前缀不能让 UTF-16 下标错位"
    assert results["emoji"]["lone_surrogate"] is False, "窗口边界不能劈开代理对"
    assert results["meta_error"] is None, results["meta_error"]
    assert results["uppercase"]["contains"], "大小写不敏感匹配仍要生效"
    assert results["plain"]["contains"], results["plain"]
    assert results["whitespace"]["contains"], (
        "服务端折叠空白命中后，双空格查询的预览必须定位到关键词"
    )
    assert results["tabbed"]["contains"], (
        "正文用 Tab 分隔时，单空格查询同样要定位到关键词"
    )
    assert results["fullwidth"]["contains"], (
        "服务端 NFKC 兜底命中全角查询时，预览窗口必须定位到半角关键词"
    )
    print("✓ 知识库预览原文定位（İ / emoji / 元字符 / 空白折叠）")


def test_id_shape_regex_is_runtime_catchable():
    """\\p{...} 属性转义必须走 RegExp 构造函数。

    写在正则字面量里是脚本解析期 early error：不支持该语法的旧引擎会让
    整份 app.js 白屏，函数体内的 try / catch 永远执行不到。
    """
    source = open(APP_JS, encoding="utf-8").read()
    assert "return /^[\\p{" not in source, (
        "含属性转义的正则字面量在旧引擎上是解析期错误，fallback 不可达"
    )
    assert "new RegExp(" in source


def test_markdown_render_cache_is_bounded():
    """打开会话的重复渲染走有界缓存，超长单条不进缓存。"""
    source = open(APP_JS, encoding="utf-8").read()
    assert "function renderMarkdownUncached(" in source, (
        "renderMarkdown 必须包一层缓存，原实现保留为 Uncached"
    )
    assert "const markdownCache = new Map();" in source
    assert "MARKDOWN_CACHE_MAX_ENTRIES" in source
    assert "MARKDOWN_CACHE_MAX_CHARS" in source
    assert "MARKDOWN_CACHE_MAX_ENTRY_CHARS" in source, (
        "超长单条不能进缓存，否则 20 万条上限的大消息会整体留在内存"
    )


def test_frontend_render_helpers():
    """转义 / 高亮 / Markdown 渲染 / 截断 / 偏好格式化的回归基线。"""
    results = _run_harness("render")
    assert results["escape_html"] == "&lt;b&gt;&quot;&amp;&#39;�", (
        "私用区占位符必须替换，避免被代码块占位恢复步骤当成注入"
    )
    assert results["agent_display_mixed"] == "预算建议", (
        "历史 _meta 的混合大小写技能名同样显示中文"
    )
    assert results["agent_display_alias"] == "行程规划", (
        "技能目录名 plan-trip 与标准名显示一致"
    )
    assert results["agent_display_unknown"] == "custom_agent"
    assert results["highlight_dotted"] == "<mark>İstanbul</mark> 出差", (
        "İ 关键字按原文长度命中并高亮"
    )
    assert (
        results["highlight_dotted_cross"]
        == "推荐顺路去 <mark>İstanbul</mark> 看看"
    ), "服务端 re.IGNORECASE 的 İ/ı 与 i 互配，前端高亮必须同口径"
    assert (
        results["highlight_fullwidth"] == "会议在<mark>2026</mark>年3月举行"
    ), "全角查询对半角正文命中时（服务端 NFKC 兜底）必须产生高亮"
    # 反向：正文全角、查询半角（服务端 _search_hit 双向归一命中）同样要
    # 高亮；NFKC 改变长度（㎏→kg）时按原文下标回切，不能错位
    assert (
        results["highlight_nfkc_body"] == "<mark>ＡＢＣ</mark> 航班"
    ), results["highlight_nfkc_body"]
    assert (
        results["highlight_nfkc_body_digits"] == "<mark>２０２６</mark>年"
    ), results["highlight_nfkc_body_digits"]
    assert "ＡＢＣ" in results["highlight_nfkc_body_expand"], (
        results["highlight_nfkc_body_expand"]
    )
    assert "㎏" in results["highlight_nfkc_body_expand"]
    assert "前文" in results["preview_nfkc_body"], (
        "全角正文 + 半角查询的命中要出现在预览窗口里（此前停在开头 140 字）"
    )
    assert "ＡＢＣ" in results["preview_nfkc_body"]
    # 斜杠日期与后端 trip_interval 的身份口径一致：徽标不能只在后端有
    assert results["date_unpadded"] == "2026-01-05", results["date_unpadded"]
    assert results["date_slash"] == "2026-03-12", results["date_slash"]
    assert results["date_bad"] is None, results["date_bad"]
    # 形状合法但非真实日历日：与后端 strptime 失败（按无日期处理）同口径
    assert results["date_invalid_calendar"] is None, results["date_invalid_calendar"]
    assert results["date_leap_valid"] == "2024-02-29", results["date_leap_valid"]
    # 全角数字日期经备份恢复保真落库后，后端按身份口径算进行中；
    # 前端必须同样归一，否则该行无徽标、卡片标签与服务器筛选分叉
    assert results["date_full_width"] == "2026-03-12", results["date_full_width"]
    # 点号 / 中文 / 「日号」与后端身份日期同口径；带时间后缀后端按无日期，
    # 前端也必须返回 null（不能按前缀截成日期）
    assert results["date_dot"] == "2026-12-01", results["date_dot"]
    assert results["date_chinese"] == "2026-12-10", results["date_chinese"]
    assert results["date_day_suffix"] == "2026-12-10", results["date_day_suffix"]
    assert results["date_time_suffix"] is None, results["date_time_suffix"]
    # 非全角 Unicode 十进制数字（后端 Python \d + int() 接受）同样要归一
    assert results["date_arabic_indic"] == "2026-12-04", (
        results["date_arabic_indic"]
    )
    assert results["date_math_digits"] == "2026-12-04", (
        results["date_math_digits"]
    )
    # 后端身份投影保留 BOM → strptime 失败按无日期；前端不能单独出徽标
    assert results["date_bom"] is None, results["date_bom"]
    # 「返程未定」占位 / 倒置区间在展示层与状态徽标同口径折叠
    assert results["dates_placeholder"] == "2026-12-01（返程未定）", (
        results["dates_placeholder"]
    )
    assert results["dates_inverted"] == "2026-12-05", results["dates_inverted"]
    assert results["dates_plain"] == "2026-12-01 ~ 2026-12-03", (
        results["dates_plain"]
    )
    # 9999-12-31 是「返程未定」占位：后端按出发当日计算，前端徽标同口径
    assert results["status_placeholder_end"]["label"] == "已结束", (
        results["status_placeholder_end"]
    )
    assert results["highlight_plain"] == "no match here", "无命中时返回转义原文"
    assert results["highlight_meta"] == "<mark>a+b</mark> (x)", (
        "正则元字符按字面匹配，不能被当成模式"
    )
    assert results["highlight_whitespace"] == "<mark>住宿 标准</mark>说明", (
        "双空格查询按空白拆分匹配正文（与服务端折叠口径一致）"
    )

    fence = results["fence_info"]
    assert fence.startswith("<pre>"), fence
    assert "&lt;&gt;" in fence and "<p>" not in fence, "代码块内容必须转义"
    assert "```inner" in results["fence_four"], "四反引号围栏内可包含三反引号"
    # CommonMark：反引号围栏 info string 不能含反引号，行首
    # 「```json``` 是示例」是普通段落，后续正文不能被吞进 <pre>
    inline_fence = results["fence_inline_tick"]
    assert "<pre>" not in inline_fence, inline_fence
    assert "是示例" in inline_fence and "后续正文" in inline_fence, inline_fence

    # CommonMark 允许 0-3 空格缩进：result_formatter 为未闭合的缩进围栏
    # 补的列 0 闭合行必须被认成闭合，后续结果不能整段被吞进 <code>
    indent_open = results["fence_indent_open"]
    assert indent_open.startswith("<pre>"), indent_open
    assert "<code>print(1)</code>" in indent_open, indent_open
    assert indent_open.index("</pre>") < indent_open.index("后续答案"), (
        "缩进围栏闭合后，后续答案必须回到代码块外"
    )
    assert "<code>" not in indent_open.split("</pre>", 1)[1], indent_open
    indent_close = results["fence_indent_close"]
    assert indent_close.index("</pre>") < indent_close.index("正文"), (
        "3 空格缩进的闭合同样按 CommonMark 生效"
    )
    too_indented = results["fence_too_indented"]
    assert "<pre>" not in too_indented, (
        "4 空格缩进按普通文本，与 CommonMark 和 result_formatter 同口径"
    )

    inline = results["inline_code"]
    assert "<code>**[x]**</code>" in inline, inline
    assert "<strong>" not in inline, "行内代码里的 ** 不能参与强调渲染"

    assert 'href="https://en.wikipedia.org/wiki/Foo_(bar)"' in results["link_paren"], (
        "链接 URL 的一层括号必须保留"
    )
    assert (
        'href="https://en.wikipedia.org/wiki/Foo**bar**"' in results["link_bold_url"]
    ), "URL 里的 ** 不能被加粗规则改写进 href"
    assert "<th>a|b</th>" in results["table_escaped_pipe"], "\\| 必须是字面竖线"
    assert "<th><code>a|b</code></th>" in results["table_code_pipe"], (
        "行内代码里的竖线不能拆列"
    )
    # 反斜杠转义：标点按字面输出，普通字符保留反斜杠；不能出现 ${ch} 乱码
    table_escape = results["table_backslash_escape"]
    assert "<th>C:\\temp</th>" in table_escape, table_escape
    assert "<th>a*b</th>" in table_escape, table_escape
    assert "${ch}" not in table_escape, "反斜杠转义不能被模板字符串求值成 ${ch}"
    # 链接文字里的行内代码要还原成 <code>，不能留下不可见占位符
    label_code = results["link_label_code"]
    assert "<code>patch</code>" in label_code, label_code
    assert "\ue000" not in label_code and "\ue001" not in label_code, label_code
    # ID 校验与服务器同口径：设备保留名拒绝、长度按码点计数
    assert results["id_reserved_nul"] is False
    assert results["id_reserved_com1"] is False
    assert results["id_ok_console"] is True
    assert results["id_astral_33"] is True, "33 个增补平面字母（66 单元）按码点合法"
    assert results["id_astral_52"] is True, "52×4=208 字节仍合法（服务端上限 210）"
    assert results["id_astral_53"] is False, "53×4=212 字节超过服务端 210 字节上限"
    assert results["id_astral_65"] is False, "65 个码点超过 64 上限"
    # 会话 ID 口径：设备名会话合法（仅用户 ID 拒绝），export 是保留路由
    assert results["session_device_name"] is True
    assert results["session_export_reserved"] is False
    assert results["session_bad_chars"] is False
    # 会话 ID 不拼文件名，服务端没有 210 字节上限：53 / 64 个增补平面字母
    # （212 / 256 字节）都必须与 is_valid_web_session_id 一致可路由
    assert results["session_astral_53"] is True, (
        "会话 ID 不应套用用户 ID 的 210 字节文件名预算"
    )
    assert results["session_astral_64"] is True, "64 码点会话 ID 服务端合法"
    sentinel = results["sentinel_injection"]
    assert "" not in sentinel and "" not in sentinel, (
        "输入里的私用区占位符必须被剥离"
    )
    assert "<code>" not in sentinel and "<a " not in sentinel, (
        "伪造占位符不能注入代码 / 链接"
    )

    table = results["table"]
    assert "<table>" in table and "<th>日期</th>" in table and "<td>小雨</td>" in table
    assert results["heading"] == "<h2>标题</h2>", "标题最小层级压到 h2"
    # CRLF / CR 行尾必须先归一化：否则标题与代码围栏渲染成字面量
    assert "<h2>标题</h2>" in results["crlf_heading"], results["crlf_heading"]
    crlf_fence = results["crlf_fence"]
    assert "<pre>" in crlf_fence and "<code" in crlf_fence, crlf_fence
    assert "```" not in crlf_fence, crlf_fence
    assert "<h2>标题</h2>" in results["cr_only"], results["cr_only"]

    assert results["slice_emoji"] == "😀😀…", "截断按码点，不能劈开代理对"
    assert results["pref_object"] == '{"a":1}', "对象偏好显示 JSON"
    assert results["pref_list"] == '汉庭、{"b":2}', "列表偏好用「、」拼接并保留对象 JSON"
    print("✓ 前端渲染 / 高亮 / 截断 / 偏好格式化基线")


def test_markdown_table_code_spans_and_bidi_display():
    """表格反引号配对 / 行尾转义竖线 / 显示层双向控制符剥离的回归。"""
    results = _run_harness("render")
    # 孤立反引号不能把整行吞成单格：表头 2 列、表体也必须 2 列
    body = results["table_unpaired_tick_body"]
    assert "<th>项目</th><th>金额</th>" in body, body
    assert "<td>酒店`</td><td>300</td>" in body, (
        "未配对反引号按字面量保留，其后的 | 仍按列分隔符拆列"
    )
    header = results["table_unpaired_tick_header"]
    assert "<th>a`</th><th>b</th>" in header, header
    assert header.count("<th>") == header.count("<td>"), header
    # 行尾 \| 是单元格内容：不能丢失字面竖线或残留悬空反斜杠
    escaped_pipe = results["table_trailing_escaped_pipe"]
    assert "<th>金额 |</th>" in escaped_pipe, escaped_pipe
    escaped_tick = results["table_escaped_tick_pipe"]
    assert "<th>a `</th><th>b</th>" in escaped_tick, (
        "反斜杠转义的字面反引号不参与配对，其后的 | 仍是列分隔符"
    )
    # 双向 / 零宽控制符在渲染出口剥离（RLO 可让显示顺序与真实字符不一致）
    for key in ("bidi_escape", "bidi_markdown", "bidi_preview", "bidi_title"):
        value = results[key]
        for code in (0x202E, 0x202D, 0x200B):
            assert chr(code) not in value, (key, value)
    assert results["bidi_zwj_kept"] == "a" + chr(0x200D) + "b", (
        "ZWJ 是 emoji 组合序列的一部分，必须保留"
    )
    # 前端剥离集合与 utils/invisible_text.DISPLAY_FORMAT_CLASS 的口径契约：
    # 各区间端点前后端同口径剥离，ZWNJ / ZWJ 前后端都保留
    from utils.invisible_text import strip_display_format

    sample_points = [
        0x061C, 0x00AD, 0x180E, 0x200B, 0x200E, 0x200F,
        0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
        0x2060, 0x2061, 0x2062, 0x2063, 0x2064,
        0x2066, 0x2067, 0x2068, 0x2069, 0x2028, 0x2029,
        0xFEFF, 0xFFF9, 0xFFFA, 0xFFFB,
        0x1BCA0, 0x1BCA3, 0x1D173, 0x1D17A, 0xE0000, 0xE007F,
    ]
    sample = "x" + "".join(chr(cp) for cp in sample_points) + "y"
    assert results["bidi_ranges"] == strip_display_format(sample) == "xy", (
        "前端与 Python 显示层剥离集合必须同口径"
    )
    assert results["bidi_joiners_kept"] == "a" + chr(0x200C) + chr(0x200D) + "b"
    print("✓ 表格反引号配对 / 行尾转义竖线 / 显示层双向控制符剥离")


def test_silent_reload_preserves_scroll():
    """静默重载（停止对账）不抢占阅读位置，普通切换仍滚到底。"""
    data = _run_harness("scrollPreserve")
    assert data["silent"] == {"scrollTop": 100, "calls": 0}, data
    assert data["normal"]["calls"] == 1, data
    assert data["normal"]["scrollTop"] == 1000, data
    print("✓ 静默重载保留滚动位置")


def test_search_hit_renders_bounded_window():
    """搜索命中在窗口外：只渲染一个窗口 + 「显示更新消息」补批。"""
    data = _run_harness("searchJump")
    initial = data["initial"]
    assert initial["count"] == 200, initial
    assert initial["partial"] is True, initial
    assert initial["earlierText"] == "", "命中在开头时不应出现更早消息按钮"
    assert initial["laterText"].startswith("显示更新消息"), initial
    # 静默重载（备份恢复后）保持同一窗口：不能恢复起点却渲染到结尾
    silent = data["silent"]
    assert silent["count"] == 200, silent
    assert silent["partial"] is True, silent
    assert silent["renderedStart"] == 0, silent
    first = data["afterFirst"]
    assert first["count"] == 400, first
    assert first["partial"] is True, first
    second = data["afterSecond"]
    assert second["count"] == 600, second
    assert second["partial"] is False, "补到会话结尾后末尾重新在 DOM 中"
    assert second["laterText"] == "", "到达结尾后按钮移除"
    assert data["afterThird"]["count"] == 600, data["afterThird"]
    print("✓ 搜索命中按窗口渲染（不会从命中处渲染到结尾）")


def test_silent_reload_restores_expanded_window():
    """静默重载恢复已展开的渲染起点，不把窗口重置回最近 200 条。"""
    data = _run_harness("silentRestoreWindow")
    assert data["initialCount"] == 200, data
    assert data["expandedStart"] == 100, data
    assert data["expandedCount"] == 400, data
    restored = data["restored"]
    assert restored["start"] == 100, restored
    assert restored["count"] == 400, restored
    assert restored["hasEarlier"] is True, restored
    print("✓ 静默重载恢复已展开的历史窗口")


def test_silent_reload_shows_appended_messages_and_keeps_expansion():
    """静默重载不能把新落库的消息藏进「显示更新消息」，也不能折叠已展开的末尾。"""
    data = _run_harness("silentAppendWindow")
    # 上次渲染到末尾后又落库两条：必须立即可见、partialHistory 保持 false
    assert data["initial"] == {
        "count": 10,
        "partial": False,
        "laterText": "",
        "renderedEnd": 10,
    }, data["initial"]
    assert data["afterAppend"]["count"] == 12, data["afterAppend"]
    assert data["afterAppend"]["partial"] is False, data["afterAppend"]
    assert data["afterAppend"]["laterText"] == "", data["afterAppend"]

    # 搜索命中窗口 → 手动展开到末尾 → 静默重载仍保持完整窗口
    assert data["windowInitial"]["count"] == 200, data["windowInitial"]
    assert data["windowInitial"]["partial"] is True, data["windowInitial"]
    assert data["expanded"]["count"] == 600, data["expanded"]
    assert data["expanded"]["renderedEnd"] == 600, data["expanded"]
    assert data["afterExpandReload"]["count"] == 600, data["afterExpandReload"]
    assert data["afterExpandReload"]["partial"] is False, data["afterExpandReload"]
    print("✓ 静默重载揭示新消息且不折叠已展开窗口")


def test_deleted_session_thread_starts_clean_on_next_send():
    """persisted=false 后保留可见回答，但下一条消息必须从干净线程开始。"""
    data = _run_harness("deletedThreadSend")
    assert data["veto"]["sessionId"] is None, data["veto"]
    assert data["veto"]["retired"] is True, data["veto"]
    sent = data["afterSend"]
    assert sent["retired"] is False, sent
    assert sent["sessionId"] == "s-new", sent
    assert sent["sentinelRemoved"] is True, "旧线程节点必须先清空再开始新轮"
    assert sent["roles"] == ["user"], sent
    bodies = data.get("bodies") or []
    assert bodies and bodies[0].get("idempotency_key"), bodies
    assert bodies[0].get("client_turn_id"), bodies
    print("✓ 已删除会话的下一轮从干净线程开始（请求携带幂等键）")


def test_retired_thread_regenerate_renders_user_question():
    """已删除会话的可见线程上「重新生成」：新会话必须补齐用户提问。"""
    data = _run_harness("retiredThreadRegenerate")
    assert data["removed"] is True, data
    assert data["sentinelGone"] is True, data
    assert data["roles"] == ["user", "assistant"], data
    print("✓ 已删除会话的可见线程重新生成会补齐用户提问")


def test_export_reports_skipped_knowledge():
    """含知识库备份导出：X-Knowledge-Skipped 让面板提示跳过条数；
    X-Knowledge-Omitted（仅知识轴超限 / 暂无法核对被省略）同样必须提示，
    且 planning-failed 引导稍后重试（与超限的清理提示不同）。"""
    data = _run_harness("knowledgeSkippedToast")
    assert data["ok"] is True, data
    assert any("知识片段" in item for item in data["toasts"]), data
    assert data["omittedOk"] is True, data
    assert any("不含知识片段" in item for item in data["omittedToasts"]), data
    assert data["planningOk"] is True, data
    assert any(
        "稍后重试" in item for item in data["planningToasts"]
    ), data
    print("✓ 含知识库备份导出提示跳过条数 / 知识段省略原因")


def test_render_markdown_caps_oversized_message():
    """超大单条消息截断渲染（防止打开会话冻结主线程），用户气泡同样受限。"""
    data = _run_harness("renderCap")
    assert data["cut"] is True, data
    assert data["cappedLength"] < 260000, data["cappedLength"]
    assert data["normalUntouched"] is True, data

    assert data["userCut"] is True, data
    assert data["userCappedLength"] < 260000, data["userCappedLength"]
    assert data["userNormalUntouched"] is True, data
    # 截断点落在代理对中间时不能产出孤立代理（浏览器显示 U+FFFD）
    assert data["emojiCapLone"] is False, "用户气泡截断不能劈开代理对"
    assert data["emojiMdLone"] is False, "Markdown 截断不能劈开代理对"
    assert data["emojiCapSuffix"] is True, data
    assert data["emojiCapLength"] == 200007, data["emojiCapLength"]
    print("✓ Markdown / 用户气泡渲染长度上限")


def test_archived_toggle_rolls_back_on_failure():
    """归档视图切换失败时回滚状态位并按恢复视图重渲染。"""
    data = _run_harness("archivedRollback")
    assert data["showArchived"] is False, data
    # 失败分支按已渲染快照回滚并重渲染；重叠点击后视图位仍与快照一致
    assert data["showArchived"] == bool(data["loadedArchived"]), data
    assert any("加载会话列表失败" in item for item in data["toasts"]), data
    assert data["renderCalls"] >= 1, data
    print("✓ 归档切换失败回滚并重渲染（含重叠点击）")


def test_send_message_confirms_pending_edit_draft():
    """存在未保存的行内编辑时，直接发送要先确认；取消则什么都不发。"""
    data = _run_harness("draftSendGuard")
    rejected = data["rejected"]
    assert rejected["fetchCalls"] == 0, rejected
    assert "尚未保存" in rejected["confirmText"], rejected
    assert rejected["inputValue"] == "新提问", rejected
    print("✓ 发送前确认未保存的编辑草稿")


def test_editor_round2_preferences_and_guards():
    """对象偏好 JSON 编辑、分隔符校验、保存中取消禁用、KB 重入确认、保留名提示、链接占位符。"""
    data = _run_harness("editorsRound2")
    pref = data["prefObject"]
    assert pref["array"] == [{"name": "如家", "level": 2}], pref
    assert "arrayInvalid" not in pref, "非法 JSON 必须返回未定义而不是部分数据"
    assert "objectInvalid" not in pref, pref
    assert pref["objectKeep"] == {"a": 2}, pref
    assert pref["plainList"] == ["汉庭", "如家"], pref

    delim = data["delimiterOnly"]
    assert delim["puts"] == 0, "仅分隔符不能提交"
    assert any("至少一个偏好项" in item for item in delim["toasts"]), delim

    assert data["prefCancelDuring"]["cancelDisabled"] is True, data["prefCancelDuring"]
    assert data["prefCancelAfter"]["cancelDisabled"] is False, data["prefCancelAfter"]

    typed = data["typedLists"]
    assert typed["numbers"] == [1, 2, 4], typed
    assert "numbersInvalid" not in typed, "非数字必须返回未定义而不是字符串数组"
    assert typed["booleans"] == [True, False], typed
    assert "booleansInvalid" not in typed, typed

    assert data["prefMaxChars"] == 10000, "偏好编辑框上限须与服务端 10000 一致"
    add_merges = data["addMerges"]
    assert add_merges["value"] == ["锦江", "汉庭"], (
        "列表型添加只提交本次新项，由服务端原子追加合并"
    )
    assert add_merges.get("append") is True, add_merges
    add_scalar = data["addScalar"]
    assert add_scalar["value"] == "上海", add_scalar
    assert "append" not in add_scalar, "标量偏好仍是整值替换"

    obj_input = data["prefObjectArrayInput"]
    assert obj_input["text"] == '[{"name":"汉庭","level":1}]', obj_input
    assert obj_input["roundtrip"] == [{"name": "汉庭", "level": 2}], obj_input
    assert obj_input["plainList"] == "汉庭、如家", obj_input

    baseline_add = data["addStatusBaseline"]
    assert baseline_add["value"] == ["如家"], (
        "添加不再拿 /api/status 快照做浏览器侧合并，只提交新项"
    )
    assert baseline_add.get("append") is True, baseline_add
    no_base = data["addNoBaseline"]
    assert no_base["puts"] == 1, "没有快照也能直接原子追加"
    assert no_base["refreshes"] == 1, "只做保存后的常规静默刷新"
    assert not any("无法读取现有偏好" in item for item in no_base["toasts"]), (
        no_base
    )
    assert no_base["body"]["value"] == ["全季"], no_base
    assert no_base["body"].get("append") is True, no_base

    unknown_add = data["addUnknownOutcome"]
    assert any("保存结果未知" in item for item in unknown_add["toasts"]), unknown_add
    assert unknown_add["refreshes"] == 1, unknown_add
    # 追加结果未知时不改写本地基线（下次追加仍由服务端锁内合并）
    assert unknown_add.get("latest") is None, unknown_add
    assert unknown_add["status"] == ["汉庭"], unknown_add

    blocked_edit = data["addBlockedWhileEditOpen"]
    assert blocked_edit["puts"] == 0, blocked_edit
    assert any("正在编辑" in item for item in blocked_edit["toasts"]), blocked_edit
    blocked_flight = data["addBlockedWhileInFlight"]
    assert blocked_flight["puts"] == 0, blocked_flight
    assert any("正在保存" in item for item in blocked_flight["toasts"]), (
        blocked_flight
    )
    blocked_delete = data["deleteBlockedWhileAddInFlight"]
    assert blocked_delete["deletes"] == 0, blocked_delete
    assert any("正在保存" in item for item in blocked_delete["toasts"]), (
        blocked_delete
    )

    finite = data["prefScalarFinite"]
    assert "infinity" not in finite, "非有限数必须判为格式无效，不能序列化成 null"
    assert "unsafeInt" not in finite, "超 2^53-1 整数必须判为格式无效"
    assert finite["normal"] == 4.5, finite

    nested = data["prefNestedNonFinite"]
    assert "objectOverflow" not in nested, "对象内非有限数必须判为格式无效"
    assert "arrayOverflow" not in nested, "对象数组内非有限数必须判为格式无效"
    assert "flatOverflow" not in nested, "对象数组内非有限数必须判为格式无效"
    assert "objectUnsafeInt" not in nested, "对象内超安全整数必须判为格式无效"
    assert nested["normal"] == {"a": 2}, nested

    blur = data["blurPrompt"]
    assert blur["changed"] is True and blur["unchanged"] is False, blur
    assert blur["newline"] is False, "输入框剥离换行后与原文一致时不算修改"

    unknown = data["deleteUnknown"]
    assert any("删除结果未知" in item for item in unknown["toasts"]), unknown
    assert unknown["refreshes"] == [{"silentFailure": True}], unknown

    deleted = data["deleteSuccess"]
    assert deleted["rowRemoved"] is True, "删除成功后必须本地移除该行"
    assert deleted["latestHas"] is False, "删除后必须清掉 preferenceLatest"
    assert deleted["statusHas"] is False, "删除后必须同步移除 state.status 里的键"
    assert deleted["refreshes"] == [{"silentFailure": True}], deleted

    kb = data["kbReclick"]
    assert kb["confirmCalls"] == 1, "同一行再次编辑且草稿已修改时必须确认"
    assert kb["kept"] == "用户新输入的草稿", kb

    assert any("设备保留名" in item for item in data["reservedHint"]), data["reservedHint"]

    href = data["href"]
    assert "http://example.com/code-x" in href, href
    assert "" not in href and "" not in href, href
    print("✓ 偏好编辑 / 保存守卫 / KB 重入确认 / 链接占位符")


def test_frontend_detail_fixes():
    """草稿合并 / 重命名待刷新 / 归档视图 / 行程重编辑与最新值。"""
    data = _run_harness("frontendDetailFixes")
    assert "你好" in data["merged"] and "草稿" in data["merged"], data
    assert data["restored"] == "你好"
    assert data["pending"]["pending"] is True and data["pending"]["loads"] == 0
    assert data["refreshed"]["pending"] is False and data["refreshed"]["loads"] == 1
    assert data["archived"]["show"] is False and data["archived"]["toggles"] == 1
    assert data["tripReclick"]["calls"] == 1, data["tripReclick"]
    assert data["tripReclick"]["destination"] == "用户改的目的地", (
        "拒绝确认后草稿必须保留"
    )
    assert data["tripReclickClean"] == 0, "未改动的重复点击不应弹确认"
    assert data["tripLatestView"] == "杭州", "刷新在途时回填最近一次保存值"
    display = data["prefDisplay"]
    assert display["known"] == "常住地", display
    assert display["constructorKey"] == "constructor", "原型链成员名必须按原键回退"
    assert display["toStringKey"] == "toString", display
    assert display["unknown"] == "custom_type", display
    agents = data["agentDisplay"]
    assert agents["constructorKey"] == "constructor", agents
    assert agents["protoKey"] == "__proto__", agents
    assert agents["upperConstructor"] == "Constructor", agents
    assert agents["known"] == "预算建议", agents
    assert agents["unknown"] == "Greeting_Agent", agents
    assert agents["intentsConstructor"] == "constructor", agents
    assert agents["intentsProtoList"] == "__proto__、toString、valueOf", agents
    assert agents["intentsObject"] == "constructor", agents
    assert agents["intentsKnown"] == "行程规划", agents
    assert agents["intentsV2"] == "预算建议、行李清单", (
        "v2 六个技能作为意图名同样显示中文"
    )
    assert agents["intentsV2Mixed"] == "行李清单、安全提醒", agents
    assert agents["intentsUnderscore"] == "预算建议", agents
    assert agents["foodPref"] == "美食偏好", agents
    assert "constructor" in agents["badge"], agents["badge"]
    assert "native code" not in agents["badge"], agents["badge"]
    pruned = data["pruned"]
    assert pruned["hotelHas"] is False, "权威快照里已缺席的类型必须回收合并基线"
    assert pruned["homeLatest"] == "北京", pruned
    assert data["prunedPut"] == ["锦江"], "已删除类型不能经合并基线复活"
    chips = data["degradedChips"]
    assert "短期记忆 · Redis（降级中）" in chips, chips
    assert any("已回退本地" in item for item in chips), chips
    assert data["themeDarkAttrs"] == {
        "label": "切换到浅色主题",
        "pressed": "true",
    }, data["themeDarkAttrs"]
    assert data["themeLightAttrs"] == {
        "label": "切换到深色主题",
        "pressed": "false",
    }, data["themeLightAttrs"]
    assert data["sidebarExpanded"] == "true", data["sidebarExpanded"]
    assert data["sidebarCollapsed"] == "false", data["sidebarCollapsed"]
    assert data["kbAnnounce"] == ["共 12 条，已显示 5 条"], data["kbAnnounce"]
    aria = data["ariaCurrent"]
    assert aria["renderActive"] == "page", aria
    assert aria["renderOther"] == "", aria
    assert aria["markActive"] == "page" and aria["markActiveClass"] is True, aria
    assert aria["markOther"] == "" and aria["markOtherClass"] is False, aria
    print("✓ 前端细节修复（草稿合并 / 待刷新 / 归档 / 行程重编辑）")


def test_user_switch_trip_preference_drafts():
    """切换用户前确认行程 / 偏好表单草稿。"""
    data = _run_harness("userSwitchFormsDraft")
    rejected = data["rejected"]
    assert rejected["confirmCalls"] == 1, rejected
    assert rejected["userId"] == "u1", rejected
    assert rejected["destination"] == "杭州" and rejected["pref"] == "汉庭", rejected
    accepted = data["accepted"]
    assert accepted["userId"] == "u2", accepted
    assert accepted["destination"] == "" and accepted["pref"] == "", accepted
    print("✓ 切换用户确认行程 / 偏好草稿")


def test_user_switch_chat_composer_draft():
    """聊天草稿与表单同口径：切换前确认，切换后清空；空输入不再静默回退。"""
    data = _run_harness("userSwitchComposer")
    rejected = data["rejected"]
    assert rejected["confirmCalls"] == 1, rejected
    assert rejected["userId"] == "u1", rejected
    assert rejected["composer"] == "A-DRAFT-SECRET", rejected
    accepted = data["accepted"]
    assert accepted["userId"] == "u2", accepted
    assert accepted["composer"] == "", accepted
    empty = data["empty"]
    assert empty["userId"] == "u3", empty
    assert any("请输入用户 ID" in toast for toast in empty["toasts"]), empty
    print("✓ 切换用户确认并清空聊天草稿")


def test_stored_invalid_user_id_falls_back_with_flag():
    """存储的非法用户 ID 回退 web_user 时记下被拒值（供启动提示）。"""
    data = _run_harness("storedUserFallback")
    assert data["userId"] == "web_user", data
    assert data["rejected"] == "con", data
    assert data["localLeft"] is None and data["sessionLeft"] is None, data
    print("✓ 非法存储用户 ID 回退并记录被拒值")


def test_delete_preference_late_response_keeps_new_user_baseline():
    """A 的偏好删除响应迟到且已切到 B：不能清掉 B 的合并基线。"""
    data = _run_harness("deletePreferenceLateResponse")
    assert data["user_id"] == "user-b", data
    assert data["latest"] == ["Rujia"], data
    assert data["status"] == ["Rujia"], data
    print("✓ 偏好删除迟到响应不污染新用户基线")


def test_trip_dedupe_unknown_outcome_refreshes():
    """行程去重删除超时 / 503：提示可能已删除、刷新并退出编辑。"""
    data = _run_harness("tripDedupeUnknown")
    for key in ("timeout", "partial503"):
        case = data[key]
        assert any("可能已删除部分行程" in toast for toast in case["toasts"]), case
        assert case["refreshed"] >= 1, case
        assert case["reset"] == 1, case
        assert case["editing"] is None, case
        assert case["button"] == "清理重复", case
    print("✓ 行程去重结果未知时刷新并复位")


def test_kb_pending_result_cleared_on_cancel():
    """评测进行中被清理动作作废后取消：结果条不能永久停在「评测中」。"""
    data = _run_harness("kbPendingCancel")
    assert "检索评测中" in data["duringEval"], data
    assert data["afterCancel"]["hidden"] is True, data
    assert data["final"]["hidden"] is True, data
    print("✓ 清理取消清掉被作废的评测进行中文案")


def test_search_failure_restores_previous_query():
    """搜索失败回滚到「已渲染查询」；被取代的失败不滚到未渲染词。"""
    data = _run_harness("sessionSearchFailure")
    single = data["single"]
    assert single["searchQuery"] == "old", single
    assert single["searchInput"] == "old", "搜索框可见词必须同步回滚"
    assert single["sessions"] == ["s-old"], single
    assert any("加载会话列表失败" in item for item in single["toasts"]), single

    # 被取代的重试：回滚目标是已渲染查询（old），晚到的成功被作废
    superseded = data["superseded"]
    assert superseded["searchQuery"] == superseded["loaded"] == "old", superseded
    assert superseded["sessions"] == ["s-old"], superseded

    assert data["moreBlocked"] is True, "状态与已渲染快照不一致时不能发分页请求"
    empty = data["emptyPage"]
    assert empty["total"] == 0, empty
    assert empty["count"] == 0, "服务端已无会话时陈旧行必须清掉"
    assert empty["offset"] == 0, empty
    print("✓ 搜索失败恢复已渲染查询（列表与分页不混入新查询）")


def test_history_renders_in_windows():
    """大历史首屏只渲染一个窗口，补批不请求网络、读完按钮消失。"""
    data = _run_harness("historyWindow")
    initial = data["initial"]
    assert initial["count"] == 200, initial
    assert initial["hasButton"] is True, initial
    assert "300" in initial["buttonText"], initial

    mid = data["afterFirst"]
    assert mid["count"] == 400, mid
    assert mid["hasButton"] is True and "100" in mid["buttonText"], mid

    done = data["afterSecond"]
    assert done["count"] == 500, done
    assert done["hasButton"] is False, done
    print("✓ 会话历史按窗口渲染并可补批")


def test_delete_last_turn_sends_turn_id():
    """删除最后一轮携带 client_turn_id：服务端据此精确匹配本轮。"""
    data = _run_harness("deleteTurn")
    assert data["turn_id"] == "turn-1", data
    assert data["expect"] == "问题", data
    assert data["removed"] is False, data
    print("✓ 删除最后一轮请求携带 turn_id")


def test_sse_stream_parsing_robustness():
    """CRLF 分帧、多行 data 与 data: null 都不能让流解析失效。"""
    events = _run_harness("sse")
    assert events == [
        {"type": "session", "session_id": "s"},
        {"type": "done", "reply": "ok"},
    ], events
    print("✓ SSE 解析兼容 CRLF / 多行 data，非对象帧被跳过")


def test_copy_fallback_cleans_up_and_restores_focus():
    """execCommand 抛错时隐藏 textarea 必须移除、焦点回到原元素。"""
    results = _run_harness("copy")
    assert results["removed"] == ["textarea"], results
    assert results["focus_restored"] == 1, results
    assert results["toasts"] == ["复制失败"], results
    print("✓ 复制回退异常时清理节点并恢复焦点")


def test_knowledge_duplicates_panel_states():
    """「查重复」按钮：无重复 / 有重复（截断提示）/ 失败三种状态文案。"""
    results = _run_harness("duplicates")
    assert results["empty"] == "没有重复内容的独立知识片段"
    assert results["groups"] == (
        "重复检查：3 组（共 7 条）：#3、#7（完全相同的内容）；#9"
        " · 其余 1 组未显示 · 确认后可在列表删除多余片段"
    ), results["groups"]
    assert results["error"] == "重复检查失败：网络抖动"
    assert results["button"] == "查重复", "结束后按钮文案必须复位"
    print("✓ 知识库重复检查面板状态")


def test_knowledge_dedupe_panel_states():
    """「清理重复」按钮：无重复 / 取消 / 执行（部分失败）/ 接口失败四种状态。"""
    results = _run_harness("dedupe")
    empty = results["empty"]
    assert empty["text"] == "没有重复片段可清理"
    assert empty["requests"] == 1, "无可清理项时只发 dry-run，不弹确认"
    assert empty["confirm_calls"] == 0

    cancel = results["cancel"]
    assert cancel["text"] == "没有重复片段可清理", (
        "取消确认不应覆盖之前的结果（此前是重复列表 / 空态）"
    )
    assert cancel["confirm_calls"] == 1
    assert cancel["requests"] == 2, "取消后不能再发删除请求"

    applied = results["applied"]
    assert applied["text"] == (
        "已清理 1 条重复片段 · 1 条已跳过（期间已删除或内容变化）"
        " · 1 条删除失败：#11（库内已有变化：计划 2 → 3）"
    )
    assert applied["warn"] is True, "有失败条目必须标黄"
    assert applied["hidden"] is False, "清理结果必须真实可见（结果条此前可能是 hidden）"
    assert applied["requests"] == 4, "dry-run + 删除各一次"
    assert applied["button"] == "清理重复"
    assert applied["editing"] is None, (
        "正在编辑的片段被清理后必须退出编辑态（否则保存永远 404）"
    )
    assert applied["submit"] == "添加片段", applied
    assert applied["chip_refreshes"] >= 1, "清理后知识库状态 chip 也要刷新"

    error = results["error"]
    assert error["text"] == "清理重复失败：boom"
    assert error["button"] == "清理重复"
    assert error["disabled"] is False, "失败后按钮必须恢复可点"

    stale = results["stale"]
    assert stale["refreshes"] == 1, (
        "删除期间其它动作抢走结果条时，列表仍必须刷新（已删除项不能继续显示）"
    )
    assert any("已清理 1 条重复片段" in text for text in stale["toasts"]), stale
    print("✓ 知识库重复清理面板状态（含并发动作占用结果条）")


def test_knowledge_actions_arbitrate_shared_result_bar():
    """评测 / 查重复共用结果条：迟到的旧响应不能覆盖新结果。"""
    results = _run_harness("arbitrate")
    assert results["after_duplicates"].startswith("重复检查：1 组"), results
    assert results["final_text"] == results["after_duplicates"], (
        "先发起、后返回的评测不能覆盖后发起的查重复结果"
    )
    assert results["eval_button"] == "检索评测"
    assert results["duplicates_button"] == "查重复"
    print("✓ 知识库工具栏动作结果条序号仲裁")


def test_trip_import_file_decoding_and_size_guard():
    """行程导入文件：UTF-8 / GBK 解码、超大文件不读取、导入中防重复提交。"""
    results = _run_harness("decode")
    assert results["utf8"] == "目的地,杭州"
    assert results["gbk"] == "目的地,上海", "GBK CSV 必须回退 gb18030 解码"
    assert results["utf16_bom"] == "目的地,上海", "UTF-16LE（BOM）必须按 UTF-16 解码"
    assert results["utf16_nobom"] == "origin,destination\n北京,上海\n", (
        "无 BOM 的 UTF-16 按 NUL 字节规律识别"
    )
    assert results["oversize_toasts"] == [
        "文件过大（上限 2 MB），请拆分后再导入"
    ]
    assert results["oversize_requests"] == 0, "超大文件不应读取或发请求"
    assert results["oversize_button"] == {"text": "导入行程", "disabled": False}
    assert results["pending_error"] is None
    assert results["busy"] == {"text": "导入中…", "disabled": True}
    assert results["busy_requests"] == 1, "导入进行中必须忽略重复选择"
    assert results["after_import"]["text"] == "导入行程"
    assert results["after_import"]["disabled"] is False
    assert results["after_import"]["toasts"][-1] == "已导入 1 条行程，跳过 60 条", (
        "结果 toast 的跳过数量同样要用 skipped_total"
    )
    assert results["after_import"]["confirm"] == (
        "将向用户 web_user 新增 1 条、更新 0 条行程，跳过 73 条。继续？\n\n"
        "跳过原因（前 2 条）：\n"
        "第 3 行：目的地为空\n"
        "第 7 行：出发日期格式应为 YYYY-MM-DD"
    ), "确认框的跳过数量必须用 skipped_total（列表最多 50 条），并展示前几条原因"
    urls = results["after_import"]["urls"]
    assert len(urls) == 2 and urls[0].endswith("dry_run=1"), urls
    assert "dry_run" not in urls[1], "正式写入不能带 dry_run"
    assert results["after_import"]["refresh_options"] == {"silentFailure": True}
    assert results["after_import"]["refresh_calls"] == 1, "成功后刷新一次概览"

    closed = results["closed"]
    assert closed["confirm_calls"] == 0, "面板关闭后不能再弹确认"
    assert closed["calls"] == 1 and closed["urls"][0].endswith("dry_run=1"), closed

    assert results["pinned_url"].endswith("user_id=user-a"), (
        "解码 / 请求期间切换用户，导入仍落在选择文件时的用户"
    )
    pinned_urls = results["pinned_urls"]
    assert len(pinned_urls) == 2
    assert pinned_urls[0].endswith("dry_run=1") and "user_id=user-a" in pinned_urls[0]
    assert "dry_run" not in pinned_urls[1] and "user_id=user-a" in pinned_urls[1]
    assert results["user_after"] == "user-b"
    pinned_toasts = results["pinned_toasts"]
    assert len(pinned_toasts) == 1, "切号说明必须与导入结果合并成一条提示"
    assert "已导入 1 条行程" in pinned_toasts[0], pinned_toasts
    assert "已切换用户：导入结果属于用户 user-a" in pinned_toasts[0], pinned_toasts
    assert results["cancel"]["calls"] == 1
    assert results["cancel"]["confirm_calls"] == 1
    assert results["cancel"]["last_toast"] == "已取消导入"
    assert results["cancel"]["urls"][0].endswith("dry_run=1"), (
        "取消场景只发过一次 dry-run 预览，不能已经写入"
    )
    assert results["char_limit"]["last_toast"] == (
        "文件过大（超过 50 万字符），请拆分后再导入"
    ), "字符数上限必须与服务端 50 万字符一致"
    assert results["char_limit"]["calls_delta"] == 0
    assert results["char_limit"]["button"] == {
        "text": "导入行程",
        "disabled": False,
    }
    print("✓ 行程导入文件解码 / 大小限制 / 用户固定 / 防重复提交")


def test_knowledge_eval_panel_states():
    """「检索评测」按钮：达标 / 低基线+告警 / 失败三种状态与标黄逻辑。"""
    results = _run_harness("eval")
    assert results["ok_text"] == (
        "检索评测：30 个问题 · hit@1 64% · hit@3 93% · hit@5 100% · MRR 0.80"
        " · 未命中 1 个：「住宿标准」"
    ), results["ok_text"]
    assert results["ok_warn"] is False, "达标时不应标黄"
    assert results["ok_button"] == "检索评测", "结束后按钮文案必须复位"

    assert "hit@5 60%" in results["low_text"], results["low_text"]
    assert "低于 80% 基线" in results["low_text"]
    assert "共享锁不可用" in results["low_text"], "告警文案必须展示"
    assert results["low_warn"] is True, "低于基线 / 有告警时必须标黄"

    assert "首次使用需加载向量模型" in results["pending"], results["pending"]
    assert results["timeout"] == 600000, (
        "冷进程评测可超过 120s：默认超时会让服务端仍持锁时前端先报失败"
    )

    assert results["error"] == "评测失败：服务暂不可用"
    assert results["error_button"] == "检索评测"
    assert results["error_busy"] is None, "失败后 aria-busy 必须移除"
    assert results["timeout_text"] == (
        "评测结果未知：服务端可能仍在评测，请稍后再试"
    ), results["timeout_text"]
    assert results["lock_text"] == (
        "评测仍在进行中：已有检索评测在运行，请等待当前评测完成后再试"
    ), results["lock_text"]
    print("✓ 检索评测面板状态")


def test_knowledge_eval_result_marked_stale_after_kb_write():
    """知识库写入成功后，仍展示的旧评测指标必须标注已变更；查重复占用时不误标。"""
    results = _run_harness("kbEvalStale")
    assert "hit@5 100%" in results["eval_text"], results["eval_text"]
    assert "知识库已变更" not in results["eval_text"]
    assert results["after_delete"] == (
        f"{results['eval_text']} · 知识库已变更，建议重新评测"
    ), results["after_delete"]
    assert results["reeval_text"] == results["eval_text"], (
        "重新评测后应恢复展示最新指标"
    )
    assert results["after_add"] == (
        f"{results['reeval_text']} · 知识库已变更，建议重新评测"
    ), results["after_add"]
    assert results["after_dedupe_delete"] == results["dedupe_text"], (
        "查重复占用结果条时不能把评测失效标注写到重复检查结果上"
    )
    print("✓ 知识库变更后评测结果标注已失效")


def test_session_html_export_uses_full_server_endpoint():
    """面板「导出对话（HTML）」走服务端完整会话（不克隆窗口化 DOM）。"""
    results = _run_harness("sessionExportHtml")
    downloads = results["downloads"]
    assert len(downloads) == 1, downloads
    url = downloads[0]["url"]
    assert "/api/sessions/s1/export?" in url, url
    assert "format=html" in url, url
    assert "user_id=u1" in url, url
    assert downloads[0]["filename"] == "aligo_s1.html"
    assert results["toasts"] == ["HTML 已导出"]
    print("✓ 会话 HTML 导出走服务端完整会话接口")


def test_trips_export_button_uses_filtered_ics_endpoint():
    """「导出行程」按展开视图的关键词 / 状态筛选走 format=ics。"""
    results = _run_harness("tripsExport")
    filtered = results["filtered"]
    assert len(filtered) == 1, filtered
    url = filtered[0]["url"]
    assert url.startswith("/api/trips/export?"), url
    assert "format=ics" in url, url
    assert "q=%E4%B8%8A%E6%B5%B7" in url, "关键词筛选必须随导出提交"
    assert "status=past" in url, "状态筛选必须随导出提交"
    assert "today=" in url, "状态筛选需带浏览器本地日期（与徽标同口径）"
    assert "user_id=u-trips" in url
    assert filtered[0]["filename"] == "aligo_trips.ics"

    collapsed = results["collapsed"][-1]
    assert "format=ics" in collapsed["url"], collapsed
    assert "q=" not in collapsed["url"] and "status=" not in collapsed["url"], (
        "收起视图不带筛选（与 CSV / HTML 导出同口径）"
    )
    print("✓ 导出行程按钮按筛选走 format=ics")


def test_kb_dedupe_unknown_outcome_refreshes():
    """清理重复超时（结果未知）：提示可能已删除并刷新列表。"""
    results = _run_harness("kbDedupeUnknownOutcome")
    assert "可能已部分或全部删除" in results["text"], results
    assert results["refreshes"] == 1
    assert results["doc_refreshes"] == 1
    assert results["button"] == "清理重复"
    print("✓ 清理重复结果未知时提示并刷新")


def test_kb_user_switch_warns_on_unsaved_draft():
    """切换用户前确认知识表单草稿；拒绝保留草稿，确认后清空。"""
    results = _run_harness("kbUserSwitchDraft")
    rejected = results["rejected"]
    assert rejected["confirmCalls"] == 1, rejected
    assert rejected["userId"] == "u1", rejected
    assert rejected["draft"] == "未保存的知识草稿", rejected
    accepted = results["accepted"]
    assert accepted["userId"] == "u2", accepted
    assert accepted["draft"] == "", accepted
    print("✓ 切换用户确认未保存知识草稿")


def test_trip_export_quality_toasts():
    """行程导出：返程截断 / 跳过 / 回导会被跳过的数据合并成一次可见提示。"""
    results = _run_harness("tripExportQuality")
    toasts = results["toasts"]
    assert len(toasts) == 1, toasts
    assert "缺少出发日期" in toasts[0], toasts
    assert "出发日期无法解析" in toasts[0], "缺失与无法解析分开提示"
    assert "返程早于出发日期" in toasts[0], toasts
    assert "重复 UID" in toasts[0] and "trips-dedupe" in toasts[0], toasts
    assert "返程日期无法解析" in toasts[0] and "单日" in toasts[0], toasts
    assert "会被跳过" in toasts[0], toasts
    assert "5000 条行程" in toasts[0] and "JSON" in toasts[0], toasts
    assert results["quiet"] == [], results["quiet"]
    print("✓ 行程导出质量提示合并为一次 toast")


def test_session_export_unassigned_notice():
    """会话合集导出排除无归属消息：响应头计数要提示完整备份入口。"""
    results = _run_harness("sessionExportUnassigned")
    warned = results["warned"]
    assert len(warned) == 1, warned
    assert "另有 2 条无会话归属" in warned[0], warned
    assert "导出 JSON" in warned[0], warned
    assert results["quiet"] == [], results["quiet"]
    print("✓ 会话合集导出提示无归属消息未包含")


def test_trip_import_ics_preview_labels_and_timezone():
    """ICS 预览按事件序号标注、warnings 透传、请求体带浏览器时区。"""
    results = _run_harness("tripImportIcsPreview")
    message = results["confirm"]
    assert "事件 2：缺少或非法的 DTSTART" in message, message
    assert "事件 3：缺少目的地（SUMMARY 为空）" in message, message
    assert "第 2 行" not in message, "ICS 不能把事件序号标成物理行号"
    assert "条记录请核对" in message, message
    body = results["bodies"][0]
    assert body["content"], body
    assert isinstance(body.get("timezone"), str) and body["timezone"], body
    print("✓ ICS 导入预览按事件标注并上报时区")


def test_trips_dedupe_panel_flow():
    """面板「清理重复」：空 / 取消 / 执行三种路径的请求与提示。"""
    results = _run_harness("tripsDedupe")

    empty = results["empty"]
    assert empty["urls"] == ["/api/trips/dedupe"], empty
    assert empty["methods"] == ["POST"]
    assert empty["bodies"] == [{"user_id": "u-dedupe", "dry_run": True}], empty
    assert empty["contentTypes"] == ["application/json"], (
        "去重是破坏性操作，必须走 JSON body（跨站表单发不出）"
    )
    assert empty["confirmCalls"] == 0, "没有重复时不弹确认"
    assert empty["toasts"] == ["没有重复行程可清理"]
    assert empty["refreshed"] == 0
    assert empty["button"] == {"text": "清理重复", "disabled": False}

    ambiguous = results["ambiguous"]
    assert ambiguous["urls"] == ["/api/trips/dedupe"], ambiguous
    assert ambiguous["confirmCalls"] == 0, "有歧义时不弹确认"
    assert ambiguous["toasts"] and "无法自动清理" in ambiguous["toasts"][0], (
        ambiguous,
        "只有歧义 id 时不能提示「没有重复行程可清理」",
    )
    assert ambiguous["refreshed"] == 0
    assert ambiguous["button"] == {"text": "清理重复", "disabled": False}

    cancel = results["cancel"]
    assert cancel["urls"] == ["/api/trips/dedupe"], "取消确认后不能再发删除请求"
    assert cancel["bodies"][0]["dry_run"] is True
    assert cancel["confirmCalls"] == 1
    assert "2 条重复行程" in cancel["confirmMessage"]
    assert cancel["toasts"] == ["已取消清理重复行程"]
    assert cancel["refreshed"] == 0
    assert cancel["button"] == {"text": "清理重复", "disabled": False}

    applied = results["applied"]
    assert applied["urls"] == ["/api/trips/dedupe", "/api/trips/dedupe"], applied
    assert applied["methods"] == ["POST", "POST"]
    assert applied["bodies"][0] == {"user_id": "u-dedupe", "dry_run": True}
    assert applied["bodies"][1] == {"user_id": "u-dedupe", "dry_run": False}, (
        "正式执行必须显式 dry_run=false（服务端默认只预览）"
    )
    assert applied["contentTypes"] == ["application/json", "application/json"]
    assert applied["toasts"] == ["已清理 2 条重复行程"]
    assert applied["refreshed"] == 1, "执行成功后刷新一次数据概览"
    assert applied["button"] == {"text": "清理重复", "disabled": False}

    # 有可清理重复、同时存在歧义 id：确认与成功提示都必须说明残留
    mixed = results["mixed"]
    assert "无法自动清理" in mixed["confirmMessage"], mixed
    assert any("无法自动清理" in toast for toast in mixed["toasts"]), mixed
    assert "已清理 1 条重复行程" in mixed["toasts"][0], mixed

    draft = results["draft"]
    assert "未提交内容" in draft["confirmMessage"], (
        "清理会退出编辑并清空表单，有草稿时必须在确认框里说明",
        draft,
    )
    assert draft["toasts"] == ["已清理 2 条重复行程"]
    print("✓ 行程去重面板（空 / 取消 / 执行）")


def test_startup_stale_session_not_used_after_failed_click():
    """初始化期间的用户点击失败时，不能把下一条消息写进从未展示的旧会话。"""
    results = _run_harness("initStale")
    assert results["ready"] is True, results
    assert results["sessionId"] is None, results
    assert results["stored"] is None, results
    assert results["welcomeShown"] >= 1, results
    print("✓ 启动恢复被点击作废后清掉未展示的旧会话")


def test_send_message_http_error_not_connection_interruption():
    """服务端明确返回 4xx/5xx 时不当成连接中断：不对账、不标记连接异常。"""
    results = _run_harness("httpError")
    for case in ("rateLimited", "unavailable"):
        data = results[case]
        assert data["reconcileCalls"] == [], data
        assert data["healthText"] != "连接异常", data
        assert data.get("healthClass") != "health err", data
        # 本轮必然未落库：输入框已被清空，必须把提问放回草稿，否则切走
        # 会话后正文只剩会随消息区重建消失的临时气泡
        assert data["input"] == "你好", data
        # 提问与错误气泡已移除（原因用 toast 展示）：留在界面会让直接
        # 回车重发出现两条相同的提问气泡
        assert data["users"] == 0, data
        assert any("请求过于频繁" in t or "正在进行" in t for t in data["toasts"]), data
        # 原因不能只在 2 秒 toast 里：保留可回看、可播报的持久错误块
        errors = data.get("turnErrors") or []
        assert len(errors) == 1, data
        assert (
            "请求过于频繁" in errors[0]["bubble"] or "正在进行" in errors[0]["bubble"]
        ), errors
        assert errors[0]["tracing"] is False, errors
    resend = results["resendRateLimited"]
    assert resend["afterResend"]["users"] == 1, resend
    # 新回合开始即清除上一轮的错误块
    assert resend["afterResend"]["turnErrors"] == 0, resend
    print("✓ HTTP 错误不再触发停止对账 / 连接异常，重发不重复气泡")


def test_busy_send_shows_feedback():
    """生成中按 Enter：不静默吞掉，提示可播报且草稿不丢。"""
    results = _run_harness("a11yRound")
    busy = results["busy"]
    assert busy["toasts"] == ["请等待当前回复完成"], busy
    assert busy["fetchCalls"] == 0, busy
    assert busy["inputKept"] == "草稿", busy
    empty = results["empty"]
    assert empty["toasts"] == [], empty
    assert empty["fetchCalls"] == 0, empty
    print("✓ 生成中发送给出反馈，空消息仍静默")


def test_form_hidden_and_composer_focus_restore():
    """表单隐藏 / 发送移除按钮后的焦点只在落空时回补，不抢用户焦点。"""
    results = _run_harness("a11yRound")
    form = results["formFocus"]
    assert form["inside"] == ["fallback"], form
    assert form["body"] == ["fallback"], form
    assert form["other"] == [], form
    composer = results["composerFocus"]
    assert composer["body"] == 1, composer
    assert composer["button"] == 0, composer
    assert composer["modal"] == 0, composer
    print("✓ 表单 / 发送后的焦点回补不抢焦点")


def test_history_heading_and_list_summary():
    """侧栏分组 h3 有 sr-only h2 上级标题，列表摘要进入 live region。"""
    results = _run_harness("a11yRound")
    heading = results["historyHeading"]
    assert heading["tag"] == "H2", heading
    assert heading["srOnly"] is True, heading
    assert heading["text"] == "对话列表", heading
    assert heading["groupHeadings"] and all(tag == "H3" for tag in heading["groupHeadings"]), heading
    assert heading["status"] == "共 2 条会话，已显示 2 条", heading
    print("✓ 侧栏标题层级与列表摘要")


def test_history_empty_state_when_all_archived():
    """全部会话已归档：空态文案与「已归档（N）」一致，可见与播报同口径。"""
    data = _run_harness("historyEmptyArchived")
    all_archived = data["all_archived"]
    assert "未归档" in all_archived["text"], all_archived
    assert "3" in all_archived["text"], all_archived
    assert all_archived["status"] == all_archived["text"], all_archived
    assert data["no_archived"]["text"] == "还没有历史对话", data
    assert data["search"]["text"] == "没有匹配的对话", data
    assert data["archived_view"]["text"] == "还没有归档的会话", data
    refreshed = data["count_refresh"]
    assert refreshed["signatureChanged"] is True, (
        "仅归档计数变化也必须改变渲染签名"
    )
    assert "已归档 1 条" in refreshed["text"], refreshed
    assert refreshed["status"] == refreshed["text"], refreshed
    assert refreshed["chip"] == "已归档（1）", refreshed
    print("✓ 全部归档时空态文案与播报一致（含仅计数变化）")


def test_sse_eof_tail_frame_is_dispatched():
    """EOF 落在帧尾空行前：完整 data: 帧仍要派发，半帧解析失败被忽略。"""
    results = _run_harness("sseEof")
    assert results["noBlank"] == [{"type": "done", "reply": "tail"}], results
    assert results["truncated"] == [], results
    assert results["withBlank"] == [{"type": "done", "reply": "ok"}], results
    print("✓ SSE EOF 尾帧补发（半帧不误派发）")


def test_replay_error_clears_transient_and_reconciles():
    """幂等回放 error（persisted=true）：提问不标临时，并登记停止对账刷新历史。"""
    data = _run_harness("replayError")
    assert data["transient"] != "1", data
    assert len(data["reconcileCalls"]) == 1, data
    call = data["reconcileCalls"][0]
    assert call["sessionId"] == "s1", call
    assert call["message"] == "重放提问", call
    assert call["turnId"], call
    assert call["reason"] == "上一请求已处理", call
    # 登记被 flush 消费（桩替代了包装层，pending 由真实 forget 清理；这里
    # 只验证对账被触发，登记保留语义不算本用例范围）
    assert data["pending"] in (0, 1), data
    print("✓ 幂等回放 error 清除临时标记并对账刷新历史")


def test_startup_does_not_override_user_session_click():
    """初始化期间的会话恢复不能作废用户已点击打开的会话。"""
    results = _run_harness("startup")
    restore = results["restore"]
    assert [item[0] for item in restore["opened"]] == ["saved-session"]
    assert restore["ready"] is True

    clicked = results["user_clicked"]
    assert [item[0] for item in clicked["opened"]] == ["clicked-session"], (
        "用户已在启动期间点开会话时，init 不能再按启动快照恢复旧会话"
    )
    assert clicked["ready"] is True
    print("✓ 启动恢复不覆盖用户点击")


def test_panel_fixes_cursor_stale_session_and_import_batches():
    """会话游标前进、幽灵会话移除、知识导入分批与字节预算。"""
    data = _run_harness("panelFixes")

    cursor = data["sessions_cursor"]
    assert "offset=50" in cursor["first_url"], cursor
    assert "offset=100" in cursor["second_url"], cursor
    assert "offset=0" in cursor["third_url"], "空页需按已加载数量从 0 重取整窗"
    assert cursor["offset"] == 75, cursor
    assert cursor["count"] == 75, cursor

    stale = data["stale_session"]
    assert stale["sessions"] == 0, stale
    assert stale["sessionId"] == "keep", stale
    assert any("已不存在" in item for item in stale["toasts"]), stale

    batches = data["kb_batches"]
    assert batches["total"] == 25000, batches
    assert batches["batch_count"] > 1, batches
    assert batches["max_batch"] <= 200, batches

    group_batches = data["kb_group_batches"]
    assert sum(len(batch) for batch in group_batches) == 4, group_batches
    for batch in group_batches:
        if "a" in batch:
            assert "c" in batch and "d" in batch, group_batches

    errors = data["kb_errors"]
    assert errors["oversize"], errors
    assert errors["huge_group"], errors
    print("✓ 面板修复：会话游标 / 幽灵会话 / 知识导入分批")


def test_reconcile_confirms_after_open_session():
    """停止对账：openSession 后以最新数据确认，迟到的落库不再误报未保存。"""
    data = _run_harness("reconcile")
    late = data["persistedLate"]
    assert late["input"] == "", late
    assert late["toasts"] == [], late
    # 最终确认发现落后再刷一次（openSession）保证界面包含刚落库的一轮
    assert late["open_calls"] == 2, late
    # 对账轮询用 5 秒短超时（默认 120 秒会让 ~12 秒判定期在挂起时失效），
    # 最终确认容忍慢响应用 15 秒
    assert late["timeouts"] and all(
        value == 5000 for value in late["timeouts"][:-1]
    ), late
    assert late["timeouts"][-1] == 15000, late

    missing = data["stillMissing"]
    assert missing["input"] == "你好", missing
    assert any("暂未确认保存结果" in item for item in missing["toasts"]), missing
    assert all(value == 5000 for value in missing["timeouts"][:-1]), missing
    assert missing["timeouts"][-1] == 15000, missing

    # 最终确认请求超时 / 失败：结果未知，不能把提问塞回输入框诱导重发
    confirm_failed = data["confirmFailed"]
    assert confirm_failed["input"] == "", confirm_failed
    assert any(
        "暂未确认保存结果" in item for item in confirm_failed["toasts"]
    ), confirm_failed

    # 判定期内始终拿不到有效响应：同样只提示、不回填输入框
    all_failed = data["allFailed"]
    assert all_failed["input"] == "", all_failed
    assert all_failed["open_calls"] == 0, all_failed
    assert any("暂未确认保存结果" in item for item in all_failed["toasts"]), (
        all_failed
    )

    # 判定期内曾拿到有效历史、仅最后一次轮询失败：按已确认未落库回填
    last_poll_failed = data["lastPollFailed"]
    assert last_poll_failed["input"] == "你好", last_poll_failed
    assert any(
        "暂未确认保存结果" in item for item in last_poll_failed["toasts"]
    ), last_poll_failed

    # 对账期间用户点击了其它会话：不能把旧提问写进当前输入框
    interleaved = data["interleaved"]
    assert interleaved["input"] == "", interleaved
    assert interleaved["toasts"] == [], interleaved
    # 登记必须保留：token 被额外推进时返回 deferred，不能清掉待恢复提问
    assert interleaved["pending"] == 1, interleaved
    print("✓ 停止对账按最终确认结果判定是否保存")


def test_kb_search_state_machine():
    """知识库搜索：429 保留列表并隐藏加载更多、回车可重试、合成期不请求。"""
    data = _run_harness("kbSearchFlow")
    foo = data["fooState"]
    assert foo["items"] == 20, foo
    assert foo["moreHidden"] is False, foo

    limited = data["after429"]
    assert limited["items"] == 20, "429 不能清空已有结果"
    assert limited["moreHidden"] is True, "条件与列表不一致时不能显示加载更多"
    assert any("过于频繁" in item for item in limited["toasts"]), limited
    assert data["moreBlocked"] is True, "不一致状态下点加载更多不能发请求"
    notice = limited["notice"]
    assert notice["hidden"] is False, "旧结果必须标注属于上次筛选"
    assert "上次" in notice["text"], notice

    retried = data["afterRetry"]
    assert retried["query"] == retried["loaded"] == "bar", retried
    assert retried["items"] == 1, retried
    assert retried["noticeHidden"] is True, "重试成功后「上次结果」提示必须消失"

    assert data["composeBlocked"] is True, "输入法合成期间按回车不能发请求"
    assert "q=baz" in data["composedUrl"], data
    print("✓ 知识库搜索状态机（429 / 分页对齐 / 重试 / 输入法）")


def test_kb_load_more_reconciles_total_drift():
    """知识库加载更多：total 漂移 / 同 total 窗口后移时整窗重取，
    按钮显隐同时看条目数（否则列表仍缺项却隐藏按钮）。"""
    data = _run_harness("kbPaginationDrift")
    assert data["initialHidden"] is False, data
    drift = data["afterDrift"]
    assert drift["total"] == 51 and drift["items"] == 20, drift
    assert drift["offset"] == 20, "漂移后不能按旧游标前进，应整窗重取"
    assert drift["hidden"] is False, "20/51 时加载更多必须可见"
    assert "offset=0" in data["driftUrl"], data
    shift = data["afterShift"]
    assert shift["total"] == 40 and shift["items"] == 20, shift
    assert shift["offset"] == 20, "同 total 窗口后移后应整窗重取"
    assert shift["hidden"] is False, shift
    assert data["partialHidden"] is False, (
        "offset 到 total 但条目不足时按钮不能隐藏"
    )
    assert data["fullHidden"] is True, "条目已满时才隐藏按钮"
    print("✓ 知识库加载更多对账 total 漂移并兜底按钮显隐")


def test_error_semantics_and_recovery_r111():
    """错误语义与失败恢复跨层一致性的前端部分（第 111 轮复审）。"""
    data = _run_harness("errorSemanticsR111")

    # getJSON 透传机器可读错误码与部分成功头
    parsed = data["getJSON"]
    assert parsed["threw"] is True and parsed["status"] == 409, parsed
    assert parsed["code"] == "capacity", parsed
    assert parsed["partial"] is True, parsed
    assert parsed["created"] == 3 and parsed["removed"] is None, parsed

    # 知识保存 409 细分：容量上限不提示「重新编辑」
    for key in ("kbCapacityNew", "kbCapacityEdit"):
        item = data[key]
        assert "重新编辑" not in item["toasts"][0], item
        assert "先删除" in item["toasts"][0], item
        assert item["refreshes"] == 1, item
    conflict = data["kbConflictEdit"]
    assert "可取消后重新编辑" in conflict["toasts"][0], conflict

    # 偏好行内保存容量 409：编辑器与草稿保留，不按并发冲突关闭
    pref = data["prefCapacity"]
    assert pref["closed"] == 0, pref
    assert pref["refreshes"] == 0, pref
    assert pref["value"] == "汉庭、锦江", "用户已编辑内容不能丢失"

    # 404 幽灵行：本地移除、计数校正、静默刷新
    for key in ("pin404", "archive404"):
        item = data[key]
        assert item["ids"] == ["B"], item
        assert item["total"] == 1 and item["offset"] == 1, item
        assert item["loads"] == 1, "应触发一次对账刷新"
        assert "已从列表移除" in item["toasts"][0], item
    assert data["archive404"]["archivedCount"] == 0, "归档计数要同步"
    renamed = data["rename404"]
    assert renamed["ids"] == ["s2"] and renamed["inputRemoved"] is True, renamed
    assert "已从列表移除" in renamed["toasts"][0], renamed

    # 删除成功路径的视图守卫：新查询列表不含该行时不得递减计数
    after_change = data["deleteAfterViewChange"]
    assert after_change["ids"] == ["X", "Y", "Z"], after_change
    assert after_change["total"] == 3 and after_change["offset"] == 3, after_change
    same_view = data["deleteSameView"]
    assert same_view["ids"] == ["B"], same_view
    assert same_view["total"] == 1 and same_view["offset"] == 1, same_view

    # 搜索框清空后回车：失败按 keepCleared 处理
    enter = data["enterCleared"]
    assert enter["calls"] == [
        {"query": "", "keepCleared": True, "reset": True}
    ], enter

    # 行程去重成功后的本地对账：幽灵行不再残留
    dedupe = data["tripDedupe"]
    assert dedupe["tripIds"] == ["trip_1", "trip_3"], dedupe
    assert dedupe["allIds"] == ["trip_1", "trip_3"], dedupe
    assert dedupe["count"] == 2 and dedupe["allTotal"] == 2, dedupe
    assert dedupe["refreshes"] == 1, dedupe

    # 计划含同 trip_id 多副本：跳过本地移除，不能抹掉服务端保留行
    same_id = data["tripDedupeSameId"]
    assert same_id["tripIds"] == ["trip_1", "trip_2", "trip_2", "trip_2"], same_id
    assert same_id["allIds"] == ["trip_1", "trip_2", "trip_2", "trip_2"], same_id
    assert same_id["count"] == 4 and same_id["allTotal"] == 4, same_id
    assert same_id["refreshes"] == 1, "仍要触发收尾刷新对账"

    # 部分成功响应头：文案被改也按部分写入对账并刷新
    partial = data["partialImportHeader"]
    assert "不同的文案" in partial["toasts"][0], partial
    assert partial["refreshes"] == 1, "部分写入必须触发收尾刷新"
    print("✓ 错误语义与失败恢复前端部分（409 / 404 / 视图守卫 / 去重对账）")


def test_download_suppresses_concurrency_and_times_out():
    """下载：并发点击被抑制；服务端挂起时 abort 超时并在结束后复位。"""
    data = _run_harness("downloadGuards")
    assert data["second"] is False, data
    assert any("仍在进行中" in item for item in data["toasts"]), data
    assert data["firstResult"] is False, data
    assert any("下载超时" in item for item in data["toasts"]), data
    # 超时后守卫复位：同一 URL 可以重新下载
    assert data["third"] is True, data
    assert data["calls"] == 2, data
    print("✓ 下载并发抑制与超时复位")


def test_retry_checks_turn_persisted_first():
    """重试前按 client_turn_id 确认已落库：已保存则刷新历史、不再重发。"""
    data = _run_harness("retryGuard")
    persisted = data["persisted"]
    assert persisted["sent"] == [], persisted
    assert persisted["opened"] == 1 and persisted["removed"] == 1, persisted
    assert any("已保存" in item for item in persisted["toasts"]), persisted
    assert persisted["timeout"] == 15000, persisted

    missing = data["missing"]
    assert missing["sent"] == ["你好"], missing
    assert missing["opened"] == 0, missing
    assert missing["timeout"] == 15000, missing

    unknown = data["unknown"]
    assert unknown["sent"] == [], "探针失败时不能重发（可能二次落库）"
    assert unknown["removed"] == 0, unknown
    assert any("无法确认" in item for item in unknown["toasts"]), unknown
    print("✓ 重试前检查本轮是否已落库（避免重复问答）")


def test_session_refresh_keeps_expanded_list():
    """刷新会话列表不能把「加载更多」展开的条数截回单页上限。"""
    data = _run_harness("sessionRefresh")
    assert data["count"] == 250, data
    assert data["offset"] == 250, data
    # 刷新按已加载数量一次取回整窗，不再按 200 一页串行补取
    assert "limit=250" in data["first_url"], data
    assert data["pending_requests"] == 0, data
    print("✓ 会话列表刷新一次取回已展开数量")


def test_session_refresh_paginated_failure_keeps_old_list():
    """补页失败时不提交新查询的半截数据，查询词与列表一起回滚。"""
    data = _run_harness("sessionSearchR67")
    assert data["returned"] is False, data
    assert data["count"] == 250, data
    assert data["first_id"] == "old-0", data
    assert data["searchQuery"] == "", data
    assert data["loadedQuery"] == "", data
    assert "q=q2" in data["second_url"], data
    print("✓ 会话补页失败保留旧列表并回滚查询词")


def test_session_refresh_skipped_while_search_loading():
    """在途搜索期间，回合结束的后台刷新不抢占 requestId。"""
    data = _run_harness("sessionRefreshGuard")
    assert data["queued_before"] == 1, data
    assert data["queued_after"] == 1, data
    assert data["in_flight"]["searchQuery"] == "q2", data
    assert data["in_flight"]["loading"] is True, data
    print("✓ 在途搜索期间后台刷新不抢占请求")


def test_session_keep_cleared_failure_shows_empty_state():
    """有意清空过滤视图后的刷新失败：不回滚旧视图，显示失败空态。"""
    data = _run_harness("sessionKeepCleared")
    assert data["returned"] is False, data
    assert data["count"] == 0, data
    assert data["loaded"] is None, data
    assert data["archived"] is False, data
    assert "加载会话列表失败" in data["html"], data
    print("✓ 清空视图刷新失败显示空态而非回滚旧词")


def test_archive_refresh_keeps_expanded_window():
    """归档收尾刷新与置顶 / 重命名同口径，不把展开窗口截回首屏 50 条。"""
    data = _run_harness("archiveRefreshWindow")
    assert "limit=250" in data["url"], data
    assert data["count"] == 250, data
    assert data["offset"] == 250, data
    print("✓ 归档后刷新保留已展开的会话窗口")


def test_open_session_confirms_pending_edit():
    """切换会话时正在编辑的草稿要确认；取消则不发请求。"""
    data = _run_harness("editGuard")
    assert data["blocked"]["asked"] == 1, data
    assert data["blocked"]["queued"] == 0, data
    assert data["allowedQueued"] == 1, data
    print("✓ 切换会话前确认丢弃编辑草稿")


def test_chat_done_persisted_signal():
    """落库被墓碑否决：done(persisted=false) 标记提问为临时并切回新对话。"""
    data = _run_harness("chatPersisted")
    veto = data["veto"]
    assert veto["sessionId"] is None, veto
    assert veto["storedSession"] is None, veto
    assert veto["transient"] == "1", veto
    assert veto["finished"] == 1 and veto["reply"] == "回答", veto
    assert any("未保存" in item for item in veto["toasts"]), veto

    ok = data["ok"]
    assert ok["transient"] is None, "正常落库要清除临时标记"
    assert ok["veto_helper"] == "1", "persisted=false 的 done 仍要保留临时标记"
    assert ok["stopped"] == "1", "停止 / 失败的回合必须保留临时标记"
    print("✓ 聊天 done 事件透传落库状态（未保存 / 正常）")


def test_knowledge_import_skip_summary_distinguishes_conflicts():
    """导入跳过摘要区分「已存在 / 无效 / 布局冲突未导入」。"""
    data = _run_harness("kbImportSummary")
    assert data["conflict"] == "（跳过 2 条：2 条布局冲突未导入）", data
    mixed = data["mixed"]
    assert "1 条已存在" in mixed and "2 条无效" in mixed, mixed
    assert "3 条布局冲突未导入" in mixed, mixed
    assert data["none"] == "", data
    assert data["legacy"] == "（跳过 2 条：2 条已存在）", data
    print("✓ 知识导入跳过摘要区分布局冲突")


def test_knowledge_import_all_invalid_reports_unrecovered():
    """全部条目无效（无预览路径）：toast 与 CLI 同结论「备份未能恢复」。"""
    data = _run_harness("kbImportAllInvalid")
    assert data["imports"] == 1, data
    toasts = data["toasts"]
    assert any("备份未能恢复" in item for item in toasts), toasts
    assert any("2 条无效" in item for item in toasts), toasts
    print("✓ 知识导入全部无效时提示备份未能恢复（与 CLI 同口径）")


def test_knowledge_shared_disclosure_in_confirmations():
    """知识库全局共享：导入 / 删除 / 清理重复确认必须披露跨账号影响。"""
    data = _run_harness("kbSharedDisclosure")
    for key in ("import_confirm", "delete_confirm", "dedupe_confirm"):
        texts = data[key]
        assert texts, (key, data)
        assert all("知识库为所有账号共享" in text for text in texts), (key, texts)
    print("✓ 知识库共享披露出现在导入 / 删除 / 去重确认")


def test_knowledge_delete_legacy_parts_without_group():
    """旧版多分片（有 parts 无 group）单条删除：不能带 group=1（服务端 400）。"""
    data = _run_harness("kbDelete")
    assert data["legacy_url"] == "/api/knowledge/documents/7", data
    assert data["legacy_toasts"][-1].startswith("已删除该分片"), data
    assert "旧版多分片" in data["legacy_toasts"][-1], data
    assert data["group_url"] == "/api/knowledge/documents/8?group=1", data
    assert data["group_toasts"][-1] == "已删除整组分片", data
    assert data["single_url"] == "/api/knowledge/documents/9", data
    assert data["single_toasts"][-1] == "知识片段已删除", data
    print("✓ 旧版多分片删除不再带 group=1")


def test_knowledge_group_delete_syncs_local_rows_on_refresh_failure():
    """整组删除后刷新失败：同组分片本地移除，总数按 count 递减（无幽灵行）。"""
    data = _run_harness("kbDeleteGroupGhost")
    removed = dict(data["removed"])
    assert removed == {"10": True, "9": True, "8": True, "5": False}, data
    assert data["items"] == [5], data
    assert data["total"] == 1, data
    assert data["offset"] == 1, "本地删除后游标要随已渲染前缀回收"
    assert data["note"] == "共 1 条，已显示 1 条", data
    print("✓ 整组删除本地同步同组分片（刷新失败无幽灵行）")


def test_kb_dedupe_success_removes_rows_locally():
    """清理重复成功但刷新失败：已删除行本地移除、计数同步，未删行保留。"""
    data = _run_harness("kbDedupeLocalRemoval")
    removed = dict(data["removed"])
    assert removed == {"3": False, "2": True, "1": True}, data
    assert data["items"] == [3], data
    assert data["total"] == 1, data
    assert data["offset"] == 1, "去重本地移除后游标要随已渲染前缀回收"
    assert data["note"] == "共 1 条，已显示 1 条", data
    assert "已清理 2 条" in data["result"], data
    print("✓ 清理重复后本地移除已删行（刷新失败仍可操作）")


def test_user_backup_import_rejects_non_utf8():
    """面板恢复备份：GBK 等非 UTF-8 文件必须提示另存，不能静默损坏后导入。"""
    data = _run_harness("userBackupDecode")
    assert any("UTF-8" in toast for toast in data["gbk_toasts"]), data
    assert data["gbk_requests"] == 0, "解码失败不能发起导入请求"
    # 读取期间切换用户：取消恢复，不弹确认、不发请求
    assert any("用户已切换" in toast for toast in data["switch_toasts"]), data
    assert data["switch_requests"] == 0, "身份已切换不能继续导入"
    print("✓ 备份恢复拒绝非 UTF-8 文件")


def test_user_backup_restore_reports_recovery_incomplete():
    """隔离账号空恢复：toast 必须明确「用户数据未恢复」；与知识片段
    失败组合时两条提示都要出现，正常恢复不能带该警告。"""
    data = _run_harness("userBackupRestore")
    assert any(
        "用户数据未恢复" in toast for toast in data["incomplete_toasts"]
    ), data
    assert all(
        "已恢复" not in toast for toast in data["incomplete_toasts"]
    ), "空恢复不能以「已恢复」开头"
    assert all(
        "已恢复" not in toast for toast in data["combo_toasts"]
    ), data
    ok_toasts = data["ok_toasts"]
    assert ok_toasts and all(
        "用户数据未恢复" not in toast for toast in ok_toasts
    ), ok_toasts
    assert any("已恢复" in toast for toast in ok_toasts), ok_toasts
    assert any(
        "知识片段未恢复" in toast and "用户数据未恢复" in toast
        for toast in data["combo_toasts"]
    ), data
    # ok=false（备份条目全部被墓碑期 / 保留字会话跳过）：与 CLI 同口径，
    # toast 以「未恢复：」开头并展示服务端给出的原因，不能谎报已恢复
    emptied = data["emptied_toasts"]
    assert emptied and emptied[-1].startswith("未恢复："), emptied
    assert all("已恢复" not in toast for toast in emptied), emptied
    assert "没有可恢复的数据" in emptied[-1], emptied
    # 迟到回滚失败（消息已复活）：以「已写入：」开头并提示再次删除会话，
    # 不能落入「未恢复：」（什么都没恢复）也无法声称「已恢复」
    rollback = data["rollback_toasts"]
    assert rollback and rollback[-1].startswith("已写入："), rollback
    assert "回滚失败" in rollback[-1], rollback
    assert "再次删除该会话" in rollback[-1], rollback

    # 部分恢复：服务端 skipped 的处理说明（墓碑会话跳过等）必须进入摘要
    partial_skip = data["partial_skip_toasts"]
    assert partial_skip and partial_skip[-1].startswith("已恢复："), partial_skip
    assert "注意：" in partial_skip[-1], partial_skip
    assert "最近被删除" in partial_skip[-1], partial_skip
    # 没有跳过说明时不能凭空出现「注意：」
    assert all("注意：" not in toast for toast in ok_toasts), ok_toasts
    # UTF-16LE BOM 备份：面板按 BOM 识别，不落到「不是 UTF-8」拒绝
    utf16 = data["utf16_toasts"]
    assert utf16 and utf16[-1].startswith("已恢复："), utf16
    # 请求体回传解析前原文：>2^53 的整数不能被 JSON.stringify 折算成
    # double 后再发出（面板与 CLI 的落库值必须一致）
    bodies = data["raw_bigint_bodies"]
    assert bodies and "9007199254740993" in bodies[0], bodies
    assert "9007199254740992" not in bodies[0], bodies

    # 408 = 请求体读取超时（服务端零写入）：不能提示「服务端可能仍在写入」
    timeouts = data["upload_timeout_toasts"]
    assert timeouts and "备份未写入服务器" in timeouts[-1], timeouts
    assert all("恢复失败" not in toast for toast in timeouts), timeouts
    # 部分完成 503：如实展示服务端文案并刷新视图，不加「恢复失败：」前缀
    partial = data["partial_toasts"]
    assert partial and partial[-1].startswith("恢复部分完成"), partial
    assert data["partial_refreshes"] >= 1, data
    # 5xx / 连接中断：结果未知（可能已部分写入），提示并刷新
    assert any("恢复结果未知" in toast for toast in data["failure_toasts"]), data
    assert data["failure_refreshes"] >= 1, data
    assert any("恢复结果未知" in toast for toast in data["network_toasts"]), data
    assert data["network_refreshes"] >= 1, data
    # 4xx 保持统一前缀且不刷新（服务端明确拒绝）
    assert any(
        toast.startswith("恢复失败：") for toast in data["failure_4xx_toasts"]
    ), data
    assert data["failure_4xx_refreshes"] == 0, data
    # 成功后的刷新失败全部静默：恢复摘要不能被刷新错误覆盖
    silent = data["silent_refresh_toasts"]
    assert len(silent) == 1 and "已恢复" in silent[0], silent
    print("✓ 恢复完成度提示与错误分支接入 toast")


def test_kb_panel_fixes():
    """知识库面板：刷新失败保留列表 / 语义同值输入退出模式 / 预览零导入 /
    只改分类再点编辑要确认。"""
    data = _run_harness("kbPanelFixes")
    keep = data["refresh_keep"]
    assert keep["items"] == [11, 12], keep
    assert keep["text"] == "", "刷新失败不能把已渲染列表替换成错误文本"
    assert keep["toasts"] == [], "静默刷新失败不弹 toast"
    toasts = data["refresh_toast"]
    assert toasts and "导入进行中" in toasts[-1], toasts
    assert data["semantic_exit"]["mode"] is False, data
    assert data["semantic_exit"]["showingSemantic"] is False, data
    assert data["semantic_exit"]["requests"], "退出语义模式必须刷新关键词列表"
    zero = data["preview_zero"]
    assert zero["imports"] == 0, "would_import=0 时不应再分批上传"
    assert any("没有需要导入" in toast for toast in zero["toasts"]), zero
    guard = data["category_guard"]
    assert guard["confirms"] == 1, "只改分类也要弹覆盖确认"
    print("✓ 知识库面板刷新 / 语义模式 / 预览 / 分类草稿守卫")


def test_upcoming_weather_normalizes_unpadded_start_date():
    """历史未补零出发日期也要命中预报行，而不是退回今日。"""
    results = _run_harness("upcomingWeather")
    unpadded = results["unpadded"]
    assert unpadded["hidden"] is False, unpadded
    assert "出发日 5°C~16°C" in unpadded["text"], unpadded["text"]
    assert "今日" not in unpadded["text"], unpadded["text"]
    out_of_window = results["out_of_window"]["text"]
    assert "今日 10°C~20°C" in out_of_window, out_of_window
    print("✓ 出发日天气：未补零日期归一后命中，窗口外退回今日")


def test_upcoming_weather_inflight_dedup():
    """同一城市的并发天气渲染只发一个 GET，序号守卫仍只渲染最后一次。"""
    results = _run_harness("upcomingWeather")
    dedup = results["weather_dedup"]
    assert dedup["queued"] == 1, dedup
    assert dedup["remaining"] == 0, dedup
    assert dedup["hidden"] is False, dedup
    assert "出发日 -2°C~6°C" in dedup["text"], dedup["text"]
    print("✓ 同一城市并发天气请求复用在途 GET")


def test_archived_probe_skips_unchanged_render():
    """归档命中数未变时探针不重建会话列表，变化时正常重建。"""
    results = _run_harness("perfRoundR62")
    probe = results["archived_probe"]
    assert probe["after_main"] == 1, probe
    assert probe["after_same_probe"] == 1, "命中数未变不应重建列表"
    assert probe["after_changed_probe"] == probe["before_changed_probe"] + 1
    assert "archived=1" in probe["probe_url"], probe["probe_url"]
    print("✓ 归档命中数未变时跳过列表重建")

_DIRECT_RUN_SKIP: dict[str, str] = {
}

def test_user_switch_clears_preference_cache():
    """切换用户必须清空 preferenceLatest：新用户追加列表型偏好不能带上
    上一用户的品牌（跨账号数据污染）。"""
    results = _run_harness("userSwitchPreferenceCache")
    assert results["cached_before"] == ["汉庭"], results
    assert results["cleared_size"] == 0, "切换用户后偏好缓存必须清空"
    assert results["user_id"] == "user-b"
    bodies = results["put_bodies"]
    assert len(bodies) == 1, bodies
    assert bodies[0]["user_id"] == "user-b", bodies
    assert bodies[0]["value"] == ["如家"], bodies
    print("✓ 切换用户清空偏好缓存，列表追加不跨账号合并")


def test_stop_reconcile_deferred_until_next_turn_ends():
    """停止对账被新回合 busy 短路时保留登记，回合结束后补跑并静默重载。"""
    results = _run_harness("stopReconcileQueue")
    assert results["first"] == "deferred", results
    assert results["pending_after_deferred"] == 1, "被跳过的对账不能丢登记"
    assert any("/api/sessions/s1" in url for url in results["urls"]), results
    assert results["opens"] == ["s1"], "已落库的回合要静默重载历史"
    assert results["pending_after_flush"] == 0, results
    print("✓ 停止对账延期到下一回合结束后补跑")


def test_open_session_guards_deleting_and_unknown_empty():
    """删除在途的会话拒绝打开；陈旧引用指向已删除会话不切走当前对话。"""
    results = _run_harness("openSessionGuards")
    assert results["deleting_requests"] == 0, "删除在途时不能发起详情请求"
    assert results["session_id"] == "A", "未知空会话不能把当前对话切走"
    assert results["new_session_calls"] == 0, results
    assert any("已不存在或还没有消息" in item for item in results["toasts"]), results
    # 未加载到目标会话必须显式返回 false：sendMessage 的发送前守卫按
    # loaded !== true 中止，裸 return 会让提问写进已删除的会话
    assert results["deleting_return"] is False, results
    assert results["ghost_return"] is False, results
    print("✓ openSession 删除在途 / 未知空会话守卫")


def test_webapp_round_interaction_fixes():
    """发送前守卫、焦点兜底、IME、超长拦截、重新生成反馈、偏好基线。"""
    results = _run_harness("webappRound")
    focus = results["focus"]
    assert focus["clamped"] == ["s3"], "删除 / 归档后应按旧索引就近聚焦"
    assert focus["indexed"] == ["s2"], focus
    assert focus["empty"] == ["search"], "列表清空时焦点回到搜索框"

    oversize = results["oversize"]
    assert oversize["fetchCalls"] == 0, "超长提问不能发出请求"
    assert any("超过 4000 字" in item for item in oversize["toasts"]), oversize

    unconfirmed = results["unconfirmed"]
    assert unconfirmed["empty"]["value"] == "合并后的提问", "空输入框仍要回填原文"
    assert "暂未确认保存结果" in unconfirmed["empty"]["toasts"][0], unconfirmed
    assert unconfirmed["withDraft"]["value"] == "已有草稿", "不能覆盖已有草稿"

    pending = results["regeneratePending"]
    assert pending == {"disabled": True, "label": "准备中…", "ariaBusy": "true"}, pending
    success = results["regenerateSuccess"]
    assert success == {"removed": 1, "sent": 1}, success
    mismatch = results["regenerateMismatch"]
    assert mismatch["disabled"] is False
    assert mismatch["label"] == "重新生成"
    assert mismatch["ariaBusy"] == ""
    assert mismatch["removed"] == 0 and mismatch["sent"] == 0, mismatch
    assert any("上一轮对话已变化" in item for item in mismatch["toasts"]), mismatch
    timeout = results["regenerateTimeout"]
    assert timeout["disabled"] is False
    assert any("结果未知" in item for item in timeout["toasts"]), timeout
    # 结果未知后再点一次：必须复用同一回退令牌，服务端才能回放首次删除
    assert timeout["firstRollbackId"], timeout
    assert timeout["secondRollbackId"] == timeout["firstRollbackId"], timeout

    pref = results["preference"]
    assert pref["latest"] == ["汉庭", "如家"], "保存成功后必须写回合并基线"
    assert pref["status"] == ["汉庭", "如家"], "状态缓存同样要同步"
    print("✓ 发送前守卫 / 焦点兜底 / IME / 超长拦截 / 重新生成反馈 / 偏好基线")


def test_webapp_round_semantic_stash_and_truncation():
    """语义检索暂存恢复、超长消息编辑入口、行程筛选合成守护。"""
    results = _run_harness("webappRound")
    semantic = results["semanticStash"]
    assert semantic["stashing"]["first"] is True, semantic
    assert "语义检索中" in semantic["stashing"]["text"], semantic
    assert semantic["restored"] == ["row1", "row2"], "并发作废后必须还原暂存列表"

    truncated = results["truncated"]
    assert truncated["longMarked"] is True, "超长消息要打截断标记"
    assert truncated["shortMarked"] is False, truncated
    assert truncated["truncatedAppends"] == 0, "截断消息不提供必然失败的编辑入口"
    assert truncated["normalAppends"] == 1, truncated

    composing = results["tripComposing"]
    assert composing["composing"] is True
    assert composing["requests"] == 0, "输入法合成期间不能请求服务端过滤"
    composed = results["tripComposed"]
    assert composed["composing"] is False
    assert composed["requests"] == 1, "合成结束后补一次过滤请求"
    assert composed["filter"] == "hang"
    print("✓ 语义暂存恢复 / 截断消息编辑入口 / 行程筛选 IME 守护")


def test_metrics_panel_uses_duration_samples():
    """纯 SSE 流量（有请求数、无计时样本）时耗时磁贴显示 —，而不是 0 ms。"""
    results = _run_harness("metricsPanel")
    sse = {str(label): value for value, label in results["sseOnly"]}
    assert sse["API 请求数"] == "3", sse
    for label in ("平均耗时", "最大耗时", "P95 耗时"):
        assert sse[label] == "—", sse
    sampled = {str(label): value for value, label in results["sampled"]}
    assert sampled["平均耗时"] == "12 ms", sampled
    assert sampled["最大耗时"] == "30 ms", sampled
    assert sampled["P95 耗时"] == "20 ms", sampled
    print("✓ 运行指标面板按计时样本数判断耗时")


def test_storage_labels_show_fallback():
    """用户卡片：配置了但回退的后端要显示「已回退」，未知状态不能冒充本地存储。"""
    data = _run_harness("storageLabels")
    assert data["fallback"] == ["Redis（已回退）", "PostgreSQL（已回退）"], data
    assert data["redis"] == ["Redis", "PostgreSQL"], data
    assert data["unknown"] == ["存储状态未知"], data
    print("✓ 用户卡片显示存储回退状态")


def test_health_refreshes_on_visibility_and_online():
    """页面重新可见 / 网络恢复时刷新健康状态（无轮询的陈旧指示纠正）。"""
    data = _run_harness("healthRefresh")
    assert data["hidden_requested"] == 0, "不可见时不应请求"
    assert data["url"] == "/api/health", data
    assert data["degraded_text"] == "降级", data
    assert "熔断器 open" in data["degraded_title"], data
    assert data["online_text"] == "在线", data
    assert data["status"] == "ok", data
    # 技能不可用导致的降级：说明真实原因，不能写成「熔断器 closed」
    assert data["skills_degraded_text"] == "降级", data
    assert "技能不可用" in data["skills_degraded_title"], data
    assert "熔断器 closed" not in data["skills_degraded_title"], data
    print("✓ 健康状态在可见 / 上线时刷新")


def test_stop_reconcile_preserves_registration_across_switch():
    """停止后切走会话：待对账登记保留，回到该会话时再对账。"""
    data = _run_harness("stopReconcileParked")
    assert data["parked"] == "deferred", data
    assert data["after_parked"]["pending"] == 1, data["after_parked"]
    assert data["after_parked"]["requests"] == 0, data["after_parked"]
    # 在另一个会话里 flush：不丢弃登记，也不发请求 / 不动当前界面
    assert data["after_flush"]["pending"] == 1, data["after_flush"]
    assert data["after_flush"]["requests"] == 0, data["after_flush"]
    # 回到 s1 打开会话：调度补对账
    assert data["opened"] is True, data
    assert data["flushes"] == 1, data
    assert data["pending_after_open"] == 1, data
    print("✓ 停止对账登记跨会话保留并在回到会话时补跑")


def test_stop_reconcile_single_flight():
    """600ms 定时器与 flush 并发对账同一回合时只执行一条链。"""
    data = _run_harness("stopReconcileSingle")
    assert data["impl_calls"] == 1, data
    assert data["second"] == "deferred", data
    assert data["first"] == "deferred", data
    assert data["pending"] == 1, data
    print("✓ 停止对账同一回合去重（单飞）")


def test_delete_inflight_session_restores_edit_entry():
    """删除在途会话作废其加载后，必须补回当前会话的编辑入口。"""
    data = _run_harness("editChipRestore")
    assert data["initial"] == 1, data
    assert data["during_load"] == 0, data
    assert data["after_delete"] == 1, "作废在途加载后必须补回编辑入口"
    assert data["session_id"] == "B", data
    assert data["session_loading"] is False, data
    print("✓ 删除作废会话加载后恢复编辑入口")


def test_trip_late_response_respects_request_user():
    """行程删除 / 编辑 404 的迟到响应不能清掉新用户正在编辑的同号行程。"""
    data = _run_harness("tripLateUserGuard")
    deleted = data["deleteSwitched"]
    assert deleted["editing"] == "trip_1", deleted
    assert deleted["destination"] == "B-杭州", deleted
    assert deleted["submit"] == "保存修改", deleted
    assert not any("行程已删除" in item for item in deleted["toasts"]), deleted
    control = data["deleteSameUser"]
    assert control["editing"] is None, control
    assert control["submit"] == "保存行程", control
    assert any("行程已删除" in item for item in control["toasts"]), control

    added = data["addSwitched"]
    assert added["editing"] == "trip_1", added
    assert added["destination"] == "B-杭州", added
    assert added["submit"] == "保存修改", added
    assert not any("已被删除" in item for item in added["toasts"]), added
    add_control = data["addSameUser"]
    assert add_control["editing"] is None, add_control
    assert add_control["submit"] == "保存行程", add_control
    print("✓ 行程迟到响应按发起账号守卫")


def test_send_blocked_while_current_session_deleting():
    """当前会话删除在途时拒绝发送；删除的是别的会话时不影响。"""
    data = _run_harness("deleteInFlightSend")
    assert data["before"]["busy"] is False, data["before"]
    blocked = data["blocked"]
    assert blocked["fetchCalls"] == 0, blocked
    assert blocked["input"] == "追问", "被拦截时不能清空草稿"
    assert any("会话正在删除" in item for item in blocked["toasts"]), blocked
    after = data["after_delete"]
    assert after["fetchCalls"] == 1, after
    assert after["lastBody"]["session_id"] is None, after
    other = data["other_session"]
    assert other["fetchCalls"] == 1, other
    assert other["body"]["session_id"] == "s1", other
    print("✓ 删除在途会话拦截发送")


def test_trip_import_partial_failure_reconciles():
    """导入部分失败 / 超时后必须刷新面板（服务端可能已写入）。"""
    data = _run_harness("tripImportFailure")
    partial = data["partial"]
    assert any("导入部分失败" in item for item in partial["toasts"]), partial
    assert not any(item.startswith("导入行程失败") for item in partial["toasts"]), (
        "503 部分失败是服务端原文提示，不能加通用失败前缀"
    )
    assert partial["refreshCalls"] == 1, partial
    assert partial["refreshOptions"][0].get("silentFailure") is True, partial
    assert partial["buttonText"] == "导入行程", partial
    assert partial["buttonDisabled"] is False, partial

    timeout = data["timeout"]
    assert any("服务端可能仍在写入" in item for item in timeout["toasts"]), timeout
    assert timeout["refreshCalls"] == 1, timeout

    bad = data["badRequest"]
    assert bad["toasts"] == ["导入行程失败：bad request"], bad
    assert bad["refreshCalls"] == 0, bad

    switched = data["switched"]
    assert switched["refreshCalls"] == 0, "切号后不能把旧用户的结果刷进新用户界面"
    assert len(switched["toasts"]) == 1, "切号说明必须合并进同一条结果提示"
    assert "导入部分失败" in switched["toasts"][0], switched
    assert "已切换用户：导入结果属于用户 user-a" in switched["toasts"][0], switched

    preview = data["previewTimeout"]
    assert preview["refreshCalls"] == 0, "预览超时零写入，无需对账刷新"
    assert any("导入预览超时" in item for item in preview["toasts"]), preview
    assert not any(
        "服务端可能仍在写入" in item for item in preview["toasts"]
    ), "预览（dry_run）超时不能声称服务端可能正在写入"
    print("✓ 行程导入部分失败 / 超时后对账刷新（预览超时单独提示）")


def test_trip_edit_partial_payload_and_cross_row_draft():
    """编辑行程只提交改动字段；未改动的跨行切换不弹未提交确认。"""
    data = _run_harness("tripEditPartial")
    partial = data["partial"]
    assert partial == [{"user_id": "u1", "purpose": "客户会议"}], partial

    noop = data["noop"]
    assert noop["puts"] == 0, "未改任何字段不应发 PUT（服务端会 400）"
    assert noop["editing"] is None and noop["formHidden"] is True, noop

    cross = data["crossRow"]
    assert cross["confirmCalls"] == 0, "未改动的跨行切换不应弹未提交确认"
    assert cross["dest"] == "成都", cross

    # 保存成功后同步本地数据源：收尾静默刷新失败时列表也回显新值
    edited = data["localSyncEdit"]
    assert edited["purposes"] == ["客户会议"], edited
    assert edited["latest"] == "客户会议", edited
    assert edited["count"] == 1, "编辑不增加总数"
    created = data["localSyncCreate"]
    assert created["ids"] == ["trip_9"], created
    assert created["count"] == 1, created
    assert created["latest"] == "杭州", created
    # 写后读回失败：服务端 200 + saved:true + warning，面板提示必须带出
    for toasts in (data["warningCreate"], data["warningEdit"]):
        assert any("暂时无法读取以检查日期重叠" in toast for toast in toasts), (
            toasts,
        )
    print("✓ 行程编辑只提交改动字段，跨行未改动不弹确认")


def test_trip_partial_update_raw_baseline_and_dirty_dates():
    """编辑基线按原始值比较；存量脏日期不阻断局部更新；去重命中的
    本地行沿用服务端保留的字段。"""
    data = _run_harness("tripPartialSemantics")
    # 带首尾空白的既有字段未改动：只提交被改的目的，不能发 trim 后的 origin
    assert data["whitespace"] == [{"user_id": "u1", "purpose": "客户会议"}], (
        data["whitespace"]
    )
    assert data["whitespaceNoop"] == 0, "未改动直接保存不应发 PUT"

    # 存量脏出发日期无法回填：编辑态关闭原生必填，只改目的仍能保存；
    # 保存后退出编辑并恢复新增语义的必填
    assert data["dirtyRequired"] == {"start": False, "dest": True}, (
        data["dirtyRequired"]
    )
    dirty = data["dirty"]
    assert dirty["puts"] == [{"user_id": "u1", "purpose": "客户会议"}], dirty
    assert dirty["editing"] is None, dirty
    assert dirty["required"] == {"start": True, "dest": True}, dirty

    # POST 去重命中且收尾刷新失败：本地行保留服务端语义（旧目的 / 返程占位）
    dedupe = data["dedupe"]
    assert dedupe["row"]["purpose"] == "客户会议", dedupe
    assert dedupe["row"]["end_date"] == "9999-12-31", dedupe
    assert dedupe["latest"]["purpose"] == "客户会议", dedupe
    assert dedupe["count"] == 1, "去重更新不增加总数"
    # 显式提交目的时只合并该字段，返程仍沿用快照
    explicit = data["dedupePurpose"]
    assert explicit["row"]["purpose"] == "新目的", explicit
    assert explicit["row"]["end_date"] == "9999-12-31", explicit
    assert explicit["latest"]["purpose"] == "新目的", explicit
    print("✓ 行程局部更新按原始基线 / 脏日期 / 去重命中合并本地行")


def test_follow_ups_attach_to_real_last_answer():
    """追问建议只挂在会话真正最后一条回答下：窗口补全覆盖后再挂。"""
    data = _run_harness("followUpsWindow")
    windowed = data["windowed"]
    assert windowed["initial"] == [], (
        "搜索命中窗口不能把建议挂在窗口中段的旧回答上",
        windowed,
    )
    assert windowed["mid"] == [], windowed
    assert [item["text"] for item in windowed["end"]] == ["回答 599"], windowed
    assert windowed["partial"] is False, windowed
    assert data["tailUser"] == [], "会话以未回答的提问结尾时不挂建议"
    assert [item["text"] for item in data["tailAssistant"]] == ["回答 1"], data
    print("✓ 追问建议挂在会话最后一条回答下")


def test_rename_unknown_outcome_not_reported_as_failure():
    """重命名超时 / 5xx：提示结果未知并刷新对账，输入框仍可重试。"""
    data = _run_harness("renameUnknownOutcome")
    after = data["afterUnknown"]
    assert after["loads"] == 1, after
    assert any("重命名结果未知" in item for item in after["toasts"]), after
    assert not any(item.startswith("重命名失败") for item in after["toasts"]), after
    assert data["retried"] is True, data
    print("✓ 重命名结果未知不谎报失败，可重试")


def test_avatar_uses_codepoint_first_character():
    """头像首字符按码点取：不劈代理对，ß 不展开成两个字母。"""
    data = _run_harness("avatarCodepoint")
    assert data["astral"] == "\U0001d400", data
    assert data["sharpS"] == "S", data
    assert data["cjk"] == "张", data
    assert data["empty"] == "旅", data
    print("✓ 头像首字符按码点截取")


def test_new_session_clears_rendered_window_start():
    """新建对话清掉上一会话的渲染窗口起点，避免 Ctrl+P 误报。"""
    data = _run_harness("renderedStartReset")
    assert data["renderedStart"] is None, data
    assert data["partial"] is False, data
    assert data["sessionId"] is None, data
    print("✓ 新建对话清理渲染窗口起点")


def test_memory_sheet_clears_user_field_error():
    """重新打开记忆面板回填合法 ID 时清掉上一篇错误标记。"""
    data = _run_harness("userFieldErrorReset")
    assert data["cleared"] is True, data
    assert data["value"] == "web_user", data
    print("✓ 记忆面板回填用户 ID 时清理错误标记")


def test_time_labels_and_assistant_timestamp():
    """未来日期单独成组；done 后气泡时钟用服务端落库时间戳。"""
    data = _run_harness("timeConsistency")
    labels = data["labels"]
    assert labels["today"] == "今天", labels
    assert labels["yesterday"] == "昨天", labels
    assert labels["earlier"] == "更早", labels
    assert labels["tomorrow"] == "未来", "未来日期不能标成今天"
    assert labels["farFuture"] == "未来", labels
    assert labels["invalid"] == "更早" and labels["empty"] == "更早", labels
    assert data["withStamp"] == data["expected"], (
        "气泡时钟必须等于服务端落库时间戳的本地展示"
    )
    assert len(data["fallback"]) == 5 and data["fallback"][2] == ":", (
        "旧服务端不带时间戳时回退完成时刻（HH:MM）"
    )
    assert data["futureGroup"] == "未来", (
        "只有未来消息的会话必须归入「未来」组（README 承诺）"
    )
    assert data["dirtyGroup"] == "更早", (
        "无 future 标记的空 updated_at 仍按「更早」"
    )
    print("✓ 未来日期分组与流式气泡时间戳")


def test_trip_dedupe_result_respects_request_user():
    """去重预览返回前已切换用户：不弹确认、不发真实删除、不动新账号表单。"""
    data = _run_harness("tripDedupeSwitchGuard")
    assert data["requests"] == 1, "切号后不能发出真实删除请求"
    assert data["confirmCalls"] == 0, "切号后不能再弹确认框"
    assert data["toasts"] == [], data
    assert data["refreshed"] == 0 and data["reset"] == 0, data
    assert data["editing"] == "trip_9", "不能重置新账号正在编辑的行程表单"
    assert data["button"] == "清理重复", data
    print("✓ 去重结果按发起账号守卫")


def test_panel_empty_state_export_label_and_conflict_total():
    """空态文案考虑状态筛选；筛选导出按钮明示子集；重叠徽标带真实总数。"""
    data = _run_harness("panelRound")
    empty = data["emptyWithStatus"]
    assert empty["text"] == "没有匹配的行程", empty
    assert empty["exportLabel"] == "导出筛选结果日历", empty
    assert empty["exportTitle"] == "按当前关键词 / 状态筛选导出（与列表同口径）", empty

    plain = data["emptyNoFilter"]
    assert plain["text"] == "还没有行程记录", plain
    assert plain["exportLabel"] == "导出全部日历", plain

    badge = data["conflictBadge"]
    assert badge is not None, "有重叠的行程必须渲染徽标"
    assert "等 25 条" in badge["title"], badge
    print("✓ 空态 / 导出按钮文案与重叠徽标总数")


def test_user_switch_storage_failure_warns_and_keeps_old_account():
    """浏览器拒绝存储时切换仍生效，但提示必须说明重载会回退。"""
    data = _run_harness("userSwitchStorageBlocked")
    switched = data["switched"]
    assert switched["userId"] == "bob", switched
    assert switched["local"] == "alice", "不得静默覆盖旧账号"
    assert switched["toasts"], switched
    # 切换开始先播报「正在切换到 …」进度，收尾提示必须说明持久化失败
    assert any("未能保存" in text for text in switched["toasts"]), switched
    assert switched["toasts"][-1] != "已切换用户", switched
    assert data["reload"] == "alice", data
    print("✓ 切换用户存储失败时明确提示且不谎称持久化")


def test_stored_invalid_session_user_id_keeps_valid_local_identity():
    """sessionStorage 的非法每标签页身份不能连 localStorage 的合法身份一起删。"""
    data = _run_harness("storedUserFallbackMixed")
    mixed = data["sessionBadLocalGood"]
    assert mixed["userId"] == "alice", mixed
    assert mixed["rejected"] == "con", mixed
    assert mixed["localLeft"] == "alice", mixed
    assert mixed["sessionLeft"] is None, mixed
    both = data["bothBad"]
    assert both["userId"] == "web_user", both
    assert both["rejected"] == "nul", both
    assert both["localLeft"] is None and both["sessionLeft"] is None, both
    local_only = data["localBadOnly"]
    assert local_only == {
        "userId": "web_user",
        "rejected": "con",
        "localLeft": None,
        "sessionLeft": None,
    }, local_only
    print("✓ sessionStorage 非法临时身份不连删 local 合法长期身份")


def test_user_switch_same_value_repairs_persisted_identity():
    """内存身份与输入一致但持久化身份分叉：显式保存要对齐 localStorage。"""
    data = _run_harness("userSwitchSameValuePersist")
    cross = data["crossTab"]
    assert cross["local"] == "alice" and cross["session"] == "alice", cross
    # 身份未变：不得做切换路径的会话重置
    assert cross["sessionId"] == "s1", cross
    assert any("已保存用户 alice" in text for text in cross["toasts"]), cross
    same = data["same"]
    assert same["toasts"] == ["当前已是用户 alice，无需切换"], same
    deep = data["deepLink"]
    assert deep["userId"] == "bob" and deep["local"] == "bob", deep
    fail = data["writeFail"]
    assert fail["local"] == "alice", fail
    assert any("未能保存" in text for text in fail["toasts"]), fail
    print("✓ 同值显式保存修复被跨标签页 / 深链接改写的长期身份")


def test_user_switch_partial_storage_failure_handled():
    """只 sessionStorage 写失败时清掉旧值；两种失败并存时提示合并。"""
    data = _run_harness("userSwitchPartialStorage")
    session_only = data["sessionOnly"]
    assert session_only["userId"] == "bob", session_only
    assert session_only["local"] == "bob", session_only
    assert session_only["session"] is None, "旧 session 身份必须清除以免遮蔽新 local"
    assert session_only["toasts"][-1] == "已切换用户", session_only
    both = data["localFailListFail"]
    assert both["local"] == "alice" and both["session"] == "bob", both
    assert "加载会话列表失败" in both["toasts"][-1], both
    assert "未能保存" in both["toasts"][-1], both
    assert data["reload"] == "bob", data
    print("✓ 部分存储失败与会话列表失败并存时提示完整")


def test_url_user_deep_link_invalid_reports_and_ignores():
    """非法 ?user= 按 README 承诺提示后忽略；有效参数仍是标签页临时身份。"""
    data = _run_harness("urlUserDeepLink")
    invalid = data["invalid"]
    assert invalid["userId"] == "u1", invalid
    assert invalid["rejected"] is True, invalid
    assert invalid["sessionLeft"] is None and invalid["localLeft"] == "u1", invalid
    valid = data["valid"]
    assert valid["userId"] == "alice" and valid["rejected"] is False, valid
    assert valid["sessionLeft"] == "alice" and valid["localLeft"] == "u1", valid
    assert any("链接中的用户 ID 无效" in text for text in data["toasts"]), data
    print("✓ 非法 ?user= 深链接提示后忽略")


def test_history_load_failure_offers_retry():
    """会话列表加载失败的空态提供重试按钮，点击后按当前查询词重取。"""
    data = _run_harness("historyRetry")
    failed = data["failed"]
    assert failed["sessions"] == 0, failed
    assert "data-history-retry" in failed["html"], failed
    assert "加载会话列表失败" in failed["html"], failed
    assert data["requested"] == 2, data
    assert data["after"]["sessions"] == ["s1"], data
    print("✓ 会话列表失败空态可重试")


def test_rename_unchanged_skips_write():
    """重命名未修改直接回车不发 PUT，避免用陈旧标题覆盖其它标签页。"""
    data = _run_harness("renameUnchanged")
    unchanged = data["unchanged"]
    assert unchanged["requests"] == 0, unchanged
    assert unchanged["focused"] >= 1, unchanged
    modified = data["modified"]
    assert modified["body"] == {"user_id": "u1", "title": "新标题"}, modified
    assert "会话已重命名" in modified["toasts"], modified
    print("✓ 重命名未修改不发请求，真实修改仍保存")


def test_chat_draft_and_stopped_turns_survive_reload():
    """草稿与待对账停止回合按用户隔离持久化，刷新后恢复。"""
    data = _run_harness("lifecyclePersistence")
    draft = data["draftCase"]
    assert draft["input"] == "去杭州的草稿", draft
    # 副本保留到发送 / 清空：未输入就连续刷新时仍能恢复
    assert draft["left"] is not None, draft
    wrong = data["draftWrongUser"]
    assert wrong["input"] == "", "其它用户的草稿不得恢复"
    assert wrong["left"] is None, "其它用户的草稿副本必须删除"
    pending = data["pendingCase"]["pending"]
    assert pending == [
        {
            "sessionId": "s1",
            "message": "未落库提问",
            "turnId": "t1",
            "reason": "已停止",
        }
    ], pending
    assert "未发送的草稿" in data["persistOnPagehide"], data
    forget = data["forgetClears"]
    assert forget["afterRemember"] is True, forget
    assert forget["afterForget"] is None, forget
    print("✓ 草稿与待对账停止回合跨刷新保留")


def test_delete_session_late_response_keeps_new_user_list():
    """A 的删除成功响应迟到且已切到 B：不能改 B 的列表 / 总数 / 游标。"""
    data = _run_harness("deleteSessionLateResponse")
    switched = data["switched"]
    assert switched["sessions"] == ["y", "z"], switched
    assert switched["total"] == 2, switched
    assert switched["offset"] == 2, switched
    assert not any("会话已删除" in item for item in switched["toasts"]), switched
    control = data["sameUser"]
    assert control["sessions"] == [], control
    assert control["total"] == 0, control
    assert control["offset"] == 0, control
    assert any("会话已删除" in item for item in control["toasts"]), control
    print("✓ 删除会话迟到响应按发起账号守卫")


def test_delete_session_unknown_outcome_reconciles():
    """删除响应中断（超时 / 5xx）时按服务端列表对账，而不是谎称失败。"""
    data = _run_harness("sessionDeleteUnknown")
    timeout = data["timeout"]
    assert timeout["sessions"] == ["B"], timeout
    assert timeout["total"] == 1, timeout
    assert timeout["offset"] == 1, timeout
    assert timeout["sessionId"] is None, timeout
    assert timeout["welcome"] >= 1, timeout
    assert any("已按服务端列表确认" in item for item in timeout["toasts"]), timeout
    server = data["serverError"]
    assert server["sessions"] == ["B"], server
    conflict = data["conflict"]
    assert conflict["list_requests"] == 0, "409 是确定失败，不应额外对账"
    assert any(item.startswith("删除失败") for item in conflict["toasts"]), conflict
    assert conflict["sessions"] == ["A", "B"], conflict
    # 对账时过滤口径已被用户改动：列表里找不到不代表已删除
    changed_view = data["viewChanged"]
    assert changed_view["sessionId"] == "A", changed_view
    assert changed_view["welcome"] == 0, changed_view
    assert any("删除结果未知" in item for item in changed_view["toasts"]), (
        changed_view
    )
    print("✓ 删除会话结果未知时对账")


def test_trip_filter_failure_does_not_claim_match_count():
    """展开行程刷新失败保留旧列表时，计数不能声称新条件匹配 N 条。"""
    data = _run_harness("tripFilterFailureStale")
    failed = data["failed"]
    assert failed["count"] == "筛选加载失败，列表为上次结果", failed
    assert "匹配 312" not in failed["count"], failed
    assert failed["rows"] > 0, "失败时必须保留旧列表"
    assert any("加载行程列表失败" in item for item in failed["toasts"]), failed
    silent = data["silent"]
    assert silent["count"] == "筛选加载失败，列表为上次结果", silent
    assert silent["toasts"] == [], silent
    assert data["recovered"] == "匹配 1 条", data
    print("✓ 行程筛选失败时计数不再假装匹配")


def test_edit_delete_unknown_outcome_message():
    """编辑重发的删除请求超时 / 5xx：提示结果未知而不是确定失败。"""
    data = _run_harness("editDeleteOutcome")
    for case in ("timeout", "serverError"):
        item = data[case]
        assert any("结果未知" in text for text in item["toasts"]), item
        assert not any(text.startswith("编辑失败") for text in item["toasts"]), item
        assert item["saveText"] == "保存并重新发送", item
        assert item["saveDisabled"] is False, item
    conflict = data["conflict"]
    assert any(text.startswith("编辑失败") for text in conflict["toasts"]), conflict
    print("✓ 编辑重发删除结果未知的提示")


def test_perf_round_probe_and_render_budget():
    """性能热路径：归档探针不阻塞主结果、展开刷新只渲染一次、
    记忆面板隐藏时不重建面板内容。"""
    data = _run_harness("perfRound")
    before = data["beforeProbe"]
    assert before["renders"] >= 1, before
    assert before["loading"] is False, before
    assert before["sessions"] == 1, before
    assert "archived=1" in data["probeUrl"], data["probeUrl"]
    stale = data["afterStaleProbe"]
    assert stale["matches"] == 0, "旧查询的迟到探针结果必须丢弃"
    assert stale["query"] == "上海", stale
    fresh = data["afterFreshProbe"]
    assert fresh["matches"] == 2, "当前查询的探针结果要补到提示上"
    expanded = data["expandedRefresh"]
    assert expanded["renders"] == 1, "展开 + 打开面板一次刷新只整块渲染一次"
    assert expanded["weather"] == 1, "同一刷新只查一次天气"
    hidden = data["hiddenPanel"]
    assert hidden["created"] < 100, hidden
    assert hidden["trips"] == 0, "隐藏面板不应重建行程列表"
    assert hidden["upcoming"] == 1, "侧栏「即将出行」仍要更新"
    assert hidden["weather"] == 1, "侧栏天气仍要刷新"
    assert hidden["archived"] == 4, hidden
    assert "无法获取数据概览" in data["hiddenCleared"], data["hiddenCleared"]
    print("✓ 性能热路径（探针不阻塞 / 单次渲染 / 隐藏面板早退）")


def test_kb_semantic_refresh_quiet_keeps_mode():
    """语义模式收尾刷新失败（429）：保留语义视图、不 toast、不切关键词列表。"""
    results = _run_harness("kbSemanticRefreshQuiet")
    quiet = results["quiet"]
    assert quiet["mode"] is True, quiet
    assert quiet["semanticQuery"] == "住宿", quiet
    assert quiet["toasts"] == [], quiet
    assert quiet["rendered"] == 0, quiet
    noisy = results["noisy"]
    assert noisy["mode"] is False, "非静默刷新失败仍按原逻辑退出语义模式"
    assert any("语义结果刷新失败" in t for t in noisy["toasts"]), noisy
    assert results["settled"] is True
    print("✓ 语义收尾刷新失败保留语义视图")


def test_kb_category_change_keeps_unsubmitted_query():
    """语义模式下切换分类：搜索框里未提交的输入不能被静默丢弃。"""
    results = _run_harness("kbCategoryDraft")
    assert results["beforeMode"] is True
    assert results["mode"] is False
    assert results["query"] == "差旅"
    assert "q=%E5%B7%AE%E6%97%85" in results["url"], results["url"]
    assert "category=%E4%BD%8F%E5%AE%BF" in results["url"], results["url"]
    print("✓ 切换分类保留未提交搜索词")


def test_kb_import_busy_not_reported_as_partial_write():
    """导入槽位繁忙 503：零写入拒绝不能被误报成「可能已写入」并多余刷新。"""
    results = _run_harness("kbImportBusy")
    assert results["toasts"] == [
        "已有知识库导入任务在处理，请稍后再试（请求 ID：0123456789abcdef）"
    ], results["toasts"]
    assert results["pendingUrls"] == []
    assert results["refreshCalls"] == 0
    assert results["importing"] is False
    assert results["buttonText"] == "导入 JSON"
    assert results["disabled"] is False
    print("✓ 导入槽位繁忙不冒充部分写入")


def test_kb_import_zero_write_503_not_reported_as_partial_write():
    """写锁忙 / 库未初始化的 503 是零写入拒绝：不提示「可能已写入」也不刷新。"""
    results = _run_harness("kbImportZeroWrite503")
    for key in ("lockBusy", "uninitialized"):
        case = results[key]
        assert not any("可能已写入" in t for t in case["toasts"]), case
        assert case["refreshCalls"] == 0, case
    partial = results["partial"]
    assert any("已刷新列表" in t for t in partial["toasts"]), partial
    assert not any("可能已写入" in t for t in partial["toasts"]), partial
    assert partial["refreshCalls"] == 2, partial
    print("✓ 导入零写入 503 不冒充部分写入，部分失败仍刷新")


def test_kb_add_unknown_outcome_refreshes_without_resend():
    """新增超时 / 504：刷新对账并提示结果未知；503 明确拒绝；均不自动重发。"""
    results = _run_harness("kbAddUnknownOutcome")
    timeout = results["timeout"]
    assert any(
        "添加结果未知" in t and "可能已添加" in t for t in timeout["toasts"]
    ), timeout
    assert timeout["refresh"] == 2, timeout
    assert timeout["posts"] == 1, "不能自动重发"
    assert timeout["content"] == "冷启动片段", "草稿必须保留"
    assert timeout["saving"] is False
    gateway = results["gateway"]
    assert any("添加结果未知" in t for t in gateway["toasts"]), gateway
    assert gateway["refresh"] == 2 and gateway["posts"] == 2, gateway
    busy = results["busy"]
    assert busy["refresh"] == 0, busy
    assert busy["toasts"] == ["知识库正在写入，请稍后重试"], busy
    print("✓ 新增结果未知时刷新对账且不自动重发")


def test_kb_delete_stale_400_refreshes_list():
    """删除返回 400（结构冲突）：提示并刷新列表，行不本地删除。"""
    results = _run_harness("kbDeleteStale400")
    assert any("已刷新列表" in t for t in results["toasts"]), results["toasts"]
    assert results["refreshArgs"] == [{"silentFailure": True}]
    assert results["removed"] is False
    assert results["deleting"] == []
    print("✓ 删除 400 时刷新列表")


def test_theme_boot_matches_apply_theme():
    """theme.js 与 app.js 用同一存储键，首帧即写入 color-scheme。"""
    results = _run_harness("theme")
    read_keys = [entry[4:] for entry in results["read_keys"]]
    assert read_keys and set(read_keys) == {"aligo.theme"}, results["read_keys"]
    assert results["empty"] == {"theme": "light", "scheme": "light"}
    stored_keys = [entry[4:] for entry in results["stored"]["set_keys"]]
    assert stored_keys == []  # 启动脚本只读不写
    assert results["stored"]["theme"] == "dark"
    assert results["stored"]["scheme"] == "dark"
    assert results["system_dark"] == {"theme": "dark", "scheme": "dark"}
    applied = results["apply"]
    assert applied["stored"] == "dark"
    assert [entry[4:] for entry in applied["set_keys"]] == ["aligo.theme"]
    assert applied["theme"] == "dark" and applied["scheme"] == "dark"
    print("✓ 主题脚本与 applyTheme 共用键并同步 color-scheme")


def test_kb_search_debounce_cancelled_on_close():
    """关闭 / 隐藏记忆面板后，知识库搜索防抖不能再补发整库请求。"""
    data = _run_harness("kbSearchCloseCancel")
    closed = data["closed"]
    assert closed["hidden"] is True, closed
    assert closed["requests"] == [], "关闭面板后不能补发知识库搜索"
    assert closed["toasts"] == [], closed
    assert data["hidden"]["requests"] == 0, "面板隐藏时定时器回调必须早退"
    assert any("q=baz" in url for url in data["normal"]["requests"]), (
        "正常防抖路径不能被守卫破坏"
    )
    print("✓ 关闭记忆面板后知识库搜索防抖不再补发")


def test_load_more_sessions_single_flight():
    """连点「加载更多」只发一次在途请求，完成后游标与列表正常前进。"""
    data = _run_harness("loadMoreDoubleClick")
    assert data["requestsAfterDouble"] == 1, "在途期间第二次点击必须被忽略"
    assert data["afterFirstPage"] == {"offset": 100, "count": 100}, data
    assert "offset=100" in data["thirdUrl"], data["thirdUrl"]
    assert data["final"] == {"offset": 150, "count": 150, "total": 150}, data
    print("✓ 加载更多会话单飞：连点只发一次请求")


def test_memory_sheet_backdrop_drag_does_not_close():
    """面板内拖选后在卡片外释放不能被当成点击遮罩；点按遮罩仍关闭。"""
    data = _run_harness("memorySheetBackdrop")
    assert data["dragOutside"] is False, "拖选文本后释放不能关闭面板"
    assert data["maskTap"] is True, "真正点按遮罩仍要关闭"
    assert data["insideClick"] is False, "卡片内点击不能关闭"
    print("✓ 记忆面板遮罩按 pointerdown 落点判定，拖选不再误关")


def test_kb_content_limits_and_legacy_draft():
    """单分片编辑按 PUT 上限放行；404 保留的长草稿不被 2000 上限锁住。"""
    data = _run_harness("kbContentLimits")
    assert data["edit_max"] == 40200, data
    assert data["reset_max"] == 4000, data
    assert data["long_edit"] == {"max": 40200, "len": 3000, "editing": 7}, data
    after = data["after_404"]
    assert after["max"] == 40200 and after["len"] == 3000, data
    assert after["editing"] is None, data
    assert any("可重新添加" in item for item in after["toasts"]), after
    blocked = data["add_blocked"]
    assert blocked["post"] == 0, "超长新增必须在发请求前拦截"
    assert any("最多 2000 字" in item for item in blocked["toasts"]), blocked
    print("✓ 知识片段编辑/新增的字数上限与保留草稿")


def test_ime_confirm_enter_guards():
    """Safari 选词回车（keyCode 229）不能提前保存偏好 / 重命名会话。"""
    data = _run_harness("imeConfirmEnter")
    assert data["prefBefore"] == 0, "229 回车不能发 PUT"
    assert len(data["prefAfter"]) == 1, data
    assert data["prefAfter"][0]["url"] == "/api/preferences/hotel_brands", data
    assert '"汉庭","如家"' in data["prefAfter"][0]["body"], data
    assert data["renameBefore"] == 1, "229 回车不能提前重命名（只有偏好 PUT）"
    assert len(data["renameAfter"]) == 2, data
    assert data["renameAfter"][-1]["url"] == "/api/sessions/s1/title", data
    assert '"新标题"' in data["renameAfter"][-1]["body"], data
    print("✓ 行内编辑的输入法选词回车不再提前保存")


def test_history_action_labels_include_session_title():
    """会话行操作按钮的可访问名必须带目标会话标题。"""
    data = _run_harness("historyActionLabels")

    def by_action(items):
        return {item["action"]: item for item in items}

    normal = by_action(data["normal"])
    assert normal["remove"]["label"] == "删除会话 北京出差", normal
    assert normal["rename"]["label"] == "重命名会话 北京出差", normal
    assert normal["archive"]["label"] == "归档会话 北京出差", normal
    assert normal["pin"]["label"] == "置顶会话 北京出差", normal
    assert normal["remove"]["title"] == "删除会话", "title 工具提示保持固定动作名"
    pinned = by_action(data["pinned"])
    assert pinned["pin"]["label"] == "取消置顶 上海出差", pinned
    archived = by_action(data["archived"])
    assert archived["restore"]["label"] == "恢复会话 归档会话", archived
    assert "pin" not in archived and "rename" not in archived, archived
    untitled = by_action(data["untitled"])
    assert untitled["remove"]["label"] == "删除会话 新对话", untitled
    assert normal["remove"]["label"] != pinned["remove"]["label"], (
        "不同会话的同类操作标签必须可区分"
    )
    assert data["current_aria"] == "page", data
    assert data["other_aria"] == "", data
    print("✓ 会话操作按钮的可访问名包含目标会话标题")


def test_history_rows_use_event_delegation():
    """会话行不再逐行注册监听器；点击与操作经容器委托分派。"""
    data = _run_harness("historyDelegation")
    assert data["listeners"] == 0, (
        f"renderHistoryItem 不应再注册行级监听器：{data['listeners']}"
    )
    assert data["actions"] == ["pin", "rename", "archive", "remove"], data
    assert data["opened"] == [{"id": "s1"}], data
    assert data["pinned"] == ["s1"], data
    print("✓ 会话列表使用事件委托渲染")


def test_window_batch_button_keeps_keyboard_focus():
    """补批按钮移除时焦点交给新批次首节点，按钮保留时不移动焦点。"""
    data = _run_harness("windowBatchFocus")
    earlier = data["earlier"]
    assert earlier["afterFirst"]["focused"] == [
        {"text": "问题 0", "calls": [{"preventScroll": True}]}
    ], earlier
    assert earlier["afterFirst"]["buttons"] == 0, earlier
    two = data["earlierTwo"]
    assert two["afterFirst"]["focused"] == [], "按钮仍保留时不能移动焦点"
    assert two["afterFirst"]["buttons"] == 1, two
    assert two["afterSecond"]["focused"] == [
        {"text": "问题 0", "calls": [{"preventScroll": True}]}
    ], two
    later = _run_harness("windowBatchFocusLater")
    assert later["first"]["focused"] == [], later
    assert later["first"]["buttons"] == 1, later
    assert later["second"]["focused"] == [
        {"text": "问题 400", "calls": [{"preventScroll": False}]}
    ], later
    print("✓ 显示更早/更新消息的末批焦点兜底")


def test_delete_row_focus_fallback():
    """删除偏好行后焦点就近回补，失败保留原按钮，空列表回添加按钮。"""
    data = _run_harness("deleteRowFocusFallback")
    assert data["middle"] == {"focus": ["row1"], "removed": True}, data
    assert data["last"] == {"focus": ["addPref"], "removed": True}, data
    assert data["failed"] == {"focus": [], "removed": False}, data
    assert data["tripHelper"] == ["next"], data
    print("✓ 删除行后的焦点兜底")


def test_preference_delete_blocked_while_saving():
    """偏好保存 PUT 在途时拒绝 DELETE，保存结束后删除照常执行。"""
    data = _run_harness("preferenceEditThenDelete")
    blocked = data["blocked"]
    assert blocked["deletes"] == 0, "保存在途时不能并发发 DELETE"
    assert blocked["removed"] is False, blocked
    assert any("正在编辑或保存" in item for item in blocked["toasts"]), blocked
    assert data["after"] == {"deletes": 1, "removed": True}, data
    print("✓ 偏好行内保存期间不能被并发删除")


def test_preference_edit_conflict_does_not_overwrite():
    """行内编辑携带 expect 快照：服务端 409 时关闭编辑器并刷新，不整值覆盖。"""
    data = _run_harness("preferenceEditConflict")
    assert data["body"] == {
        "user_id": "u1",
        "value": ["汉庭", "锦江"],
        "expect": ["汉庭"],
    }, data
    assert any("偏好保存未生效" in item for item in data["toasts"]), data
    assert any("重新编辑" in item for item in data["toasts"]), data
    assert data["refreshes"] == 1, data
    print("✓ 偏好编辑 409 冲突不覆盖并刷新")


def test_network_error_normalized():
    """浏览器英文网络错误统一中文兜底；HTTP / AbortError / 业务错误不误伤。"""
    data = _run_harness("networkErrorText")
    assert data["loadToasts"] == [
        "加载会话列表失败：无法连接服务器，请检查网络后重试"
    ], data
    assert data["direct"]["name"] == "Error", data
    assert data["direct"]["message"] == "无法连接服务器，请检查网络后重试", data
    assert "Failed to fetch" not in data["direct"]["message"], data
    assert data["http"]["message"] == "Failed to fetch upstream", data
    assert data["http"]["status"] == 500, data
    assert data["aborted"] == {"name": "AbortError", "message": "aborted"}, data
    assert data["business"] == {"message": "响应不是 JSON（测试）"}, data
    assert data["downloaded"] is False, data
    assert data["downloadToast"] == "下载失败：无法连接服务器，请检查网络后重试", data
    print("✓ 网络层错误统一中文口径")


def test_session_toggle_unknown_outcome_reconciles():
    """置顶 / 归档响应中断时按服务端对账，确定失败不额外刷新。"""
    data = _run_harness("sessionToggleUnknown")
    applied = data["pinApplied"]
    assert applied["loads"] == 1, applied
    assert "已置顶会话（响应中断，已按服务端确认）" in applied["toasts"][-1], applied
    failed = data["pinFailed"]
    assert failed["loads"] == 1, failed
    assert failed["toasts"][-1].startswith("置顶失败"), failed
    assert "请重试" in failed["toasts"][-1], failed
    rejected = data["pinRejected"]
    assert rejected["loads"] == 0, "429 等确定失败不额外对账"
    assert rejected["toasts"][0].startswith("操作失败"), rejected
    archive = data["archiveApplied"]
    assert "会话已归档（响应中断，已按服务端确认）" in archive["toasts"][-1], archive
    assert archive["refreshes"] == 1, archive
    # PUT 成功但收尾静默刷新失败：本地列表必须先同步，不能与提示矛盾
    pin_local = data["pinRefreshFailed"]
    assert pin_local["sessions"][0] == {"id": "A", "pinned": True}, pin_local
    assert pin_local["loads"] == 1, pin_local
    archive_local = data["archiveRefreshFailed"]
    assert [item["id"] for item in archive_local["sessions"]] == ["B"], archive_local
    assert archive_local["total"] == 1, archive_local
    assert archive_local["offset"] == 1, archive_local
    assert archive_local["archivedCount"] == 1, archive_local
    print("✓ 置顶/归档响应中断按服务端对账")


def test_kb_save_keeps_legacy_edit_disabled():
    """知识保存收尾只恢复本次锁定的按钮，新渲染的旧多分片编辑仍禁用。"""
    data = _run_harness("kbSaveRestoresLockedRowButtons")
    assert data == {"legacy": True, "normal": False, "fresh": True, "saving": False}, data
    print("✓ 知识保存收尾不点亮 legacy 编辑按钮")


def test_leave_filtered_view_on_first_send():
    """从归档 / 搜索视图发首条消息：立即按空查询重载侧栏。"""
    data = _run_harness("archivedLeaveOnFirstSend")
    archived = data["archived"]
    assert archived["calls"][0] == {
        "query": "",
        "reset": True,
        "silentFailure": True,
    }, archived
    assert archived["showArchived"] is False, archived
    search = data["search"]
    assert search["calls"][0] == {
        "query": "",
        "reset": True,
        "silentFailure": True,
    }, search
    assert search["searchValue"] == "" and search["searchQuery"] == "", search
    print("✓ 首条消息离开归档/搜索视图立即重载侧栏")


def test_knowledge_refresh_race_and_busy_chip():
    """chip / 分类并发刷新只认最后一次；「正在写入」不把已有 chip 闪红。"""
    results = _run_harness("knowledgeRefreshRace")
    assert results["chip_text"] == "知识库 · 142 片段", results
    assert results["chip_count"] == 1, "旧响应不能重复绘制 chip"
    assert results["chip_after_busy"] == "知识库 · 142 片段", results
    assert results["chip_count_after_busy"] == 1, "正在写入不应新增错误 chip"
    assert results["chip_after_dim"] == "知识库 · 5 片段（维度未校验）", results
    assert results["chip_after_unreadable"] == "知识库 · 6 片段（维度未校验）", results
    assert results["category_texts"][-1] == "A（2）", results["category_texts"]
    print("✓ 知识库 chip / 分类刷新竞态守卫")


_R60_CACHE = None


def _r60() -> dict:
    """第 60 轮逻辑复审场景只跑一次 node（多组断言共用）。"""
    global _R60_CACHE
    if _R60_CACHE is None:
        _R60_CACHE = _run_harness("webappjsLogicR60")
    return _R60_CACHE


def test_copy_label_and_regenerate_prefix_limits():
    """超长回答 / 提问只处理前缀：读屏标签与重新生成不对全文做展开。"""
    data = _r60()
    copy = data["copy"]
    assert copy["normal"] == "复制回答：北京 出差计划", copy["normal"]
    assert copy["label"] == "复制回答：" + "a" * 20, copy["label"]
    # 前 4000 字符都是空白：截断后摘要为空，证明没有扫描整段 5000+ 文本
    assert copy["whitespace"] == "复制回答", copy["whitespace"]
    assert copy["elapsed"] < 3000, copy["elapsed"]
    regen = data["regenerate"]
    assert any("无法重新发送" in item for item in regen["toasts"]), regen["toasts"]
    assert regen["chip"]["long"] is False, "超长提问不应渲染注定 422 的重新生成入口"
    assert regen["chip"]["short"] is True, regen["chip"]
    print("✓ 复制标签 / 重新生成只处理前缀")


def test_echo_false_http_error_removes_previous_user_bubble():
    """重新生成 / 重试收到 HTTP 错误：上一轮提问气泡不留下孤立行。"""
    data = _r60()["echoFalseHttpError"]
    assert data["removed"] is True, "echo:false 失败后旧提问气泡必须一并移除"
    assert data["draft"] == "你好", data["draft"]
    assert any("请求过于频繁" in item for item in data["toasts"]), data["toasts"]
    print("✓ echo:false HTTP 错误的孤立提问清理")


def test_metrics_late_response_and_failure_do_not_override():
    """refreshMetrics 只应用最新请求：迟到成功 / 迟到失败都不覆盖已渲染指标。"""
    metrics = _r60()["metrics"]
    assert metrics["afterLate"]["values"][0] == "20", metrics["afterLate"]
    assert "缓存会话 2 个" in metrics["afterLate"]["note"], metrics["afterLate"]
    assert metrics["afterLateFailure"]["values"][-5] == "30", metrics["afterLateFailure"]
    assert "缓存会话 3 个" in metrics["afterLateFailure"]["note"], metrics["afterLateFailure"]
    assert "无法获取运行指标" not in metrics["afterLateFailure"]["note"]
    print("✓ 运行指标并发守卫（迟到响应 / 迟到失败）")


def test_health_response_survives_user_switch():
    """/api/health 是全局数据：切换用户后迟到响应仍要应用。"""
    health = _r60()["health"]
    assert health["hasHealth"] is True, health
    assert health["text"] == "在线", health
    print("✓ 全局健康响应在切号后仍然生效")


def test_status_cached_failure_renders_overview():
    """首次打开面板刷新失败：用缓存渲染，不停在「加载中」。"""
    data = _r60()["statusCachedFailure"]
    assert data["renders"] >= 1, data
    assert any("已保留上次结果" in item for item in data["toasts"]), data["toasts"]
    print("✓ 数据概览失败回退到缓存渲染")


def test_kb_delete_unknown_outcome_refreshes():
    """知识片段删除结果未知（无状态码）：刷新列表对账。"""
    data = _r60()["kbDeleteUnknown"]
    assert any("删除结果未知" in item for item in data["toasts"]), data["toasts"]
    assert data["queued"] >= 2, "结果未知后应同时刷新 chip 与片段列表"
    print("✓ 知识删除结果未知时刷新对账")


def test_sessions_non_reset_failure_rolls_back_query():
    """非 reset 刷新失败按已渲染快照回滚；本地清除不被回滚。"""
    data = _r60()["sessionsRollback"]
    assert data["drifted"] == "old", data
    assert data["cleared"] == "", data
    print("✓ 会话列表查询词快照回滚")


def test_trip_form_reset_clears_field_errors():
    """form.reset 程序化清空后，字段错误标记必须显式清除。"""
    cleared = _r60()["fieldErrors"]
    assert "destination" in cleared and "start" in cleared, cleared
    print("✓ 行程表单重置清除字段错误")


def test_health_version_mismatch_notice():
    """页面构建版本与后端不一致时提示刷新，且顶栏如实标注两侧版本。"""
    results = _run_harness("versionMismatch")
    first = results["mismatch"]["first"]
    assert first["toasts"], "版本不一致必须提示刷新"
    assert "页面版本 v1.0.0" in first["toasts"][0], first["toasts"]
    assert "v2.0.0" in first["toasts"][0], first["toasts"]
    assert "页面 v1.0.0" in first["title"], first["title"]
    assert "后端 v2.0.0" in first["title"], first["title"]
    second = results["mismatch"]["second"]
    assert len(second["toasts"]) == 1, "同一次页面生命周期只提示一次"
    assert results["match"]["toasts"] == [], "同版本不应提示"
    assert results["match"]["title"].endswith("v2.0.0"), results["match"]["title"]
    assert results["noBuild"]["toasts"] == [], "取不到构建版本时跳过比对"
    assert results["noBuild"]["title"].endswith("v2.0.0"), results["noBuild"]["title"]
    print("✓ 前后端版本不一致时提示刷新（同版本 / 无构建版本不提示）")


def test_upcoming_trip_follows_current_today_and_local_mutations():
    """侧栏「下一行程」陈旧快照：按当前 today 复核，删除清空、更新合并。"""
    results = _run_harness("tripStateR128")
    assert results["staleHidden"] is True, "已结束的陈旧 next_trip 不能继续展示"
    assert results["reselected"]["hidden"] is False
    assert results["reselected"]["route"].endswith("杭州"), results["reselected"]
    assert results["reselected"]["label"] == "即将出行", results["reselected"]
    assert results["afterForget"]["nextTrip"] is None
    assert results["afterForget"]["count"] == 0
    assert results["forgetHidden"] is True
    assert results["rememberedEnd"] == results["expectedEnd"]
    assert results["expectedEnd"] in results["cardText"], results["cardText"]
    print("✓ 下一行程按当前 today 复核 / 删除清空 / 更新合并")


if __name__ == "__main__":
    import _tmp_registry

    _tmp_registry.install()
    import sys as _sys

    # Windows 控制台 / 重定向管道默认 GBK：✓ 等字符会抛 UnicodeEncodeError
    # 把清单截断在第一个用例；先切 UTF-8（不支持时保持原状）——与其它
    # 直跑清单同一守卫
    try:
        for _stream in (_sys.stdout, _sys.stderr):
            _reconfigure = getattr(_stream, "reconfigure", None)
            if callable(_reconfigure):
                _reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass
    # 全部用例都经 _run_harness 依赖 node：模块级无 skipif，直跑必须
    # 自己守卫——否则首个用例的 pytest.skip（Skipped 是 BaseException）
    # 会冒泡成 traceback、后续用例全部不执行
    import shutil as _shutil

    if _shutil.which("node") is None:
        print("未安装 node，跳过前端行为直跑用例（请通过 pytest 运行）")
        raise SystemExit(0)
    test_session_request_race_guards()
    test_upcoming_trip_follows_current_today_and_local_mutations()
    test_retired_thread_reset_on_open_session()
    test_knowledge_preview_locates_hits_in_original_text()
    test_id_shape_regex_is_runtime_catchable()
    test_markdown_render_cache_is_bounded()
    test_frontend_render_helpers()
    test_markdown_table_code_spans_and_bidi_display()
    test_frontend_detail_fixes()
    test_user_switch_trip_preference_drafts()
    test_user_switch_chat_composer_draft()
    test_stored_invalid_user_id_falls_back_with_flag()
    test_delete_preference_late_response_keeps_new_user_baseline()
    test_trip_dedupe_unknown_outcome_refreshes()
    test_kb_pending_result_cleared_on_cancel()
    test_knowledge_duplicates_panel_states()
    test_knowledge_dedupe_panel_states()
    test_kb_panel_fixes()
    test_knowledge_actions_arbitrate_shared_result_bar()
    test_trip_import_file_decoding_and_size_guard()
    test_trips_export_button_uses_filtered_ics_endpoint()
    test_kb_dedupe_unknown_outcome_refreshes()
    test_kb_user_switch_warns_on_unsaved_draft()
    test_trip_export_quality_toasts()
    test_session_export_unassigned_notice()
    test_trip_import_ics_preview_labels_and_timezone()
    test_trips_dedupe_panel_flow()
    test_startup_stale_session_not_used_after_failed_click()
    test_send_message_http_error_not_connection_interruption()
    test_busy_send_shows_feedback()
    test_form_hidden_and_composer_focus_restore()
    test_history_heading_and_list_summary()
    test_history_empty_state_when_all_archived()
    test_startup_does_not_override_user_session_click()
    test_knowledge_eval_panel_states()
    test_knowledge_eval_result_marked_stale_after_kb_write()
    test_panel_fixes_cursor_stale_session_and_import_batches()
    test_reconcile_confirms_after_open_session()
    test_knowledge_import_skip_summary_distinguishes_conflicts()
    test_knowledge_import_all_invalid_reports_unrecovered()
    test_knowledge_shared_disclosure_in_confirmations()
    test_knowledge_delete_legacy_parts_without_group()
    test_knowledge_group_delete_syncs_local_rows_on_refresh_failure()
    test_kb_dedupe_success_removes_rows_locally()
    test_user_backup_import_rejects_non_utf8()
    test_user_backup_restore_reports_recovery_incomplete()
    test_chat_done_persisted_signal()
    test_health_version_mismatch_notice()
    test_search_hit_renders_bounded_window()
    test_silent_reload_restores_expanded_window()
    test_search_failure_restores_previous_query()
    test_upcoming_weather_normalizes_unpadded_start_date()
    test_upcoming_weather_inflight_dedup()
    test_archived_probe_skips_unchanged_render()
    test_archived_toggle_rolls_back_on_failure()
    test_copy_fallback_cleans_up_and_restores_focus()
    test_delete_last_turn_sends_turn_id()
    test_deleted_session_thread_starts_clean_on_next_send()
    test_retired_thread_regenerate_renders_user_question()
    test_export_reports_skipped_knowledge()
    test_editor_round2_preferences_and_guards()
    test_history_renders_in_windows()
    test_open_session_confirms_pending_edit()
    test_render_markdown_caps_oversized_message()
    test_retry_checks_turn_persisted_first()
    test_download_suppresses_concurrency_and_times_out()
    test_kb_search_state_machine()
    test_kb_load_more_reconciles_total_drift()
    test_kb_semantic_refresh_quiet_keeps_mode()
    test_kb_category_change_keeps_unsubmitted_query()
    test_kb_import_busy_not_reported_as_partial_write()
    test_kb_delete_stale_400_refreshes_list()
    test_send_message_confirms_pending_edit_draft()
    test_session_html_export_uses_full_server_endpoint()
    test_session_refresh_keeps_expanded_list()
    test_silent_reload_preserves_scroll()
    test_silent_reload_shows_appended_messages_and_keeps_expansion()
    test_sse_stream_parsing_robustness()
    test_sse_eof_tail_frame_is_dispatched()
    test_replay_error_clears_transient_and_reconciles()
    test_user_switch_clears_preference_cache()
    test_stop_reconcile_deferred_until_next_turn_ends()
    test_open_session_guards_deleting_and_unknown_empty()
    test_webapp_round_interaction_fixes()
    test_webapp_round_semantic_stash_and_truncation()
    test_metrics_panel_uses_duration_samples()
    test_storage_labels_show_fallback()
    test_health_refreshes_on_visibility_and_online()
    test_stop_reconcile_preserves_registration_across_switch()
    test_stop_reconcile_single_flight()
    test_delete_inflight_session_restores_edit_entry()
    test_trip_late_response_respects_request_user()
    test_send_blocked_while_current_session_deleting()
    test_trip_import_partial_failure_reconciles()
    test_trip_edit_partial_payload_and_cross_row_draft()
    test_trip_partial_update_raw_baseline_and_dirty_dates()
    test_trip_dedupe_result_respects_request_user()
    test_panel_empty_state_export_label_and_conflict_total()
    test_user_switch_storage_failure_warns_and_keeps_old_account()
    test_stored_invalid_session_user_id_keeps_valid_local_identity()
    test_user_switch_same_value_repairs_persisted_identity()
    test_user_switch_partial_storage_failure_handled()
    test_url_user_deep_link_invalid_reports_and_ignores()
    test_history_load_failure_offers_retry()
    test_rename_unchanged_skips_write()
    test_chat_draft_and_stopped_turns_survive_reload()
    test_delete_session_late_response_keeps_new_user_list()
    test_delete_session_unknown_outcome_reconciles()
    test_trip_filter_failure_does_not_claim_match_count()
    test_edit_delete_unknown_outcome_message()
    test_perf_round_probe_and_render_budget()
    test_theme_boot_matches_apply_theme()
    test_kb_search_debounce_cancelled_on_close()
    test_load_more_sessions_single_flight()
    test_memory_sheet_backdrop_drag_does_not_close()
    test_kb_content_limits_and_legacy_draft()
    test_ime_confirm_enter_guards()
    test_history_action_labels_include_session_title()
    test_history_rows_use_event_delegation()
    test_window_batch_button_keeps_keyboard_focus()
    test_delete_row_focus_fallback()
    test_preference_delete_blocked_while_saving()
    test_preference_edit_conflict_does_not_overwrite()
    test_network_error_normalized()
    test_session_toggle_unknown_outcome_reconciles()
    test_kb_save_keeps_legacy_edit_disabled()
    test_leave_filtered_view_on_first_send()
    test_knowledge_refresh_race_and_busy_chip()
    test_kb_import_zero_write_503_not_reported_as_partial_write()
    test_kb_add_unknown_outcome_refreshes_without_resend()
    test_copy_label_and_regenerate_prefix_limits()
    test_echo_false_http_error_removes_previous_user_bubble()
    test_metrics_late_response_and_failure_do_not_override()
    test_health_response_survives_user_switch()
    test_status_cached_failure_renders_overview()
    test_kb_delete_unknown_outcome_refreshes()
    test_sessions_non_reset_failure_rolls_back_query()
    test_trip_form_reset_clears_field_errors()
    test_session_refresh_paginated_failure_keeps_old_list()
    test_session_refresh_skipped_while_search_loading()
    test_session_keep_cleared_failure_shows_empty_state()
    test_archive_refresh_keeps_expanded_window()
    test_follow_ups_attach_to_real_last_answer()
    test_rename_unknown_outcome_not_reported_as_failure()
    test_avatar_uses_codepoint_first_character()
    test_new_session_clears_rendered_window_start()
    test_memory_sheet_clears_user_field_error()
    test_time_labels_and_assistant_timestamp()
    test_error_semantics_and_recovery_r111()
    print("\n全部通过")
