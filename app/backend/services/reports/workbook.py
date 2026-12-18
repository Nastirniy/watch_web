"""
ObservationReportService - Generates Excel (.xlsx) reports for observations.
Report language: Ukrainian. Frequency values in MHz.
Datetimes are displayed in Kyiv local time (EET UTC+2 / EEST UTC+3).

One row per frequency band (ObservationFrequency); observation columns repeat
for every band of the observation.

Five report types (_LAYOUTS):
  RC_FREQ_PART       - rc bands: observed date, start time, disappear time,
                       signal type, frequency_min, frequency_max, [spacer], comment
  VIDEO_FREQ_PART    - same layout for video bands
  RC_FREQ_GROUPED    - the layout of rc_freq_part with the emitter group (link_group) after frequency_max
  VIDEO_FREQ_GROUPED - the layout of video_freq_part with the emitter group
  ALL_FIELDS         - every band: user, post, post code, corps, brigade, signal type, category,
                       status, confidence, band kind, emitter group, frequency min/max/center,
                       bandwidth, observed date and time, disappear time, duration,
                       disappearance marked by, comment, creation date, tags, archive
The four presets (ObservationReportType.band_kind) follow the same rules.

Rows are ordered by observed time, then observation, then band id; the row fill alternates per
observation, not per band. A disappear time on a later Kyiv day than the observed one carries " (+N д)". Archived rows
(the band or its observation) show "Так" in the all_fields archive column and grey italics in the
presets. Archived tags, signal types, categories and units carry " (архівовано)", in the rows and in the filter
rows (where an archived post of post_ids is marked too).
"""

import hashlib
import io
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import (
    BinaryIO,
    Dict,
    Hashable,
    Iterable,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    TypeVar,
    Union,
    overload,
)
from zoneinfo import ZoneInfo

from pydantic import BaseModel
from xlsxwriter import Workbook
from xlsxwriter.format import Format
from xlsxwriter.worksheet import Worksheet

from app.backend.enums.general import (
    BandRows,
    ConfidenceLevel,
    FrequencyKind,
    ObservationReportType,
    ObservationStatus,
    ScopeGroupKind,
    TagMatch,
    UnitPlacement,
)
from app.backend.filters.observation_report_filter import ObservationReportCriteria, ReportBand, narrows_bands
from app.backend.filters.simple_engine import as_criteria, stored_value
from app.backend.services.places.refs import PlaceRef
from app.backend.services.reports.files import create_report_file
from app.backend.services.scope.groups import UNIT_KINDS
from app.backend.services.scope.units import UnitLabel, asked_unit_ids

# The chunk the finished file is hashed in
_HASH_CHUNK_BYTES = 1024 * 1024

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

# The emitter group's header: an all_fields column, and in a grouped preset the column before the spacer
_GROUP_HEADER = "Група"

_HEADERS_ALL_FIELDS = [
    "Користувач",
    "Пост",
    "Код поста",
    "Корпус",       # one column per unit kind (_UNIT_COLUMNS), in UNIT_KINDS order
    "Бригада",
    "Область",      # the place of the post now (PlaceRef), after the unit columns
    "Район",
    "Громада",
    "Населений пункт",
    "Тип сигналу",
    "Категорія",
    "Статус",
    "Рівень впевненості",
    "Тип частоти",
    _GROUP_HEADER,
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
_COLUMN_WIDTHS_ALL     = [20, 20, 12, 20, 20, 22, 22, 22, 22, 28, 20, 12, 14, 12, 8, 20, 20, 20, 14, 16, 18, 18, 16, 20, 40, 16, 30, 8]

# The emitter group of a grouped preset (the all_fields column of the same name and width), inserted at the spacer
# column the presets share: after "Частота макс", before the spacer
_GROUP_WIDTH = _COLUMN_WIDTHS_ALL[_HEADERS_ALL_FIELDS.index(_GROUP_HEADER)]
_PRESET_SPACER = _HEADERS_RC_FREQ.index("")


ItemT = TypeVar("ItemT")


def _with_group(items: List[ItemT], item: ItemT) -> List[ItemT]:
    """items (a preset's headers or widths) with item inserted at the presets' spacer column"""
    return [*items[:_PRESET_SPACER], item, *items[_PRESET_SPACER:]]


_HEADERS_RC_FREQ_GROUPED = _with_group(_HEADERS_RC_FREQ, _GROUP_HEADER)
_HEADERS_VIDEO_FREQ_GROUPED = _with_group(_HEADERS_VIDEO_FREQ, _GROUP_HEADER)
_COLUMN_WIDTHS_GROUPED = _with_group(_COLUMN_WIDTHS_PARTIAL, _GROUP_WIDTH)


@dataclass(frozen=True)
class _Layout:
    """The sheet of a report type: its title, headers ("" is the spacer column), one width per header, and whether a
    preset row carries the emitter group"""
    title: str
    headers: List[str]
    widths: List[int]
    grouped: bool = False


_LAYOUTS = {
    ObservationReportType.RC_FREQ_PART: _Layout(
        "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - RC ЧАСТОТИ", _HEADERS_RC_FREQ, _COLUMN_WIDTHS_PARTIAL),
    ObservationReportType.VIDEO_FREQ_PART: _Layout(
        "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - ВІДЕО ЧАСТОТИ", _HEADERS_VIDEO_FREQ, _COLUMN_WIDTHS_PARTIAL),
    ObservationReportType.RC_FREQ_GROUPED: _Layout(
        "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - RC ЧАСТОТИ (З ГРУПАМИ)", _HEADERS_RC_FREQ_GROUPED, _COLUMN_WIDTHS_GROUPED,
        grouped=True),
    ObservationReportType.VIDEO_FREQ_GROUPED: _Layout(
        "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - ВІДЕО ЧАСТОТИ (З ГРУПАМИ)", _HEADERS_VIDEO_FREQ_GROUPED, _COLUMN_WIDTHS_GROUPED,
        grouped=True),
    ObservationReportType.ALL_FIELDS: _Layout(
        "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - ВСІ ПОЛЯ", _HEADERS_ALL_FIELDS, _COLUMN_WIDTHS_ALL),
}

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
# An archived unit, post, tag, signal type or category; until the report is localised on the web side
ARCHIVED_SUFFIX = " (архівовано)"


# XlsxWriter's options for every report: rows streamed through a temporary file (constant_memory), and write()
# never turns a str into a formula, a number or a link (the report calls the typed writers anyway, _put)
_WORKBOOK_OPTIONS = {"constant_memory": True, "strings_to_formulas": False, "strings_to_numbers": False,
                     "strings_to_urls": False}
# The column widths above are Excel's stored widths (characters of the default font's widest digit): a stored
# width w is w * 7 pixels for the default Calibri 11 (max digit width 7 px), which set_column_pixels writes back as w
_DIGIT_PIXELS = 7


def _put(ws: Worksheet, row: int, col: int, value: object, look: Optional[Format]) -> None:
    """One cell through XlsxWriter's typed writers, never write(): a str is always a string cell, written unchanged
    (a leading `=` or `#N/A` stays text, the sheet holds it as an inline string, never a formula); an empty str or
    None is a blank cell that keeps its look; a number is a number. The format of a text look carries `quote_prefix`,
    which keeps it text when the cell is edited in a spreadsheet; nothing visible is added. A line break is one LF,
    as Excel keeps it in a cell (a comment may hold CR LF; XlsxWriter would write the CR as `_x000D_`); any other
    character xlsx cannot hold is escaped by XlsxWriter (`_xHHHH_`, the standard's escape).

    Text that starts with `<r>` and ends with `</r>` is escaped like any other text: XlsxWriter before 3.3.5 took
    it for rich-string markup and wrote it unescaped, so requirements pin 3.3.5 or later (the report tests write
    such text and read the cell back).

    A write XlsxWriter refuses or cuts says so only by its return code (-1 past the sheet, -2 a str over 32767
    characters, cut): the report fails (ValueError, the global 500) rather than hand out a wrong cell."""
    if value is None or value == "":
        code = ws.write_blank(row, col, None, look)
    elif isinstance(value, str):
        if "\r" in value:
            value = value.replace("\r\n", "\n").replace("\r", "\n")
        code = ws.write_string(row, col, value, look)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        code = ws.write_number(row, col, value, look)
    else:
        raise TypeError(f"a report cell takes text or a number, not {type(value).__name__}")
    if code < 0:
        raise ValueError(f"XlsxWriter refused a report cell (row {row}, column {col}, code {code})")


# Format properties of XlsxWriter (add_format), merged into one look
Look = Mapping[str, object]


class _Looks:
    """The formats of one report, one per look and built once: every cell of a look shares its Format, so no
    format is built per cell. A look is given as parts (font, fill, border, alignment, quote), merged only when the
    look is first asked for."""

    def __init__(self, workbook: Workbook) -> None:
        self._workbook = workbook
        self._formats: Dict[object, Format] = {}

    def get(self, key: Hashable, *parts: Look) -> Format:
        look = self._formats.get(key)
        if look is None:
            look = self._formats[key] = self._workbook.add_format({k: v for part in parts for k, v in part.items()})
        return look


def _font(bold: bool = False, size: int = 10, color: str = "000000", italic: bool = False) -> Look:
    return {"font_name": "Arial", "font_size": size, "bold": bold, "italic": italic, "font_color": f"#{color}"}


def _fill(hex_color: str) -> Look:
    return {"pattern": 1, "bg_color": f"#{hex_color}"}   # a solid fill: XlsxWriter writes bg_color as its fgColor


_THIN_BORDER = {"border": 1}
_CENTER = {"align": "center", "valign": "vcenter", "text_wrap": True}
_LEFT = {"align": "left", "valign": "vcenter", "text_wrap": True}
_QUOTE = {"quote_prefix": True}


def _kind_label(kind: str) -> str:
    return _KIND_LABELS.get(kind, kind)


def _status_label(status: Optional[str]) -> str:
    return "" if status is None else _STATUS_LABELS.get(status, status)


def _confidence_label(level: Optional[str]) -> str:
    return "" if level is None else _CONFIDENCE_LABELS.get(level, level)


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


def archived_name(name: str, archived: bool) -> str:
    """A name marked when its row is archived"""
    return f"{name}{ARCHIVED_SUFFIX}" if archived else name


class _Named(Protocol):
    """A tag, signal type or category row"""
    @property
    def name(self) -> str: ...


class _Person(Protocol):
    """A user row"""
    @property
    def username(self) -> str: ...

    @property
    def username_alias(self) -> Optional[str]: ...


def _archived_label(row: _Named) -> str:
    """The name of a tag, signal type or category, marked when archived"""
    return archived_name(row.name, bool(getattr(row, "is_deleted", False)))


# Excel's limit of one cell: 32767 characters (XlsxWriter refuses a longer str, _put fails the report)
EXCEL_CELL_LIMIT = 32767


def _joined_within_cell(parts: Sequence[str]) -> str:
    """The parts joined with ", " as one cell of a filter row. A list that does not fit keeps as many leading parts
    as fit and ends with the note " та ще N (усього M)": how many more were asked and the total, so a long filter
    list never makes the cell longer than Excel's limit (the report would fail)"""
    total = len(parts)
    if total == 0:
        return ""
    sizes = 0
    for part in parts:
        sizes += len(part)
        if sizes + 2 * (total - 1) > EXCEL_CELL_LIMIT:
            break
    else:
        return ", ".join(parts)
    room = EXCEL_CELL_LIMIT - len(f" та ще {total} (усього {total})")   # the note with its longest numbers
    shown = 0
    length = 0
    for part in parts:
        step = len(part) + (2 if shown else 0)
        if length + step > room:
            break
        length += step
        shown += 1
    note = f"та ще {total - shown} (усього {total})"
    return f"{', '.join(parts[:shown])} {note}" if shown else note


def _named_id(item_id: int, names: Optional[Dict[int, str]]) -> str:
    """A filter id as "name (#id)" where the route gave a name, else as "#id" """
    if names and item_id in names:
        return f"{names[item_id]} (#{item_id})"
    return f"#{item_id}"


def _named_ids(ids: Iterable[int], names: Optional[Dict[int, str]]) -> str:
    return _joined_within_cell([_named_id(i, names) for i in ids])


def _user_name(user: Optional[_Person], user_id: Optional[int]) -> str:
    """The alias, else the username; a row whose user is not loaded shows #id"""
    if user is None:
        return "" if user_id is None else f"#{user_id}"
    return user.username_alias or user.username


def _unit_label(unit: Optional[UnitLabel]) -> str:
    if unit is None:
        return ""
    return archived_name(unit.name, unit.archived)


def _place_cells(place: Optional[PlaceRef]) -> Tuple[str, str, str, str]:
    """The oblast, raion, hromada and settlement of the post's place now (the place itself counts at its own level);
    empty cells for a post without a place"""
    if place is None:
        return "", "", "", ""
    own = {place.level: place.name}
    names = [place.oblast.name if place.oblast else own.get("oblast", ""),
             place.raion.name if place.raion else own.get("raion", ""),
             place.hromada.name if place.hromada else own.get("hromada", ""),
             place.city_name or ""]       # the city as PostResponse.city shows it (Kyiv and its districts: Kyiv)
    return names[0], names[1], names[2], names[3]


def _unit_filter_label(unit_id: int, units: Optional[Dict[int, UnitLabel]]) -> str:
    if units and unit_id in units:
        return f"{_unit_label(units[unit_id])} (#{unit_id})"
    return f"#{unit_id}"


MAX_COVERAGE_UNITS = 10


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


def _build_filter_rows(params: ObservationReportCriteria,
                       units: Optional[Dict[int, UnitLabel]] = None,
                       coverage: Optional[ReportCoverage] = None,
                       names: Optional[Dict[str, Dict[int, str]]] = None) -> List[tuple]:
    """units: the labels of the corps_ids / brigade_ids (unit_labels); coverage: the first row; names: kind ("posts",
    "users", "signal_types", "tags") -> id -> name (archived ones marked) of the post_ids, of the user_ids and
    disappeared_by_ids, of the signal_type_ids, of the tag_ids the caller may see named (the route decides); every
    other id is shown as #id"""
    names = names or {}
    rows = []
    if coverage is not None:
        rows.append(("Охоплення:", _coverage_value(coverage)))
    covered = len(rows)
    if params.observation_ids:
        rows.append(("ID спостережень:", _joined_within_cell([str(i) for i in params.observation_ids])))
    if params.user_ids:
        rows.append(("Користувачі:", _named_ids(params.user_ids, names.get("users"))))
    if params.post_ids:
        rows.append(("Пости:", _named_ids(params.post_ids, names.get("posts"))))
    asked = asked_unit_ids(params)
    for kind, ids in asked.items():
        if ids:
            rows.append((_UNIT_FILTER_LABELS[kind], _joined_within_cell([_unit_filter_label(i, units) for i in ids])))
    if any(asked.values()):
        rows.append(("Належність:", _PLACEMENT_LABELS[UnitPlacement(params.placement)]))
    if params.place_ids:
        rows.append(("Місця:", _named_ids(params.place_ids, names.get("places"))))
    if params.signal_type_ids:
        rows.append(("Типи сигналів:", _named_ids(params.signal_type_ids, names.get("signal_types"))))
    if params.statuses:
        rows.append(("Статуси:", _joined_within_cell([_status_label(stored_value(status)) for status in params.statuses])))
    if params.confidence_level:
        rows.append(("Рівень впевненості:", _confidence_label(stored_value(params.confidence_level))))
    if params.is_disappeared is not None:
        rows.append(("Зникнення:", "зникли" if params.is_disappeared else "не зникли"))
    if params.disappeared_by_ids:
        rows.append(("Зникнення зафіксував:", _named_ids(params.disappeared_by_ids, names.get("users"))))
    if params.tag_ids:
        label = "Теги (усі):" if params.tag_match == TagMatch.ALL else "Теги (будь-який):"
        rows.append((label, _named_ids(params.tag_ids, names.get("tags"))))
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
    @overload
    def generate_excel(
        cls,
        frequencies: Sequence[ReportBand],
        params: Union[ObservationReportCriteria, BaseModel],
        units: Optional[Dict[int, Dict[str, UnitLabel]]] = None,
        unit_filters: Optional[Dict[int, UnitLabel]] = None,
        export_id: Optional[str] = None,
        coverage: Optional[ReportCoverage] = None,
        names: Optional[Dict[str, Dict[int, str]]] = None,
        places: Optional[Mapping[int, PlaceRef]] = None,
        target: None = None,
    ) -> bytes: ...

    @classmethod
    @overload
    def generate_excel(
        cls,
        frequencies: Sequence[ReportBand],
        params: Union[ObservationReportCriteria, BaseModel],
        units: Optional[Dict[int, Dict[str, UnitLabel]]] = None,
        unit_filters: Optional[Dict[int, UnitLabel]] = None,
        export_id: Optional[str] = None,
        coverage: Optional[ReportCoverage] = None,
        names: Optional[Dict[str, Dict[int, str]]] = None,
        places: Optional[Mapping[int, PlaceRef]] = None,
        *,
        target: BinaryIO,
    ) -> None: ...

    @classmethod
    def generate_excel(
        cls,
        frequencies: Sequence[ReportBand],
        params: Union[ObservationReportCriteria, BaseModel],
        units: Optional[Dict[int, Dict[str, UnitLabel]]] = None,
        unit_filters: Optional[Dict[int, UnitLabel]] = None,
        export_id: Optional[str] = None,
        coverage: Optional[ReportCoverage] = None,
        names: Optional[Dict[str, Dict[int, str]]] = None,
        places: Optional[Mapping[int, PlaceRef]] = None,
        target: Optional[BinaryIO] = None,
    ) -> Optional[bytes]:
        """units: observation id -> unit kind -> label for the unit columns of all_fields, as the placement says
        (services/scope/units.py observation_unit_labels); unit_filters: the labels of corps_ids / brigade_ids;
        export_id: the request id, written into the file (a meta row and the custom document property `export_id`)
        to match the file with its audit row; None (no request) writes neither; names: the names of the filter rows
        (_build_filter_rows). The bands are ReportBand rows (filters/observation_report_filter.py load_rows: plain
        columns, no entity); anything with the same attributes works, an ObservationFrequency with its relations
        loaded included.

        target: a binary file the zipped workbook is written to (seekable, as a zip needs; the report keeps no copy)
        and None is returned; without one the file is returned as bytes.

        The workbook is written by XlsxWriter in constant_memory mode: a row goes to a temporary file as soon as
        the next one begins, so rows are written in order and only the sheet being written is not held in memory. The
        temporary file lives in a directory of this report (under TMPDIR), removed with it whether it succeeds or
        fails (test_a_failed_report_leaves_no_temporary_file)."""
        params = as_criteria(ObservationReportCriteria, params)
        buf = io.BytesIO() if target is None else target
        with tempfile.TemporaryDirectory(prefix="watch-web-report-") as tmpdir:
            workbook = Workbook(buf, {**_WORKBOOK_OPTIONS, "tmpdir": tmpdir})
            try:
                cls._write_report(workbook, frequencies, params, units, unit_filters, export_id, coverage, names, places)
            except BaseException as failure:
                # Cleanup and re-raise: close() is XlsxWriter's public way to close its row file, which Windows
                # cannot remove while it is open; the half file it writes into buf is dropped. The original error is
                # the one raised, an error of close() becomes its __cause__
                try:
                    workbook.close()
                except BaseException as close_failure:
                    raise failure from close_failure
                raise
            workbook.close()
        return buf.getvalue() if isinstance(buf, io.BytesIO) else None

    @classmethod
    def generate_excel_file(
        cls,
        path: Path,
        frequencies: Sequence[ReportBand],
        params: Union[ObservationReportCriteria, BaseModel],
        units: Optional[Dict[int, Dict[str, UnitLabel]]] = None,
        unit_filters: Optional[Dict[int, UnitLabel]] = None,
        export_id: Optional[str] = None,
        coverage: Optional[ReportCoverage] = None,
        names: Optional[Dict[str, Dict[int, str]]] = None,
        places: Optional[Mapping[int, PlaceRef]] = None,
    ) -> str:
        """generate_excel into a new file at path (blocking: a worker thread); returns the SHA-256 of the file, read
        back in chunks. A failure removes the file and raises."""
        try:
            with create_report_file(path) as out:
                cls.generate_excel(frequencies, params, units, unit_filters, export_id, coverage, names, places,
                                   target=out)
            digest = hashlib.sha256()
            with open(path, "rb") as written:
                while chunk := written.read(_HASH_CHUNK_BYTES):
                    digest.update(chunk)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return digest.hexdigest()

    @classmethod
    def _write_report(
        cls,
        workbook: Workbook,
        frequencies: Sequence[ReportBand],
        params: ObservationReportCriteria,
        units: Optional[Dict[int, Dict[str, UnitLabel]]],
        unit_filters: Optional[Dict[int, UnitLabel]],
        export_id: Optional[str],
        coverage: Optional[ReportCoverage],
        names: Optional[Dict[str, Dict[int, str]]],
        places: Optional[Mapping[int, PlaceRef]],
    ) -> None:
        rtype = ObservationReportType(params.report_type)
        layout = _LAYOUTS[rtype]
        headers, report_label, col_widths = layout.headers, layout.title, layout.widths
        preset = rtype.band_kind is not None

        ws = workbook.add_worksheet("Звіт спостережень")
        if export_id is not None:
            # XlsxWriter has no core identifier property (dc:identifier): the id is a custom document property
            workbook.set_custom_property("export_id", export_id)

        # Every cell of one look shares its Format, built once per report (_Looks); the parts are built once here
        looks = _Looks(workbook)
        data_font = _font(size=10)
        grey_font = _font(size=10, color=_ARCHIVED_COLOR, italic=True)
        meta_fill = _fill(cls._COLOR_META_BG)
        alt_fill = _fill(cls._COLOR_ALT_ROW_BG)
        spacer_fills = {False: _fill(cls._COLOR_SPACER_BG), True: _fill(cls._COLOR_SPACER_ALT)}

        # --- The rows above the column headers: (cells as (value, look), merged from this column to the last one,
        # row height) ---
        meta_look = looks.get("meta", _font(bold=True, size=10), meta_fill, _LEFT)
        top: List[tuple] = [
            ([(report_label, looks.get("title", _font(bold=True, size=13, color="FFFFFF"),
                                       _fill(cls._COLOR_TITLE_BG), _CENTER))], 1, 26),
            ([(f"Дата формування: {_fmt_dt(datetime.now(timezone.utc))} (за київським часом)", meta_look)], 1, None),
        ]
        if export_id is not None:
            top.append(([(f"Ідентифікатор вивантаження: {export_id}", meta_look)], 1, None))
        observation_count = len({f.observation_id for f in frequencies})
        top.append(([(f"Загальна кількість записів: {len(frequencies)} (спостережень: {observation_count})",
                      meta_look)], 1, None))
        # The presets mark archived rows by their look only: say so where the report may hold any (include_deleted)
        if preset and params.include_deleted:
            top.append(([(_ARCHIVED_LEGEND, looks.get(
                "legend", _font(size=10, color=_ARCHIVED_COLOR, italic=True), meta_fill, _LEFT))], 1, None))
        top.append(([], None, None))  # blank
        top.append(([("Критерії відбору даних:", looks.get(
            "criteria", _font(bold=True, size=11, color="FFFFFF"), _fill(cls._COLOR_CRITERIA_BG), _LEFT))], 1, 20))
        value_look = looks.get("filter_value", data_font, _LEFT, _QUOTE)
        for label, value in _build_filter_rows(params, unit_filters, coverage, names):
            top.append(([(label, meta_look), (value, value_look)], 2, None))
        top.append(([], None, None))  # blank

        num_cols = len(headers)
        header_row = len(top)   # zero-based, as XlsxWriter counts rows and columns
        for col, width in enumerate(col_widths):
            ws.set_column_pixels(col, col, width * _DIGIT_PIXELS)
        ws.freeze_panes(header_row + 1, 0)

        # Rows are written in order; a row's height is set before its cells (constant_memory writes a row out when
        # the next one begins)
        for row, (cells, merged_from, height) in enumerate(top):
            if height is not None:
                ws.set_row(row, height)
            if merged_from is not None and num_cols > merged_from:
                # merge_range writes its value with write(), which guesses the type: it gets a blank, and the first
                # cell is written over by _put in the same look (XlsxWriter's documented way to merge a value
                # write() must not guess)
                ws.merge_range(row, merged_from - 1, row, num_cols - 1, None, cells[merged_from - 1][1])
            for col, (value, look) in enumerate(cells):
                _put(ws, row, col, value, look)

        spacer_header = looks.get("spacer_header", _THIN_BORDER, spacer_fills[False])
        header_look = looks.get("header", _THIN_BORDER, _font(bold=True, size=10, color="FFFFFF"),
                                _fill(cls._COLOR_COL_HDR_BG), _CENTER)
        ws.set_row(header_row, 36)
        for col, header in enumerate(headers):
            _put(ws, header_row, col, header, spacer_header if header == "" else header_look)

        def data_look(is_spacer: bool, use_alt: bool, is_text: bool, grey: bool) -> Format:
            """At most ten looks: the spacer by row fill; any other cell by row fill, text (quote_prefix) and the
            grey italics of an archived preset row"""
            if is_spacer:
                return looks.get(("spacer", use_alt), _THIN_BORDER, spacer_fills[use_alt])
            return looks.get(("data", use_alt, is_text, grey), _THIN_BORDER, _LEFT, _QUOTE if is_text else {},
                             grey_font if grey else data_font, alt_fill if use_alt else {})

        spacer_col = headers.index("") if "" in headers else None

        use_alt = True
        previous_observation = None
        for row, band in enumerate(frequencies, start=header_row + 1):
            # The fill alternates per observation (D7): the rows come ordered by observation, then band id
            if band.observation_id != previous_observation:
                use_alt = not use_alt
                previous_observation = band.observation_id
            obs = band.observation
            archived = bool(band.is_deleted or obs.is_deleted)

            signal_name = _archived_label(obs.signal_type) if obs.signal_type else f"#{obs.signal_type_id}"
            observed_date, observed_time, disappear_time = _observed_cells(obs.observed_at, obs.disappeared_at)

            if not preset:
                post = obs.post
                category = obs.signal_type.category if obs.signal_type is not None else None
                tags_str = ", ".join(_archived_label(t) for t in obs.tags) if obs.tags else ""
                observation_units = (units or {}).get(obs.id, {})
                row_data = [
                    _user_name(obs.user, obs.user_id),
                    post.name if post else f"#{obs.post_id}",
                    post.code if post else "",
                    *(_unit_label(observation_units.get(kind.value)) for kind in UNIT_KINDS),
                    *_place_cells((places or {}).get(post.place_id) if post and post.place_id else None),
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
            else:  # a preset: the query already selected its kind; a grouped one adds the group before the spacer
                row_data = [
                    observed_date,
                    observed_time,
                    disappear_time,
                    signal_name,
                    _fmt_decimal(band.frequency_min),
                    _fmt_decimal(band.frequency_max),
                    *((band.link_group,) if layout.grouped else ()),
                    "",
                    obs.comment or "",
                ]

            # The presets mark an archived row in grey italics (D5); all_fields has its archive column
            grey = preset and archived
            for col, value in enumerate(row_data):
                _put(ws, row, col, value, data_look(col == spacer_col, use_alt, isinstance(value, str), grey))
