"""Excel report: the duration column is expressed in minutes, not in the stored seconds; every filter of the
observation list, frequency_kind and band_rows."""
import io
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import openpyxl
from sqlmodel import select

from app.backend.api.v1 import V1
from app.backend.enums.general import BandRows, FrequencyKind, ObservationReportType
from app.backend.enums.routes import ObservationRoutes
from app.backend.filters.observation_report_filter import ObservationReportCriteria
from app.backend.models.observation import Observation, ObservationFrequency
from app.backend.services.observation_report_service import (
    ObservationReportService,
    _HEADERS_ALL_FIELDS,
    _build_filter_rows,
    _fmt_minutes,
)
from tests.helpers import make_admin, make_dictionary, make_observation, make_post, make_user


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
RC_FIRST_HEADER = "Дата створення"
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
        ObservationFrequency.observation_id == observation.id, ObservationFrequency.frequency_min == Decimal("100")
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
    # The filter text is printed in the file, where openpyxl cannot write a control character
    bell = await client.post(REPORT, json={"report_type": "all_fields", "comment_contains": "abc"},
                             headers=headers(admin))
    item = _error_item(bell)
    assert (item["code"], item["pointer"]) == ("text_control_character", "#/comment_contains")


async def test_disappeared_filters_narrow(client, db, headers):
    admin, (gone, other, stays) = await _observations(
        db, [("rc", "100", "110")], [("rc", "200", "210")], [("rc", "300", "310")])
    marker = await make_user(db)
    await _set(db, gone, disappeared_at=datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc), disappeared_by=marker.id)
    await _set(db, other, disappeared_at=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc), disappeared_by=admin.id)

    async def mins(**filters):
        return _mins(await client.post(REPORT, json={"report_type": "all_fields", **filters}, headers=headers(admin)))

    assert await mins(is_disappeared=True) == [100.0, 200.0]
    assert await mins(is_disappeared=False) == [300.0]
    assert await mins(disappeared_by=marker.id) == [100.0]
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
        is_disappeared=True, disappeared_by=12, comment_contains="alpha", last_n_days=7,
        updated_at_from=datetime(2026, 11, 1, 10, 0, tzinfo=timezone.utc),
        updated_at_to=datetime(2026, 11, 2, 10, 0, tzinfo=timezone.utc),
        disappeared_at_from=datetime(2026, 11, 3, 10, 0, tzinfo=timezone.utc),
        disappeared_at_to=datetime(2026, 11, 4, 10, 0, tzinfo=timezone.utc),
    )))
    assert rows["Тип частоти:"] == "Відео"
    assert rows["Смуги:"] == "усі смуги спостереження"
    assert rows["Зникнення:"] == "зникли"
    assert rows["Зникнення зафіксував:"] == "#12"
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
