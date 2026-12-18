"""
Filters package - Simple typed filtering for API endpoints
"""

# Simple filter engine
from app.backend.filters.category_filter import CategoryFilterService
from app.backend.filters.media_filter import MediaFilterService

# Filter services
from app.backend.filters.observations.observations import ObservationFilterService
from app.backend.filters.post_filter import PostFilterService
from app.backend.filters.role_filter import RoleFilterService
from app.backend.filters.signal_type_filter import SignalTypeFilterService
from app.backend.filters.simple_engine import SimpleFilterEngine
from app.backend.filters.tag_filter import TagFilterService
from app.backend.filters.user_filter import UserFilterService

__all__ = [
    # Engine
    "SimpleFilterEngine",
    # Services
    "ObservationFilterService",
    "UserFilterService",
    "PostFilterService",
    "RoleFilterService",
    "CategoryFilterService",
    "SignalTypeFilterService",
    "TagFilterService",
    "MediaFilterService",
]
