"""Move the tree base role of every user `authz_report --base-roles` lists to their home node (owner 2026-12-18).

    python -m app.backend.cli.base_roles            # dry run: one line per user, nothing written
    python -m app.backend.cli.base_roles --apply [--include-root]

A home move takes the base role of the user's type along since 2026-12-10; a user moved before that rule kept it at an
earlier home (or holds it nowhere). Per listed user, in its own transaction under the locks of a home move: the role
is given at the home node and, when the user held it at exactly one other node (the earlier home), removed there;
held at two or more other nodes it is given at home and the others stay (the line says so); held nowhere it is
given. A user whose home, type or role changed since the report is skipped with the reason. Archived and deactivated
users are fixed too; a user without a home is skipped (the role would act on every post) unless --include-root; a
user whose home node is archived is skipped. Audit rows role_assignment.create / role_assignment.delete (via base_roles, no acting user) and
one user.changed event per fixed user, as the home move writes them. Each user is committed before the next one: an
error ends the run with the traceback, the users done stay, and the next run continues. A second --apply finds
nothing. Exit 0 on success. Safe while the API runs; run it in the api container (DEPLOYMENT.md).
"""
import argparse
import asyncio
import contextlib
import io
import sys
from typing import List, Optional

from app.backend.auth.roles.base_role_repair import RepairOutcome, RepairStatus, repair_base_roles


def outcome_line(outcome: RepairOutcome) -> str:
    """One line per user: id, username, type, home, role, where it is held, and the action or the reason"""
    away = outcome.away
    held = ", ".join(away.held_at) if away.held_at else "nowhere"
    if outcome.listed_held_at is not None:
        listed = ", ".join(outcome.listed_held_at) if outcome.listed_held_at else "nowhere"
        held += f" (the report said: {listed})"
    head = (f"user {away.user_id} {away.username}: type {away.user_type}, home {away.home}, role {away.role}, "
            f"held at {held}")
    if outcome.status is RepairStatus.PLANNED:
        return f"{head}: would {outcome.text}"
    if outcome.status is RepairStatus.FIXED:
        return f"{head}: fixed ({outcome.text})"
    return f"{head}: skipped ({outcome.text})"


def summary_line(outcomes: List[RepairOutcome], apply: bool) -> str:
    counts = {status: sum(1 for item in outcomes if item.status is status) for status in RepairStatus}
    notes = sum(1 for item in outcomes if item.note)
    if not apply:
        return f"dry run: {counts[RepairStatus.PLANNED]} user(s) to fix, {notes} note(s); nothing written (--apply writes)"
    return f"fixed: {counts[RepairStatus.FIXED]}, skipped: {counts[RepairStatus.SKIPPED]}, notes: {notes}"


async def run(apply: bool, include_root: bool) -> int:
    with contextlib.redirect_stdout(sys.stderr):   # loading the settings prints a line: stdout is the report
        from app.backend.database import close_db, get_session_maker

    session_maker = await get_session_maker()
    outcomes: List[RepairOutcome] = []
    try:
        async for outcome in repair_base_roles(session_maker, apply, include_root):
            outcomes.append(outcome)
            print(outcome_line(outcome), flush=True)
            if outcome.note:
                print(f"  note: {outcome.note}", flush=True)
    finally:
        await close_db()
    print(summary_line(outcomes, apply))
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Move the base role of the users listed by authz_report --base-roles "
                                                 "to their home node (a dry run without --apply)")
    parser.add_argument("--apply", action="store_true", help="write the changes (default: a dry run)")
    parser.add_argument("--include-root", action="store_true",
                        help="also give the base role at the root (every post) to users without a home")
    args = parser.parse_args(argv)
    if not sys.stdout.isatty() and isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8")
    return asyncio.run(run(args.apply, args.include_root))


if __name__ == "__main__":
    sys.exit(main())
