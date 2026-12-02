"""utils/containment.py: the one sanctioned broad catch (CLAUDE.md, Errors: worker loops, the health report and
best-effort probes that document it). It contains an Exception only, keeps it in `.error`, and logs one line
`<label>: <Type>: <exception>` in the name of the caller, never of containment.py; the traceback only from ERROR up."""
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


def _lines(records) -> list:
    """(message, level, module, function, has a traceback) of every record"""
    return [(r["message"], r["level"].name, r["name"], r["function"], r["exception"] is not None) for r in records]


def test_below_error_one_line_with_the_reason_and_no_traceback(records):
    """A WARNING or DEBUG loop that fails every round (a database outage) writes one line per round, as before"""
    _fail_in_with("sweep failed", level="WARNING")
    _fail_in_with("down row not written", level="DEBUG")
    assert _lines(records) == [
        ("sweep failed: ValueError: bad value", "WARNING", __name__, "_fail_in_with", False),
        ("down row not written: ValueError: bad value", "DEBUG", __name__, "_fail_in_with", False),
    ], "in the name of the caller, not containment.py"


def test_from_error_up_the_reason_on_the_line_and_the_traceback(records):
    _fail_in_with("job failed")
    _fail_in_with("worker down", level="CRITICAL")
    assert _lines(records) == [
        ("job failed: ValueError: bad value", "ERROR", __name__, "_fail_in_with", True),
        ("worker down: ValueError: bad value", "CRITICAL", __name__, "_fail_in_with", True),
    ]
    assert all(isinstance(r["exception"].value, ValueError) and r["exception"].traceback is not None
               for r in records)


async def test_async_with_logs_in_the_name_of_the_caller_too(records):
    guard = await _fail_in_async_with("hub loop failed")
    await _fail_in_async_with("sweep failed", level="WARNING")
    assert isinstance(guard.error, ValueError)
    assert _lines(records) == [
        ("hub loop failed: ValueError: bad value", "ERROR", __name__, "_fail_in_async_with", True),
        ("sweep failed: ValueError: bad value", "WARNING", __name__, "_fail_in_async_with", False),
    ]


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


def test_unknown_level_is_refused_at_construction():
    with pytest.raises(ValueError, match="unknown log level"):
        contained("label", level="WARN")     # not a loguru level name: refused here, never inside __exit__
