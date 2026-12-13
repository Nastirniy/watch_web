"""Excel report: the duration column is expressed in minutes, not in the stored seconds; every filter of the
observation list, frequency_kind and band_rows; columns, labels, archive marks, names in the filter rows."""
import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import openpyxl
import pytest
from sqlalchemy import inspect as sa_inspect
from sqlmodel import col, select

from app.backend.api.v1 import V1
from app.backend.auth.scope import Node
from app.backend.enums.general import (
    BandRows,
    ConfidenceLevel,
    FrequencyKind,
    ObservationReportType,
    ObservationStatus,
    Permissions,
    UserType,
)
from app.backend.enums.routes import ObservationRoutes
from app.backend.filters.observation_report_filter import ObservationReportCriteria, ObservationReportFilter
from app.backend.models.observation import Category, Observation, ObservationFrequency, ObservationTag, SignalType, Tag
from app.backend.services.observation_report_service import (
    _COLUMN_WIDTHS_ALL,
    _COLUMN_WIDTHS_PARTIAL,
    _HEADERS_ALL_FIELDS,
    _HEADERS_RC_FREQ,
    _HEADERS_VIDEO_FREQ,
    _LAYOUTS,
    _PRESET_SPACER,
    ObservationReportService,
    _build_filter_rows,
    _fmt_minutes,
)
from tests.helpers import (
    assign,
    column_width,
    make_admin,
    make_dictionary,
    make_observation,
    make_post,
    make_role,
    make_user,
)


def test_fmt_minutes_rounds_to_one_decimal():
    assert _fmt_minutes(None) is None
    assert _fmt_minutes(0) == 0.0
    assert _fmt_minutes(45) == 0.8
    assert _fmt_minutes(60) == 1.0
    assert _fmt_minutes(150) == 2.5
    assert _fmt_minutes(3600) == 60.0


def test_filter_rows_show_duration_bounds_in_minutes():
    rows = dict(_build_filter_rows(ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS, duration_from=90, duration_to=600)))
    assert rows["Тривалість від (хв):"] == "1.5"
    assert rows["Тривалість до (хв):"] == "10.0"
    assert not any("(сек)" in label for label in rows)


def test_all_fields_report_writes_duration_in_minutes():
    observation = Observation(
        id=1,
        user_id=1,
        post_id=1,
        signal_type_id=1,
        observed_at=datetime(2026, 9, 9, 10, 0, tzinfo=timezone.utc),
        disappeared_at=datetime(2026, 9, 9, 10, 2, 30, tzinfo=timezone.utc),
        duration_seconds=150,
    )
    band = ObservationFrequency(
        id=1,
        observation_id=1,
        kind="rc",
        frequency_min=Decimal("100.000"),
        frequency_max=Decimal("200.000"),
        frequency_center=Decimal("150.000"),
        bandwidth=Decimal("100.000"),
    )
    band.observation = observation
    params = ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS)

    workbook = openpyxl.load_workbook(io.BytesIO(ObservationReportService.generate_excel([band], params)))
    sheet = workbook.active
    header_row = next(row for row in sheet.iter_rows(values_only=True) if row[0] == _HEADERS_ALL_FIELDS[0])
    assert "Тривалість (хв)" in header_row
    duration_col = header_row.index("Тривалість (хв)")

    data_row = next(
        row for row in sheet.iter_rows(min_row=1, values_only=True)
        if row[duration_col] not in (None, "Тривалість (хв)") and isinstance(row[duration_col], (int, float))
    )
    assert data_row[duration_col] == 2.5


def test_report_survives_dates_at_the_edge_of_the_calendar():
    """An observation stored with observed_at 9999-12-31 23:59:59 (accepted by the API) made every report that
    included it answer 500: the conversion to Kyiv time overflowed. Such a value is shown in UTC instead."""
    observation = Observation(
        id=2, user_id=1, post_id=1, signal_type_id=1,
        observed_at=datetime(9999, 12, 31, 23, 59, 59), disappeared_at=datetime(9999, 12, 31, 23, 59, 59),
        created_at=datetime(9999, 12, 31, 23, 0, 0),
    )
    band = ObservationFrequency(id=2, observation_id=2, kind="rc", frequency_min=Decimal("1.000"),
                                frequency_max=Decimal("2.000"), frequency_center=Decimal("1.500"))
    band.observation = observation
    for report_type in ObservationReportType:
        params = ObservationReportCriteria(report_type=report_type, observed_at_from=datetime(9999, 12, 31))
        workbook = openpyxl.load_workbook(io.BytesIO(ObservationReportService.generate_excel([band], params)))
        values = [v for row in workbook.active.iter_rows(values_only=True) for v in row if v is not None]
        assert "23:59:59" in values or any("31.12.9999" in str(v) for v in values), report_type


# ---------------------------------------------------------------- every filter of the list; frequency_kind; band_rows
REPORT = V1.path(ObservationRoutes.REPORT)
RC_FIRST_HEADER = "Дата спостереження"
ALL_FIRST_HEADER = _HEADERS_ALL_FIELDS[0]
RC_MIN_COLUMN = 4                                            # "Частота мін (МГц)" of rc_freq_part
ALL_MIN_COLUMN = _HEADERS_ALL_FIELDS.index("Частота мін (МГц)")
ALL_COMMENT_COLUMN = _HEADERS_ALL_FIELDS.index("Коментар")


def _data_rows(response, first_header):
    assert response.status_code == 200, response.text
    rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.iter_rows(values_only=True))
    header_at = next(i for i, row in enumerate(rows) if row[0] == first_header)
    return rows[header_at + 1:]


def _mins(response, first_header=ALL_FIRST_HEADER, column=ALL_MIN_COLUMN):
    return sorted(row[column] for row in _data_rows(response, first_header))


def _error_item(response) -> dict:
    assert response.status_code == 422, response.text
    errors = response.json()["errors"]
    assert len(errors) == 1, errors
    return errors[0]


async def _observations(db, *bands):
    """An administrator and one observation per list of (kind, min, max) bands, all at one post"""
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    post = await make_post(db)
    made = [await make_observation(db, admin, post, ids["signal_type_id"], bands=b) for b in bands]
    return admin, made


async def _set(db, observation, **values):
    row = await db.get(Observation, observation.id)
    for name, value in values.items():
        setattr(row, name, value)
    db.add(row)
    await db.commit()


async def test_band_rows_matching_vs_all(client, db, headers):
    admin, _ = await _observations(
        db, [("rc", "100", "110"), ("rc", "400", "410")], [("rc", "100", "110")])
    body = {"report_type": "all_fields", "frequency_center_from": "300"}
    matching = await client.post(REPORT, json=body, headers=headers(admin))
    assert _mins(matching) == [400.0], "matching: only the band meeting the band filters"
    default = await client.post(REPORT, json={**body, "band_rows": "matching"}, headers=headers(admin))
    assert _mins(default) == [400.0]
    every = await client.post(REPORT, json={**body, "band_rows": "all"}, headers=headers(admin))
    assert _mins(every) == [100.0, 400.0], "all: every band of the observation that has a band >= 300"


async def test_band_rows_all_keeps_preset_kind(client, db, headers):
    admin, _ = await _observations(db, [("rc", "400", "410"), ("video", "1200", "1210")])
    response = await client.post(REPORT, json={"report_type": "rc_freq_part", "frequency_center_from": "300",
                                               "band_rows": "all"}, headers=headers(admin))
    assert _mins(response, RC_FIRST_HEADER, RC_MIN_COLUMN) == [400.0], "a preset shows only bands of its kind"


async def test_preset_other_kind_matches_only(client, db, headers):
    admin, _ = await _observations(db, [("rc", "400", "410"), ("video", "1200", "1210")])
    for band_rows in ("matching", "all"):
        response = await client.post(REPORT, json={"report_type": "rc_freq_part", "frequency_center_from": "1000",
                                                   "band_rows": band_rows}, headers=headers(admin))
        assert _data_rows(response, RC_FIRST_HEADER) == [], "the video band >= 1000 does not qualify an rc report"


async def test_all_fields_kind_video_all(client, db, headers):
    admin, _ = await _observations(db, [("rc", "400", "410"), ("video", "1200", "1210")], [("rc", "100", "110")])
    matching = await client.post(REPORT, json={"report_type": "all_fields", "frequency_kind": "video"},
                                 headers=headers(admin))
    assert _mins(matching) == [1200.0]
    every = await client.post(REPORT, json={"report_type": "all_fields", "frequency_kind": "video", "band_rows": "all"},
                              headers=headers(admin))
    assert _mins(every) == [400.0, 1200.0], "every band of the observation with a video band, of every kind"


async def test_band_rows_all_shows_archived_bands_only_with_include_deleted(client, db, headers):
    """D11: the rows are the bands the observation may show, by the archive rule of the report rows"""
    admin, (observation,) = await _observations(db, [("rc", "100", "110"), ("rc", "400", "410")])
    low = (await db.exec(select(ObservationFrequency).where(
        col(ObservationFrequency.observation_id) == observation.id, col(ObservationFrequency.frequency_min) == Decimal("100")
    ))).one()
    low.is_deleted = True
    db.add(low)
    await db.commit()
    body = {"report_type": "all_fields", "frequency_center_from": "300", "band_rows": "all"}
    live = await client.post(REPORT, json=body, headers=headers(admin))
    assert _mins(live) == [400.0]
    archived = await client.post(REPORT, json={**body, "include_deleted": True}, headers=headers(admin))
    assert _mins(archived) == [100.0, 400.0]
    qualifying = await client.post(REPORT, json={"report_type": "all_fields", "frequency_center_to": "200",
                                                 "band_rows": "all"}, headers=headers(admin))
    assert _data_rows(qualifying, ALL_FIRST_HEADER) == [], "an archived band never qualifies without include_deleted"


async def test_kind_conflicts_with_preset(client, db, headers):
    admin, _ = await _observations(db, [("rc", "400", "410")])
    response = await client.post(REPORT, json={"report_type": "rc_freq_part", "frequency_kind": "video"},
                                 headers=headers(admin))
    item = _error_item(response)
    assert item["code"] == "report_kind_conflict" and item["pointer"] == "#/frequency_kind", item
    same = await client.post(REPORT, json={"report_type": "rc_freq_part", "frequency_kind": "rc"},
                             headers=headers(admin))
    assert _mins(same, RC_FIRST_HEADER, RC_MIN_COLUMN) == [400.0]


async def test_last_n_days_with_observed_bounds_is_422(client, db, headers):
    admin = await make_admin(db)
    response = await client.post(REPORT, json={"report_type": "all_fields", "last_n_days": 7,
                                               "observed_at_from": "2026-11-01T00:00:00Z"}, headers=headers(admin))
    item = _error_item(response)
    assert item["code"] == "date_filters_conflict" and item["pointer"] == "#/last_n_days", item


async def test_empty_statuses_is_422(client, db, headers):
    """statuses: [] would match nothing (observation_conditions); the report refuses it instead of a silent no-filter"""
    admin = await make_admin(db)
    response = await client.post(REPORT, json={"report_type": "all_fields", "statuses": []}, headers=headers(admin))
    item = _error_item(response)
    assert item["code"] == "too_short" and item["pointer"] == "#/statuses", item
    assert item["min_length"] == 1, item


@pytest.mark.parametrize("field", ["observation_ids", "user_ids", "post_ids", "corps_ids", "brigade_ids",
                                   "signal_type_ids", "tag_ids", "disappeared_by_ids"])
async def test_every_empty_list_filter_is_422(client, db, headers, field):
    """Every list filter of the report refuses [] as statuses does: never a silent no-filter"""
    admin = await make_admin(db)
    response = await client.post(REPORT, json={"report_type": "all_fields", field: []}, headers=headers(admin))
    item = _error_item(response)
    assert item["code"] == "too_short" and item["pointer"] == f"#/{field}", item
    assert item["min_length"] == 1, item


async def test_the_single_disappeared_by_is_not_a_filter(client, db, headers):
    """Replaced by disappeared_by_ids: like any field the body does not know, 422 extra_forbidden"""
    admin = await make_admin(db)
    response = await client.post(REPORT, json={"report_type": "all_fields", "disappeared_by": admin.id},
                                 headers=headers(admin))
    item = _error_item(response)
    assert item["code"] == "extra_forbidden" and item["pointer"] == "#/disappeared_by", item


async def test_last_n_days_narrows(client, db, headers):
    admin, (recent, old) = await _observations(db, [("rc", "100", "110")], [("rc", "200", "210")])
    await _set(db, old, observed_at=datetime.now(timezone.utc) - timedelta(days=30))
    response = await client.post(REPORT, json={"report_type": "all_fields", "last_n_days": 7}, headers=headers(admin))
    assert _mins(response) == [100.0]


async def test_comment_contains_narrows(client, db, headers):
    admin, (first, second) = await _observations(db, [("rc", "100", "110")], [("rc", "200", "210")])
    await _set(db, first, comment="Alpha emitter")
    await _set(db, second, comment="beta")
    response = await client.post(REPORT, json={"report_type": "all_fields", "comment_contains": "alph"},
                                 headers=headers(admin))
    rows = _data_rows(response, ALL_FIRST_HEADER)
    assert [row[ALL_COMMENT_COLUMN] for row in rows] == ["Alpha emitter"]
    too_long = await client.post(REPORT, json={"report_type": "all_fields", "comment_contains": "x" * 101},
                                 headers=headers(admin))
    assert _error_item(too_long)["pointer"] == "#/comment_contains"
    # The filter text is printed in the file: it follows the free-text rule, no control character
    bell = await client.post(REPORT, json={"report_type": "all_fields", "comment_contains": "abc"},
                             headers=headers(admin))
    item = _error_item(bell)
    assert (item["code"], item["pointer"]) == ("text_control_character", "#/comment_contains")


async def test_disappeared_filters_narrow(client, db, headers):
    admin, (gone, other, stays) = await _observations(
        db, [("rc", "100", "110")], [("rc", "200", "210")], [("rc", "300", "310")])
    marker, second = await make_user(db), await make_user(db)
    await _set(db, gone, disappeared_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc), disappeared_by=marker.id)
    await _set(db, other, disappeared_at=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc), disappeared_by=second.id)

    async def mins(**filters):
        return _mins(await client.post(REPORT, json={"report_type": "all_fields", **filters}, headers=headers(admin)))

    assert await mins(is_disappeared=True) == [100.0, 200.0]
    assert await mins(is_disappeared=False) == [300.0]
    assert await mins(disappeared_by_ids=[marker.id]) == [100.0]
    assert await mins(disappeared_by_ids=[marker.id, second.id]) == [100.0, 200.0]
    assert await mins(disappeared_by_ids=[admin.id]) == []
    assert await mins(disappeared_at_from="2026-11-15T00:00:00Z") == [200.0]
    assert await mins(disappeared_at_to="2026-11-15T00:00:00Z") == [100.0]


async def test_updated_at_range_narrows(client, db, headers):
    admin, (early, late) = await _observations(db, [("rc", "100", "110")], [("rc", "200", "210")])
    await _set(db, early, updated_at=datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc))
    await _set(db, late, updated_at=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc))

    async def mins(**filters):
        return _mins(await client.post(REPORT, json={"report_type": "all_fields", **filters}, headers=headers(admin)))

    assert await mins(updated_at_from="2026-11-10T00:00:00Z") == [200.0]
    assert await mins(updated_at_to="2026-11-10T00:00:00Z") == [100.0]
    assert await mins(updated_at_from="2026-11-01T00:00:00Z", updated_at_to="2026-11-30T00:00:00Z") == [100.0, 200.0]


def test_filter_rows_new_labels():
    rows = dict(_build_filter_rows(ObservationReportCriteria(
        report_type=ObservationReportType.ALL_FIELDS, frequency_kind=FrequencyKind.VIDEO, band_rows=BandRows.ALL,
        is_disappeared=True, disappeared_by_ids=[12, 13], comment_contains="alpha", last_n_days=7,
        updated_at_from=datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc),
        updated_at_to=datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc),
        disappeared_at_from=datetime(2026, 11, 3, 10, 0, tzinfo=timezone.utc),
        disappeared_at_to=datetime(2026, 11, 4, 10, 0, tzinfo=timezone.utc),
    )))
    assert rows["Тип частоти:"] == "Відео"
    assert rows["Смуги:"] == "усі смуги спостереження"
    assert rows["Зникнення:"] == "зникли"
    assert rows["Зникнення зафіксував:"] == "#12, #13"
    assert rows["Коментар містить:"] == "alpha"
    assert rows["За останні днів:"] == "7"
    assert rows["Змінено від:"] == "01.11.2026 12:00:00"
    assert rows["Змінено до:"] == "02.11.2026 12:00:00"
    assert rows["Час зникнення від:"] == "03.11.2026 12:00:00"
    assert rows["Час зникнення до:"] == "04.11.2026 12:00:00"
    assert "Додаткові фільтри:" not in rows

    matching = dict(_build_filter_rows(ObservationReportCriteria(
        report_type=ObservationReportType.RC_FREQ_PART, frequency_center_from=Decimal("300"), is_disappeared=False)))
    assert matching["Смуги:"] == "лише ті, що відповідають фільтрам"
    assert matching["Зникнення:"] == "не зникли"
    rc = dict(_build_filter_rows(ObservationReportCriteria(
        report_type=ObservationReportType.RC_FREQ_PART, frequency_kind=FrequencyKind.RC, band_rows=BandRows.ALL)))
    assert rc["Тип частоти:"] == "RC"
    assert "Смуги:" not in rc, "the preset's own kind is no band condition of its own"
    assert "Смуги:" not in dict(_build_filter_rows(ObservationReportCriteria(
        report_type=ObservationReportType.ALL_FIELDS, band_rows=BandRows.ALL)))


# ---------------------------------------------------------------- columns, labels, archive marks (Task 4)
UTC = timezone.utc
ARCHIVED = " (архівовано)"


def _obs(observation_id, observed_at, disappeared_at=None, **values):
    return Observation(id=observation_id, user_id=1, post_id=1, signal_type_id=1, observed_at=observed_at,
                       disappeared_at=disappeared_at, created_at=datetime(2026, 9, 1, 8, 0, tzinfo=UTC), **values)


def _freq(band_id, observation, low="100.000", kind="rc", is_deleted=False):
    band = ObservationFrequency(id=band_id, observation_id=observation.id, kind=kind, frequency_min=Decimal(low),
                                frequency_max=Decimal(low) + 10, frequency_center=Decimal(low) + 5,
                                bandwidth=Decimal("10.000"), is_deleted=is_deleted)
    band.observation = observation
    return band


def _sheet(bands, report_type=ObservationReportType.ALL_FIELDS, **criteria):
    """(rows above the header, the header row, the data rows as cells) of an in-memory report"""
    out = ObservationReportService.generate_excel(
        bands, ObservationReportCriteria(report_type=report_type, **criteria))
    sheet = openpyxl.load_workbook(io.BytesIO(out)).active
    rows = list(sheet.iter_rows())
    first = _HEADERS_ALL_FIELDS[0] if report_type == ObservationReportType.ALL_FIELDS else _HEADERS_RC_FREQ[0]
    at = next(i for i, row in enumerate(rows) if row[0].value == first)
    return sheet, [[c.value for c in row] for row in rows[:at]], [c.value for c in rows[at]], rows[at + 1:]


def _named(header, row):
    return dict(zip(header, (cell.value for cell in row), strict=True))


def test_all_fields_headers_and_widths():
    assert _HEADERS_ALL_FIELDS == [
        "Користувач", "Пост", "Код поста", "Корпус", "Бригада", "Область", "Район", "Громада", "Населений пункт",
        "Тип сигналу", "Категорія", "Статус",
        "Рівень впевненості", "Тип частоти", "Група", "Частота мін (МГц)", "Частота макс (МГц)",
        "Частота центр (МГц)", "Смуга (МГц)", "Дата спостереження", "Час спостереження", "Час зникнення",
        "Тривалість (хв)", "Зникнення зафіксував", "Коментар", "Дата створення", "Теги", "Архів"]
    assert len(_COLUMN_WIDTHS_ALL) == len(_HEADERS_ALL_FIELDS)
    observation = _obs(1, datetime(2026, 9, 9, 10, 0, tzinfo=UTC))
    sheet, _, header, _ = _sheet([_freq(1, observation)])
    assert header == _HEADERS_ALL_FIELDS
    for column, width in enumerate(_COLUMN_WIDTHS_ALL, start=1):
        assert column_width(sheet, column) == width
    assert _HEADERS_RC_FREQ[0] == "Дата спостереження"
    assert _COLUMN_WIDTHS_PARTIAL[_HEADERS_RC_FREQ.index("Час зникнення")] == 16
    preset, _, header, _ = _sheet([_freq(1, observation)], ObservationReportType.RC_FREQ_PART)
    assert [value or "" for value in header] == _HEADERS_RC_FREQ    # the spacer header reads back empty
    assert column_width(preset, 3) == 16


def test_status_and_confidence_labels():
    at = datetime(2026, 9, 9, 10, 0, tzinfo=UTC)
    bands = [
        _freq(1, _obs(1, at, status="active", confidence_level="low")),
        _freq(2, _obs(2, at, status="disappeared", confidence_level="high")),
        _freq(3, _obs(3, at, status="active", confidence_level="medium")),
        # a stored value without a label (data written outside the API) is shown as stored
        _freq(4, _obs(4, at, status="odd_stored", confidence_level="unknown")),
    ]
    _, _, header, data = _sheet(bands)
    shown = [(_named(header, row)["Статус"], _named(header, row)["Рівень впевненості"]) for row in data]
    assert shown == [("Активне", "Низький"), ("Зникло", "Високий"), ("Активне", "Середній"),
                     ("odd_stored", "unknown")]
    rows = dict(_build_filter_rows(ObservationReportCriteria(
        report_type=ObservationReportType.ALL_FIELDS,
        statuses=[ObservationStatus.ACTIVE, ObservationStatus.DISAPPEARED, "odd_stored"],
        confidence_level=ConfidenceLevel.HIGH)))
    assert rows["Статуси:"] == "Активне, Зникло, odd_stored"
    assert rows["Рівень впевненості:"] == "Високий"


def test_observed_date_and_next_day_disappear():
    bands = [
        # 23:59 -> 00:01 Kyiv (EEST, UTC+3): the next day
        _freq(1, _obs(1, datetime(2026, 9, 9, 20, 59, tzinfo=UTC), datetime(2026, 9, 9, 21, 1, tzinfo=UTC))),
        # 22:30 UTC is the next Kyiv date
        _freq(2, _obs(2, datetime(2026, 9, 9, 22, 30, tzinfo=UTC))),
        # over the DST change (25.10.2026 04:00 EEST -> 03:00 EET): 00:30 -> 23:30 Kyiv of the same day
        _freq(3, _obs(3, datetime(2026, 10, 24, 21, 30, tzinfo=UTC), datetime(2026, 10, 25, 21, 30, tzinfo=UTC))),
        _freq(4, _obs(4, datetime(2026, 10, 24, 21, 30, tzinfo=UTC), datetime(2026, 10, 25, 22, 30, tzinfo=UTC))),
        _freq(5, _obs(5, datetime(2026, 9, 1, 10, 0, tzinfo=UTC), datetime(2026, 9, 4, 10, 0, tzinfo=UTC))),
        # the edge of the calendar: shown in UTC, no suffix
        _freq(6, _obs(6, datetime(9999, 12, 31, 23, 59, 59), datetime(9999, 12, 31, 23, 59, 59))),
    ]
    expected = [
        ("09.09.2026", "23:59:00", "00:01:00 (+1 д)"),
        ("10.09.2026", "01:30:00", None),
        ("25.10.2026", "00:30:00", "23:30:00"),
        ("25.10.2026", "00:30:00", "00:30:00 (+1 д)"),
        ("01.09.2026", "13:00:00", "13:00:00 (+3 д)"),
        ("31.12.9999", "23:59:59", "23:59:59"),
    ]
    _, _, header, data = _sheet(bands, ObservationReportType.RC_FREQ_PART)
    assert [tuple(cell.value or None for cell in row[:3]) for row in data] == expected
    _, _, header, data = _sheet(bands)
    columns = ("Дата спостереження", "Час спостереження", "Час зникнення")
    assert [tuple(_named(header, row)[c] or None for c in columns) for row in data] == expected


def test_archived_rows_marked():
    at = datetime(2026, 9, 9, 10, 0, tzinfo=UTC)
    live = _obs(1, at, comment="live")
    gone = _obs(2, at, comment="gone", is_deleted=True)
    bands = [_freq(1, live), _freq(2, live, low="200.000", is_deleted=True), _freq(3, gone)]
    _, top, header, data = _sheet(bands, include_deleted=True)
    assert [_named(header, row)["Архів"] or None for row in data] == [None, "Так", "Так"]
    assert all(not row[0].font.i for row in data), "all_fields marks archived rows by its column only"
    assert not any("Сірим курсивом" in str(value) for row in top for value in row)

    for report_type in (ObservationReportType.RC_FREQ_PART, ObservationReportType.VIDEO_FREQ_PART):
        kind = "rc" if report_type == ObservationReportType.RC_FREQ_PART else "video"
        typed = [_freq(1, live, kind=kind), _freq(2, live, low="200.000", kind=kind, is_deleted=True),
                 _freq(3, gone, kind=kind)]
        _, top, header, data = _sheet(typed, report_type, include_deleted=True)
        assert ["Сірим курсивом - архівні записи"] in [[v for v in row if v] for row in top]
        looks = [(row[0].font.i, row[0].font.color.rgb[-6:]) for row in data]
        assert looks == [(False, "000000"), (True, "808080"), (True, "808080")], report_type
        assert data[1][7].font.i and data[1][7].font.color.rgb.endswith("808080"), "the comment too"
        _, top, _, _ = _sheet(typed[:1], report_type)
        assert not any("Сірим курсивом" in str(value) for row in top for value in row), "only with include_deleted"


def test_fill_alternates_per_observation():
    at = datetime(2026, 9, 9, 10, 0, tzinfo=UTC)
    a, b, c = _obs(1, at), _obs(2, at), _obs(3, at)
    bands = [_freq(1, a), _freq(2, a, low="200.000"), _freq(3, b), _freq(4, c), _freq(5, c, low="300.000")]
    for report_type in (ObservationReportType.ALL_FIELDS, ObservationReportType.RC_FREQ_PART):
        _, _, _, data = _sheet(bands, report_type)
        alt = [row[0].fill.fill_type is not None for row in data]
        assert alt == [False, False, True, False, False], report_type
        assert data[2][0].fill.fgColor.rgb.endswith("EBF3FB")


def test_archived_tag_and_signal_type_suffix():
    at = datetime(2026, 9, 9, 10, 0, tzinfo=UTC)
    observation = _obs(1, at)
    observation.signal_type = SignalType(id=1, code="ST", name="Old type", is_deleted=True)
    observation.tags = [Tag(id=1, name="kept"), Tag(id=2, name="gone", is_deleted=True)]
    _, top, header, data = _sheet([_freq(1, observation)], include_deleted=True)
    row = _named(header, data[0])
    assert row["Тип сигналу"] == "Old type" + ARCHIVED
    assert row["Теги"] == "kept, gone" + ARCHIVED
    _, _, _, data = _sheet([_freq(1, observation)], ObservationReportType.RC_FREQ_PART)
    assert data[0][3].value == "Old type" + ARCHIVED
    rows = dict(_build_filter_rows(ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS,
                                                             include_deleted=True)))
    assert rows["Включати архівні:"] == "Так"
    assert "Включати видалені:" not in rows


def test_archived_category_suffix_and_unloaded_user():
    """R7: an archived category is marked like a signal type; R5: a user not loaded prints #id"""
    observation = _obs(1, datetime(2026, 9, 9, 10, 0, tzinfo=UTC), disappeared_by=9)
    observation.signal_type = SignalType(id=1, code="ST", name="Type")
    observation.signal_type.category = Category(id=1, name="Old category", alias="old", is_deleted=True)
    _, _, header, data = _sheet([_freq(1, observation)])
    row = _named(header, data[0])
    assert row["Категорія"] == "Old category" + ARCHIVED
    assert row["Користувач"] == "#1" and row["Зникнення зафіксував"] == "#9"
    observation.signal_type.category = Category(id=2, name="Live category", alias="live")
    _, _, header, data = _sheet([_freq(1, observation)])
    assert _named(header, data[0])["Категорія"] == "Live category"


async def test_presets_load_only_what_they_print(db):
    """R6: a preset prints the signal type of the observation only; all_fields every relation it prints"""
    await _observations(db, [("rc", "100", "110"), ("video", "1200", "1210")])
    printed_by_all = {"user", "disappeared_by_user", "post", "signal_type", "tags"}
    for report_type in ObservationReportType:
        db.expunge_all()
        query = ObservationReportFilter.build_query(ObservationReportCriteria(report_type=report_type), None,
                                                    unit_condition=None)
        band = (await db.exec(query)).all()[0]
        unloaded = sa_inspect(band.observation).unloaded & printed_by_all
        if report_type.band_kind is None:
            assert unloaded == set(), report_type
            assert "category" not in sa_inspect(band.observation.signal_type).unloaded
        else:
            assert unloaded == printed_by_all - {"signal_type"}, report_type


def test_filter_rows_use_the_given_names():
    rows = dict(_build_filter_rows(
        ObservationReportCriteria(report_type=ObservationReportType.ALL_FIELDS, post_ids=[3, 4], user_ids=[5, 6],
                                  signal_type_ids=[7, 8], disappeared_by_ids=[5, 9]),
        names={"posts": {3: "Alpha"}, "users": {5: "User 5"}, "signal_types": {8: "Beta"}}))
    assert rows["Пости:"] == "Alpha (#3), #4"
    assert rows["Користувачі:"] == "User 5 (#5), #6"
    assert rows["Типи сигналів:"] == "#7, Beta (#8)"
    assert rows["Зникнення зафіксував:"] == "User 5 (#5), #9"


async def test_two_bands_of_one_kind_are_two_rows(client, db, headers):
    admin, (observation,) = await _observations(
        db, [("rc", "400", "410"), ("rc", "100", "110"), ("video", "1200", "1210")])
    await _set(db, observation, comment="two bands")
    response = await client.post(REPORT, json={"report_type": "rc_freq_part"}, headers=headers(admin))
    rows = _data_rows(response, RC_FIRST_HEADER)
    assert [row[RC_MIN_COLUMN] for row in rows] == [400.0, 100.0], "one row per rc band, in band id order"
    assert rows[0][:4] == rows[1][:4] and rows[0][7] == rows[1][7] == "two bands"


def _filter_rows_of(response, first_header=ALL_FIRST_HEADER):
    assert response.status_code == 200, response.text
    rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.iter_rows(values_only=True))
    header_at = next(i for i, row in enumerate(rows) if row[0] == first_header)
    return {row[0]: row[1] for row in rows[:header_at] if row[0] and str(row[0]).endswith(":")}


def _file_text(response) -> str:
    sheet = openpyxl.load_workbook(io.BytesIO(response.content)).active
    return "\n".join(str(value) for row in sheet.iter_rows(values_only=True) for value in row if value is not None)


async def test_filter_rows_name_posts_users_signal_types(client, db, headers):
    admin = await make_admin(db)
    ids = await make_dictionary(db)
    signal_type = await db.get(SignalType, ids["signal_type_id"])
    post = await make_post(db, name="Alpha post")
    author = await make_user(db, post_id=post.id)
    marker = await make_user(db, post_id=post.id)
    observation = await make_observation(db, author, post, ids["signal_type_id"])
    await _set(db, observation, disappeared_at=datetime.now(timezone.utc), disappeared_by=marker.id)
    response = await client.post(REPORT, json={
        "report_type": "all_fields", "post_ids": [post.id], "user_ids": [author.id],
        "signal_type_ids": [signal_type.id], "disappeared_by_ids": [marker.id]}, headers=headers(admin))
    block = _filter_rows_of(response)
    assert block["Пости:"] == f"Alpha post (#{post.id})"
    assert block["Користувачі:"] == f"{author.username_alias} (#{author.id})"
    assert block["Типи сигналів:"] == f"{signal_type.name} (#{signal_type.id})"
    assert block["Зникнення зафіксував:"] == f"{marker.username_alias} (#{marker.id})"
    (row,) = _data_rows(response, ALL_FIRST_HEADER)
    row = dict(zip(_HEADERS_ALL_FIELDS, row, strict=True))
    assert row["Код поста"] == post.code
    assert row["Категорія"] == (await db.get(Category, ids["category_id"])).name
    assert row["Статус"] == "Активне" and row["Рівень впевненості"] == "Середній"
    assert row["Зникнення зафіксував"] == marker.username_alias
    assert row["Архів"] in ("", None)


async def _reader(db, node, *extra, user_type=None):
    role = await make_role(db, [Permissions.OBSERVATION_VIEW, Permissions.EXPORT_CREATE])
    user = await make_user(db, user_type=user_type)
    await assign(db, user, role, node)
    for permission, at in extra:
        await assign(db, user, await make_role(db, [permission]), at)
    return user


async def test_filter_rows_hide_foreign_user_names(client, db, headers):
    ids = await make_dictionary(db)
    other_type = (await make_dictionary(db))["signal_type_id"]
    mine = await make_post(db)
    other = await make_post(db)
    reader = await _reader(db, Node.post(mine.id))
    foreign = await make_user(db, post_id=other.id)
    author = await make_user(db, post_id=other.id)       # home elsewhere, but the author of a row of the report
    await make_observation(db, author, mine, ids["signal_type_id"])

    response = await client.post(REPORT, json={
        "report_type": "all_fields", "user_ids": [foreign.id, reader.id], "disappeared_by_ids": [foreign.id, reader.id],
        "signal_type_ids": [other_type]}, headers=headers(reader))
    block = _filter_rows_of(response)
    assert block["Користувачі:"] == f"#{foreign.id}, {reader.username_alias} (#{reader.id})"
    assert block["Зникнення зафіксував:"] == f"#{foreign.id}, {reader.username_alias} (#{reader.id})"
    assert block["Типи сигналів:"] == f"#{other_type}", "no signal_type.view and not in the rows"
    text = _file_text(response)
    assert foreign.username not in text and foreign.username_alias not in text

    authored = await client.post(REPORT, json={
        "report_type": "rc_freq_part", "user_ids": [author.id], "signal_type_ids": [ids["signal_type_id"]]},
        headers=headers(reader))
    block = _filter_rows_of(authored, RC_FIRST_HEADER)
    assert block["Користувачі:"] == f"{author.username_alias} (#{author.id})", "the author of a row"
    assert block["Типи сигналів:"].endswith(f"(#{ids['signal_type_id']})"), "a type of the rows"

    viewer = await _reader(db, Node.post(mine.id), (Permissions.USER_VIEW, Node.post(other.id)),
                           user_type=UserType.ADMINISTRATOR)
    covered = await client.post(REPORT, json={"report_type": "all_fields", "disappeared_by_ids": [foreign.id]},
                                headers=headers(viewer))
    assert _filter_rows_of(covered)["Зникнення зафіксував:"] == f"{foreign.username_alias} (#{foreign.id})"


async def test_filter_rows_name_tags_by_the_signal_type_rule(client, db, headers):
    """W1: a tag of tag_ids is named where tag.view is held anywhere or the tag is on a row of the report (a preset
    too, which loads no tags), else #id; an archived tag is marked"""
    ids = await make_dictionary(db)
    mine = await make_post(db)
    reader = await _reader(db, Node.post(mine.id))
    on_row = await db.get(Tag, ids["tag_id"])
    archived_on_row = await db.get(Tag, (await make_dictionary(db))["tag_id"])
    foreign = await db.get(Tag, (await make_dictionary(db))["tag_id"])
    observation = await make_observation(db, reader, mine, ids["signal_type_id"])
    db.add_all([ObservationTag(observation_id=observation.id, tag_id=on_row.id),
                ObservationTag(observation_id=observation.id, tag_id=archived_on_row.id)])
    archived_on_row.is_deleted = True
    db.add(archived_on_row)
    await db.commit()
    body = {"tag_ids": [on_row.id, archived_on_row.id, foreign.id]}

    for report_type, first_header in (("rc_freq_part", RC_FIRST_HEADER), ("all_fields", ALL_FIRST_HEADER)):
        response = await client.post(REPORT, json={"report_type": report_type, **body}, headers=headers(reader))
        assert _filter_rows_of(response, first_header)["Теги (будь-який):"] == (
            f"{on_row.name} (#{on_row.id}), {archived_on_row.name} (архівовано) (#{archived_on_row.id}), "
            f"#{foreign.id}"), report_type
        assert foreign.name not in _file_text(response).split()

    viewer = await _reader(db, Node.post(mine.id), (Permissions.TAG_VIEW, Node.post(mine.id)),
                           user_type=UserType.ADMINISTRATOR)
    response = await client.post(REPORT, json={"report_type": "rc_freq_part", **body}, headers=headers(viewer))
    assert _filter_rows_of(response, RC_FIRST_HEADER)["Теги (будь-який):"].endswith(
        f"{foreign.name} (#{foreign.id})"), "tag.view held: every tag named"


async def test_filter_rows_mark_an_archived_post(client, db, headers):
    """W3: a post of post_ids that is archived is marked as signal types and tags are"""
    admin = await make_admin(db)
    live = await make_post(db, name="Live post")
    gone = await make_post(db, name="Gone post")
    gone.is_deleted = True
    db.add(gone)
    await db.commit()
    response = await client.post(REPORT, json={"report_type": "all_fields", "post_ids": [live.id, gone.id]},
                                 headers=headers(admin))
    assert _filter_rows_of(response)["Пости:"] == f"Live post (#{live.id}), Gone post (архівовано) (#{gone.id})"


# --- Grouped presets (D7, Task 4b): the preset's columns plus the emitter group ---

GROUPED = {
    "rc_freq_grouped": ("rc", "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - RC ЧАСТОТИ (З ГРУПАМИ)",
                        ["Дата спостереження", "Час початку", "Час зникнення", "Тип сигналу", "Частота мін (МГц)",
                         "Частота макс (МГц)", "Група", "", "Коментар"]),
    "video_freq_grouped": ("video", "ЗВІТ ПРО СПОСТЕРЕЖЕННЯ - ВІДЕО ЧАСТОТИ (З ГРУПАМИ)",
                           ["Дата спостереження", "Час початку", "Час зникнення", "Тип сигналу",
                            "Відео частота мін (МГц)", "Відео частота макс (МГц)", "Група", "", "Коментар"]),
}
GROUP_COLUMN = 6
GROUPED_SPACER_COLUMN = 7


def test_every_report_type_has_a_layout():
    """One sheet layout per report type, one width per header; the presets share the spacer column the grouped ones
    insert the group at"""
    assert set(_LAYOUTS) == set(ObservationReportType)
    for report_type, layout in _LAYOUTS.items():
        assert len(layout.widths) == len(layout.headers), report_type
        assert layout.grouped == report_type.value.endswith("_grouped"), report_type
        if layout.grouped:
            assert layout.headers.index("") == _PRESET_SPACER + 1, report_type
            assert layout.headers[_PRESET_SPACER] == "Група", report_type
    assert _HEADERS_RC_FREQ.index("") == _HEADERS_VIDEO_FREQ.index("") == _PRESET_SPACER


def test_grouped_preset_headers():
    observation = _obs(1, datetime(2026, 9, 9, 10, 0, tzinfo=UTC), comment="note")
    for value, (kind, title, expected) in GROUPED.items():
        report_type = ObservationReportType(value)
        assert report_type.band_kind == FrequencyKind(kind)
        band = _freq(1, observation, kind=kind)
        band.link_group = 3
        sheet, top, header, data = _sheet([band], report_type)
        assert top[0][0] == title, value
        assert [cell or "" for cell in header] == expected, value      # the spacer header reads back empty
        widths = [column_width(sheet, column) for column in range(1, len(expected) + 1)]
        assert widths == [16, 12, 16, 28, 22, 22, 8, 4, 40], value
        (row,) = data
        assert row[GROUP_COLUMN].value == 3 and row[-1].value == "note"
        assert row[GROUPED_SPACER_COLUMN].fill.fgColor.rgb.endswith("F2F2F2"), "the spacer after the group"
        assert row[GROUP_COLUMN].fill.fill_type is None, "the group is a data cell"


def test_grouped_preset_follows_preset_rules():
    """Archive marks (grey italics, the legend), observed date and "+N д", the fill per observation"""
    a = _obs(1, datetime(2026, 9, 9, 20, 59, tzinfo=UTC), datetime(2026, 9, 9, 21, 1, tzinfo=UTC))
    b = _obs(2, datetime(2026, 9, 9, 22, 30, tzinfo=UTC), is_deleted=True)
    bands = [_freq(1, a), _freq(2, a, low="200.000", is_deleted=True), _freq(3, b)]
    for band, group in zip(bands, (1, 2, None), strict=True):
        band.link_group = group
    _, top, _, data = _sheet(bands, ObservationReportType("rc_freq_grouped"), include_deleted=True)
    assert ["Сірим курсивом - архівні записи"] in [[v for v in row if v] for row in top]
    assert [tuple(cell.value or None for cell in row[:3]) for row in data] == [
        ("09.09.2026", "23:59:00", "00:01:00 (+1 д)"), ("09.09.2026", "23:59:00", "00:01:00 (+1 д)"),
        ("10.09.2026", "01:30:00", None)]
    assert [row[GROUP_COLUMN].value for row in data] == [1, 2, None]
    looks = [(row[GROUP_COLUMN].font.i, row[GROUP_COLUMN].font.color.rgb[-6:]) for row in data]
    assert looks == [(False, "000000"), (True, "808080"), (True, "808080")]
    assert [row[0].fill.fill_type is not None for row in data] == [False, False, True]


async def test_grouped_preset_shows_link_group(client, db, headers):
    admin, (grouped, plain) = await _observations(
        db, [("rc", "2400", "2480"), ("rc", "868", "870"), ("video", "5800", "5820")], [("rc", "433", "434")])
    bands = (await db.exec(select(ObservationFrequency).where(
        col(ObservationFrequency.observation_id) == grouped.id).order_by(ObservationFrequency.id))).all()
    for band, group in zip(bands, (1, 2, 1), strict=True):
        band.link_group = group
        db.add(band)
    await db.commit()
    for band_rows in ("matching", "all"):
        response = await client.post(REPORT, json={"report_type": "rc_freq_grouped", "band_rows": band_rows},
                                     headers=headers(admin))
        rows = _data_rows(response, RC_FIRST_HEADER)
        assert [(row[4], row[GROUP_COLUMN]) for row in rows] == [(2400.0, 1), (868.0, 2), (433.0, None)], band_rows
    video = await client.post(REPORT, json={"report_type": "video_freq_grouped"}, headers=headers(admin))
    assert [(row[4], row[GROUP_COLUMN]) for row in _data_rows(video, RC_FIRST_HEADER)] == [(5800.0, 1)]


async def test_grouped_preset_kind_conflict(client, db, headers):
    admin, _ = await _observations(db, [("video", "5800", "5820")])
    response = await client.post(REPORT, json={"report_type": "video_freq_grouped", "frequency_kind": "rc"},
                                 headers=headers(admin))
    item = _error_item(response)
    assert item["code"] == "report_kind_conflict" and item["pointer"] == "#/frequency_kind", item
    same = await client.post(REPORT, json={"report_type": "video_freq_grouped", "frequency_kind": "video"},
                             headers=headers(admin))
    assert [row[4] for row in _data_rows(same, RC_FIRST_HEADER)] == [5800.0]


async def test_grouped_presets_load_only_the_signal_type(db):
    await _observations(db, [("rc", "100", "110"), ("video", "1200", "1210")])
    for value in GROUPED:
        db.expunge_all()
        query = ObservationReportFilter.build_query(
            ObservationReportCriteria(report_type=ObservationReportType(value)), None, unit_condition=None)
        band = (await db.exec(query)).all()[0]
        assert band.kind == GROUPED[value][0], value
        unloaded = sa_inspect(band.observation).unloaded
        assert "signal_type" not in unloaded, value
        assert {"user", "disappeared_by_user", "post", "tags"} <= unloaded, value


async def test_report_types_lists_grouped(client, db, headers):
    admin = await make_admin(db)
    response = await client.get(V1.path(ObservationRoutes.REPORT_TYPES), headers=headers(admin))
    assert response.status_code == 200, response.text
    choices = {choice["value"]: choice for choice in response.json()}
    assert choices["rc_freq_grouped"]["label"] == "RC частоти з групами"
    assert choices["video_freq_grouped"]["label"] == "Відео частоти з групами"
    for grouped, preset in (("rc_freq_grouped", "rc_freq_part"), ("video_freq_grouped", "video_freq_part")):
        assert choices[grouped]["description"] == choices[preset]["description"] + ", група випромінювача"
