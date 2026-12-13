"""The places of a corps or brigade: the oblasts its visible active posts are in"""
from typing import FrozenSet, List, Literal, Protocol, Sequence, Union

from pydantic import Field
from sqlmodel.ext.asyncio.session import AsyncSession

from app.backend.auth.context import AuthContext
from app.backend.services.places.unit_places import unit_places
from app.backend.utils.validators import PlainTextModel


class UnitPlaceResponse(PlainTextModel):
    id: int
    name: str
    post_count: int = Field(description="Active posts of the unit in this oblast where the caller has post.view")


class _HasPlaces(Protocol):
    id: int
    places: List[UnitPlaceResponse]


async def with_unit_places(session: AsyncSession, auth: AuthContext, responses: Sequence[_HasPlaces],
                           viewable: Union[FrozenSet[int], None, Literal["read"]] = "read") -> None:
    """Fill `places` of unit responses (one read for the whole page); the posts counted are those post_count counts"""
    found = await unit_places(session, auth, [response.id for response in responses], viewable)
    for response in responses:
        response.places = [UnitPlaceResponse(id=item.id, name=item.name, post_count=item.post_count)
                           for item in found.get(response.id, [])]
