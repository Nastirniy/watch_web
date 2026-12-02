"""The one sanctioned broad catch.

CLAUDE.md, Errors: "Never turn `except Exception` into an error code, a `None` / `False` result or a log line: catch
only the failure the code is about (...) and let everything else reach the global 500 `internal_error`. Cleanup that
must run on any failure catches, cleans up and re-raises. Allowed broad catches: worker loops, the health report,
best-effort probes that document it."

`contained()` is that allowed catch, named and in one place, for those kinds only: the modules that may use it are
`CONTAINMENT_USERS` in tests/infra/test_lint.py. It is never a way around the rule: everywhere else a site catches
the failure it is about.

    with contained("upload sessions sweep failed", level="WARNING"):
        await sweep()                 # a failure: one line with the reason, the loop goes on

    with contained("database check", log=False) as guard:
        return await check()
    report(guard.error)               # the site logs and answers on the failure itself

An Exception is contained and kept in `.error`; a cancellation, KeyboardInterrupt or SystemExit passes. With
`log=True` one line `<label>: <ExceptionType>: <exception>` is logged at `level`, in the name of the caller (its
module, function and line), never of this module; the traceback is attached only at ERROR and above. Below ERROR
(a WARNING or DEBUG loop failing every round, a database outage say) it stays one line per failure. No FastAPI, no
database (utils/).
"""
from types import TracebackType
from typing import Literal, Optional, get_args

from loguru import logger

Level = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# Frames between the logging call and the caller's `with` / `async with`: _contain, then __exit__ / __aexit__
_CALLER_DEPTH = 2
# A traceback goes with the line from this level up (the sites that logged one before); below it, one line
_TRACEBACK_FROM = logger.level("ERROR").no


class Containment:
    """The context manager `contained()` returns: `with` and `async with` alike (a class, not a generator: the
    `except Exception` a @contextmanager would need is the broad catch this module exists to keep in one place)"""

    def __init__(self, label: str, level: Level, log: bool):
        if level not in get_args(Level):      # here, at construction: a mistake in __exit__ would replace the error
            raise ValueError(f"unknown log level {level!r}")
        self.label = label
        self.level = level
        self.log = log
        self.error: Optional[Exception] = None

    def __enter__(self) -> "Containment":
        return self

    def __exit__(self, exc_type: Optional[type], exc: Optional[BaseException],
                 tb: Optional[TracebackType]) -> bool:
        return self._contain(exc)

    async def __aenter__(self) -> "Containment":
        return self

    async def __aexit__(self, exc_type: Optional[type], exc: Optional[BaseException],
                        tb: Optional[TracebackType]) -> bool:
        return self._contain(exc)

    def _contain(self, exc: Optional[BaseException]) -> bool:
        if not isinstance(exc, Exception):
            return False                  # nothing raised, or a stop (CancelledError, KeyboardInterrupt, SystemExit)
        self.error = exc
        if self.log:
            # The reason stays on the line (grep, line-based alerts); the traceback only from ERROR up
            with_traceback = logger.level(self.level).no >= _TRACEBACK_FROM
            logger.opt(depth=_CALLER_DEPTH, exception=exc if with_traceback else None).log(
                self.level, f"{self.label}: {type(exc).__name__}: {exc}")
        return True


def contained(label: str, *, level: Level = "ERROR", log: bool = True) -> Containment:
    """Contain an Exception raised in the block (the allowed broad catch of a worker loop, the health report or a
    documented best-effort probe). log=True: `<label>: <ExceptionType>: <exception>` is logged once at `level`, the
    traceback attached from ERROR up; log=False: only captured in `.error`, for a site that logs and answers on the
    failure itself."""
    return Containment(label, level, log)
