from typing import get_args

from app.backend.api.shared.dependencies import SessionDep
from app.backend.database import get_session


def test_session_dep_is_get_session():
    _, marker = get_args(SessionDep)
    assert marker.dependency is get_session  # dependency_overrides[get_session] keeps working
