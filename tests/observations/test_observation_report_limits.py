"""Excel report: at most settings.reports.max_rows band rows, styles built once per report, unit labels read only for
the report that shows them, a filter unit named only where both report permissions cover it."""
import io
import os
import tempfile
import threading
import zipfile
from datetime import datetime, timezone
from decimal import Decimal

import openpyxl
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.api.v1 import V1
from app.backend.api.v1 import observations as observations_routes
from app.backend.auth.scope import Node
from app.backend.config import settings
from app.backend.enums.general import ObservationReportType, Permissions, UserType
from app.backend.enums.routes import ObservationRoutes
from app.backend.filters.observation_report_filter import ObservationReportCriteria
from app.backend.models.observation import Category, Observation, ObservationFrequency, SignalType, Tag
from app.backend.models.post import Post
from app.backend.models.user import User
from app.backend.services import observation_report_data as report_data
from app.backend.services import observation_report_service as report_service
from app.backend.services.scope_groups import UNIT_KINDS
from app.backend.services.units import UnitLabel
from tests.helpers import (
    assign,
    column_width,
    make_admin,
    make_dictionary,
    make_group,
    make_post,
    make_role,
    make_user,
    observation_payload,
)

REPORT = V1.path(ObservationRoutes.REPORT)


async def _observe(client, h, post, signal_type_id, count):
    for i in range(count):
        r = await client.post(V1.path(ObservationRoutes.CREATE),
                              json={**observation_payload(post.id, signal_type_id), "comment": f"o{i}"}, headers=h)
        assert r.status_code == 200, r.text


def _rows(response, first_header):
    assert response.status_code == 200, response.text
    rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.iter_rows(values_only=True))
    header_at = next(i for i, row in enumerate(rows) if row[0] == first_header)
    return rows[:header_at], rows[header_at + 1:]


async def test_report_at_the_limit_succeeds(client, db, headers, monkeypatch):
    monkeypatch.setattr(settings.reports, "max_rows", 3)
    h = headers(await make_admin(db))
    ids = await make_dictionary(db)
    await _observe(client, h, await make_post(db), ids["signal_type_id"], 3)
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=h)
    _, data = _rows(response, "Користувач")
    assert len(data) == 3


async def test_report_over_the_limit_answers_422(client, db, headers, monkeypatch):
    monkeypatch.setattr(settings.reports, "max_rows", 3)
    h = headers(await make_admin(db))
    ids = await make_dictionary(db)
    await _observe(client, h, await make_post(db), ids["signal_type_id"], 4)
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=h)
    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "report_too_large"
    assert body["max_rows"] == 3


async def test_the_workbook_is_built_off_the_event_loop(client, db, headers, monkeypatch):
    """The build (seconds for a large report) runs in a worker thread, so the loop serves other requests meanwhile;
    it gets loaded rows only and never the session"""
    h = headers(await make_admin(db))
    ids = await make_dictionary(db)
    await _observe(client, h, await make_post(db), ids["signal_type_id"], 2)
    stock = observations_routes.ObservationReportService.generate_excel
    seen = []

    def recording(*args, **kwargs):
        seen.append(threading.current_thread())
        assert not any(isinstance(value, AsyncSession) for value in (*args, *kwargs.values()))
        return stock(*args, **kwargs)

    monkeypatch.setattr(observations_routes.ObservationReportService, "generate_excel", recording)
    for report_type in ObservationReportType:
        response = await client.post(REPORT, json={"report_type": report_type.value}, headers=h)
        assert response.status_code == 200, response.text
    assert len(seen) == len(ObservationReportType)
    assert threading.current_thread() not in seen


async def test_rc_report_reads_no_unit_labels(client, db, headers, monkeypatch):
    h = headers(await make_admin(db))
    ids = await make_dictionary(db)
    corps = await make_group(db, name="Corps 1", kind="corps")
    await _observe(client, h, await make_post(db, group_id=corps.id), ids["signal_type_id"], 1)

    async def refuse(*args, **kwargs):
        raise AssertionError("observation_unit_labels is not needed by the rc report")

    monkeypatch.setattr(report_data, "observation_unit_labels", refuse)
    response = await client.post(REPORT, json={"report_type": "rc_freq_part", "corps_ids": [corps.id]}, headers=h)
    _, data = _rows(response, "Дата спостереження")
    assert len(data) == 1


async def test_report_names_a_filter_unit_only_where_export_create_is_held_too(client, db, headers):
    corps_a = await make_group(db, name="Corps A", kind="corps")
    elsewhere = await make_post(db, name="Elsewhere")
    view_only_at_a = await make_role(db, [Permissions.OBSERVATION_VIEW])
    export_elsewhere = await make_role(db, [Permissions.EXPORT_CREATE])
    both = await make_role(db, [Permissions.OBSERVATION_VIEW, Permissions.EXPORT_CREATE])

    split = await make_user(db)
    await assign(db, split, view_only_at_a, Node.group(corps_a.id))
    await assign(db, split, export_elsewhere, Node.post(elsewhere.id))
    whole = await make_user(db)
    await assign(db, whole, both, Node.group(corps_a.id))

    async def unit_row(user):
        response = await client.post(REPORT, json={"report_type": "all_fields", "corps_ids": [corps_a.id]},
                                     headers=headers(user))
        top, _ = _rows(response, "Користувач")
        return next(row[1] for row in top if row[0] == "Корпуси:")

    # export.create held off the corps' path: the corps lies outside the report's rights, the filter is refused
    # (owner rule 2026-11-28: none of the ids inside, 403 filter_outside_scope)
    refused = await client.post(REPORT, json={"report_type": "all_fields", "corps_ids": [corps_a.id]},
                                headers=headers(split))
    assert refused.status_code == 403 and refused.json()["code"] == "filter_outside_scope", refused.text
    assert await unit_row(whole) == f"Corps A (#{corps_a.id})"


async def test_report_names_a_filter_unit_by_the_rule_that_kept_it(client, db, headers):
    """The filter rows name a unit kept by the narrowing (node_named with each right of the report, or recorded in
    the caller's history), as the coverage line names the units of the caller's posts: rights at a post inside the
    brigade name the brigade and its corps; a foreign unit is dropped and never named"""
    corps = await make_group(db, name="Corps K", kind="corps")
    brigade_a = await make_group(db, name="Brigade A", parent_id=corps.id, kind="brigade")
    foreign = await make_group(db, name="Brigade Foreign", parent_id=corps.id, kind="brigade")
    post_a = await make_post(db, group_id=brigade_a.id)
    await make_post(db, group_id=foreign.id)
    analyst = await make_user(db, user_type=UserType.ANALYST)
    await assign(db, analyst, await make_role(db, [Permissions.OBSERVATION_VIEW, Permissions.EXPORT_CREATE]),
                 Node.post(post_a.id))
    response = await client.post(REPORT, json={"report_type": "rc_freq_part", "brigade_ids": [brigade_a.id, foreign.id],
                                               "corps_ids": [corps.id]}, headers=headers(analyst))
    top, _ = _rows(response, "Дата спостереження")
    block = {row[0]: row[1] for row in top if row[0]}
    assert block["Бригади:"] == f"Brigade A (#{brigade_a.id})"
    assert block["Корпуси:"] == f"Corps K (#{corps.id})"
    assert "Brigade A" in block["Охоплення:"]
    assert not any("Brigade Foreign" in str(value) or f"#{foreign.id}" in str(value) for row in top for value in row)


def _band(i, archived=False):
    observation = Observation(
        id=i, user_id=1, post_id=1, signal_type_id=1, comment=f"c{i}",
        observed_at=datetime(2026, 9, 9, 10, 0, tzinfo=timezone.utc),
        disappeared_at=datetime(2026, 9, 9, 10, 2, 30, tzinfo=timezone.utc),
        created_at=datetime(2026, 9, 9, 10, 0, tzinfo=timezone.utc), duration_seconds=150)
    band = ObservationFrequency(id=i, observation_id=i, kind="rc", frequency_min=Decimal("100.000"),
                                frequency_max=Decimal("200.000"), frequency_center=Decimal("150.000"),
                                bandwidth=Decimal("100.000"), is_deleted=archived)
    band.observation = observation
    return band


class _FormatCount:
    """The report's workbook seen through its public API: every add_format call is counted and passed on"""

    def __init__(self, workbook, added):
        self._workbook = workbook
        self._added = added

    def add_format(self, properties=None):
        self._added.append(properties)
        return self._workbook.add_format(properties)

    def __getattr__(self, name):
        return getattr(self._workbook, name)


def test_formats_are_built_once_per_report(monkeypatch):
    """Every cell of one look shares its Format (_Looks): the formats a report adds do not grow with its rows"""
    added = []
    stock = report_service.Workbook
    monkeypatch.setattr(report_service, "Workbook", lambda *args, **kwargs: _FormatCount(stock(*args, **kwargs), added))

    def count_for(bands, report_type):
        added.clear()
        report_service.ObservationReportService.generate_excel(
            [_band(i, archived=i % 2 == 1) for i in range(bands)],      # half the bands archived
            ObservationReportCriteria(report_type=report_type, include_deleted=True))
        return len(added)

    for report_type in ObservationReportType:
        assert count_for(50, report_type) == count_for(5, report_type) <= 16, report_type


def test_rows_keep_their_look_when_cells_share_styles():
    """Data cells take the style of the first cell that looks the same: fill by row parity, a text cell stays text"""
    bands = [_band(i) for i in range(1, 5)]
    bands[1].observation.comment = "=SUM(A1)"
    out = report_service.ObservationReportService.generate_excel(
        bands, ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS))
    sheet = openpyxl.load_workbook(io.BytesIO(out)).active
    first = next(row[0].row for row in sheet.iter_rows() if row[0].value == "Користувач") + 1
    plain, alt = sheet.cell(first, 1), sheet.cell(first + 1, 1)
    assert plain.fill.fill_type is None and alt.fill.fgColor.rgb.endswith("EBF3FB")
    assert alt.font.name == "Arial" and alt.border.left.style == "thin" and alt.alignment.wrap_text
    comment = sheet.cell(first + 1, report_service._HEADERS_ALL_FIELDS.index("Коментар") + 1)
    assert comment.value == "=SUM(A1)" and comment.data_type == "s" and comment.quotePrefix
    number = report_service._HEADERS_ALL_FIELDS.index("Частота мін (МГц)") + 1
    assert sheet.cell(first, number).value == 100.0 and not sheet.cell(first, number).quotePrefix
    assert sheet.cell(first + 2, 1).fill.fill_type is None  # parity goes on


def test_text_keeps_its_line_breaks_and_escapes_control_characters():
    """A comment's CR LF or CR is one LF in the cell, as Excel keeps a line break; a control character the input
    rule refuses but stored data may hold is written with the standard's escape (_xHHHH_), the report does not fail"""
    bands = [_band(1), _band(2), _band(3)]
    bands[0].observation.comment = "one\r\ntwo\rthree\nfour"
    bands[1].observation.comment = "bell \x07"
    out = report_service.ObservationReportService.generate_excel(
        bands, ObservationReportCriteria(report_type=ObservationReportType.RC_FREQ_PART))
    sheet = openpyxl.load_workbook(io.BytesIO(out)).active
    first = next(row[0].row for row in sheet.iter_rows() if row[0].value == "Дата спостереження") + 1
    comment = report_service._HEADERS_RC_FREQ.index("Коментар") + 1
    assert sheet.cell(first, comment).value == "one\ntwo\nthree\nfour"
    with zipfile.ZipFile(io.BytesIO(out)) as book:
        sheet_xml = book.read("xl/worksheets/sheet1.xml").decode()
    assert "bell _x0007_" in sheet_xml and "_x000D_" not in sheet_xml


def _rgb(cell, part="fill"):
    color = cell.fill.fgColor if part == "fill" else cell.font.color
    return color.rgb[-6:] if color is not None and color.rgb else None


def test_report_layout_survives_the_write_only_workbook():
    """The look of the file: title, meta and criteria rows merged and coloured, row heights, column widths, frozen
    header, header and spacer cells, the sheet title and the export id property"""
    bands = [_band(1), _band(2), _band(3, archived=True)]
    out = report_service.ObservationReportService.generate_excel(
        bands, ObservationReportCriteria(report_type=ObservationReportType.RC_FREQ_PART, include_deleted=True,
                                         comment_contains="=x"), export_id="a" * 32)
    book = openpyxl.load_workbook(io.BytesIO(out))
    sheet = book.active
    assert sheet.title == "Звіт спостережень"
    assert {prop.name: prop.value for prop in book.custom_doc_props.props} == {"export_id": "a" * 32}
    rows = list(sheet.iter_rows())
    header = next(row[0].row for row in rows if row[0].value == "Дата спостереження")
    criteria = next(row[0].row for row in rows if row[0].value == "Критерії відбору даних:")
    filter_row = next(row[0].row for row in rows if row[0].value == "Коментар містить:")
    assert sheet.freeze_panes == f"A{header + 1}"
    merged = {str(r) for r in sheet.merged_cells.ranges}
    for row in range(1, criteria + 1):
        if sheet.cell(row, 1).value is not None:
            assert f"A{row}:H{row}" in merged, row
    assert f"B{filter_row}:H{filter_row}" in merged
    # 26 and 20 pt stored as whole pixels (35 and 27 px), the height Excel draws them with at 96 dpi
    assert [sheet.row_dimensions[r].height for r in (1, criteria, header)] == [26.25, 20.25, 36]
    assert [column_width(sheet, c) for c in range(1, 9)] == report_service._COLUMN_WIDTHS_PARTIAL

    title = sheet.cell(1, 1)
    assert title.value == "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - RC ЧАСТОТИ"
    assert (title.font.b, title.font.sz, _rgb(title, "font"), _rgb(title)) == (True, 13, "FFFFFF", "1F4E79")
    assert title.alignment.horizontal == "center"
    meta = sheet.cell(2, 1)
    assert meta.font.b and _rgb(meta) == "D6E4F0" and meta.alignment.horizontal == "left"
    legend = next(row[0] for row in rows if row[0].value == "Сірим курсивом - архівні записи")
    assert legend.font.i and _rgb(legend, "font") == "808080" and _rgb(legend) == "D6E4F0"
    assert _rgb(sheet.cell(criteria, 1)) == "2C5F8A" and sheet.cell(criteria, 1).font.sz == 11
    label, value = sheet.cell(filter_row, 1), sheet.cell(filter_row, 2)
    assert label.font.b and _rgb(label) == "D6E4F0"
    assert value.value == "=x" and value.data_type == "s" and value.quotePrefix and value.fill.fill_type is None

    head = sheet.cell(header, 1)
    assert (head.font.b, _rgb(head, "font"), _rgb(head), head.border.top.style) == (True, "FFFFFF", "2E75B6", "thin")
    assert head.alignment.wrap_text and head.alignment.horizontal == "center"
    spacer = report_service._HEADERS_RC_FREQ.index("") + 1
    assert _rgb(sheet.cell(header, spacer)) == "F2F2F2" and sheet.cell(header, spacer).border.left.style == "thin"
    # data spacer cells by row fill; the archived row grey italics, the spacer of it too only by its fill
    assert [_rgb(sheet.cell(header + i, spacer)) for i in (1, 2, 3)] == ["F2F2F2", "E8EFF7", "F2F2F2"]
    assert sheet.cell(header + 3, 1).font.i and not sheet.cell(header + 1, 1).font.i
    assert sheet.cell(header + 1, 5).value == 100.0 and sheet.cell(header + 1, 5).data_type == "n"


def _refuse_in_the_second_row(monkeypatch, value, tmp_path, seen):
    """_fmt_decimal answers `value` from its fifth call on, inside the second data row: the rows before it are in the
    temporary file by then, which `seen` records"""
    calls = []
    stock = report_service._fmt_decimal

    def late(original):
        calls.append(original)
        if len(calls) <= 4:
            return stock(original)
        seen.extend(path for path in tmp_path.rglob("*") if path.is_file())
        return value

    monkeypatch.setattr(report_service, "_fmt_decimal", late)


@pytest.mark.parametrize("value, message", [
    (datetime(2026, 1, 1, tzinfo=timezone.utc), "a report cell takes text or a number"),
    (float("nan"), "NAN/INF not supported"),
], ids=["refused_by_the_report", "refused_by_xlsxwriter"])
def test_a_failed_report_leaves_no_temporary_file(monkeypatch, tmp_path, value, message):
    """XlsxWriter's constant_memory streams the rows into a temporary file in a directory of the report (under
    TMPDIR); a report failing after the first rows removes both, whether _put or XlsxWriter refused the value, and
    the original error is the one raised"""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    seen = []
    _refuse_in_the_second_row(monkeypatch, value, tmp_path, seen)
    with pytest.raises(TypeError, match=message):
        report_service.ObservationReportService.generate_excel(
            [_band(1), _band(2)], ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS))
    assert seen, "the rows before it were streamed into a temporary file"
    assert not list(tmp_path.iterdir())


def test_a_report_leaves_no_temporary_file(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    out = report_service.ObservationReportService.generate_excel(
        [_band(1), _band(2)], ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS))
    assert out[:2] == b"PK" and not list(tmp_path.iterdir())


# ---------------------------------------------------------------- text shaped like XlsxWriter's rich-string markup
# XlsxWriter before 3.3.5 took a str that starts with <r> and ends with </r> for a pre-built rich string and wrote it
# without XML escaping: stored free text of that shape could put live formulas into the report, or make it
# unopenable. requirements.txt pins a fixed release; these tests fail on an older one
RICH_INJECTION = ('<r><t>x</t></r></is></c><c t="str"><f>HYPERLINK("http://example.invalid","click")</f></c>'
                  '<c t="inlineStr"><is><r><t>y</t></r>')
RICH_PLAIN = "<r>hello</r>"


def _markup_band(text):
    """A band whose every free-text field (comment, names, usernames, unit) is `text`"""
    band = _band(1)
    observation = band.observation
    observation.comment = text
    observation.user = User(id=1, username="u1", username_alias=text)
    observation.post = Post(id=1, name=text, code="P1")
    observation.signal_type = SignalType(id=1, code="ST", name=text)
    observation.signal_type.category = Category(id=1, name=text, alias="cat")
    observation.tags = [Tag(id=1, name=text)]
    return band


@pytest.mark.parametrize("report_type", [ObservationReportType.RC_FREQ_PART, ObservationReportType.ALL_FIELDS])
@pytest.mark.parametrize("text", [RICH_INJECTION, RICH_PLAIN], ids=["injection", "plain"])
def test_text_shaped_like_rich_string_markup_is_written_as_text(report_type, text):
    """Every text cell of the report (data, filter values) holds exactly the stored text: no formula, no broken file"""
    out = report_service.ObservationReportService.generate_excel(
        [_markup_band(text)],
        ObservationReportCriteria(report_type=report_type, comment_contains=text, corps_ids=[5]),
        units={1: {kind.value: UnitLabel(id=5, name=text, archived=False) for kind in UNIT_KINDS}},
        unit_filters={5: UnitLabel(id=5, name=text, archived=False)})
    with zipfile.ZipFile(io.BytesIO(out)) as book:
        sheet_xml = book.read("xl/worksheets/sheet1.xml").decode()
    assert "<f>" not in sheet_xml
    sheet = openpyxl.load_workbook(io.BytesIO(out)).active
    cells = [cell for row in sheet.iter_rows() for cell in row if cell.value is not None]
    assert all(cell.data_type != "f" for cell in cells)
    headers = (report_service._HEADERS_ALL_FIELDS if report_type == ObservationReportType.ALL_FIELDS
               else report_service._HEADERS_RC_FREQ)
    header_row = next(c.row for c in cells if c.column == 1 and c.value == headers[0])
    data = {header: sheet.cell(header_row + 1, col).value for col, header in enumerate(headers, start=1)}
    expected = (["Коментар", "Тип сигналу"] if report_type != ObservationReportType.ALL_FIELDS
                else ["Коментар", "Тип сигналу", "Категорія", "Теги", "Користувач", "Пост", "Корпус", "Бригада"])
    for header in expected:
        assert data[header] == text, header
        cell = sheet.cell(header_row + 1, headers.index(header) + 1)
        assert cell.data_type == "s" and cell.quotePrefix, header
    filter_row = next(c.row for c in cells if c.column == 1 and c.value == "Коментар містить:")
    value = sheet.cell(filter_row, 2)
    assert value.value == text and value.data_type == "s" and value.quotePrefix
    assert sum(1 for c in cells if c.value == text) == len(expected) + 1


@pytest.mark.filterwarnings("ignore:String length must be less than or equal to Excel's limit:UserWarning")
def test_a_text_longer_than_a_cell_holds_fails_the_report():
    """XlsxWriter truncates a str over 32767 characters and says so only by its return code: the report fails (the
    global 500) rather than hand out a cut comment, text shaped like rich-string markup included"""
    for text in ("x" * 40000, "<r>" + "x" * 40000 + "</r>"):
        band = _band(1)
        band.observation.comment = text
        with pytest.raises(ValueError, match="refused a report cell"):
            report_service.ObservationReportService.generate_excel(
                [band], ObservationReportCriteria(report_type=ObservationReportType.RC_FREQ_PART))


def test_a_cell_past_the_sheet_fails():
    with tempfile.TemporaryDirectory() as tmpdir:
        workbook = report_service.Workbook(io.BytesIO(), {"constant_memory": True, "tmpdir": tmpdir})
        ws = workbook.add_worksheet()
        look = workbook.add_format({"bold": True})
        try:
            for value in ("x", RICH_PLAIN, 1, None):
                with pytest.raises(ValueError, match="refused a report cell"):
                    report_service._put(ws, 1_048_576, 0, value, look)
        finally:
            workbook.close()


# ---------------------------------------------------------------- a filter cell is never over Excel's cell limit
def test_a_long_list_is_cut_to_the_cell_limit_with_a_note():
    parts = [f"#{i}" for i in range(1, 20001)]
    cell = report_service._joined_within_cell(parts)
    assert len(cell) <= report_service.EXCEL_CELL_LIMIT == 32767
    shown = cell.split(" та ще ")[0].split(", ")
    assert shown == parts[:len(shown)] and 0 < len(shown) < len(parts)
    assert cell.endswith(f" та ще {len(parts) - len(shown)} (усього {len(parts)})")


def test_a_list_that_fits_is_joined_whole():
    parts = [f"#{i}" for i in range(1, 100)]
    assert report_service._joined_within_cell(parts) == ", ".join(parts)
    # exactly at the limit stays whole, one character more is cut
    limit = report_service.EXCEL_CELL_LIMIT
    exact = ["x" * (limit - 4), "yy"]
    assert report_service._joined_within_cell(exact) == ", ".join(exact) and len(", ".join(exact)) == limit
    over = ["x" * (limit - 4), "yyy"]
    cut = report_service._joined_within_cell(over)
    assert len(cut) <= limit and cut.endswith("(усього 2)") and "yyy" not in cut


def test_a_single_part_over_the_limit_is_cut_too():
    cell = report_service._joined_within_cell(["x" * 40000])
    assert len(cell) <= report_service.EXCEL_CELL_LIMIT and cell == "та ще 1 (усього 1)"


@pytest.mark.parametrize("field, label", [
    ("observation_ids", "ID спостережень:"), ("tag_ids", "Теги (будь-який):"),
    ("disappeared_by_ids", "Зникнення зафіксував:"), ("signal_type_ids", "Типи сигналів:"),
    ("place_ids", "Місця:"), ("user_ids", "Користувачі:")])
async def test_report_with_many_ids_in_a_filter_list_answers_200(client, db, headers, field, label):
    """One list per request: SQLite caps the bound variables of one statement (MariaDB has no such cap)"""
    count = 4000 if field == "place_ids" else 10000   # the place filter binds each id several times
    h = headers(await make_admin(db))
    ids = await make_dictionary(db)
    await _observe(client, h, await make_post(db), ids["signal_type_id"], 1)
    response = await client.post(REPORT, json={"report_type": "all_fields", field: list(range(100000000, 100000000 + count))},
                                 headers=h)
    assert response.status_code == 200, response.text
    top, _ = _rows(response, "Користувач")
    cell = next(row[1] for row in top if row[0] == label)
    assert len(cell) <= 32767
    assert cell.endswith(f"(усього {count})") and " та ще " in cell


# ---------------------------------------------------------------- the coverage line
async def _filter_block(client, h, body=None):
    response = await client.post(REPORT, json={"report_type": "all_fields", **(body or {})}, headers=h)
    top, _ = _rows(response, "Користувач")
    start = next(i for i, row in enumerate(top) if str(row[0]).startswith("Критер"))
    return [(row[0], row[1]) for row in top[start + 1:] if row[0]]


async def _reader(db, node):
    role = await make_role(db, [Permissions.OBSERVATION_VIEW, Permissions.EXPORT_CREATE])
    user = await make_user(db)
    await assign(db, user, role, node)
    return user


async def test_coverage_line_root_caller(client, db, headers):
    block = await _filter_block(client, headers(await make_admin(db)))
    assert block == [("Охоплення:", "усі пости системи"), ("Додаткові фільтри:", "не задано")]


async def test_coverage_line_limited_caller(client, db, headers):
    corps = await make_group(db, name="Корпус 1", kind="corps")
    b1 = await make_group(db, name="Бригада 1", parent_id=corps.id, kind="brigade")
    b2 = await make_group(db, name="Бригада А", parent_id=corps.id, kind="brigade")
    b3 = await make_group(db, name="Бригада Б", parent_id=corps.id, kind="brigade")
    await make_post(db, group_id=b1.id)
    await make_post(db, group_id=b2.id)
    await make_post(db, group_id=b2.id)
    await make_post(db, group_id=b3.id)
    user = await _reader(db, Node.group(b2.id))
    await assign(db, user, await make_role(db, [Permissions.OBSERVATION_VIEW, Permissions.EXPORT_CREATE]),
                 Node.group(b3.id))
    block = await _filter_block(client, headers(user))
    assert block[0] == ("Охоплення:", "пости в межах ваших прав: 3, з підрозділів: Бригада А, Бригада Б")


async def test_coverage_one_post_of_a_corps(client, db, headers):
    corps = await make_group(db, name="Корпус Секрет", kind="corps")
    brigade = await make_group(db, name="Бригада 2", parent_id=corps.id, kind="brigade")
    post = await make_post(db, group_id=brigade.id)
    await make_post(db, group_id=brigade.id)
    user = await _reader(db, Node.post(post.id))
    block = await _filter_block(client, headers(user))
    assert block[0] == ("Охоплення:", "пости в межах ваших прав: 1, з підрозділів: Бригада 2")
    assert "Корпус Секрет" not in block[0][1]


async def test_coverage_names_the_corps_of_a_post_directly_under_it(client, db, headers):
    corps = await make_group(db, name="Корпус 1", kind="corps")
    post = await make_post(db, group_id=corps.id)
    user = await _reader(db, Node.post(post.id))
    block = await _filter_block(client, headers(user))
    assert block[0] == ("Охоплення:", "пости в межах ваших прав: 1, з підрозділів: Корпус 1")


async def test_coverage_marks_an_archived_brigade_with_live_posts(client, db, headers):
    corps = await make_group(db, name="Корпус 1", kind="corps")
    brigade = await make_group(db, name="Бригада 2", parent_id=corps.id, kind="brigade")
    await make_post(db, group_id=brigade.id)
    brigade.is_deleted = True
    db.add(brigade)
    await db.commit()
    user = await _reader(db, Node.group(corps.id))
    block = await _filter_block(client, headers(user))
    assert block[0] == ("Охоплення:", "пости в межах ваших прав: 1, з підрозділів: Бригада 2 (архівовано)")


async def test_coverage_counts_no_archived_posts(client, db, headers):
    brigade = await make_group(db, name="Бригада 2", kind="brigade")
    await make_post(db, group_id=brigade.id)
    archived = await make_post(db, group_id=brigade.id)
    archived.is_deleted = True
    db.add(archived)
    await db.commit()
    user = await _reader(db, Node.group(brigade.id))
    block = await _filter_block(client, headers(user))
    assert block[0] == ("Охоплення:", "пости в межах ваших прав: 1, з підрозділів: Бригада 2")


async def test_coverage_names_capped_at_ten(client, db, headers):
    corps = await make_group(db, name="Корпус 1", kind="corps")
    for i in range(12):
        brigade = await make_group(db, name=f"Бригада {i:02d}", parent_id=corps.id, kind="brigade")
        await make_post(db, group_id=brigade.id)
    user = await _reader(db, Node.group(corps.id))
    block = await _filter_block(client, headers(user))
    names = ", ".join(f"Бригада {i:02d}" for i in range(10))
    assert block[0] == ("Охоплення:", f"пости в межах ваших прав: 12, з підрозділів: {names} та ще 2")


async def test_no_filters_line(client, db, headers):
    h = headers(await make_admin(db))
    assert ("Додаткові фільтри:", "не задано") in await _filter_block(client, h)
    block = await _filter_block(client, h, {"include_deleted": True})
    assert block[0][0] == "Охоплення:"
    assert all(label != "Додаткові фільтри:" for label, _ in block)
    assert all("Всі записи" not in str(value) for _, value in block)


async def test_the_report_file_is_removed_after_the_answer(client, db, headers, monkeypatch, tmp_path):
    """The workbook is streamed from a file of storage.temp_path, which is gone once the answer is sent"""
    monkeypatch.setattr(settings.storage, "temp_path", str(tmp_path))
    h = headers(await make_admin(db))
    ids = await make_dictionary(db)
    await _observe(client, h, await make_post(db), ids["signal_type_id"], 2)
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=h)
    assert response.status_code == 200, response.text
    assert response.headers["content-length"] == str(len(response.content))
    assert openpyxl.load_workbook(io.BytesIO(response.content)).active is not None
    assert list((tmp_path / "reports").iterdir()) == []


async def test_a_failed_report_removes_its_file(client, db, headers, monkeypatch, tmp_path):
    monkeypatch.setattr(settings.storage, "temp_path", str(tmp_path))
    h = headers(await make_admin(db))
    ids = await make_dictionary(db)
    await _observe(client, h, await make_post(db), ids["signal_type_id"], 1)

    def failing(*args, **kwargs):
        kwargs["target"].write(b"half")
        raise RuntimeError("the build failed")

    monkeypatch.setattr(report_service.ObservationReportService, "generate_excel", failing)
    response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=h)
    assert response.status_code == 500
    assert list((tmp_path / "reports").iterdir()) == []


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
async def test_the_report_file_is_private_in_its_own_folder(client, db, headers, monkeypatch, tmp_path):
    """Written to <temp_path>/reports as 0600 (folder 0700) whatever the umask"""
    monkeypatch.setattr(settings.storage, "temp_path", str(tmp_path))
    seen = {}
    original = report_service.ObservationReportService.generate_excel_file.__func__

    def spy(cls, path, *args, **kwargs):
        digest = original(cls, path, *args, **kwargs)
        seen["path"] = path
        seen["file_mode"] = path.stat().st_mode & 0o777
        seen["dir_mode"] = path.parent.stat().st_mode & 0o777
        return digest

    monkeypatch.setattr(report_service.ObservationReportService, "generate_excel_file", classmethod(spy))
    old_umask = os.umask(0o022)
    try:
        h = headers(await make_admin(db))
        ids = await make_dictionary(db)
        await _observe(client, h, await make_post(db), ids["signal_type_id"], 1)
        response = await client.post(REPORT, json={"report_type": "all_fields"}, headers=h)
    finally:
        os.umask(old_umask)
    assert response.status_code == 200, response.text
    assert seen["path"].parent == tmp_path / "reports"
    assert seen["file_mode"] == 0o600 and seen["dir_mode"] == 0o700
