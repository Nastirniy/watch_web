"""media_ids of an observation answer follows media.view: absent from the body (not an empty list, which would read
as "no files") where media.view is not in effect at the observation's post; decided per row in a list."""
import pytest

from app.backend.api.v1 import V1
from app.backend.auth.scope import Node
from app.backend.enums.general import Permissions
from app.backend.enums.routes import ObservationRoutes, SearchRoutes
from tests.helpers import (
    give,
    make_dictionary,
    make_group,
    make_media,
    make_observation,
    make_post,
    make_user,
    observation_payload,
)

LIST = V1.path(ObservationRoutes.LIST_ALL)
CREATE = V1.path(ObservationRoutes.CREATE)
SEARCH = V1.path(SearchRoutes.OBSERVATIONS)
WRITER = [Permissions.OBSERVATION_VIEW, Permissions.OBSERVATION_CREATE, Permissions.OBSERVATION_UPDATE,
          Permissions.OBSERVATION_ARCHIVE]


def _row(rows: list, observation_id: int) -> dict:
    return next(row for row in rows if row["id"] == observation_id)


@pytest.mark.asyncio
async def test_media_ids_absent_from_every_answer_without_media_view(client, db, headers):
    post = await make_post(db)
    ids = await make_dictionary(db)
    user = await make_user(db, perms=WRITER, post_id=post.id)
    observation = await make_observation(db, user, post, ids["signal_type_id"])
    await make_media(db, observation, user)
    by_id = {"observation_id": observation.id}

    answers = {
        "list": _row((await client.get(LIST, headers=headers(user))).json(), observation.id),
        "search": _row((await client.get(SEARCH, headers=headers(user))).json()["items"], observation.id),
        "update": (await client.put(V1.path(ObservationRoutes.OBSERVATION_BY_ID, **by_id), json={"comment": "x"},
                                    headers=headers(user))).json(),
        "archive": (await client.post(V1.path(ObservationRoutes.OBSERVATION_ARCHIVE, **by_id),
                                      headers=headers(user))).json(),
        "restore": (await client.post(V1.path(ObservationRoutes.OBSERVATION_RESTORE, **by_id),
                                      headers=headers(user))).json(),
        "create": (await client.post(CREATE, json=observation_payload(post.id, ids["signal_type_id"]),
                                     headers=headers(user))).json(),
    }
    for route, body in answers.items():
        assert "id" in body and "tag_ids" in body, f"{route}: {body}"
        assert "media_ids" not in body, f"{route} names media without media.view"
    # Other optional members stay present as null: only media_ids is left out
    assert answers["create"]["comment"] is None and answers["create"]["disappeared_at"] is None


@pytest.mark.asyncio
async def test_media_ids_present_with_media_view(client, db, headers):
    post = await make_post(db)
    ids = await make_dictionary(db)
    user = await make_user(db, perms=[*WRITER, Permissions.MEDIA_VIEW], post_id=post.id)
    observation = await make_observation(db, user, post, ids["signal_type_id"])
    media = await make_media(db, observation, user)
    await make_media(db, observation, user, is_deleted=True)

    rows = (await client.get(LIST, headers=headers(user))).json()
    assert _row(rows, observation.id)["media_ids"] == [media.id], "archived media stays out"
    found = (await client.get(SEARCH, headers=headers(user))).json()["items"]
    assert _row(found, observation.id)["media_ids"] == [media.id]
    created = await client.post(CREATE, json=observation_payload(post.id, ids["signal_type_id"]), headers=headers(user))
    assert created.status_code == 200, created.text
    assert created.json()["media_ids"] == []


@pytest.mark.asyncio
async def test_media_ids_decided_per_post_in_a_list(client, db, headers):
    group = await make_group(db)
    first, second = await make_post(db, group_id=group.id), await make_post(db, group_id=group.id)
    ids = await make_dictionary(db)
    user = await make_user(db)
    await give(db, user, [Permissions.OBSERVATION_VIEW], Node.group(group.id))
    await give(db, user, [Permissions.MEDIA_VIEW], Node.post(first.id))
    seen = await make_observation(db, user, first, ids["signal_type_id"])
    hidden = await make_observation(db, user, second, ids["signal_type_id"])
    media = await make_media(db, seen, user)
    await make_media(db, hidden, user)

    for rows in ((await client.get(LIST, headers=headers(user))).json(),
                 (await client.get(SEARCH, headers=headers(user))).json()["items"]):
        assert _row(rows, seen.id)["media_ids"] == [media.id]
        assert "media_ids" not in _row(rows, hidden.id)
