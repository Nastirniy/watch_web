"""
ObservationReportService - Generates Excel (.xlsx) reports for observations.
Report language: Ukrainian. Frequency values in MHz.
Datetimes are displayed in Kyiv local time (EET UTC+2 / EEST UTC+3).

One row per frequency band (ObservationFrequency); observation columns repeat
for every band of the observation.

Three report types:
  RC_FREQ_PART    - rc bands: observed date, start time, disappear time,
                    signal type, frequency_min, frequency_max, [spacer], comment
  VIDEO_FREQ_PART - same layout for video bands
  ALL_FIELDS      - every band: user, post, post code, corps, brigade, signal type, category,
                    status, confidence, band kind, emitter group, frequency min/max/center,
                    bandwidth, observed date and time, disappear time, duration,
                    disappearance marked by, comment, creation date, tags, archive

Rows are ordered by observed time, then observation, then band id; the row fill alternates per
observation, not per band. A disappear time on a later Kyiv day than the observed one carries " (+N д)". Archived rows
(the band or its observation) show "Так" in the all_fields archive column and grey italics in the
presets. Archived tags, signal types and categories carry " (архівовано)".
"""

import io
import os
from datetime import datetime, timezone
from decimal import Decimal
from dataclasses import dataclass
from typing import List, Optional, Dict, Tuple
from zoneinfo import ZoneInfo

import openpyxl
from openpyxl.cell import Cell, WriteOnlyCell
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.styles.cell_style import StyleArray
from openpyxl.utils import get_column_letter

from app.backend.enums.general import (BandRows, ConfidenceLevel, FrequencyKind, ObservationReportType,
                                      ObservationStatus, ScopeGroupKind, TagMatch, UnitPlacement)
from app.backend.models.observation import ObservationFrequency
from app.backend.filters.observation_report_filter import ObservationReportCriteria, narrows_bands
from app.backend.filters.simple_engine import as_criteria, stored_value
from app.backend.services.scope_groups import UNIT_KINDS
from app.backend.services.units import UnitLabel, asked_unit_ids

_KYIV_TZ = ZoneInfo("Europe/Kyiv")

_HEADERS_RC_FREQ = [
    "Дата спостереження",
    "Час початку",
    "Час зникнення",
    "Тип сигналу",
    "Частота мін (МГц)",
    "Частота макс (МГц)",
    "",        # spacer
    "Коментар",
]

_HEADERS_VIDEO_FREQ = [
    "Дата спостереження",
    "Час початку",
    "Час зникнення",
    "Тип сигналу",
    "Відео частота мін (МГц)",
    "Відео частота макс (МГц)",
    "",        # spacer
    "Коментар",
]

_HEADERS_ALL_FIELDS = [
    "Користувач",
    "Пост",
    "Код поста",
    "Корпус",       # one column per unit kind (_UNIT_COLUMNS), in UNIT_KINDS order
    "Бригада",
    "Тип сигналу",
    "Категорія",
    "Статус",
    "Рівень впевненості",
    "Тип частоти",
    "Група",
    "Частота мін (МГц)",
    "Частота макс (МГц)",
    "Частота центр (МГц)",
    "Смуга (МГц)",
    "Дата спостереження",
    "Час спостереження",
    "Час зникнення",
    "Тривалість (хв)",
    "Зникнення зафіксував",
    "Коментар",
    "Дата створення",
    "Теги",
    "Архів",
]

# One width per header, in header order
_COLUMN_WIDTHS_PARTIAL = [16, 12, 16, 28, 22, 22, 4, 40]
_COLUMN_WIDTHS_ALL     = [20, 20, 12, 20, 20, 28, 20, 12, 14, 12, 8, 20, 20, 20, 14, 16, 18, 18, 16, 20, 40, 16, 30, 8]

_KIND_LABELS = {
    FrequencyKind.RC.value: "RC",
    FrequencyKind.VIDEO.value: "Відео",
}
# A stored value without a label (a status Task 2b removes, data written outside the API) is shown as stored
_STATUS_LABELS = {
    ObservationStatus.ACTIVE.value: "Активне",
    ObservationStatus.DISAPPEARED.value: "Зникло",
}
_CONFIDENCE_LABELS = {
    ConfidenceLevel.LOW.value: "Низький",
    ConfidenceLevel.MEDIUM.value: "Середній",
    ConfidenceLevel.HIGH.value: "Високий",
}
_ARCHIVED_COLOR = "808080"
_ARCHIVED_LEGEND = "Сірим курсивом - архівні записи"

# The unit columns of all_fields and the filter rows of corps_ids / brigade_ids, one per UNIT_KINDS
_UNIT_COLUMNS = {ScopeGroupKind.CORPS: "Корпус", ScopeGroupKind.BRIGADE: "Бригада"}
_UNIT_FILTER_LABELS = {ScopeGroupKind.CORPS: "Корпуси:", ScopeGroupKind.BRIGADE: "Бригади:"}
_PLACEMENT_LABELS = {
    UnitPlacement.RECORDED: "на момент створення спостереження",
    UnitPlacement.CURRENT: "поточна (де пост зараз)",
}
_BAND_ROWS_LABELS = {
    BandRows.MATCHING: "лише ті, що відповідають фільтрам",
    BandRows.ALL: "усі смуги спостереження",
}
# Until the report is localised on the web side
ARCHIVED_UNIT_SUFFIX = " (архівовано)"


def _text(ws, value, style: StyleArray) -> Cell:
    """A write-only cell with a shared style; a str is always a string cell, written unchanged.

    openpyxl would store a str starting with `=` as a formula and `#N/A` and the other error names as an error cell
    (`Cell._bind_value`, which also refuses characters xlsx cannot hold); forcing the type keeps user text (comment,
    names, filter values) text, and the writer puts a string cell into the file as an inline string, never as a
    formula. The style of a text look carries `quotePrefix`, which keeps it text when the cell is edited in a
    spreadsheet; nothing visible is added. Numbers and dates stay typed."""
    cell = WriteOnlyCell(ws, value)
    if isinstance(value, str):
        cell.data_type = "s"
    # Shared, never copied: a write-only cell is written once and dropped, and the writer only reads its style
    cell._style = style
    return cell


def _placed(cells: List[Cell], row_idx: int):
    """The row's cells at their places: a write-only sheet's stock `_values_to_row` takes a value or a cell and, for
    a cell, first tries it as a value and then builds a spare cell (about a fifth of the build time of a large
    report). Every row of the report is cells made by _text, so they are only placed. Without this hook (another
    openpyxl) the stock path writes the same cells, only slower."""
    for col_idx, cell in enumerate(cells, 1):
        cell.row = row_idx
        cell.column = col_idx
        yield cell


class _Looks:
    """The styles of one report, one per look and built once: every cell of a look shares its StyleArray (an index
    into the workbook's font, fill, border and alignment tables), so no style object is built per cell"""

    def __init__(self, ws):
        self._ws = ws
        self._styles: Dict[object, StyleArray] = {}

    def get(self, key, *, font=None, fill=None, border=None, alignment=None, quote=False) -> StyleArray:
        if key not in self._styles:
            cell = WriteOnlyCell(self._ws)
            if font is not None:
                cell.font = font
            if fill is not None:
                cell.fill = fill
            if border is not None:
                cell.border = border
            if alignment is not None:
                cell.alignment = alignment
            if quote:
                cell.quotePrefix = True
            self._styles[key] = cell._style
        return self._styles[key]


def _discard(ws) -> None:
    """Remove the temporary file a write-only sheet streams its rows into, when the report fails after the first
    row (openpyxl would remove it only at the exit of the process); the error is re-raised by the caller"""
    writer = ws._writer
    if writer is None:
        return
    try:
        if ws._rows is not None:
            ws._rows.close()
        writer.close()
    finally:
        if os.path.exists(writer.out):
            writer.cleanup()


def _kind_label(kind: str) -> str:
    return _KIND_LABELS.get(kind, kind)


def _status_label(status: Optional[str]) -> str:
    return _STATUS_LABELS.get(status, status or "")


def _confidence_label(level: Optional[str]) -> str:
    return _CONFIDENCE_LABELS.get(level, level or "")


def _to_kyiv(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    try:
        return value.astimezone(_KYIV_TZ)
    except OverflowError:
        # A stored value at the edge of the calendar (9999-12-31 23:59) has no Kyiv time: shown in UTC
        return value


def _fmt_date(value: Optional[datetime]) -> str:
    """DD.MM.YYYY"""
    k = _to_kyiv(value)
    return k.strftime("%d.%m.%Y") if k else ""


def _fmt_dt(value: Optional[datetime]) -> str:
    """DD.MM.YYYY HH:MM:SS - used in header meta block"""
    k = _to_kyiv(value)
    return k.strftime("%d.%m.%Y %H:%M:%S") if k else ""


def _observed_cells(observed_at: Optional[datetime], disappeared_at: Optional[datetime]) -> Tuple[str, str, str]:
    """Observed date, observed time and disappear time, each value converted once; a disappear time on a later Kyiv
    day than the observed one carries " (+N д)" (D4)"""
    observed = _to_kyiv(observed_at)
    disappeared = _to_kyiv(disappeared_at)
    disappear_time = disappeared.strftime("%H:%M:%S") if disappeared else ""
    if observed and disappeared:
        days = (disappeared.date() - observed.date()).days
        if days > 0:
            disappear_time += f" (+{days} д)"
    if observed is None:
        return "", "", disappear_time
    return observed.strftime("%d.%m.%Y"), observed.strftime("%H:%M:%S"), disappear_time


def _fmt_decimal(value: Optional[Decimal]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 3)


def _fmt_minutes(seconds: Optional[int]) -> Optional[float]:
    """Duration stored in seconds, shown in the report as minutes with one decimal (45 s -> 0.8, 150 s -> 2.5)."""
    if seconds is None:
        return None
    return round(seconds / 60, 1)


# An archived tag, signal type or category: the archive wording of the units
DELETED_TAG_SUFFIX = ARCHIVED_UNIT_SUFFIX


def _archived_label(row) -> str:
    """The name of a tag, signal type or category, marked when archived"""
    return f"{row.name}{DELETED_TAG_SUFFIX}" if getattr(row, "is_deleted", False) else row.name


def _tag_label(tag) -> str:
    return _archived_label(tag)


def _tag_filter_label(tag_id: int, tag_names: Optional[Dict[int, str]]) -> str:
    if tag_names and tag_id in tag_names:
        return f"{tag_names[tag_id]} (#{tag_id})"
    return f"#{tag_id}"


def _named_ids(ids, names: Optional[Dict[int, str]]) -> str:
    """Filter ids as "name (#id)" where the route gave a name, else as "#id" """
    return ", ".join(_tag_filter_label(i, names) for i in ids)


def _user_name(user, user_id: Optional[int]) -> str:
    """The alias, else the username; a row whose user is not loaded shows #id"""
    if user is None:
        return "" if user_id is None else f"#{user_id}"
    return user.username_alias or user.username


def _unit_label(unit: Optional[UnitLabel]) -> str:
    if unit is None:
        return ""
    return f"{unit.name}{ARCHIVED_UNIT_SUFFIX}" if unit.archived else unit.name


def _unit_filter_label(unit_id: int, units: Optional[Dict[int, UnitLabel]]) -> str:
    if units and unit_id in units:
        return f"{_unit_label(units[unit_id])} (#{unit_id})"
    return f"#{unit_id}"


MAX_COVERAGE_UNITS = 10

# The kinds of names a report's filter rows may carry (generate_excel names)
REPORT_NAME_KINDS = ("posts", "users", "signal_types")


@dataclass(frozen=True)
class ReportCoverage:
    """What the caller's rights let the report read: all_posts (every post), else post_count (posts not archived)
    and the lowest unit of each of them (coverage_units, labelled)"""
    all_posts: bool
    post_count: int
    units: Tuple[UnitLabel, ...] = ()


def _coverage_value(coverage: ReportCoverage) -> str:
    if coverage.all_posts:
        return "усі пости системи"
    value = f"пости в межах ваших прав: {coverage.post_count}"
    if coverage.units:
        shown = sorted(coverage.units, key=lambda unit: (unit.name, unit.id))[:MAX_COVERAGE_UNITS]
        value += ", з підрозділів: " + ", ".join(_unit_label(unit) for unit in shown)
        if len(coverage.units) > len(shown):
            value += f" та ще {len(coverage.units) - len(shown)}"
    return value


def _build_filter_rows(params: ObservationReportCriteria, tag_names: Optional[Dict[int, str]] = None,
                       units: Optional[Dict[int, UnitLabel]] = None,
                       coverage: Optional[ReportCoverage] = None,
                       names: Optional[Dict[str, Dict[int, str]]] = None) -> List[tuple]:
    """units: the labels of the corps_ids / brigade_ids (unit_labels); coverage: the first row; names: kind
    (REPORT_NAME_KINDS) -> id -> name of the post_ids, of the user_ids and disappeared_by, of the signal_type_ids
    the caller may see named (the route decides); every other id is shown as #id"""
    names = names or {}
    rows = []
    if coverage is not None:
        rows.append(("Охоплення:", _coverage_value(coverage)))
    covered = len(rows)
    if params.observation_ids:
        rows.append(("ID спостережень:", ", ".join(str(i) for i in params.observation_ids)))
    if params.user_ids:
        rows.append(("Користувачі:", _named_ids(params.user_ids, names.get("users"))))
    if params.post_ids:
        rows.append(("Пости:", _named_ids(params.post_ids, names.get("posts"))))
    asked = asked_unit_ids(params)
    for kind, ids in asked.items():
        if ids:
            rows.append((_UNIT_FILTER_LABELS[kind], ", ".join(_unit_filter_label(i, units) for i in ids)))
    if any(asked.values()):
        rows.append(("Належність:", _PLACEMENT_LABELS[UnitPlacement(params.placement)]))
    if params.signal_type_ids:
        rows.append(("Типи сигналів:", _named_ids(params.signal_type_ids, names.get("signal_types"))))
    if params.statuses:
        rows.append(("Статуси:", ", ".join(_status_label(stored_value(status)) for status in params.statuses)))
    if params.confidence_level:
        rows.append(("Рівень впевненості:", _confidence_label(stored_value(params.confidence_level))))
    if params.is_disappeared is not None:
        rows.append(("Зникнення:", "зникли" if params.is_disappeared else "не зникли"))
    if params.disappeared_by is not None:
        rows.append(("Зникнення зафіксував:", _named_ids([params.disappeared_by], names.get("users"))))
    if params.tag_ids:
        label = "Теги (усі):" if params.tag_match == TagMatch.ALL else "Теги (будь-який):"
        rows.append((label, ", ".join(_tag_filter_label(i, tag_names) for i in params.tag_ids)))
    if params.frequency_kind is not None:
        rows.append(("Тип частоти:", _kind_label(stored_value(params.frequency_kind))))
    if params.frequency_center_from is not None:
        rows.append(("Частота центр від (МГц):", str(params.frequency_center_from)))
    if params.frequency_center_to is not None:
        rows.append(("Частота центр до (МГц):", str(params.frequency_center_to)))
    if params.bandwidth_from is not None:
        rows.append(("Смуга від (МГц):", str(params.bandwidth_from)))
    if params.bandwidth_to is not None:
        rows.append(("Смуга до (МГц):", str(params.bandwidth_to)))
    if narrows_bands(params):   # band_rows changes nothing without a band condition of its own
        rows.append(("Смуги:", _BAND_ROWS_LABELS[BandRows(params.band_rows)]))
    if params.duration_from is not None:
        rows.append(("Тривалість від (хв):", str(_fmt_minutes(params.duration_from))))
    if params.duration_to is not None:
        rows.append(("Тривалість до (хв):", str(_fmt_minutes(params.duration_to))))
    if params.comment_contains:
        rows.append(("Коментар містить:", params.comment_contains))
    if params.observed_at_from:
        rows.append(("Час спостереження від:", _fmt_dt(params.observed_at_from)))
    if params.observed_at_to:
        rows.append(("Час спостереження до:", _fmt_dt(params.observed_at_to)))
    if params.last_n_days is not None:
        rows.append(("За останні днів:", str(params.last_n_days)))
    if params.created_at_from:
        rows.append(("Дата створення від:", _fmt_dt(params.created_at_from)))
    if params.created_at_to:
        rows.append(("Дата створення до:", _fmt_dt(params.created_at_to)))
    if params.updated_at_from:
        rows.append(("Змінено від:", _fmt_dt(params.updated_at_from)))
    if params.updated_at_to:
        rows.append(("Змінено до:", _fmt_dt(params.updated_at_to)))
    if params.disappeared_at_from:
        rows.append(("Час зникнення від:", _fmt_dt(params.disappeared_at_from)))
    if params.disappeared_at_to:
        rows.append(("Час зникнення до:", _fmt_dt(params.disappeared_at_to)))
    if params.include_deleted:
        rows.append(("Включати архівні:", "Так"))
    if len(rows) == covered:
        rows.append(("Додаткові фільтри:", "не задано"))
    return rows


class ObservationReportService:

    _COLOR_TITLE_BG    = "1F4E79"
    _COLOR_META_BG     = "D6E4F0"
    _COLOR_COL_HDR_BG  = "2E75B6"
    _COLOR_ALT_ROW_BG  = "EBF3FB"
    _COLOR_CRITERIA_BG = "2C5F8A"
    _COLOR_SPACER_BG   = "F2F2F2"
    _COLOR_SPACER_ALT  = "E8EFF7"

    @classmethod
    def generate_excel(
        cls,
        frequencies: List[ObservationFrequency],
        params: ObservationReportCriteria,
        tag_names: Optional[Dict[int, str]] = None,
        units: Optional[Dict[int, Dict[str, UnitLabel]]] = None,
        unit_filters: Optional[Dict[int, UnitLabel]] = None,
        export_id: Optional[str] = None,
        coverage: Optional[ReportCoverage] = None,
        names: Optional[Dict[str, Dict[int, str]]] = None,
    ) -> bytes:
        """units: observation id -> unit kind -> label for the unit columns of all_fields, as the placement says
        (services/units.py observation_unit_labels); unit_filters: the labels of corps_ids / brigade_ids;
        export_id: the request id, written into the file (a meta row and the workbook identifier) to match the file
        with its audit row; None (no request) writes neither; names: the names of the filter rows
        (_build_filter_rows). The bands come with their observation and the relations the report type prints
        loaded (ObservationReportFilter.loader_options).

        The workbook is written in openpyxl's write-only mode: rows are streamed in order and never kept, so
        everything about the sheet (column widths, the frozen header, row heights, merged ranges) is set before the
        rows it concerns."""
        params = as_criteria(ObservationReportCriteria, params)
        rtype = params.report_type
        if rtype == ObservationReportType.VIDEO_FREQ_PART:
            headers = _HEADERS_VIDEO_FREQ
            report_label = "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - ВІДЕО ЧАСТОТИ"
            col_widths = _COLUMN_WIDTHS_PARTIAL
        elif rtype == ObservationReportType.ALL_FIELDS:
            headers = _HEADERS_ALL_FIELDS
            report_label = "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - ВСІ ПОЛЯ"
            col_widths = _COLUMN_WIDTHS_ALL
        else:  # RC_FREQ_PART
            headers = _HEADERS_RC_FREQ
            report_label = "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - RC ЧАСТОТИ"
            col_widths = _COLUMN_WIDTHS_PARTIAL

        wb = openpyxl.Workbook(write_only=True)
        ws = wb.create_sheet("Звіт спостережень")
        ws._values_to_row = _placed     # every appended row is cells made by _text (_placed)
        if export_id is not None:
            wb.properties.identifier = export_id

        # Style objects are built once per report and every cell of one look shares its style (_Looks)
        fonts: Dict[tuple, Font] = {}
        fills: Dict[str, PatternFill] = {}

        def _font(bold=False, size=10, color="000000", italic=False):
            key = (bold, size, color, italic)
            if key not in fonts:
                fonts[key] = Font(name="Arial", bold=bold, size=size, color=color, italic=italic)
            return fonts[key]

        def _fill(hex_color):
            if hex_color not in fills:
                fills[hex_color] = PatternFill(fill_type="solid", fgColor=hex_color)
            return fills[hex_color]

        thin = Side(style="thin")
        thin_border = Border(left=thin, right=thin, top=thin, bottom=thin)
        center = Alignment(horizontal="center", vertical="center", wrap_text=True)
        left   = Alignment(horizontal="left",   vertical="center", wrap_text=True)
        looks = _Looks(ws)

        num_cols = len(headers)
        last_col = get_column_letter(num_cols)

        # --- The rows above the column headers, built first: the frozen pane below them is set before any row ---
        meta_look = looks.get("meta", font=_font(bold=True, size=10), fill=_fill(cls._COLOR_META_BG), alignment=left)
        top: List[tuple] = [   # (cells, merged from this column to the last one, row height)
            ([_text(ws, report_label, looks.get("title", font=_font(bold=True, size=13, color="FFFFFF"),
                                                fill=_fill(cls._COLOR_TITLE_BG), alignment=center))], 1, 26),
            ([_text(ws, f"Дата формування: {_fmt_dt(datetime.now(timezone.utc))} (за київським часом)",
                    meta_look)], 1, None),
        ]
        if export_id is not None:
            top.append(([_text(ws, f"Ідентифікатор вивантаження: {export_id}", meta_look)], 1, None))
        observation_count = len({f.observation_id for f in frequencies})
        top.append(([_text(ws, f"Загальна кількість записів: {len(frequencies)} (спостережень: {observation_count})",
                           meta_look)], 1, None))
        # The presets mark archived rows by their look only: say so where the report may hold any (include_deleted)
        if rtype != ObservationReportType.ALL_FIELDS and params.include_deleted:
            top.append(([_text(ws, _ARCHIVED_LEGEND, looks.get(
                "legend", font=_font(size=10, color=_ARCHIVED_COLOR, italic=True), fill=_fill(cls._COLOR_META_BG),
                alignment=left))], 1, None))
        top.append(([], None, None))  # blank
        top.append(([_text(ws, "Критерії відбору даних:", looks.get(
            "criteria", font=_font(bold=True, size=11, color="FFFFFF"), fill=_fill(cls._COLOR_CRITERIA_BG),
            alignment=left))], 1, 20))
        value_look = looks.get("filter_value", font=_font(size=10), alignment=left, quote=True)
        for label, value in _build_filter_rows(params, tag_names, unit_filters, coverage, names):
            top.append(([_text(ws, label, meta_look), _text(ws, value, value_look)], 2, None))
        top.append(([], None, None))  # blank

        header_row = len(top) + 1
        for col_idx, width in enumerate(col_widths, start=1):
            ws.column_dimensions[get_column_letter(col_idx)].width = width
        ws.freeze_panes = f"A{header_row + 1}"
        for row, (_, merged_from, height) in enumerate(top, start=1):
            if merged_from is not None and num_cols > merged_from:
                ws.merged_cells.add(f"{get_column_letter(merged_from)}{row}:{last_col}{row}")
            if height is not None:
                ws.row_dimensions[row].height = height
        ws.row_dimensions[header_row].height = 36

        spacer_header = looks.get("spacer_header", border=thin_border, fill=_fill(cls._COLOR_SPACER_BG))
        header_look = looks.get("header", border=thin_border, font=_font(bold=True, size=10, color="FFFFFF"),
                                fill=_fill(cls._COLOR_COL_HDR_BG), alignment=center)

        def data_look(is_spacer: bool, use_alt: bool, is_text: bool, grey: bool) -> StyleArray:
            """At most ten looks: the spacer by row fill; any other cell by row fill, text (quotePrefix) and the
            grey italics of an archived preset row"""
            if is_spacer:
                return looks.get(("spacer", use_alt), border=thin_border,
                                 fill=_fill(cls._COLOR_SPACER_ALT if use_alt else cls._COLOR_SPACER_BG))
            return looks.get(
                ("data", use_alt, is_text, grey), border=thin_border, alignment=left, quote=is_text,
                font=_font(size=10, color=_ARCHIVED_COLOR, italic=True) if grey else _font(size=10),
                fill=_fill(cls._COLOR_ALT_ROW_BG) if use_alt else None)

        spacer_col = headers.index("") if "" in headers else None
        preset = rtype != ObservationReportType.ALL_FIELDS

        try:
            for cells, _, _ in top:
                ws.append(cells)
            ws.append([_text(ws, header, spacer_header if header == "" else header_look) for header in headers])

            use_alt = True
            previous_observation = None
            for band in frequencies:
                # The fill alternates per observation (D7): the rows come ordered by observation, then band id
                if band.observation_id != previous_observation:
                    use_alt = not use_alt
                    previous_observation = band.observation_id
                obs = band.observation
                archived = bool(band.is_deleted or obs.is_deleted)

                signal_name = _archived_label(obs.signal_type) if obs.signal_type else str(obs.signal_type_id)
                observed_date, observed_time, disappear_time = _observed_cells(obs.observed_at, obs.disappeared_at)

                if not preset:
                    post = obs.post
                    category = obs.signal_type.category if obs.signal_type is not None else None
                    tags_str = ", ".join(_tag_label(t) for t in obs.tags) if obs.tags else ""
                    observation_units = (units or {}).get(obs.id, {})
                    row_data = [
                        _user_name(obs.user, obs.user_id),
                        post.name if post else str(obs.post_id),
                        post.code if post else "",
                        *(_unit_label(observation_units.get(kind.value)) for kind in UNIT_KINDS),
                        signal_name,
                        _archived_label(category) if category is not None else "",
                        _status_label(obs.status),
                        _confidence_label(obs.confidence_level),
                        _kind_label(band.kind),
                        band.link_group,
                        _fmt_decimal(band.frequency_min),
                        _fmt_decimal(band.frequency_max),
                        _fmt_decimal(band.frequency_center),
                        _fmt_decimal(band.bandwidth),
                        observed_date,
                        observed_time,
                        disappear_time,
                        _fmt_minutes(obs.duration_seconds),
                        _user_name(obs.disappeared_by_user, obs.disappeared_by),
                        obs.comment or "",
                        _fmt_date(obs.created_at),
                        tags_str,
                        "Так" if archived else "",
                    ]
                else:  # RC_FREQ_PART / VIDEO_FREQ_PART: the query already selected the kind
                    row_data = [
                        observed_date,
                        observed_time,
                        disappear_time,
                        signal_name,
                        _fmt_decimal(band.frequency_min),
                        _fmt_decimal(band.frequency_max),
                        "",
                        obs.comment or "",
                    ]

                # The presets mark an archived row in grey italics (D5); all_fields has its archive column
                grey = preset and archived
                ws.append([_text(ws, value, data_look(col == spacer_col, use_alt, isinstance(value, str), grey))
                           for col, value in enumerate(row_data)])

            buf = io.BytesIO()
            wb.save(buf)
        except BaseException:
            _discard(ws)
            raise
        return buf.getvalue()
