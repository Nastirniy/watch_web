"""utils/containment.py: the one sanctioned broad catch (CLAUDE.md, Errors: worker loops, the health report and
best-effort probes that document it). It contains an Exception only, keeps it in `.error`, and logs the label once
with the traceback in the name of the caller, never of containment.py."""
import asyncio

import pytest
from loguru import logger

from app.backend.utils.containment import Containment, contained


@pytest.fixture
def records():
    captured = []
    sink = logger.add(lambda message: captured.append(message.record), level="DEBUG", format="{message}")
    yield captured
    logger.remove(sink)


def _fail_in_with(label: str, **options) -> Containment:
    with contained(label, **options) as guard:
        raise ValueError("bad value")
    return guard


async def _fail_in_async_with(label: str, **options) -> Containment:
    async with contained(label, **options) as guard:
        await asyncio.sleep(0)
        raise ValueError("bad value")
    return guard


def test_a_value_error_is_contained_and_kept():
    guard = _fail_in_with("probe failed", log=False)
    assert isinstance(guard.error, ValueError) and str(guard.error) == "bad value"


def test_nothing_raised_leaves_no_error(records):
    with contained("probe failed") as guard:
        pass
    assert guard.error is None and records == []


def test_the_label_is_logged_once_at_the_level_with_the_traceback_in_the_name_of_the_caller(records):
    _fail_in_with("sweep failed", level="WARNING")
    assert len(records) == 1
    record = records[0]
    assert record["message"] == "sweep failed" and record["level"].name == "WARNING"
    assert isinstance(record["exception"].value, ValueError) and record["exception"].traceback is not None
    assert (record["name"], record["function"]) == (__name__, "_fail_in_with"), "the caller, not containment.py"


async def test_async_with_logs_in_the_name_of_the_caller_too(records):
    guard = await _fail_in_async_with("hub loop failed")
    assert isinstance(guard.error, ValueError)
    assert [(r["message"], r["level"].name, r["name"], r["function"]) for r in records] == [
        ("hub loop failed", "ERROR", __name__, "_fail_in_async_with")]


def test_the_default_level_is_error(records):
    _fail_in_with("job failed")
    assert [record["level"].name for record in records] == ["ERROR"]


def test_log_false_only_captures(records):
    guard = _fail_in_with("health failed", log=False)
    assert isinstance(guard.error, ValueError) and records == []


@pytest.mark.parametrize("stop", [asyncio.CancelledError, KeyboardInterrupt, SystemExit])
def test_a_stop_passes_through(stop, records):
    with pytest.raises(stop):
        with contained("loop failed") as guard:
            raise stop()
    assert guard.error is None and records == []


async def test_a_cancellation_passes_through_async_with(records):
    with pytest.raises(asyncio.CancelledError):
        async with contained("loop failed") as guard:
            raise asyncio.CancelledError()
    assert guard.error is None and records == []
