"""行程 CSV 导入测试（无需 API Key、不访问网络）。

运行：python tests/test_trip_import.py\n"""
import contextlib
import io
import json
import os
import sys
import tempfile

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

import pytest

import cli
from context import storage
from utils.trip_export import render_trips_ics
from utils.trip_import import parse_trips_csv, parse_trips_ics


class _ImportStore:
    """内存行程存储：复刻「同路线 + 同起止日期更新目的」的去重语义。"""

    def __init__(self):
        self.trips: list[dict] = []
        self.saved: list[dict] = []
        self.closed = False

    def get_trip_history(self, limit=None):
        return [dict(trip) for trip in self.trips]

    @staticmethod
    def _key(trip):
        start = trip.get("start_date") or ""
        return (
            trip.get("origin"),
            trip.get("destination"),
            start,
            trip.get("end_date") or start,
        )

    def save_trip_history(self, trip):
        self.saved.append(dict(trip))
        key = self._key(trip)
        for existing in self.trips:
            if self._key(existing) == key:
                existing.update(trip)
                return existing.get("trip_id")
        new = {**trip, "trip_id": f"trip_{len(self.trips) + 1}"}
        self.trips.append(new)
        return new["trip_id"]

    def save_trip_histories(self, rows, *, default_new_purpose=None):
        created = updated = 0
        for row in rows:
            hit = any(self._key(existing) == self._key(row) for existing in self.trips)
            if (
                not hit
                and row.get("purpose") is None
                and default_new_purpose is not None
            ):
                row = {**row, "purpose": default_new_purpose}
            self.save_trip_history(row)
            if hit:
                updated += 1
            else:
                created += 1
        return created, updated

    def close(self):
        self.closed = True


def _write_csv(text: str) -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="chailv_import_"), "trips.csv")
    io.open(path, "w", encoding="utf-8-sig").write(text)
    return path


def _write_ics(text: str) -> str:
    path = os.path.join(tempfile.mkdtemp(prefix="chailv_import_"), "trips.ics")
    io.open(path, "w", encoding="utf-8-sig", newline="").write(text)
    return path


def test_parse_chinese_and_english_headers():
    rows, errors = parse_trips_csv(
        "出发地,目的地,出发日期,返程日期,目的\n北京,上海,2026-12-01,2026-12-03,出差\n"
    )
    assert not errors
    assert rows == [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        }
    ]
    english, errors_en = parse_trips_csv(
        "origin,destination,start_date,end_date,purpose\n"
        "北京,杭州,2026-12-10,,培训\n"
    )
    assert not errors_en
    assert english[0]["destination"] == "杭州" and english[0]["purpose"] == "培训"
    print("✓ 中英文字段名解析")


def test_parse_skips_invalid_rows():
    text = (
        "出发地,目的地,出发日期,返程日期,目的\n"
        "北京,上海,2026-12-01,2026-12-03,出差\n"
        ",,2026-12-10,,\n"
        "北京,广州,2026-13-01,,\n"
        "北京,深圳,2026-12-05,2026-12-04,\n"
    )
    rows, errors = parse_trips_csv(text)
    assert len(rows) == 1
    reasons = dict(errors)
    assert reasons[3] == "目的地为空"
    assert "出发日期格式" in reasons[4]
    assert "结束日期不能早于出发日期" in reasons[5]
    print("✓ 非法行收集错误而不中断")


def test_parse_missing_columns_and_empty():
    rows, errors = parse_trips_csv("出发地,目的地\n北京,上海\n")
    assert rows == [] and "缺少必需列" in errors[0][1]
    rows, errors = parse_trips_csv("")
    assert rows == [] and errors[0][1] == "文件为空"
    print("✓ 缺列 / 空文件报错")


def test_csv_malformed_quote_reports_error_instead_of_merging():
    """引号错位时非严格模式会把后续行静默合并成一条记录、零错误导入：

    strict=True 必须改为带行号的解析错误，已解析的有效行保留。
    """
    text = (
        "出发地,目的地,出发日期\n"
        "北京,上海,2026-12-01\n"
        'C,"D,2026-01-02\n'
        'X,"Y,2026-01-03"\n'
    )
    rows, errors = parse_trips_csv(text)
    assert [row["destination"] for row in rows] == ["上海"], rows
    assert errors, "引号错位必须报错，不能把两行静默合并成一条行程"
    assert "CSV 解析失败" in errors[0][1], errors
    print("✓ CSV 引号错位报错而非静默合并")


def test_csv_error_does_not_drop_following_rows():
    """错位引号只跳过当前记录：其后可解析的行照常导入（不中断其余项）。"""
    text = (
        "出发地,目的地,出发日期\n"
        "北京,上海,2026-12-01\n"
        '广州,"深"圳,2026-12-02,,x\n'
        "北京,广州,2026-12-03\n"
        "上海,杭州,2026-12-04\n"
    )
    rows, errors = parse_trips_csv(text)
    assert [row["destination"] for row in rows] == ["上海", "广州", "杭州"], rows
    assert any(
        "CSV 解析失败" in message for _line, message in errors
    ), errors
    print("✓ CSV 解析错误不再丢弃后续行")


def test_runner_imports_and_dedupes(monkeypatch):
    store = _ImportStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    path = _write_csv(
        "出发地,目的地,出发日期,返程日期,目的\n"
        "北京,上海,2026-12-01,2026-12-03,出差\n"
        "北京,广州,2026-12-10,,培训\n"
    )
    code = cli.run_trips_import_standalone("u-import", path)
    assert code == 0
    assert len(store.trips) == 2
    assert store.closed
    # 重复导入：全部命中去重，只更新目的（统计字段必须真实反映）
    captured = io.StringIO()
    real_stdout = sys.stdout
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone("u-import", path, as_json=True)
    finally:
        sys.stdout = real_stdout
    assert code == 0
    payload = json.loads(captured.getvalue())
    assert payload["created"] == 0 and payload["updated"] == 2, payload
    assert len(store.trips) == 2, "重复导入不能新增行程"
    # 字段保真：返程日期不能被导入路径丢掉
    assert store.saved[-2]["end_date"] == "2026-12-03"
    assert store.saved[-1]["end_date"] == ""
    print("✓ 导入与重复导入去重")


def test_runner_json_output_and_skipped(monkeypatch):
    store = _ImportStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    path = _write_csv(
        "出发地,目的地,出发日期,返程日期,目的\n"
        "北京,上海,2026-12-01,,\n"
        "坏行,,2026-01-01,,\n"
    )
    captured = io.StringIO()
    real_stdout = sys.stdout
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone("u-json", path, as_json=True)
    finally:
        sys.stdout = real_stdout
    assert code == 0
    payload = json.loads(captured.getvalue())
    assert payload["ok"] is True
    assert payload["rows"] == 1 and payload["created"] == 1
    assert payload["skipped"][0]["line"] == 3
    print("✓ --json 输出与跳过清单")


def test_runner_skipped_reason_stripped_of_controls(monkeypatch):
    """成功路径的跳过原因来自不可信文件：ESC / OSC 不能直达终端。"""
    import contextlib

    from utils import trip_import as trip_import_module

    store = _ImportStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    path = _write_csv("出发地,目的地,出发日期\n北京,上海,2026-12-01\n")
    monkeypatch.setattr(
        trip_import_module,
        "import_trips_from_text",
        lambda store, text, dry_run=False, force_ics=False: {
            "format": "csv",
            "rows": 1,
            "created": 1,
            "updated": 0,
            "skipped": [{"line": 2, "reason": "日期非法\x1b]52;c;QUJD\x07"}],
            "skipped_total": 1,
        },
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_trips_import_standalone("u-esc", path)
    assert code == 0
    text = out.getvalue()
    assert "\x1b" not in text and "\x07" not in text, repr(text)
    assert "日期非法" in text
    print("✓ trips-import 跳过原因剥离控制序列")


def test_runner_no_rows_detail_single_line(monkeypatch):
    """全部行无效时，原因串（多行 CSV 字段）不能伪造出独立输出行。"""
    import contextlib

    from utils import trip_import as trip_import_module

    store = _ImportStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    path = _write_csv("出发地,目的地,出发日期\n北京,上海,2026-12-01\n")
    monkeypatch.setattr(
        trip_import_module,
        "import_trips_from_text",
        lambda store, text, dry_run=False, force_ics=False: {
            "format": "csv",
            "rows": 0,
            "created": 0,
            "updated": 0,
            "skipped": [
                {
                    "line": 2,
                    "reason": "日期非法\n  已从 x.csv 导入 5 个事件",
                }
            ],
            "skipped_total": 1,
        },
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.run_trips_import_standalone("u-bad", path)
    assert code == 1
    text = out.getvalue()
    assert "日期非法 已从 x.csv 导入 5 个事件" in text, text
    assert not any(
        line.startswith("  已从") for line in text.splitlines()
    ), "换行伪造出了独立输出行"
    print("✓ trips-import 无有效行时原因单行化")


def test_runner_dry_run_preview(monkeypatch):
    store = _ImportStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    rows_text = chr(10).join([
        "出发地,目的地,出发日期,返程日期,目的",
        "北京,上海,2026-12-01,2026-12-03,出差",
        "北京,广州,2026-12-10,,培训",
        "",
    ])
    path = _write_csv(rows_text)

    captured = io.StringIO()
    real_stdout = sys.stdout
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone(
            "u-dry", path, as_json=True, dry_run=True
        )
    finally:
        sys.stdout = real_stdout
    payload = json.loads(captured.getvalue())
    assert code == 0 and payload["dry_run"] is True
    assert payload["created"] == 2 and payload["updated"] == 0
    assert store.trips == [] and store.saved == [], "预览不得写库"

    captured = io.StringIO()
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone("u-dry", path, as_json=True)
    finally:
        sys.stdout = real_stdout
    real = json.loads(captured.getvalue())
    assert real["dry_run"] is False
    assert real["created"] == payload["created"]
    assert real["updated"] == payload["updated"]
    assert len(store.trips) == 2

    captured = io.StringIO()
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone(
            "u-dry", path, as_json=True, dry_run=True
        )
    finally:
        sys.stdout = real_stdout
    again = json.loads(captured.getvalue())
    assert again["created"] == 0 and again["updated"] == 2
    print("✓ trips-import --dry-run 预览且与真实导入一致")


def test_runner_errors(monkeypatch):
    store = _ImportStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    assert cli.run_trips_import_standalone("bad id!", "/tmp/x.csv") == 1
    assert cli.run_trips_import_standalone("u1", "/nonexistent/file.csv") == 1
    empty = _write_csv("出发地,目的地,出发日期,返程日期,目的\n")
    assert cli.run_trips_import_standalone("u1", empty) == 1
    print("✓ 非法用户 / 文件不存在 / 无有效行均失败退出")


def test_runner_rejects_oversized_file_before_read(monkeypatch):
    """读入前按文件大小拒绝：误选大文件不先占满内存再报错。"""
    store = _ImportStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    monkeypatch.setattr(cli.os.path, "getsize", lambda path: 26 * 1024 * 1024)
    captured = io.StringIO()
    real_stdout = sys.stdout
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone(
            "u-big", "/tmp/whatever.csv", as_json=True
        )
    finally:
        sys.stdout = real_stdout
    assert code == 1
    payload = json.loads(captured.getvalue())
    assert payload["ok"] is False and "过大" in payload["error"]
    print("✓ 超限文件在读入前拒绝")


def test_runner_reports_partial_import(monkeypatch):
    """批量写入中途失败：报告已提交条数（重跑按同路线同日期去重，安全）。"""
    from utils.errors import PartialImportError

    store = _ImportStore()

    def failing_save(rows, **kwargs):
        raise PartialImportError("批量保存在第 2 条后失败：db down", 1, 1)

    store.save_trip_histories = failing_save
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    path = _write_csv(
        "出发地,目的地,出发日期,返程日期,目的\n"
        "北京,上海,2026-12-01,2026-12-02,出差\n"
        "北京,杭州,2026-12-03,2026-12-04,出差\n"
    )
    captured = io.StringIO()
    real_stdout = sys.stdout
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone("u-partial", path, as_json=True)
    finally:
        sys.stdout = real_stdout
    payload = json.loads(captured.getvalue())
    assert code == 1
    assert payload["ok"] is False
    assert "已提交 1 条新增、1 条更新" in payload["error"]
    print("✓ 部分导入失败报告已提交条数")


def test_runner_rejects_gbk_csv(monkeypatch):
    """GBK 编码的 CSV：友好报错（--json 也有结构化输出）。"""
    store = _ImportStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    path = os.path.join(tempfile.mkdtemp(prefix="chailv_import_"), "gbk.csv")
    with io.open(path, "wb") as handle:
        handle.write("出发地,目的地,出发日期\n北京,上海,2026-12-01\n".encode("gbk"))
    captured = io.StringIO()
    real_stdout = sys.stdout
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone("u-gbk", path, as_json=True)
    finally:
        sys.stdout = real_stdout
    assert code == 1
    payload = json.loads(captured.getvalue())
    assert payload["ok"] is False and "UTF-8" in payload["error"]
    print("✓ GBK CSV 友好报错")


def test_ics_roundtrip_matches_export():
    trips = [
        {
            "trip_id": "t1",
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-11-10",
            "end_date": "2026-11-12",
            "purpose": "客户会议",
        },
        {
            "trip_id": "t2",
            "origin": "杭州",
            "destination": "成都",
            "start_date": "2026-12-01",
            "end_date": "2026-12-01",
            "purpose": "会议,对接",  # ASCII 逗号：导出转义、导入还原
        },
    ]
    rows, errors = parse_trips_ics(render_trips_ics(trips, "u1"))
    assert errors == []
    # 导出按出发日期倒序（CSV / ICS / HTML 同一口径），断言与插入序无关
    expected = [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-11-10",
            "end_date": "2026-11-12",
            "purpose": "客户会议",
        },
        {
            "origin": "杭州",
            "destination": "成都",
            "start_date": "2026-12-01",
            "end_date": "2026-12-01",
            "purpose": "会议,对接",
        },
    ]
    # 导入行携带本工具导出的完整 UID（c2）：再导出必须逐字复用，
    # 日历客户端才不会把同一行程当新事件追加
    parsed_uids = [row.get("uid_token") for row in rows]
    assert all(uid and uid.startswith("aligo-") for uid in parsed_uids)
    reexported = render_trips_ics(rows, "u1")
    for uid in parsed_uids:
        assert f"UID:{uid}" in reexported
    rows = [
        {key: value for key, value in row.items() if key != "uid_token"}
        for row in rows
    ]
    assert sorted(rows, key=lambda row: row["start_date"], reverse=True) == sorted(
        expected, key=lambda row: row["start_date"], reverse=True
    ), rows
    print("✓ ICS 导出→导入往返保真（多日 / 单日 / 转义逗号）")


def test_ics_roundtrip_escapes_machine_delimiters():
    """出发地 / 目的地含箭头或全角逗号时，DESCRIPTION 机器段仍可原样回导。"""
    trip = {
        "trip_id": "t1",
        "origin": "北京 → 天津",
        "destination": "上海，浦东",
        "start_date": "2026-12-01",
        "end_date": "2026-12-02",
        "purpose": "出差",
    }
    text = render_trips_ics([trip], "u1")
    rows, errors = parse_trips_ics(text)
    assert errors == [], errors
    assert len(rows) == 1
    assert rows[0]["origin"] == "北京 → 天津", rows[0]
    assert rows[0]["destination"] == "上海，浦东", rows[0]
    assert rows[0]["start_date"] == "2026-12-01"
    print("✓ ICS 往返：字段中的箭头 / 全角逗号不再被拆错")


def test_ics_unfold_and_lf_only():
    purpose = "超长目的说明" * 12  # > 75 字节，SUMMARY / DESCRIPTION 必然折行
    trips = [
        {
            "trip_id": "t1",
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-11-10",
            "end_date": "2026-11-10",
            "purpose": purpose,
        }
    ]
    text = render_trips_ics(trips, "u1")
    assert "\r\n " in text, "导出端应折行"
    # LF-only 的日历文件（部分工具就是这样写出的）同样可解析
    rows, errors = parse_trips_ics(text.replace("\r\n", "\n"))
    assert errors == []
    assert rows[0]["purpose"] == purpose, "折行拼接后文本必须完整"
    assert rows[0]["destination"] == "上海"
    print("✓ ICS 折行展开与 LF-only 文件")


def test_ics_invalid_utc_offset_does_not_abort():
    """偏移超出 ±23:59（timezone() 会 ValueError）按浮动时间处理，不中断导入。"""
    text = (
        "BEGIN:VCALENDAR\n"
        "BEGIN:VEVENT\n"
        "DTSTART:20261110T090000+9999\n"
        "SUMMARY:坏偏移事件\n"
        "END:VEVENT\n"
        "BEGIN:VEVENT\n"
        "DTSTART;VALUE=DATE:20261112\n"
        "SUMMARY:杭州 → 成都（会议）\n"
        "END:VEVENT\n"
        "END:VCALENDAR\n"
    )
    rows, errors = parse_trips_ics(text)
    assert errors == [], errors
    assert [row["start_date"] for row in rows] == ["2026-11-10", "2026-11-12"]
    print("✓ ICS 非法 UTC 偏移不再中断整份导入")


def test_ics_tzid_parameter_matches_utc_representation():
    """TZID 参数必须参与换算：Outlook 写法与同一时刻的 UTC 写法同一天。"""
    template = (
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\n{line}\n"
        "SUMMARY:北京 → 上海（出差）\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    utc_rows, utc_errors = parse_trips_ics(
        template.format(line="DTSTART:20261111T043000Z")
    )
    tz_rows, tz_errors = parse_trips_ics(
        template.format(line="DTSTART;TZID=America/New_York:20261110T233000")
    )
    assert utc_errors == [] and tz_errors == []
    assert tz_rows[0]["start_date"] == utc_rows[0]["start_date"], (
        "同一时刻的 TZID 写法与 UTC 写法必须换算到同一天"
    )

    # 未知 TZID 按浮动时间处理，不中断解析
    bad_rows, bad_errors = parse_trips_ics(
        template.format(line="DTSTART;TZID=Not/AZone:20261110T233000")
    )
    assert bad_errors == []
    assert bad_rows[0]["start_date"] == "2026-11-10"
    print("✓ ICS TZID 参数参与时区换算")


def test_csv_oversized_field_returns_error_and_keeps_rows():
    """单字段超过 csv 上限：按解析错误返回，已解析行保留而不是 traceback。"""
    import csv as csv_module

    huge = "x" * (csv_module.field_size_limit() + 10)
    text = (
        "出发地,目的地,出发日期\n"
        "北京,上海,2026-01-01\n"
        '北京,"' + huge + '",2026-01-02\n'
    )
    rows, errors = parse_trips_csv(text)
    assert [row["destination"] for row in rows] == ["上海"], "已解析行必须保留"
    assert any("CSV 解析失败" in message for _, message in errors), errors
    print("✓ 超长 CSV 字段按解析错误返回（不再整条命令 traceback）")

def test_csv_import_normalizes_historical_date_forms():
    """历史 CSV 的未补零 / 全角 / 点号日期按身份口径归一后入库；真坏日期仍拒绝。"""
    from utils.trip_import import parse_trips_csv

    text = (
        "出发地,目的地,出发日期,返程日期\n"
        "北京,上海,2026-1-5,2026-1-7\n"
        "北京,广州,２０２６-１２-０１,\n"
        "北京,深圳,2026.3.12,\n"
        "北京,杭州,2026-13-40,\n"
        "北京,苏州,待定,\n"
    )
    rows, errors = parse_trips_csv(text)
    assert [row["start_date"] for row in rows] == [
        "2026-01-05",
        "2026-12-01",
        "2026-03-12",
    ], rows
    assert rows[0]["end_date"] == "2026-01-07"
    assert len(errors) == 2, errors
    assert all("日期格式" in message for _, message in errors), errors
    print("✓ 历史 CSV 日期按身份口径归一（真坏日期仍拒绝）")


def test_trip_identity_normalizes_unpadded_dates():
    """去重键对 YYYY-M-D 补零：历史未补零行程与补零后的导入视为同一行程。"""
    from utils.trip_import import trip_identity

    unpadded = trip_identity(
        {"origin": "北京", "destination": "上海", "start_date": "2026-1-5"}
    )
    padded = trip_identity(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-01-05",
            "end_date": "2026-1-5",
        }
    )
    assert unpadded == padded
    # 非法数字形态（越界月日）保持原样，不做“修正”
    assert trip_identity({"start_date": "2026-13-40"})[2] == "2026-13-40"
    # 9999-12-31「返程未定」占位与缺省返程是同一身份；真实返程仍不同
    placeholder = trip_identity(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "9999-12-31",
        }
    )
    no_end = trip_identity(
        {"origin": "北京", "destination": "上海", "start_date": "2026-12-01"}
    )
    assert placeholder == no_end
    assert placeholder != trip_identity(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-05",
        }
    )
    # 城市行政后缀只在身份键上折叠（原文仍由存储 / 导出保真）
    assert trip_identity(
        {"origin": "北京市", "destination": "杭州市", "start_date": "2026-12-01"}
    ) == trip_identity(
        {"origin": "北京", "destination": "杭州", "start_date": "2026-12-01"}
    )
    print("✓ 去重键归一未补零日期")


def test_ics_collects_invalid_events():
    text = (
        "BEGIN:VCALENDAR\nVERSION:2.0\n"
        "BEGIN:VEVENT\n"
        "DTSTART;VALUE=DATE:20261110\n"
        "SUMMARY:北京 → 上海（出差）\n"
        "END:VEVENT\n"
        "BEGIN:VEVENT\n"
        "SUMMARY:没有日期的会议\n"
        "END:VEVENT\n"
        "END:VCALENDAR\n"
    )
    rows, errors = parse_trips_ics(text)
    assert len(rows) == 1 and rows[0]["destination"] == "上海"
    assert errors[0][0] == 2 and "DTSTART" in errors[0][1]

    rows, errors = parse_trips_ics("BEGIN:VCALENDAR\nEND:VCALENDAR\n")
    assert rows == [] and "未找到 VEVENT" in errors[0][1]
    print("✓ ICS 非法事件收集错误而不中断")


def test_ics_external_summary_fallback():
    """外部日历的普通事件：无「出发地 → 目的地」结构时以 SUMMARY 为目的地。"""
    text = (
        "BEGIN:VCALENDAR\nVERSION:2.0\n"
        "BEGIN:VEVENT\n"
        "DTSTART;VALUE=DATE:20261110\n"
        "DTEND;VALUE=DATE:20261111\n"
        "SUMMARY:外部日历事件\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    rows, errors = parse_trips_ics(text)
    assert errors == []
    assert rows == [
        {
            "origin": "",
            "destination": "外部日历事件",
            "start_date": "2026-11-10",
            "end_date": "2026-11-10",  # 排他 DTEND=次日 → 单日
            # 外部事件没有目的：保留 None，去重更新时不覆盖已有目的，
            # 新建行程由导入助手补默认「出差」
            "purpose": None,
        }
    ], rows
    print("✓ ICS 外部事件 SUMMARY 回退")


def test_ics_valarm_before_properties_keeps_event_description():
    """VALARM 在事件属性之前时，闹钟文本不能顶替事件级 DESCRIPTION。"""
    text = (
        "BEGIN:VCALENDAR\nVERSION:2.0\n"
        "BEGIN:VEVENT\n"
        "BEGIN:VALARM\nACTION:DISPLAY\nDESCRIPTION:出行提醒\nEND:VALARM\n"
        "DTSTART;VALUE=DATE:20261205\n"
        "DTEND;VALUE=DATE:20261208\n"
        "SUMMARY:Team offsite\n"
        "DESCRIPTION:Aligo 行程：北京 → 上海，2026-12-05 ~ 2026-12-07，出差\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    rows, errors = parse_trips_ics(text)
    assert errors == [], errors
    assert len(rows) == 1, rows
    assert rows[0]["origin"] == "北京", rows[0]
    assert rows[0]["destination"] == "上海", "事件级描述不能被闹钟文本顶替"
    assert rows[0]["purpose"] == "出差", rows[0]
    print("✓ VALARM 在属性前时事件级描述不被闹钟文本顶替")


def test_ics_structure_errors_do_not_duplicate_events():
    """多余 END / 嵌套 BEGIN / 缺少 END 不能静默重复或丢失事件。"""
    base = (
        "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261110\n"
        "SUMMARY:北京 → 上海（出差）\nEND:VEVENT\n"
    )
    rows, errors = parse_trips_ics(base + "END:VEVENT\n")
    assert len(rows) == 1, "多余的 END 不能拿上一份属性再生成一条"
    assert any("多余的 END:VEVENT" in reason for _, reason in errors), errors

    nested = (
        "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261110\n"
        "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261111\n"
        "SUMMARY:北京 → 上海（出差）\nEND:VEVENT\nEND:VEVENT\n"
    )
    rows, errors = parse_trips_ics(nested)
    assert len(rows) == 1 and rows[0]["start_date"] == "2026-11-11", rows
    assert any("事件嵌套" in reason for _, reason in errors), errors

    rows, errors = parse_trips_ics(
        "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261110\n"
    )
    assert rows == []
    assert any("缺少 END:VEVENT" in reason for _, reason in errors), errors
    print("✓ ICS 结构错误不重复 / 不丢事件")


def test_ics_quoted_tzid_parameter_is_unquoted():
    """带引号的 TZID（TZID="UTC"）按引号内值查询时区，不按未知时区浮动。"""
    text = (
        "BEGIN:VEVENT\n"
        'DTSTART;TZID="UTC":20261205T120000\n'
        "SUMMARY:北京 → 上海（出差）\n"
        "END:VEVENT\n"
    )
    rows, errors = parse_trips_ics(text)
    assert errors == [], errors
    assert rows[0]["start_date"] == "2026-12-05", rows
    print("✓ 带引号 TZID 参数被正确解析")


def test_ics_roundtrip_unparsable_end_uses_machine_description():
    """返程日期无法解析：X-ALIGO-TRIP-END 保真回导，身份与原行闭合。

    日历事件本身仍按单日（DTEND=出发日+1）导出；DESCRIPTION 机器段继续
    写单日日期以兼容旧导入器，但新的导入器优先采用 X 属性里的原始值，
    否则同账号回导会按新身份重复新增行程。
    """
    trip = {
        "trip_id": "t-bad-end",
        "origin": "",
        "destination": "上海",
        "start_date": "2026-12-05",
        "end_date": "待定",
        "purpose": "出差",
    }
    text = render_trips_ics([trip], "u1")
    assert "X-ALIGO-TRIP-END:待定" in text
    assert "DTEND;VALUE=DATE:20261206" in text, "日历仍按单日导出"
    rows, errors = parse_trips_ics(text)
    assert errors == [], errors
    assert len(rows) == 1, rows
    # 走 DESCRIPTION 机器段：空出发地回导后仍为空（SUMMARY 回退会变成「出发地」）
    assert rows[0]["origin"] == "", rows[0]
    assert rows[0]["destination"] == "上海", rows[0]
    assert rows[0]["start_date"] == "2026-12-05"
    assert rows[0]["end_date"] == "待定", "原始返程日期经 X 属性保真回导"
    assert rows[0]["purpose"] == "出差"
    from utils.trip_import import trip_identity

    assert trip_identity(rows[0]) == trip_identity(trip), "往返身份必须闭合"
    print("✓ 无法解析的返程日期经 X 属性往返（身份闭合，日历仍单日）")


def test_ics_long_unparsable_end_keeps_identity():
    """超过 100 字字段上限的脏返程日期仍需经 X 属性回导。

    否则回导把返程压成出发当日、身份键改变，重复导入会新增一条重复
    行程（去重键不同，trips-dedupe 也清不掉）。属性上限与导入端同为
    _MAX_ICS_X_ATTR_CHARS；超出该界的属性只被忽略、事件本身不丢。
    """
    from utils.trip_export import _MAX_ICS_X_ATTR_CHARS
    from utils.trip_import import trip_identity

    long_end = "待定" + "x" * 99  # 101 字符：超过字段上限、低于属性上限
    assert len(long_end) == 101
    trip = {
        "trip_id": "t-long-end",
        "origin": "",
        "destination": "上海",
        "start_date": "2026-12-05",
        "end_date": long_end,
        "purpose": "出差",
    }
    text = render_trips_ics([trip], "u1")
    unfolded = text.replace("\r\n ", "")
    assert f"X-ALIGO-TRIP-END:{long_end}" in unfolded
    rows, errors = parse_trips_ics(text)
    assert errors == [], errors
    assert len(rows) == 1, rows
    assert rows[0]["end_date"] == long_end, rows[0]
    assert trip_identity(rows[0]) == trip_identity(trip), "往返身份必须闭合"

    huge_end = "待定" + "y" * (_MAX_ICS_X_ATTR_CHARS + 10)
    trip2 = dict(trip, trip_id="t-huge-end", end_date=huge_end)
    text2 = render_trips_ics([trip2], "u1")
    assert "X-ALIGO-TRIP-END" not in text2
    rows2, errors2 = parse_trips_ics(text2)
    assert errors2 == [], errors2
    assert len(rows2) == 1, "属性超限只忽略属性，事件不能丢"
    assert rows2[0]["end_date"] == "2026-12-05"
    print("✓ 超长脏返程日期经 X 属性回导（属性上限 2000）")


def test_ics_old_file_without_x_attr_falls_back():
    """旧导出文件（无 X-ALIGO-TRIP-END）行为不变：回导为单日。"""
    trip = {
        "trip_id": "t-bad-end2",
        "origin": "",
        "destination": "上海",
        "start_date": "2026-12-05",
        "end_date": "待定",
        "purpose": "出差",
    }
    text = render_trips_ics([trip], "u1")
    lines = [
        line
        for line in text.replace("\r\n ", "").split("\r\n")
        if not line.startswith("X-ALIGO-TRIP-END:")
    ]
    rows, errors = parse_trips_ics("\r\n".join(lines))
    assert errors == [], errors
    assert rows[0]["end_date"] == "2026-12-05", rows
    print("✓ 旧导出文件无 X 属性时回导为单日（向后兼容）")


def test_ics_calendar_dtend_only_edit_is_honored():
    """外部日历只改 DTEND：以事件日期为准，旧机器段不能把改期回滚。"""
    trip = {
        "trip_id": "t-edit",
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-05",
        "end_date": "2026-12-07",
        "purpose": "出差",
    }
    text = render_trips_ics([trip], "u1")
    extended = text.replace(
        "DTEND;VALUE=DATE:20261208", "DTEND;VALUE=DATE:20261211"
    )
    rows, errors = parse_trips_ics(extended)
    assert errors == [] and rows[0]["end_date"] == "2026-12-10", rows
    shortened = text.replace(
        "DTEND;VALUE=DATE:20261208", "DTEND;VALUE=DATE:20261207"
    )
    rows, errors = parse_trips_ics(shortened)
    assert errors == [] and rows[0]["end_date"] == "2026-12-06", rows
    print("✓ 日历端只改 DTEND 的编辑被尊重（机器段不再回滚）")


def test_ics_x_attribute_does_not_override_external_dtend_edit():
    """X-ALIGO-TRIP-END 只在 DTEND 仍是导出端单日占位时采用：外部日历把
    「返程待定」事件改长（DTEND 变多日）后回导，改期不能被旧脏值回滚。"""
    trip = {
        "trip_id": "t-x-edit",
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-05",
        "end_date": "待定",
        "purpose": "出差",
    }
    text = render_trips_ics([trip], "u1")
    assert "X-ALIGO-TRIP-END:待定" in text, text
    rows, errors = parse_trips_ics(text)
    assert errors == [] and rows[0]["end_date"] == "待定", rows
    extended = text.replace(
        "DTEND;VALUE=DATE:20261206", "DTEND;VALUE=DATE:20261211"
    )
    assert extended != text, "测试载荷必须真的改到 DTEND"
    rows, errors = parse_trips_ics(extended)
    assert errors == [] and rows[0]["end_date"] == "2026-12-10", rows
    print("✓ X 属性不覆盖外部日历对 DTEND 的改期")


def test_ics_dirty_dates_use_x_attribute_only_when_needed():
    """X 属性仅承载真正无法解析的日期；旧式脏 end<start 仍由机器段闭合。"""
    slash = {
        "trip_id": "t-slash-end",
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-05",
        "end_date": "2026/12/20",
    }
    text = render_trips_ics([slash], "u1")
    assert "X-ALIGO-TRIP-END" not in text, "可解析的斜杠日期不需要 X 属性"
    from utils.trip_import import trip_identity

    rows, errors = parse_trips_ics(text)
    assert errors == [], errors
    assert trip_identity(rows[0]) == trip_identity(slash), rows
    # 形态合法但日历非法的日期（2026-13-40）同样进 X 属性：机器段的
    # 严格日期闸门不会采用它，只有 X 能让身份闭合
    impossible = dict(slash, trip_id="t-impossible", end_date="2026-13-40")
    text2 = render_trips_ics([impossible], "u1")
    assert "X-ALIGO-TRIP-END:2026-13-40" in text2
    rows, errors = parse_trips_ics(text2)
    assert errors == [], errors
    assert rows[0]["end_date"] == "2026-13-40", rows
    assert trip_identity(rows[0]) == trip_identity(impossible), rows
    print("✓ 可解析的旧格式日期不产生 X 属性且身份闭合；非法日历日期经 X 闭合")


def test_ics_empty_origin_roundtrip():
    """空出发地按原值写入 DESCRIPTION：往返后不能变成「出发地」占位行程。"""
    trips = [
        {
            "trip_id": "t1",
            "origin": "",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-01",
            "purpose": "出差",
        }
    ]
    text = render_trips_ics(trips, "u1")
    assert "Aligo 行程： → 上海" in text, "DESCRIPTION 保留空出发地"
    assert "出发地 → 上海" in text, "SUMMARY 仍是给人看的占位文案"
    rows, errors = parse_trips_ics(text)
    assert errors == []
    assert rows[0]["origin"] == "", rows[0]
    assert rows[0]["destination"] == "上海"
    print("✓ ICS 空出发地往返保真（不产生「出发地」占位）")


def test_ics_datetime_offset_converts_local_date():
    """Z / ±HHMM 的 DATE-TIME 先换算本机时区再取日期，不能直接截前 8 位。"""
    from datetime import datetime, timedelta, timezone

    text = (
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
        "DTSTART:20261110T233000-0500\n"
        "DTEND:20261111T013000-0500\n"
        "SUMMARY:越洋航班\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    rows, errors = parse_trips_ics(text)
    assert errors == []
    start_local = datetime(2026, 11, 10, 23, 30, tzinfo=timezone(-timedelta(hours=5)))
    start_local = start_local.astimezone()
    end_local = datetime(2026, 11, 11, 1, 30, tzinfo=timezone(-timedelta(hours=5)))
    end_local = end_local.astimezone()
    assert rows[0]["start_date"] == start_local.strftime("%Y-%m-%d"), rows[0]
    expected_end = end_local.date()
    if expected_end < start_local.date():
        expected_end = start_local.date()
    assert rows[0]["end_date"] == expected_end.strftime("%Y-%m-%d"), rows[0]

    zulu = (
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
        "DTSTART:20261110T233000Z\n"
        "SUMMARY:UTC 事件\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    rows, errors = parse_trips_ics(zulu)
    assert errors == []
    expected = datetime(2026, 11, 10, 23, 30, tzinfo=timezone.utc).astimezone()
    assert rows[0]["start_date"] == expected.strftime("%Y-%m-%d")
    print("✓ ICS 带时区 DATE-TIME 按本机日期导入")


def test_ics_timed_end_inclusive_except_midnight():
    """DATE-TIME 的 DTEND 是含尾时刻：只有恰好 00:00 才按排他日期减一天。"""
    def event(start: str, end: str) -> str:
        return (
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
            f"DTSTART:{start}\nDTEND:{end}\n"
            "SUMMARY:客户会议\n"
            "END:VEVENT\nEND:VCALENDAR\n"
        )

    rows, _ = parse_trips_ics(event("20261110T090000", "20261112T180000"))
    assert rows[0]["end_date"] == "2026-11-12", "跨日定时事件不能被减一天"

    rows, _ = parse_trips_ics(event("20261110T230000", "20261111T060000"))
    assert rows[0]["end_date"] == "2026-11-11", "红眼航班按落地日结束"

    rows, _ = parse_trips_ics(event("20261110T090000", "20261110T180000"))
    assert rows[0]["end_date"] == "2026-11-10", "同日定时事件当天结束"

    rows, _ = parse_trips_ics(event("20261110T090000", "20261111T000000"))
    assert rows[0]["end_date"] == "2026-11-10", "恰为 00:00 仍按排他日期处理"
    print("✓ ICS DATE-TIME 结束时刻含尾，仅 00:00 排他")


def test_ics_duration_with_timed_start_keeps_full_end_day():
    """DATE-TIME 起点 + 纯日 / 周 DURATION：结束时刻含尾，与等价 DTEND 一致。"""
    def event(start: str, duration: str) -> str:
        return (
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
            f"DTSTART:{start}\nDURATION:{duration}\n"
            "SUMMARY:客户会议\n"
            "END:VEVENT\nEND:VCALENDAR\n"
        )

    rows, _ = parse_trips_ics(event("20261110T090000", "P2D"))
    assert rows[0]["end_date"] == "2026-11-12", "定时起点的 P2D 不能少一天"
    rows, _ = parse_trips_ics(event("20261110T090000", "P1D"))
    assert rows[0]["end_date"] == "2026-11-11"
    rows, _ = parse_trips_ics(event("20261110T090000", "P1W"))
    assert rows[0]["end_date"] == "2026-11-17"
    rows, _ = parse_trips_ics(event("20261110T090000", "PT48H"))
    assert rows[0]["end_date"] == "2026-11-12"

    def date_event(duration: str) -> str:
        return (
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
            "DTSTART;VALUE=DATE:20261110\n"
            f"DURATION:{duration}\n"
            "SUMMARY:全天会议\n"
            "END:VEVENT\nEND:VCALENDAR\n"
        )

    # 全天（VALUE=DATE）起点仍按排他日期口径减一天
    rows, _ = parse_trips_ics(date_event("P2D"))
    assert rows[0]["end_date"] == "2026-11-11"
    rows, _ = parse_trips_ics(date_event("P2DT5H"))
    assert rows[0]["end_date"] == "2026-11-12"
    print("✓ ICS 定时起点 + 纯日/周时长结束日含尾")


def test_ics_inverted_dtend_warns_instead_of_silent_drop():
    """DTEND 能解析但早于 DTSTART：按单日导入并提示，不静默截断。"""
    def event(start: str, end: str) -> str:
        return (
            "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
            f"DTSTART;VALUE=DATE:{start}\n"
            f"DTEND;VALUE=DATE:{end}\n"
            "SUMMARY:北京 → 上海（出差）\n"
            "END:VEVENT\nEND:VCALENDAR\n"
        )

    rows, errors = parse_trips_ics(event("20261210", "20261208"))
    assert len(rows) == 1
    assert rows[0]["end_date"] == ""
    warnings = getattr(errors, "warnings", [])
    assert len(warnings) == 1 and "DTEND" in warnings[0][1], warnings

    # DATE-TIME 写反同样告警
    timed = (
        "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
        "DTSTART:20261210T180000\nDTEND:20261210T090000\n"
        "SUMMARY:写反的会议\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    rows, errors = parse_trips_ics(timed)
    assert rows[0]["end_date"] == ""
    assert len(getattr(errors, "warnings", [])) == 1

    # 合法的多日事件不产生告警
    rows, errors = parse_trips_ics(event("20261208", "20261210"))
    assert rows[0]["end_date"] == "2026-12-09"
    assert not getattr(errors, "warnings", [])
    print("✓ ICS 倒置 DTEND 告警而不静默截断")


def test_csv_formula_guard_roundtrip():
    """公式注入防护前导引号在导入端还原，含已有引号的值也可逆。"""
    from utils.trip_export import render_trips_csv

    trips = [
        {
            "origin": "-北京",
            "destination": "@上海",
            "start_date": "2026-12-01",
            "end_date": "",
            "purpose": "=1+1",
        },
        {
            "origin": "'@已有引号",
            "destination": "+86 广州",
            "start_date": "2026-12-02",
            "end_date": "",
            "purpose": "\t制表符开头",
        },
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-03",
            "end_date": "",
            "purpose": "普通行程",
        },
    ]
    rows, errors = parse_trips_csv(render_trips_csv(trips))
    assert errors == []
    # 导出按出发日期倒序（CSV / ICS / HTML 同一口径）：按出发地配对，
    # 不依赖行序
    by_origin = {row["origin"]: row for row in rows}
    assert len(by_origin) == len(trips)
    for original in trips:
        restored = by_origin[original["origin"]]
        for field in ("origin", "destination", "start_date", "end_date", "purpose"):
            assert restored[field] == original[field], (field, restored, original)
    print("✓ CSV 公式防护前缀往返还原（含已有引号）")


def test_csv_error_line_numbers_physical():
    """引号包裹的多行字段之后，报错行号必须是物理行号。"""
    text = (
        "出发地,目的地,出发日期,返程日期,目的\n"
        '北京,上海,2026-12-01,,"第一行\n第二行"\n'
        "北京,广州,2026-13-01,,\n"
    )
    rows, errors = parse_trips_csv(text)
    assert len(rows) == 1
    assert errors == [(4, "出发日期格式应为 YYYY-MM-DD：2026-13-01")], errors
    print("✓ CSV 报错行号为物理行号")


def test_csv_preserves_text_whitespace_and_trims_dates():
    """文本字段保留首尾空白（身份保真）；日期字段先去空白再解析。"""
    text = (
        "出发地,目的地,出发日期,返程日期,目的\n"
        " 北京 , 上海 , 2026-12-01 ,2026-12-02, 出差 \n"
    )
    rows, errors = parse_trips_csv(text)
    assert errors == [], errors
    row = rows[0]
    assert row["origin"] == " 北京 ", repr(row["origin"])
    assert row["destination"] == " 上海 ", repr(row["destination"])
    assert row["purpose"] == " 出差 ", repr(row["purpose"])
    assert row["start_date"] == "2026-12-01"
    # 纯空白的文本字段仍按空处理：目的地为空报错、目的归 None
    rows, errors = parse_trips_csv(
        "出发地,目的地,出发日期,目的\n北京,   ,2026-12-01,   \n"
    )
    assert rows == [] and errors[0][1] == "目的地为空", errors
    # 仅不可见字符的目的地与空白同口径
    rows, errors = parse_trips_csv(
        "出发地,目的地,出发日期\n北京,​,2026-12-01\n"
    )
    assert rows == [] and errors[0][1] == "目的地为空", errors
    rows, errors = parse_trips_csv(
        "目的地,出发日期,目的\n上海,2026-12-01,   \n"
    )
    assert errors == [] and rows[0]["purpose"] is None, rows
    print("✓ CSV 文本字段保真、空白归一、日期去空白")


def test_csv_balanced_misquote_merge_warns():
    """错位引号被后文引号闭合：仍导入但必须给出跨行告警。"""
    from utils.trip_import import import_trips_from_text

    text = (
        "出发地,目的地,出发日期,返程日期,目的\n"
        '广州,"深圳,2026-12-02\n北京,上海",2026-12-03,2026-12-03,会议\n'
    )
    rows, errors = parse_trips_csv(text)
    assert len(rows) == 1 and errors == [], (rows, errors)
    warns = getattr(errors, "warnings")
    assert warns.total == 1 and warns[0][0] == 2, list(warns)
    store = _ImportStore()
    result = import_trips_from_text(store, text)
    assert result["skipped_total"] == 0, "告警不改变跳过计数"
    assert result["warnings_total"] == 1
    assert result["warnings"][0]["line"] == 2
    # 合法多行目的不产生告警
    ok_text = (
        "出发地,目的地,出发日期,目的\n"
        '北京,上海,2026-12-01,"第一行\n第二行"\n'
    )
    _, ok_errors = parse_trips_csv(ok_text)
    assert getattr(ok_errors, "warnings").total == 0
    print("✓ 跨行错位引号告警（不拦截合法多行目的）")


def test_csv_unknown_optional_columns_warn():
    """可选列名拼错会被静默丢字段：必须列出未识别列而不是零告警成功。"""
    text = (
        "出发地,目的地,出发日期,结束日期,事由\n"
        "北京,上海,2026-12-01,2026-12-02,客户会议\n"
    )
    rows, errors = parse_trips_csv(text)
    assert len(rows) == 1 and errors == [], (rows, errors)
    row = rows[0]
    assert row["end_date"] == "" and row["purpose"] is None, row
    warns = getattr(errors, "warnings")
    assert warns.total == 1, list(warns)
    assert "未识别的列" in warns[0][1]
    assert "结束日期" in warns[0][1] and "事由" in warns[0][1]

    # 重复的已知列在映射建立后被忽略，但列名受支持：不误报
    _, dup_errors = parse_trips_csv(
        "目的地,目的地,出发日期\n上海,杭州,2026-12-01\n"
    )
    assert getattr(dup_errors, "warnings").total == 0

    # 导出文件恰好只含受支持表头：回导不产生新告警
    from utils.trip_export import render_trips_csv

    exported = render_trips_csv(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-01",
                "end_date": "",
                "purpose": "会议",
            }
        ]
    )
    _, export_errors = parse_trips_csv(exported)
    assert getattr(export_errors, "warnings").total == 0
    print("✓ 未识别的 CSV 列以警告提示（重复已知列 / 导出回导不误报）")


def test_csv_unclosed_quote_reports_record_start_and_lost_lines():
    """未闭合引号吞掉文件尾部：行号指向记录起点，按丢失物理行计数。"""
    text = (
        "出发地,目的地,出发日期,返程日期,目的\n"
        "北京,上海,2026-12-01,2026-12-01,会议\n"
        '广州,"深圳,2026-12-02,2026-12-02,会议\n'
        "杭州,苏州,2026-12-03,2026-12-03,会议\n"
        "南京,无锡,2026-12-04,2026-12-04,会议\n"
    )
    rows, errors = parse_trips_csv(text)
    assert len(rows) == 1, "前缀有效行必须保留"
    assert errors.total == 3, errors.total
    assert errors[0][0] == 3, errors
    assert "引号未闭合" in errors[0][1] and "3 个物理行" in errors[0][1], errors
    print("✓ 未闭合引号报记录起点并按丢失物理行计入跳过总数")


def test_parse_header_case_insensitive_and_skips_blank_lines():
    """英文表头不区分大小写；表头前空行 / BOM 不再误报「缺少必需列」。"""
    text = (
        "\n \nOrigin,Destination,Start_Date,End_Date,Purpose\n"
        "北京,上海,2026-12-01,2026-12-02,会议\n"
    )
    rows, errors = parse_trips_csv(text)
    assert errors == [] and len(rows) == 1, (rows, errors)
    assert rows[0]["destination"] == "上海"
    text2 = (
        "﻿\n\n出发地,目的地,出发日期\n"
        "北京,上海,2026-12-01\n"
        "北京,广州,2026-13-01,,\n"
    )
    rows2, errors2 = parse_trips_csv(text2)
    assert len(rows2) == 1, rows2
    assert errors2[0][0] == 5, errors2
    rows3, errors3 = parse_trips_csv("From,To,Date\n北京,上海,2026-12-01\n")
    assert rows3 == [] and errors3[0][0] == 1
    assert "缺少必需列" in errors3[0][1] and "实际表头" in errors3[0][1], errors3
    rows4, errors4 = parse_trips_csv("﻿\n\n")
    assert rows4 == [] and errors4[0][1] == "文件为空"
    print("✓ 表头大小写 / 前导空行 / 缺列回显 / 全空白文件")


def test_ics_user_timezone_conversion():
    """面板上报的浏览器时区决定定时事件取日期（与 CLI 本机时区同口径）。"""
    text = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\nUID:x\r\nDTSTART:20261110T233000Z\r\n"
        "SUMMARY:北京 → 上海（会议）\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    rows, errors = parse_trips_ics(text, user_tz="Asia/Shanghai")
    assert errors == [] and rows[0]["start_date"] == "2026-11-11", rows
    rows, errors = parse_trips_ics(text, user_tz="UTC")
    assert errors == [] and rows[0]["start_date"] == "2026-11-10", rows
    tzid_text = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\nUID:y\r\n"
        "DTSTART;TZID=Asia/Shanghai:20261111T073000\r\n"
        "SUMMARY:北京 → 上海（会议）\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    rows, errors = parse_trips_ics(tzid_text, user_tz="UTC")
    assert errors == [] and rows[0]["start_date"] == "2026-11-10", rows
    # 非法时区回退本机时区，不能中断导入
    rows, errors = parse_trips_ics(text, user_tz="Not/AZone")
    assert errors == [] and rows[0]["start_date"].startswith("2026-11-")
    print("✓ ICS 导入按浏览器时区换算定时事件日期")


def test_parse_ics_row_limit_can_be_disabled_for_export_roundtrip():
    """只读导出自检可解析超过单次导入上限的全量 ICS，默认上限不变。"""
    events = "".join(
        "BEGIN:VEVENT\r\nUID:%d\r\nDTSTART;VALUE=DATE:20261201\r\n"
        "SUMMARY:北京 → 上海（会议）\r\nEND:VEVENT\r\n" % index
        for index in range(5001)
    )
    text = "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + events + "END:VCALENDAR\r\n"
    rows, errors = parse_trips_ics(text, max_rows=None)
    assert len(rows) == 5001 and errors == []
    with pytest.raises(ValueError):
        parse_trips_ics(text)
    print("✓ ICS 解析行数上限可显式关闭（默认仍 5000）")


def test_trip_skip_label_and_roundtrip_counts():
    """跳过标签格式区分物理行 / 事件序号；回导自检计数与导入端一致。"""
    from utils.trip_export import render_trips_csv, render_trips_ics
    from utils.trip_import import trip_export_roundtrip_problems, trip_skip_label

    assert trip_skip_label(3, "csv") == "第3行"
    assert trip_skip_label(2, "ics") == "事件2"
    assert trip_skip_label(0, "ics") == ""
    assert trip_skip_label("x", "csv") == "第0行"
    bad = [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-05",
            "end_date": "2026-12-01",
        }
    ]
    total, errors = trip_export_roundtrip_problems(
        render_trips_csv(bad), is_ics=False
    )
    assert total == 1 and errors, (total, errors)
    long_trip = [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-05",
            "end_date": "2026-12-06",
            "purpose": "A" * 150,
        }
    ]
    total_ics, _ = trip_export_roundtrip_problems(
        render_trips_ics(long_trip, "u1"), is_ics=True
    )
    assert total_ics == 1, total_ics
    total_empty, _ = trip_export_roundtrip_problems(
        render_trips_ics([], "u1"), is_ics=True
    )
    assert total_empty == 0
    print("✓ 跳过标签格式 / 导出回导自检计数")


def test_ics_unparsable_end_roundtrip_no_duplicate_real_store():
    """真实存储：脏返程日期导出 ICS 再导入只更新、不重复新增。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils.trip_import import import_trips_from_text

    store = LongTermMemory("u-x-roundtrip", tempfile.mkdtemp())
    store.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-05",
                "end_date": "待定",
                "purpose": "会议",
            }
        ]
    )
    text = render_trips_ics(store.get_trip_history(limit=None), "u-x-roundtrip")
    result = import_trips_from_text(store, text)
    assert result["created"] == 0 and result["updated"] == 1, result
    trips = store.get_trip_history(limit=None)
    assert len(trips) == 1 and trips[0]["end_date"] == "待定", trips
    assert store.data["statistics"]["total_trips"] == 1
    print("✓ 脏返程日期 ICS 往返不再重复新增（真实存储）")


def test_slash_date_roundtrip_no_duplicate_real_store():
    """真实存储：斜杠旧格式日期导出 CSV / ICS 再导入只更新、不丢行。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils.trip_export import render_trips_csv
    from utils.trip_import import import_trips_from_text

    store = LongTermMemory("u-slash-roundtrip", tempfile.mkdtemp())
    store.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026/3/12",
                "end_date": "2026/3/13",
                "purpose": "会议",
            }
        ]
    )
    trips = store.get_trip_history(limit=None)
    for text in (render_trips_csv(trips), render_trips_ics(trips, "u-slash-roundtrip")):
        result = import_trips_from_text(store, text)
        assert result["created"] == 0 and result["updated"] == 1, result
    assert len(store.get_trip_history(limit=None)) == 1
    print("✓ 斜杠旧格式日期 CSV / ICS 往返不新建重复行程")


def test_runner_imports_ics_and_dedupes(monkeypatch):
    store = _ImportStore()
    monkeypatch.setattr(
        storage, "create_long_term_memory", lambda *args, **kwargs: store
    )
    trips = [
        {
            "trip_id": "t1",
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        }
    ]
    path = _write_ics(render_trips_ics(trips, "u-ics"))

    captured = io.StringIO()
    real_stdout = sys.stdout
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone(
            "u-ics", path, as_json=True, as_ics=True
        )
    finally:
        sys.stdout = real_stdout
    payload = json.loads(captured.getvalue())
    assert code == 0 and payload["format"] == "ics"
    assert payload["created"] == 1 and payload["skipped"] == []

    # 不传 --ics 时按内容（BEGIN:VCALENDAR）自动识别；重复导入只更新
    captured = io.StringIO()
    sys.stdout = captured
    try:
        code = cli.run_trips_import_standalone("u-ics", path, as_json=True)
    finally:
        sys.stdout = real_stdout
    payload = json.loads(captured.getvalue())
    assert code == 0 and payload["format"] == "ics"
    assert payload["created"] == 0 and payload["updated"] == 1
    assert len(store.trips) == 1 and store.saved[-1]["end_date"] == "2026-12-03"
    print("✓ ICS 导入 + 自动识别 + 去重")


def test_runner_dispatch_ics(monkeypatch):
    calls = []
    monkeypatch.setattr(
        cli,
        "run_trips_import_standalone",
        lambda user_id, path, as_json=False, as_ics=False, dry_run=False: (
            calls.append((user_id, path, as_json, as_ics, dry_run)) or 0
        ),
    )
    monkeypatch.setattr(
        sys, "argv", ["cli.py", "trips-import", "u1", "x.ics", "--ics", "--json"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("u1", "x.ics", True, True, False)

    monkeypatch.setattr(
        sys, "argv", ["cli.py", "trips-import", "u1", "x.ics", "--dry-run"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert calls[-1] == ("u1", "x.ics", False, False, True)

    monkeypatch.setattr(sys, "argv", ["cli.py", "trips-import", "u1", "--ics"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2
    print("✓ trips-import dispatch --ics / --dry-run")


def test_ics_extreme_year_datetime_skipped():
    """可解析但换算越界的 DATE-TIME（0001-01-01+1400）逐事件跳过不崩溃。"""
    from utils.trip_import import parse_trips_ics

    ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "BEGIN:VEVENT",
            "UID:extreme-1",
            "SUMMARY:北京 → 上海（出差）",
            "DTSTART:00010101T000000+1400",
            "DTEND:00010102T000000+1400",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    rows, errors = parse_trips_ics(ics)
    assert rows == [], rows
    assert errors, "越界时间要按非法事件报告而不是静默通过"
    print("✓ 极端年份的 ICS 时间按非法事件跳过")


def test_ics_extreme_year_tzid_datetime_skipped():
    """TZID 换算越界（0001 年）逐事件跳过，同一 ICS 其余事件照常导入。"""
    from utils.trip_import import parse_trips_ics

    ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "BEGIN:VEVENT",
            "UID:extreme-tzid",
            "SUMMARY:北京 → 上海（出差）",
            "DTSTART;TZID=Asia/Shanghai:00010101T000000",
            "DTEND;TZID=Asia/Shanghai:00010102T000000",
            "END:VEVENT",
            "BEGIN:VEVENT",
            "UID:valid-after",
            "SUMMARY:北京 → 广州（出差）",
            "DTSTART:20261110T090000",
            "DTEND:20261111T180000",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    rows, errors = parse_trips_ics(ics)
    assert errors == [(1, "缺少或非法的 DTSTART")], errors
    assert len(rows) == 1, rows
    assert rows[0]["start_date"] == "2026-11-10"
    print("✓ TZID 极端年份的 ICS 事件按非法事件跳过、其余照常导入")


def test_import_trips_from_text_csv_and_ics():
    """CSV / ICS 文本导入：解析、去重模拟（dry-run）与格式自动识别。"""
    from utils.trip_import import import_trips_from_text

    csv_text = (
        "出发地,目的地,出发日期,返程日期,目的\n"
        "北京,上海,2026-12-01,2026-12-03,出差\n"
    )
    store = _ImportStore()
    result = import_trips_from_text(store, csv_text)
    assert result["format"] == "csv"
    assert (result["rows"], result["created"], result["updated"]) == (1, 1, 0)
    assert store.saved and store.saved[0]["destination"] == "上海"

    store = _ImportStore()
    store.trips.append(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        }
    )
    dry = import_trips_from_text(store, csv_text, dry_run=True)
    assert (dry["rows"], dry["created"], dry["updated"]) == (1, 0, 1)
    assert store.saved == [], "dry-run 不能写库"

    ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "BEGIN:VEVENT",
            "UID:web-import-1",
            "SUMMARY:北京 → 广州（出差）",
            "DTSTART:20261210T090000",
            "DTEND:20261211T180000",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    store = _ImportStore()
    ics_result = import_trips_from_text(store, ics)
    assert ics_result["format"] == "ics"
    assert ics_result["rows"] == 1
    assert store.saved and store.saved[0]["destination"] == "广州"

    empty = import_trips_from_text(_ImportStore(), "不是行程")
    assert empty["rows"] == 0 and empty["skipped"]
    print("✓ 行程文本导入（CSV / dry-run 去重 / ICS 自动识别 / 无可导入项）")


def test_import_rejects_oversized_bad_text_and_caps_skipped():
    """行数上限 / NUL 文本整份拒绝 / 解析错误列表有界。"""
    import utils.trip_import as trip_import

    header = "origin,destination,start_date,end_date,purpose\n"
    big = header + "".join(
        f"北京,D{i},2026-01-01,,出差\n" for i in range(5001)
    )
    with pytest.raises(ValueError, match="单次最多导入 5000 条"):
        trip_import.import_trips_from_text(_ImportStore(), big)

    # CSV 的 NUL 行为随 Python 版本不同（3.10 的 csv 直接报错整行），
    # 用 iCalendar 验证同一字段校验分支
    with pytest.raises(ValueError, match="NUL"):
        trip_import.import_trips_from_text(
            _ImportStore(),
            "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\n"
            "DTSTART;VALUE=DATE:20261201\nDTEND;VALUE=DATE:20261202\n"
            "SUMMARY:北\x00京\nEND:VEVENT\nEND:VCALENDAR\n",
        )

    bad_rows = header + "".join("坏行\n" for _ in range(200))
    result = trip_import.import_trips_from_text(_ImportStore(), bad_rows)
    assert result["rows"] == 0
    assert len(result["skipped"]) == trip_import._MAX_SKIPPED == 50
    assert result["skipped_total"] == 200
    print("✓ 行程导入行数上限 / NUL 拒绝 / 错误列表有界")


def test_import_preserves_existing_purpose():
    """缺省目的不覆盖已有行程的目的；新行程才补默认「出差」。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils.trip_import import import_trips_from_text

    store = LongTermMemory("u-import-purpose", tempfile.mkdtemp())
    assert store.save_trip_history(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "客户会议",
        }
    )
    result = import_trips_from_text(
        store,
        "origin,destination,start_date,end_date\n"
        "北京,上海,2026-12-01,2026-12-03\n",
    )
    assert result["updated"] == 1
    existing = next(
        trip
        for trip in store.get_trip_history(limit=None)
        if trip["destination"] == "上海"
    )
    assert existing["purpose"] == "客户会议", "缺省目的不能覆盖用户改过的目的"

    result2 = import_trips_from_text(
        store,
        "origin,destination,start_date,end_date\n"
        "北京,杭州,2026-12-10,2026-12-11\n",
    )
    assert result2["created"] == 1
    created = next(
        trip
        for trip in store.get_trip_history(limit=None)
        if trip["destination"] == "杭州"
    )
    assert created["purpose"] == "出差", "新行程缺省目的补「出差」"
    print("✓ 行程导入缺省目的保留已有 / 新行程补默认")


def test_ics_regex_scan_is_bounded():
    """恶意超长 DESCRIPTION / SUMMARY 只扫描前缀，正则不会二次方回溯。"""
    import time

    from utils.trip_import import parse_trips_ics

    evil = " → " * 40000
    text = (
        "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\n"
        "DTSTART;VALUE=DATE:20261110\nDTEND;VALUE=DATE:20261111\n"
        f"DESCRIPTION:Aligo 行程：{evil}\n"
        f"SUMMARY:{evil}\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    started = time.perf_counter()
    rows, errors = parse_trips_ics(text)
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"超长 SUMMARY/DESCRIPTION 解析耗时 {elapsed:.2f}s"
    # 超长字段按行跳过（与 Web / CLI 的 100 字上限一致），解析本身仍有界
    assert rows == []
    assert any("超过 100 字" in reason for _, reason in errors), errors
    print("✓ ICS 超长 SUMMARY / DESCRIPTION 解析有界且按行拒绝")


def test_import_force_ics_and_purpose_precedence():
    """--ics 强制按 iCalendar 解析；同文件内空白目的不覆盖前一行给出的目的。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils.trip_import import import_trips_from_text

    csv_text = (
        "origin,destination,start_date,end_date\n"
        "北京,上海,2026-12-01,2026-12-03\n"
    )
    forced = import_trips_from_text(
        _ImportStore(), csv_text, dry_run=True, force_ics=True
    )
    assert forced["format"] == "ics"
    assert forced["rows"] == 0, "--ics 必须按 iCalendar 解析（CSV 文本没有 VEVENT）"

    store = LongTermMemory("u-import-purpose-order", tempfile.mkdtemp())
    text = (
        "origin,destination,start_date,end_date,purpose\n"
        "北京,上海,2026-12-01,2026-12-03,客户会议\n"
        "北京,上海,2026-12-01,2026-12-03,\n"
    )
    result = import_trips_from_text(store, text)
    assert (result["created"], result["updated"]) == (1, 1)
    trip = store.get_trip_history(limit=None)[0]
    assert trip["purpose"] == "客户会议", (
        "后一行空白目的不能覆盖本批前一行显式给出的目的"
    )
    print("✓ 导入 --ics 强制格式 / 批内目的优先级")


def test_import_rejects_oversized_raw_text(monkeypatch):
    """解析前先拒绝超过原始文本上限的文件（CLI 无请求体上限）。"""
    import utils.trip_import as trip_import

    monkeypatch.setattr(trip_import, "_MAX_IMPORT_CHARS", 100)
    with pytest.raises(ValueError, match="导入文件过大"):
        trip_import.import_trips_from_text(_ImportStore(), "x" * 101)
    print("✓ 导入原始文本上限")


def test_parse_rejects_overlong_fields():
    """字段超过 100 字按行跳过（与 Web / CLI 写入口径一致）。"""
    from utils.trip_import import parse_trips_csv

    long_dest = "目" * 101
    rows, errors = parse_trips_csv(
        "出发地,目的地,出发日期\n北京,%s,2026-01-05\n上海,%s,2026-01-06\n"
        % (long_dest, "目" * 100)
    )
    assert [row["destination"] for row in rows] == ["目" * 100]
    assert any("字段 destination 超过 100 字" in reason for _, reason in errors)
    print("✓ 超长字段按行跳过（100 字边界保留）")


def test_parse_row_cap_fails_fast():
    """超过 5000 行的文件在解析阶段就报错（不先物化全部行 / 错误）。"""
    from utils.trip_import import parse_trips_csv

    body = "出发地,目的地,出发日期\n" + "".join(
        f"北京,城市{i},2026-01-05\n" for i in range(5001)
    )
    with pytest.raises(ValueError, match="单次最多导入 5000 条"):
        parse_trips_csv(body)
    print("✓ 超 5000 行在解析阶段快速失败")


def test_parse_errors_materialization_is_bounded():
    """大量坏行的错误列表有界：只物化前 1000 条，total 精确计数。"""
    from utils.trip_import import parse_trips_csv

    body = "出发地,目的地,出发日期\n" + "北京,,2026-01-05\n" * 2000
    rows, errors = parse_trips_csv(body)
    assert rows == []
    assert len(errors) == 1000
    assert errors.total == 2000
    print("✓ 解析错误列表有界（total 精确）")
def test_ics_roundtrip_dirty_dates_closed():
    """end<start / 9999-12-31 的脏日期导出再导入仍按同一身份（不新增重复）。"""
    from utils.trip_export import render_trips_ics
    from utils.trip_import import parse_trips_ics, trip_identity

    cases = [
        {
            "trip_id": "t1",
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-05",
            "end_date": "2026-12-01",
            "purpose": "出差",
        },
        {
            "trip_id": "t2",
            "origin": "北京",
            "destination": "广州",
            "start_date": "9999-12-31",
            "end_date": "9999-12-31",
            "purpose": "出差",
        },
    ]
    rows, errors = parse_trips_ics(render_trips_ics(cases, "u1"))
    assert errors == [], errors
    by_destination = {row["destination"]: row for row in rows}
    for case in cases:
        row = by_destination[case["destination"]]
        assert trip_identity(row) == trip_identity(case), case
    print("✓ ICS 脏日期往返身份闭合")


def test_ics_unfold_long_line_is_linear():
    """超长折行展开必须线性完成（旧实现逐段拼接字符串是 O(n²)，5M 要 20+ 秒）。"""
    import time

    from utils.trip_import import _unfold_ics

    payload = "A" * 3_000_000
    folded = "\r\n ".join(
        payload[index : index + 75] for index in range(0, len(payload), 75)
    )
    text = "BEGIN:VEVENT\r\nX:" + folded + "\r\nEND:VEVENT"
    started = time.monotonic()
    lines = _unfold_ics(text)
    elapsed = time.monotonic() - started
    assert lines[0] == "BEGIN:VEVENT"
    assert lines[1] == "X:" + payload
    assert elapsed < 5.0, f"展开 3M 字符折行耗时 {elapsed:.1f}s（疑似恢复 O(n²)）"
    print("✓ 超长 ICS 折行线性展开")


def test_ics_roundtrip_linebreak_identity_closed():
    """字段内 CR / CRLF 导出往返后身份不变（不再重复新增）。"""
    from utils.trip_export import render_trips_ics
    from utils.trip_import import parse_trips_ics, trip_identity

    trip = {
        "trip_id": "t3",
        "origin": "北京",
        "destination": "a\rb\r\nc",
        "start_date": "2026-12-05",
        "end_date": "2026-12-06",
    }
    rows, errors = parse_trips_ics(render_trips_ics([trip], "u1"))
    assert errors == [], errors
    assert trip_identity(rows[0]) == trip_identity(trip)
    print("✓ ICS 换行归一后身份闭合")


def test_ics_unescape_preserves_unknown_escapes():
    """RFC 之外的转义保留反斜杠：静默吞掉会把 C:\\temp 改写成 C:temp。"""
    from utils.trip_import import _ics_unescape

    assert _ics_unescape("C:\\temp") == "C:\\temp"
    assert _ics_unescape("x\\dy\\uz") == "x\\dy\\uz"
    assert _ics_unescape("a\\;b\\,c") == "a;b,c"
    assert _ics_unescape("line1\\nline2") == "line1\nline2"
    assert _ics_unescape("path\\\\to") == "path\\to"
    print("✓ ICS 未知转义保留反斜杠")


def test_ics_summary_balanced_full_width_parens():
    """SUMMARY 回退按最外层括号拆分：目的 / 目的地含全角括号都不跑偏。"""

    def row_for(summary):
        text = (
            "BEGIN:VEVENT\n"
            "DTSTART;VALUE=DATE:20261205\n"
            f"SUMMARY:{summary}\n"
            "END:VEVENT\n"
        )
        rows, errors = parse_trips_ics(text)
        assert errors == [], errors
        return rows[0]

    nested_purpose = row_for("北京 → 上海（会议（重要））")
    assert nested_purpose["origin"] == "北京", nested_purpose
    assert nested_purpose["destination"] == "上海", nested_purpose
    assert nested_purpose["purpose"] == "会议（重要）", nested_purpose

    paren_destination = row_for("北京 → 上海（浦东）（会议）")
    assert paren_destination["destination"] == "上海（浦东）", paren_destination
    assert paren_destination["purpose"] == "会议", paren_destination

    plain = row_for("外部日历事件")
    assert plain["destination"] == "外部日历事件", plain

    normal = row_for("北京 → 杭州（出差）")
    assert normal["destination"] == "杭州", normal
    assert normal["purpose"] == "出差", normal
    print("✓ SUMMARY 全角括号按最外层配对拆分")


def test_import_rejects_when_total_limit_would_be_exceeded(monkeypatch):
    """导入不能把行程总数推过上限；与现有行程重复的行不计入新增。"""
    from utils import trip_import as module

    store = _ImportStore()
    store.trips.append(
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "2026-12-03",
            "purpose": "出差",
        }
    )
    monkeypatch.setattr(module, "MAX_TOTAL_TRIPS", 1)
    duplicate_csv = (
        "出发地,目的地,出发日期,返程日期,目的\n"
        "北京,上海,2026-12-01,2026-12-03,出差\n"
    )
    result = module.import_trips_from_text(store, duplicate_csv)
    assert (result["created"], result["updated"]) == (0, 1), result

    new_csv = (
        "出发地,目的地,出发日期,返程日期,目的\n"
        "北京,杭州,2026-12-02,,\n"
    )
    with pytest.raises(ValueError, match="上限"):
        module.import_trips_from_text(store, new_csv, dry_run=True)
    with pytest.raises(ValueError, match="上限"):
        module.import_trips_from_text(store, new_csv)
    print("✓ 行程导入总量上限（重复行不计入新增）")

def test_parse_csv_row_limit_can_be_disabled_for_export_roundtrip():
    """只读回导检查可关闭行数上限；导入路径默认仍受限。"""
    from utils.trip_export import render_trips_csv

    trips = [
        {"origin": "北京", "destination": f"城市{i}", "start_date": "2026-12-05"}
        for i in range(5001)
    ]
    text = render_trips_csv(trips)
    with pytest.raises(ValueError, match="最多导入"):
        parse_trips_csv(text)
    rows, errors = parse_trips_csv(text, max_rows=None)
    assert len(rows) == 5001 and errors == []
    print("✓ 导出的超限 CSV 可关闭行数上限回读")

def test_trip_export_import_limit_levels():
    """导出超过导入上限时给出「回导会被拒」级别（导出本身仍成功）。"""
    from utils.trip_import import (
        WEB_IMPORT_MAX_CHARS,
        trip_export_import_limit,
        trip_export_import_limit_note,
    )

    assert trip_export_import_limit("a" * 1000) == ""
    assert trip_export_import_limit("a" * (WEB_IMPORT_MAX_CHARS + 1)) == "panel"
    assert trip_export_import_limit("a" * 5_000_001) == "cli"
    # 字节超 2MB 但字符数未超面板上限（多字节字符）也按面板级提示
    assert trip_export_import_limit("汉" * 600_000) == "panel"
    assert "CLI" in trip_export_import_limit_note("cli")
    assert "面板" in trip_export_import_limit_note("panel")
    print("✓ 行程导出导入上限级别判定")


def test_ics_unparsable_dtend_warns_instead_of_silent_drop():
    """DTEND 写了但无法解析：仍按单日导入，但经 warnings 提示返程被截。"""
    text = (
        "BEGIN:VCALENDAR\nVERSION:2.0\n"
        "BEGIN:VEVENT\n"
        "DTSTART;VALUE=DATE:20261110\n"
        "DTEND;VALUE=DATE:20260231\n"
        "SUMMARY:北京 → 上海（出差）\n"
        "END:VEVENT\n"
        "END:VCALENDAR\n"
    )
    rows, errors = parse_trips_ics(text)
    assert len(rows) == 1
    assert rows[0]["start_date"] == "2026-11-10"
    assert rows[0]["end_date"] == ""
    warnings = getattr(errors, "warnings", [])
    assert len(warnings) == 1 and "DTEND" in warnings[0][1]
    # 没有 DTEND 的合法单日事件不产生告警
    plain = text.replace("DTEND;VALUE=DATE:20260231\n", "")
    rows, errors = parse_trips_ics(plain)
    assert len(rows) == 1
    assert not getattr(errors, "warnings", [])
    print("✓ ICS 非法 DTEND 告警而不静默截断")


def test_parse_csv_normalizes_crlf_like_cli():
    """面板原样文本（CRLF）与 CLI 通用换行读法归一：多行字段字面值一致。

    Windows / Excel 保存的导出文件经面板带 CRLF、经 CLI 是 LF；此前
    同一文件两个入口入库的多行字段字面值不同，边界长度还会整行丢。
    """
    from utils.trip_export import render_trips_csv

    trips = [
        {
            "origin": "北京",
            "destination": "上海",
            "start_date": "2026-12-01",
            "end_date": "",
            "purpose": "第一行\n第二行",
        }
    ]
    lf_text = render_trips_csv(trips)
    crlf_text = lf_text.replace("\n", "\r\n")
    lf_rows, lf_errors = parse_trips_csv(lf_text)
    crlf_rows, crlf_errors = parse_trips_csv(crlf_text)
    assert lf_errors == [] and crlf_errors == []
    assert crlf_rows == lf_rows
    assert crlf_rows[0]["purpose"] == "第一行\n第二行"
    # 边界：100 字 + 一个换行，CRLF 也只占 100 个字面字符
    boundary = "长" * 99 + "\n"
    rows, errors = parse_trips_csv(
        render_trips_csv([{**trips[0], "purpose": boundary}]).replace(
            "\n", "\r\n"
        )
    )
    assert errors == [] and len(rows) == 1, errors
    assert rows[0]["purpose"] == boundary
    print("✓ CSV 入口无关：CRLF 与 LF 解析结果一致")


def test_import_trips_volume_guard_blocks_write(monkeypatch):
    """导入后导出体积越限：与备份恢复同一互斥 + 复核，拒绝且不写库。"""
    from utils import user_import as ui
    from utils.errors import ImportVolumeError
    from utils.trip_import import import_trips_from_text

    entered: list[str] = []

    @contextlib.contextmanager
    def fake_exclusion(store):
        entered.append("lock")
        yield

    monkeypatch.setattr(ui, "_import_exclusion", fake_exclusion)
    monkeypatch.setattr(
        ui,
        "merged_backup_limit_problem",
        lambda store, sections, **kwargs: "约 60.0 MB 超过导入上限 50 MB",
    )
    store = _ImportStore()
    text = (
        "出发地,目的地,出发日期\n"
        "北京,上海,2026-12-01\n"
    )
    raised = None
    try:
        import_trips_from_text(store, text)
    except ImportVolumeError as exc:
        raised = exc
    assert raised is not None, "越限必须拒绝导入"
    assert "导入中止" in str(raised)
    assert entered == ["lock"], entered
    assert store.trips == [], "越限时不能写入任何行程"
    print("✓ trips-import 导入互斥内复核导出体积，越限拒绝")


def test_x_attr_end_with_newline_roundtrip():
    """含换行的脏返程日期经 X 属性往返（导出投影本就保留 LF）。"""
    from utils.trip_export import render_trips_ics
    from utils.trip_import import parse_trips_ics, trip_identity

    trip = {
        "trip_id": "t-newline-end",
        "origin": "北京",
        "destination": "上海",
        "start_date": "2026-12-05",
        "end_date": "2026-01-02\n备注",
        "purpose": "出差",
    }
    rows, errors = parse_trips_ics(render_trips_ics([trip], "u1"))
    assert errors == [], errors
    assert len(rows) == 1, rows
    assert rows[0]["end_date"] == "2026-01-02\n备注", rows[0]
    assert trip_identity(rows[0]) == trip_identity(trip), "往返身份必须闭合"
    print("✓ 含换行的返程日期经 X 属性往返（身份闭合）")


def test_ics_uid_token_parsed_from_own_export_only():
    """只保存本工具导出的完整 UID；外部日历的任意 UID 仍被忽略。"""
    from utils.trip_import import parse_trips_ics

    template = (
        "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\n"
        "{uid}"
        "DTSTART;VALUE=DATE:20261110\n"
        "SUMMARY:北京 → 上海（出差）\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    external, errors = parse_trips_ics(
        template.format(uid="UID:abc-123@example.com\n")
    )
    assert errors == [], errors
    assert "uid_token" not in external[0]
    full_uid = "aligo-0123456789abcdef@aligo.local"
    own, errors2 = parse_trips_ics(template.format(uid=f"UID:{full_uid}\n"))
    assert errors2 == [], errors2
    assert own[0]["uid_token"] == full_uid
    print("✓ ICS 导入只沿用本工具的完整 UID")


def test_ics_uid_survives_reimport_real_store():
    """真实存储：导出的 ICS 导入到空库后再导出，日历 UID 逐字不变。"""
    import tempfile

    from context.long_term_memory import LongTermMemory
    from utils.trip_export import render_trips_ics
    from utils.trip_import import import_trips_from_text

    def uids(text):
        return [
            line
            for line in text.replace("\r\n ", "").split("\r\n")
            if line.startswith("UID:")
        ]

    source = LongTermMemory("u-uid-src", tempfile.mkdtemp())
    source.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-05",
                "end_date": "2026-12-06",
                "purpose": "会议",
            }
        ]
    )
    exported = render_trips_ics(
        source.get_trip_history(limit=None), "u-uid-src"
    )
    target = LongTermMemory("u-uid-src", tempfile.mkdtemp())
    result = import_trips_from_text(target, exported)
    assert result["created"] == 1 and result["updated"] == 0, result
    reexported = render_trips_ics(
        target.get_trip_history(limit=None), "u-uid-src"
    )
    assert uids(reexported) == uids(exported), (
        uids(reexported),
        uids(exported),
    )
    # 同库重复导入仍稳定（去重更新不刷新 UID）
    again = import_trips_from_text(target, exported)
    assert again["created"] == 0 and again["updated"] == 1, again
    reexported2 = render_trips_ics(
        target.get_trip_history(limit=None), "u-uid-src"
    )
    assert uids(reexported2) == uids(exported)
    print("✓ ICS 换库导入后再导出 UID 逐字复用（真实存储）")


def test_ics_uid_conflict_falls_back_to_random_token():
    """同库另一条行程已占用完整 UID 时不再复用（回退随机 token）。"""
    import re as _re
    import tempfile

    from context.long_term_memory import LongTermMemory

    store = LongTermMemory("u-uid-conflict", tempfile.mkdtemp())
    full_uid = "aligo-0123456789abcdef@aligo.local"
    store.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "上海",
                "start_date": "2026-12-05",
                "end_date": "2026-12-06",
                "purpose": "会议",
                "uid_token": full_uid,
            }
        ]
    )
    store.save_trip_histories(
        [
            {
                "origin": "北京",
                "destination": "广州",
                "start_date": "2026-12-08",
                "end_date": "2026-12-09",
                "purpose": "另一行程",
                "uid_token": full_uid,
            }
        ]
    )
    trips = store.get_trip_history(limit=None)
    assert len(trips) == 2, trips
    assert trips[0]["uid_token"] == full_uid
    assert _re.fullmatch(r"[0-9a-f]{16}", trips[1]["uid_token"]), trips[1]
    print("✓ 同库 UID 冲突回退随机 token")


def test_ics_duration_supported():
    """RFC 5545 DURATION：多日全天事件不再被静默压成单日。"""
    from utils.trip_import import parse_trips_ics

    def parse_event(extra, start="DTSTART;VALUE=DATE:20261110\n"):
        text = (
            "BEGIN:VCALENDAR\nVERSION:2.0\nBEGIN:VEVENT\n"
            + start
            + extra
            + "SUMMARY:北京 → 上海（出差）\nEND:VEVENT\nEND:VCALENDAR\n"
        )
        return parse_trips_ics(text)

    rows, errors = parse_event("DURATION:P3D\n")
    assert errors == [], errors
    assert rows[0]["end_date"] == "2026-11-12", rows
    # 与 DTEND;VALUE=DATE:20261113（排他）等价
    rows2, _ = parse_event("DTEND;VALUE=DATE:20261113\n")
    assert rows2[0]["end_date"] == rows[0]["end_date"]
    # 含时间分量：结束时刻含在内
    rows3, errors3 = parse_event(
        "DURATION:P2DT5H\n", start="DTSTART:20261110T000000\n"
    )
    assert errors3 == [], errors3
    assert rows3[0]["end_date"] == "2026-11-12", rows3
    # 周分量
    rows_week, _ = parse_event("DURATION:P1W\n")
    assert rows_week[0]["end_date"] == "2026-11-16", rows_week
    # 非法时长：单日 + 告警（不能静默）
    rows4, errors4 = parse_event("DURATION:P3X\n")
    assert rows4[0]["end_date"] == ""
    reasons = [reason for _, reason in getattr(errors4, "warnings", [])]
    assert any("时长" in reason for reason in reasons), reasons
    print("✓ ICS DURATION 解析（P3D / P1W / 含时 / 非法告警）")


def test_ics_duration_overlong_or_overflowing_falls_back():
    """超长 / 越界 DURATION 只降级该事件时长，不能中断整份日历导入。

    CPython 对 ``int(str)`` 有 4300 位转换上限（ValueError），timedelta
    构造又要求分量在 C long 范围（OverflowError）：不可信日历里的
    ``DURATION:P<4301 个 9>D`` 曾让 parse_trips_ics 直接抛出，同文件其它
    合法事件全部不导入。
    """
    from utils.trip_import import parse_trips_ics

    def build(duration_line: str) -> str:
        return (
            "BEGIN:VCALENDAR\nVERSION:2.0\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261110\nDURATION:P3D\n"
            "SUMMARY:北京 → 上海（出差）\nEND:VEVENT\n"
            "BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261120\n"
            + duration_line
            + "SUMMARY:上海 → 北京（返程）\nEND:VEVENT\nEND:VCALENDAR\n"
        )

    for duration_line in (
        "DURATION:P" + "9" * 4301 + "D\n",  # 超过 int 字符串转换上限
        "DURATION:P" + "9" * 10 + "W\n",  # 周分量超出 C long
        "DURATION:P" + "9" * 10 + "D\n",
        "DURATION:PT" + "9" * 5000 + "H\n",
    ):
        rows, errors = parse_trips_ics(build(duration_line))
        assert len(rows) == 2, (duration_line[:20], rows)
        assert rows[0]["end_date"] == "2026-11-12", rows[0]
        assert rows[1]["end_date"] == "", rows[1]
        reasons = [reason for _, reason in getattr(errors, "warnings", [])]
        assert any("时长" in reason for reason in reasons), reasons
    print("✓ 超长 / 越界 DURATION 逐事件降级，不中断整份 ICS 导入")


def test_machine_segment_beyond_scan_window():
    """首尾空白很长的字段（机器段超 2000 字符）回导不丢、身份闭合。"""
    from utils.trip_export import render_trips_ics
    from utils.trip_import import parse_trips_ics, trip_identity

    origin = "北京" + " " * 4000
    purpose = "出差" + " " * 2500
    trip = {
        "trip_id": "t-long-fields",
        "origin": origin,
        "destination": "上海",
        "start_date": "2026-12-05",
        "end_date": "2026-12-06",
        "purpose": purpose,
    }
    rows, errors = parse_trips_ics(render_trips_ics([trip], "u1"))
    assert errors == [], errors
    assert len(rows) == 1, rows
    # 出发地不能被丢进目的地（超窗后正则失配、回退 SUMMARY 的旧行为），
    # 超长目的也不能被静默截断
    assert rows[0]["origin"] == origin, len(rows[0]["origin"])
    assert rows[0]["destination"] == "上海"
    assert rows[0]["purpose"] == purpose, len(rows[0]["purpose"] or "")
    assert trip_identity(rows[0]) == trip_identity(trip), "往返身份必须闭合"
    print("✓ 超 2000 字符机器段线性解析（字段保真、身份闭合）")


def test_trip_export_import_limit_rows():
    """5000 行导入上限进入导出侧提示（rows 级别）。"""
    from utils.trip_import import (
        trip_export_import_limit,
        trip_export_import_limit_note,
    )

    assert trip_export_import_limit("a" * 1000) == ""
    assert trip_export_import_limit("a" * 1000, rows=5000) == ""
    assert trip_export_import_limit("a" * 1000, rows=5001) == "rows"
    # 字符级更严重时优先更严重的级别
    assert trip_export_import_limit("a" * 5_000_001, rows=5001) == "cli"
    note = trip_export_import_limit_note("rows")
    assert "5000" in note and "JSON" in note
    print("✓ 导出回导自检覆盖 5000 行导入上限")


if __name__ == "__main__":
    import _stdio
    import _tmp_registry

    _stdio.ensure_utf8()
    _tmp_registry.install()
    test_parse_chinese_and_english_headers()
    test_parse_skips_invalid_rows()
    test_parse_missing_columns_and_empty()
    test_csv_malformed_quote_reports_error_instead_of_merging()
    test_csv_error_does_not_drop_following_rows()
    test_csv_unknown_optional_columns_warn()
    test_ics_roundtrip_matches_export()
    test_ics_roundtrip_escapes_machine_delimiters()
    test_ics_unfold_and_lf_only()
    test_ics_unfold_long_line_is_linear()
    test_ics_collects_invalid_events()
    test_ics_unparsable_dtend_warns_instead_of_silent_drop()
    test_ics_duration_with_timed_start_keeps_full_end_day()
    test_ics_inverted_dtend_warns_instead_of_silent_drop()
    test_ics_external_summary_fallback()
    test_ics_summary_balanced_full_width_parens()
    test_ics_unescape_preserves_unknown_escapes()
    test_ics_valarm_before_properties_keeps_event_description()
    test_ics_structure_errors_do_not_duplicate_events()
    test_ics_quoted_tzid_parameter_is_unquoted()
    test_ics_roundtrip_unparsable_end_uses_machine_description()
    test_ics_long_unparsable_end_keeps_identity()
    test_ics_old_file_without_x_attr_falls_back()
    test_ics_calendar_dtend_only_edit_is_honored()
    test_ics_x_attribute_does_not_override_external_dtend_edit()
    test_ics_dirty_dates_use_x_attribute_only_when_needed()
    test_ics_empty_origin_roundtrip()
    test_ics_datetime_offset_converts_local_date()
    test_trip_identity_normalizes_unpadded_dates()
    test_csv_import_normalizes_historical_date_forms()
    test_ics_invalid_utc_offset_does_not_abort()
    test_ics_tzid_parameter_matches_utc_representation()
    test_csv_oversized_field_returns_error_and_keeps_rows()
    test_ics_timed_end_inclusive_except_midnight()
    test_ics_extreme_year_tzid_datetime_skipped()
    test_import_trips_from_text_csv_and_ics()
    test_import_rejects_oversized_bad_text_and_caps_skipped()
    test_import_preserves_existing_purpose()
    test_import_force_ics_and_purpose_precedence()
    test_ics_regex_scan_is_bounded()
    test_csv_formula_guard_roundtrip()
    test_csv_error_line_numbers_physical()
    test_csv_preserves_text_whitespace_and_trims_dates()
    test_csv_balanced_misquote_merge_warns()
    test_csv_unclosed_quote_reports_record_start_and_lost_lines()
    test_parse_header_case_insensitive_and_skips_blank_lines()
    test_ics_user_timezone_conversion()
    test_parse_ics_row_limit_can_be_disabled_for_export_roundtrip()
    test_trip_skip_label_and_roundtrip_counts()
    test_parse_csv_normalizes_crlf_like_cli()
    test_ics_unparsable_end_roundtrip_no_duplicate_real_store()
    test_slash_date_roundtrip_no_duplicate_real_store()
    for case in (
        test_runner_imports_and_dedupes,
        test_runner_dry_run_preview,
        test_runner_json_output_and_skipped,
        test_runner_skipped_reason_stripped_of_controls,
        test_runner_no_rows_detail_single_line,
        test_runner_errors,
        test_runner_reports_partial_import,
        test_runner_rejects_oversized_file_before_read,
        test_runner_rejects_gbk_csv,
        test_runner_imports_ics_and_dedupes,
        test_runner_dispatch_ics,
        test_import_rejects_oversized_raw_text,
        test_import_rejects_when_total_limit_would_be_exceeded,
        test_import_trips_volume_guard_blocks_write,
    ):
        mp = pytest.MonkeyPatch()
        try:
            case(mp)
        finally:
            mp.undo()
    test_parse_rejects_overlong_fields()
    test_parse_row_cap_fails_fast()
    test_parse_errors_materialization_is_bounded()
    test_ics_roundtrip_dirty_dates_closed()
    test_ics_roundtrip_linebreak_identity_closed()
    test_ics_extreme_year_datetime_skipped()
    test_parse_csv_row_limit_can_be_disabled_for_export_roundtrip()
    test_trip_export_import_limit_levels()
    test_x_attr_end_with_newline_roundtrip()
    test_ics_uid_token_parsed_from_own_export_only()
    test_ics_uid_survives_reimport_real_store()
    test_ics_uid_conflict_falls_back_to_random_token()
    test_ics_duration_supported()
    test_ics_duration_overlong_or_overflowing_falls_back()
    test_machine_segment_beyond_scan_window()
    test_trip_export_import_limit_rows()
    print("\n全部通过")
