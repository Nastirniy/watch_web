"""Every query model of v1 converts into the criteria of the service that filters with it.

A filter service declares what it filters by (a frozen dataclass of criteria); the query model of a version is
that version's contract. A field the version accepts but the service does not know would be dropped silently,
so the conversion refuses it (TypeError) and this test names it before any request does.
"""
import dataclasses
import enum
import typing
from typing import get_args

import pytest

from app.backend.api.v1.models.query.audit import AuditFilterParams, AuditSortField
from app.backend.api.v1.models.query.brigades import BrigadeFilterParams
from app.backend.api.v1.models.query.categories import CategoryFilterParams, CategorySortField
from app.backend.api.v1.models.query.certificates import CertificateFilterParams, CertificateSortField
from app.backend.api.v1.models.query.corps import UnitFilterParams, UnitSortField
from app.backend.api.v1.models.query.guides import GuideFilterParams, GuideSortField
from app.backend.api.v1.models.query.media import MediaFilterParams, MediaSortField
from app.backend.api.v1.models.query.media_formats import MediaFormatFilterParams, MediaFormatSortField
from app.backend.api.v1.models.query.observations import ObservationFilterParams, ObservationSortField
from app.backend.api.v1.models.query.places import PlaceChildrenParams, PlaceFilterParams, PlaceSortField
from app.backend.api.v1.models.query.posts import PostFilterParams, PostSortField
from app.backend.api.v1.models.query.roles import RoleFilterParams, RoleSortField
from app.backend.api.v1.models.query.scope_groups import ScopeGroupFilterParams, ScopeGroupSortField
from app.backend.api.v1.models.query.signal_types import SignalTypeFilterParams, SignalTypeSortField
from app.backend.api.v1.models.query.tags import TagFilterParams, TagSortField
from app.backend.api.v1.models.query.users import UserFilterParams, UserSortField
from app.backend.api.v1.models.request.observations import ObservationReportParams
from app.backend.enums.general import ObservationReportType, Permissions, RoleKind
from app.backend.filters.category_filter import CategoryFilterService
from app.backend.filters.certificate_filter import CertificateFilterService
from app.backend.filters.media_filter import MediaFilterService
from app.backend.filters.media_format_filter import MediaFormatFilterService
from app.backend.filters.observations.observations import ObservationFilterService
from app.backend.filters.observations.report import ObservationReportCriteria
from app.backend.filters.place_filter import PlaceFilterService
from app.backend.filters.post_filter import PostFilterService
from app.backend.filters.role_filter import RoleFilterService
from app.backend.filters.scope_group_filter import ScopeGroupFilterService
from app.backend.filters.signal_type_filter import SignalTypeFilterService
from app.backend.filters.simple_engine import as_criteria
from app.backend.filters.tag_filter import TagFilterService
from app.backend.filters.unit_filter import UnitFilterService
from app.backend.filters.user_filter import UserCriteria, UserFilterService
from app.backend.services.audit.query import AuditFilterService
from app.backend.services.guides import GuideFilterService

V1_LISTS = [
    (AuditFilterParams, AuditSortField, AuditFilterService),
    (CategoryFilterParams, CategorySortField, CategoryFilterService),
    (CertificateFilterParams, CertificateSortField, CertificateFilterService),
    (BrigadeFilterParams, UnitSortField, UnitFilterService),
    (GuideFilterParams, GuideSortField, GuideFilterService),
    (UnitFilterParams, UnitSortField, UnitFilterService),
    (MediaFilterParams, MediaSortField, MediaFilterService),
    (MediaFormatFilterParams, MediaFormatSortField, MediaFormatFilterService),
    (ObservationFilterParams, ObservationSortField, ObservationFilterService),
    (PlaceChildrenParams, PlaceSortField, PlaceFilterService),
    (PlaceFilterParams, PlaceSortField, PlaceFilterService),
    (PostFilterParams, PostSortField, PostFilterService),
    (RoleFilterParams, RoleSortField, RoleFilterService),
    (ScopeGroupFilterParams, ScopeGroupSortField, ScopeGroupFilterService),
    (SignalTypeFilterParams, SignalTypeSortField, SignalTypeFilterService),
    (TagFilterParams, TagSortField, TagFilterService),
    (UserFilterParams, UserSortField, UserFilterService),
]
IDS = [query.__name__ for query, _, _ in V1_LISTS]


def _criteria_fields(criteria_class) -> set:
    return {field.name for field in dataclasses.fields(criteria_class)}


@pytest.mark.parametrize("query, sort_field, service", V1_LISTS, ids=IDS)
def test_query_model_converts_into_the_service_criteria(query, sort_field, service):
    assert set(query.model_fields) <= _criteria_fields(service.CRITERIA)
    criteria = service.criteria(query(page=2, page_size=10))
    assert isinstance(criteria, service.CRITERIA) and criteria.offset == 10


@pytest.mark.parametrize("query, sort_field, service", V1_LISTS, ids=IDS)
def test_every_sort_field_of_v1_is_sortable_by_the_service(query, sort_field, service):
    assert set(get_args(sort_field)) <= set(service.SORTABLE_FIELDS)


def test_report_body_converts_into_the_report_criteria():
    assert set(ObservationReportParams.model_fields) <= _criteria_fields(ObservationReportCriteria)
    criteria = as_criteria(ObservationReportCriteria, ObservationReportParams(report_type="all_fields", tag_ids=[7]))
    assert criteria.report_type is ObservationReportType.ALL_FIELDS and criteria.tag_ids == [7]


def test_report_body_matches_list_filters():
    """The report filters by everything the observation list filters by (and the list by everything the report
    does): a filter added to one is added to the other"""
    report = set(ObservationReportParams.model_fields) - {"report_type", "observation_ids", "band_rows"}
    listed = set(ObservationFilterParams.model_fields) - {"page", "page_size", "sort_by", "sort_order", "id"}
    assert report == listed, {"report only": sorted(report - listed), "list only": sorted(listed - report)}


def test_a_field_the_service_does_not_know_is_refused():
    class WithUnknownField(TagFilterParams):
        colour: str = "red"

    with pytest.raises(TypeError):
        TagFilterService.criteria(WithUnknownField())


def test_neither_criteria_nor_a_query_model_is_refused():
    """A value of another kind (here the criteria of another service) is a TypeError, never read field by field"""
    with pytest.raises(TypeError):
        TagFilterService.criteria(UserCriteria())


def _enums_in(annotation) -> set:
    """The Enum classes an annotation names (inside Optional, List, Annotated)"""
    if isinstance(annotation, type):
        return {annotation} if issubclass(annotation, enum.Enum) else set()
    return set().union(*(_enums_in(arg) for arg in typing.get_args(annotation))) if typing.get_args(annotation) else set()


@pytest.mark.parametrize("query, sort_field, service", V1_LISTS, ids=IDS)
def test_an_enum_field_is_that_enum_in_the_criteria(query, sort_field, service):
    """as_criteria passes the query model's values on as they are: an enum field of the query model holds its members
    in the criteria too, so the criteria's annotation names that enum (a str there would be a false type)"""
    hints = typing.get_type_hints(service.CRITERIA)
    wrong = {name: sorted(e.__name__ for e in _enums_in(field.annotation) - _enums_in(hints[name]))
             for name, field in query.model_fields.items() if name in hints}
    assert {name: enums for name, enums in wrong.items() if enums} == {}


def test_role_permissions_and_kind_arrive_as_their_enums():
    criteria = RoleFilterService.criteria(RoleFilterParams(permissions=["post.view"], kind="tree"))
    assert criteria.permissions == [Permissions.POST_VIEW] and criteria.kind is RoleKind.TREE
