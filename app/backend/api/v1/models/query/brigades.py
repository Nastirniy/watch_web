"""
BrigadeFilterParams - Strongly typed filter parameters for brigades (GET /brigades)
"""

from typing import List, Optional

from pydantic import Field

from app.backend.api.v1.models.query.corps import UnitFilterParams


class BrigadeFilterParams(UnitFilterParams):
    """Filter parameters for brigade search"""

    corps_ids: Optional[List[int]] = Field(
        default=None, description="Brigades of any of these corps: ?corps_ids=1&corps_ids=2; an id of another kind "
                                  "gives nothing. A corps is within your rights when it lies inside a subtree where "
                                  "you hold scope_group.view, or on one path with a node where you hold it. Ids "
                                  "outside your rights (unknown ones alike) are dropped; none inside answers 403 "
                                  "filter_outside_scope")
