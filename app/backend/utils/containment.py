"""The one sanctioned broad catch.

CLAUDE.md, Errors: "Never turn `except Exception` into an error code, a `None` / `False` result or a log line: catch
only the failure the code is about (...) and let everything else reach the global 500 `internal_error`. Cleanup that
must run on any failure catches, cleans up and re-raises. Allowed broad catches: worker loops, the health report,
best-effort probes that document it."

`contained()` is that allowed catch, named and in one place, for those kinds only: the modules that may use it are
`CONTAINMENT_USERS` in tests/infra/test_lint.py. It is never a way around the rule: everywhere else a site catches
the failure it is about.

    with contained("upload sessions sweep failed", level="WARNING"):
        await sweep()                 # a failure: one line with its traceback, the loop goes on

    with contained("database check", log=False) as guard:
        return await check()
    report(guard.error)               # the site logs and answers on the failure itself

An Exception is contained and kept in `.error`; a cancellation, KeyboardInterrupt or SystemExit passes. With
`log=True` the label is logged once at `level` with the traceback, in the name of the caller (its module, function
and line), never of this module. No FastAPI, no database (utils/).
"""
from types import TracebackType
from typing import Optional

from loguru import logger

# Frames between the logging call and the caller's `with` / `async with`: _contain, then __exit__ / __aexit__
_CALLER_DEPTH = 2


class Containment:
    """The context manager `contained()` returns: `with` and `async with` alike (a class, not a generator: the
    `except Exception` a @contextmanager would need is the broad catch this module exists to keep in one place)"""

    def __init__(self, label: str, level: str, log: bool):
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
            logger.opt(depth=_CALLER_DEPTH, exception=exc).log(self.level, self.label)
        return True


def contained(label: str, *, level: str = "ERROR", log: bool = True) -> Containment:
    """Contain an Exception raised in the block (the allowed broad catch of a worker loop, the health report or a
    documented best-effort probe). log=True: `label` is logged once at `level` with the traceback; log=False: only
    captured in `.error`, for a site that logs and answers on the failure itself."""
    return Containment(label, level, log)
