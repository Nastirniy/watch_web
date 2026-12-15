"""The OpenAPI document of v1 (/api/v1/openapi.json, /api/v1/docs) documents every response the API really gives.

- every error response is application/problem+json and names its problem types (oneOf + discriminator on code);
- the problem types of a route are those its decorator declares (responses=problems(...)), merged by FastAPI with
  the app (internal_error) and the version router (401 set, validation_error); tests/conftest.py checks that every
  problem the suite makes the app answer is declared;
- a real error body validates against the schema of its problem type (the documentation is 1:1);
- no success response is documented as JSON without a schema.
"""
import json
from typing import List, Optional

import pytest
from pydantic import BaseModel, ConfigDict, Field

from app.backend.api.v1 import V1
from app.backend.api.v1.models.response.search import SearchResponse
from app.backend.auth.require import Require
from app.backend.enums.errors import PROBLEM_ENUMS, AccessErrorCode, AuthErrorCode, ErrorCode, FieldErrorCode
from app.backend.enums.routes import APIVersionRoutes, PostRoutes, TagRoutes
from app.backend.errors.openapi import FRAMEWORK_PROBLEMS, problem_models, schema_name
from app.backend.errors.problems import PROBLEM_JSON
from app.backend.utils.validators import AbsentMembersModel, AbsentModel, PlainTextModel
from tests.helpers import make_admin, make_user

# Answered by the framework outside any operation
GLOBAL_PROBLEMS = set(FRAMEWORK_PROBLEMS)
API_PREFIXES = tuple(version.value + "/" for version in APIVersionRoutes)


@pytest.fixture(scope="module")
def schema():
    from app.main import fastapi_app
    return V1.openapi(fastapi_app)


def _operations(schema):
    for path, item in schema["paths"].items():
        for method, operation in item.items():
            yield f"{method.upper()} {path}", operation


def _codes(response) -> set:
    media = response["content"][PROBLEM_JSON]["schema"]
    refs = media.get("oneOf", [media])
    return {ref["$ref"].rsplit("/", 1)[1] for ref in refs}


def _names(*codes) -> set:
    return {schema_name(code) for code in codes}


def test_fastapi_validation_schemas_are_replaced(schema):
    components = schema["components"]["schemas"]
    assert "HTTPValidationError" not in components and "ValidationError" not in components
    assert "FieldError" in components
    validation = components[schema_name(ErrorCode.VALIDATION_ERROR)]
    assert validation["properties"]["errors"]["items"]["$ref"].endswith("/FieldError")


def test_error_responses_are_problems(schema):
    for name, operation in _operations(schema):
        for status, response in operation["responses"].items():
            if int(status) < 400:
                continue
            assert list(response["content"]) == [PROBLEM_JSON], f"{name} {status}"
            for code in _codes(response):
                component = schema["components"]["schemas"][code]
                assert component["properties"]["status"]["const"] == int(status), f"{name}: {code} under {status}"
        assert "500" in operation["responses"], f"{name} does not document internal_error"


def test_no_success_response_is_json_without_a_schema(schema):
    for name, operation in _operations(schema):
        for status, response in operation["responses"].items():
            if int(status) >= 400:
                continue
            for media_type, media in response.get("content", {}).items():
                assert media.get("schema"), f"{name} {status} {media_type}: no schema"


def test_authentication_and_permissions_follow_require(schema):
    from fastapi.routing import APIRoute

    from app.main import fastapi_app
    for route in fastapi_app.routes:
        if not isinstance(route, APIRoute) or not route.path.startswith(API_PREFIXES) or not route.include_in_schema:
            continue
        spec = next((d.call for d in route.dependant.dependencies if isinstance(d.call, Require)), None)
        if spec is None:
            continue
        for method in route.methods:
            responses = schema["paths"][route.path_format][method.lower()]["responses"]
            assert _names(AuthErrorCode.CREDENTIALS_REQUIRED, AuthErrorCode.INVALID_TOKEN) <= _codes(responses["401"]), route.path
            forbidden = _codes(responses["403"]) if "403" in responses else set()
            if spec.all or spec.any or spec.at_root:
                assert schema_name(AccessErrorCode.PERMISSION_DENIED) in forbidden, route.path


def test_route_problems_come_from_its_declaration(schema):
    update_post = schema["paths"][V1.path(PostRoutes.POST_BY_ID)]["put"]["responses"]
    assert _codes(update_post["404"]) == _names(ErrorCode.POST_NOT_FOUND, ErrorCode.SCOPE_GROUP_NOT_FOUND,
                                                    ErrorCode.PLACE_NOT_FOUND)
    assert _codes(update_post["400"]) == _names(ErrorCode.POST_CODE_TAKEN, ErrorCode.BODY_PARSE_ERROR)
    assert _codes(update_post["422"]) == _names(ErrorCode.VALIDATION_ERROR, ErrorCode.MOVE_NOT_ALONE)
    assert "415" not in update_post


def test_body_parse_error_is_declared_on_every_operation_with_a_body_and_on_no_other(schema):
    own = {}
    for name, operation in _operations(schema):
        declared = _codes(operation["responses"]["400"]) if "400" in operation["responses"] else set()
        has_body = "requestBody" in operation
        assert (schema_name(ErrorCode.BODY_PARSE_ERROR) in declared) == has_body, name
        if has_body:
            own[name] = declared
    assert own, "no operation with a body"
    # an operation with its own 400 problems keeps them, as a discriminated union
    update_post = schema["paths"][V1.path(PostRoutes.POST_BY_ID)]["put"]["responses"]["400"]
    assert _codes(update_post) == _names(ErrorCode.POST_CODE_TAKEN, ErrorCode.BODY_PARSE_ERROR)
    assert update_post["content"][PROBLEM_JSON]["schema"]["discriminator"]["mapping"].keys() == {
        "post_code_taken", "body_parse_error"}
    assert "`post_code_taken`" in update_post["description"] and "`body_parse_error`" in update_post["description"]
    create_tag = schema["paths"][V1.path(TagRoutes.CREATE)]["post"]["responses"]["400"]
    assert _codes(create_tag) == _names(ErrorCode.TAG_NAME_TAKEN, ErrorCode.TAG_NAME_ARCHIVED, ErrorCode.BODY_PARSE_ERROR)


def test_every_problem_type_is_documented_somewhere(schema):
    documented = set()
    for _, operation in _operations(schema):
        for status, response in operation["responses"].items():
            if int(status) >= 400:
                documented |= _codes(response)
    for cls in PROBLEM_ENUMS:
        for code in cls:
            if code not in GLOBAL_PROBLEMS:
                assert schema_name(code) in documented, f"{code.value} is answered by no route: remove it or raise it"


def test_catalog_components(schema):
    """Every problem type and every field error code is in the document: the web client types its
    translations from them (WEB_TOOLING.md); nothing is injected besides the framework problems"""
    components = schema["components"]["schemas"]
    every = [code for cls in PROBLEM_ENUMS for code in cls]
    assert {schema_name(code) for code in every} <= set(components)
    assert components["FieldErrorCode"]["enum"] == [code.value for code in FieldErrorCode]
    assert "Problem" not in components and "ProblemCode" not in components
    post_not_found = components[schema_name(ErrorCode.POST_NOT_FOUND)]
    assert post_not_found["properties"]["code"]["const"] == "post_not_found"
    assert set(post_not_found["required"]) == {"type", "title", "status", "detail", "instance", "code"}
    assert post_not_found["additionalProperties"] is False


def _reachable(schema, node, found: set) -> set:
    """Names of the components `node` refers to, directly or through other components"""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref":
                name = value.rsplit("/", 1)[-1]
                if name not in found:
                    found.add(name)
                    _reachable(schema, schema["components"]["schemas"][name], found)
            else:
                _reachable(schema, value, found)
    elif isinstance(node, list):
        for value in node:
            _reachable(schema, value, found)
    return found


def test_response_fields_with_a_default_are_required(schema):
    """The web generates its types with openapi-typescript --default-non-nullable false (WEB_TOOLING.md): a response
    field with a default must be in `required` or the client types it as maybe missing. Optional in a response means
    left out of the body (absent_not_null: no default, no null variant). A new response model takes a base with
    utils/validators.SERIALIZED_DEFAULTS_REQUIRED (ResponseModel, PlainTextModel, SecureBaseModel)"""
    names = set()
    for _, operation in _operations(schema):
        _reachable(schema, operation["responses"], names)
    wrong = []
    for name in sorted(names):
        component = schema["components"]["schemas"][name]
        required = set(component.get("required", ()))
        for field, prop in component.get("properties", {}).items():
            if field not in required and ("default" in prop or {"type": "null"} in prop.get("anyOf", [])):
                wrong.append(f"{name}.{field}")
    assert wrong == []
    # The setting acts in responses only: a request field with a default stays optional, and no model is split into
    # an -Input and an -Output component
    post_update = schema["components"]["schemas"]["PostUpdate"]
    assert "force" not in post_update.get("required", ())
    assert [name for name in schema["components"]["schemas"] if name.endswith(("-Input", "-Output"))] == []


# ------------------------------------------------------------------ real bodies match their schema

def test_operation_ids_are_unique_function_names(schema):
    ids = [operation["operationId"] for _, operation in _operations(schema)]
    assert len(ids) == len(set(ids))
    assert schema["paths"][V1.path(PostRoutes.POST_BY_ID)]["put"]["operationId"] == "update_post"


def test_component_names_carry_no_module_path(schema):
    """Two models of one name and different fields make FastAPI name BOTH components after their module path
    (app__backend__api__v1__...__UserResponse), which renames the types the web client uses"""
    assert [name for name in schema["components"]["schemas"] if "__" in name] == []


def test_optional_members_are_absent_not_null(schema):
    """Bodies leave an optional member out; the schema must not type it as a present nullable value"""
    post_not_found = schema["components"]["schemas"][schema_name(ErrorCode.POST_NOT_FOUND)]
    assert post_not_found["properties"]["post_id"] == {"type": "integer", "title": "Post Id"}
    assert "post_id" not in post_not_found["required"]


class AbsentProbe(AbsentModel):
    kept: int
    gone: Optional[int] = None


class AbsentProbeIgnoring(AbsentProbe):
    """A subclass with a config of its own (as AuditParamsBase) keeps the base's serializer and schema rule"""
    model_config = ConfigDict(extra="ignore")


class AbsentHolder(BaseModel):
    probe: AbsentProbe
    optional_probe: Optional[AbsentProbe] = None


@pytest.mark.parametrize("model", [AbsentProbe, AbsentProbeIgnoring])
def test_absent_model_leaves_none_members_out_of_every_dump(model):
    """AbsentModel (utils/validators.py) sets its serializer through __get_pydantic_core_schema__, a pydantic internal
    hook: a pydantic upgrade that stops honouring it must fail here, not in the web client (events, audit params)"""
    probe = model(kept=1)
    assert probe.model_dump() == {"kept": 1}
    assert probe.model_dump(mode="json") == {"kept": 1}
    assert json.loads(probe.model_dump_json()) == {"kept": 1}
    assert model(kept=1, gone=0).model_dump() == {"kept": 1, "gone": 0}, "only None is absent"
    assert model.model_json_schema(mode="serialization")["properties"]["gone"] == {"type": "integer", "title": "Gone"}
    nested = AbsentHolder(probe=probe, optional_probe=probe)
    assert json.loads(nested.model_dump_json()) == {"probe": {"kept": 1}, "optional_probe": {"kept": 1}}
    assert nested.model_dump(mode="json")["probe"] == {"kept": 1}


class AbsentMembersProbe(PlainTextModel, AbsentMembersModel):
    absent_members = frozenset({"gone"})
    kept: Optional[int] = None
    gone: Optional[List[int]] = None


def test_absent_members_model_leaves_only_the_named_members_out():
    """AbsentMembersModel (utils/validators.py): only the members a class names may be absent; every other None
    member stays null in the body and present in `required` (SERIALIZED_DEFAULTS_REQUIRED of the other base)"""
    probe = AbsentMembersProbe()
    assert probe.model_dump() == {"kept": None}
    assert probe.model_dump(mode="json") == {"kept": None}
    assert json.loads(probe.model_dump_json()) == {"kept": None}
    assert AbsentMembersProbe(gone=[]).model_dump() == {"kept": None, "gone": []}, "only None is absent"
    nested = json.loads(SearchResponse[AbsentMembersProbe].create("probe", [probe], 1, 1, 10).model_dump_json())
    assert nested["items"] == [{"kept": None}]
    schema = AbsentMembersProbe.model_json_schema(mode="serialization")
    assert schema["required"] == ["kept"]
    assert schema["properties"]["gone"] == {"type": "array", "items": {"type": "integer"}, "title": "Gone"}
    assert {"type": "null"} in schema["properties"]["kept"]["anyOf"]


def test_absent_members_must_be_optional_fields():
    with pytest.raises(TypeError, match="unknown"):
        type("Wrong", (AbsentMembersModel,), {"__annotations__": {"kept": int}, "absent_members": frozenset({"unknown"})})
    with pytest.raises(TypeError, match="kept"):
        type("Wrong", (AbsentMembersModel,), {"__annotations__": {"kept": int}, "absent_members": frozenset({"kept"})})
    with pytest.raises(TypeError, match="json_schema_extra"):
        type("Wrong", (AbsentMembersModel,), {"model_config": ConfigDict(json_schema_extra={"examples": []})})


def test_absent_members_mistakes_are_refused_when_the_class_is_defined():
    """An alias (FastAPI dumps by_alias: the member would never be absent), a subclass naming fewer members than its
    base (the base's member would turn null and required) and AbsentModel as a second base (its serializer drops every
    None member while the schema follows absent_members)"""
    with pytest.raises(TypeError, match="alias"):
        type("Wrong", (AbsentMembersModel,), {"__annotations__": {"gone": Optional[int]},
                                              "gone": Field(default=None, alias="goneAlias"),
                                              "absent_members": frozenset({"gone"})})
    with pytest.raises(TypeError, match="alias"):
        type("Wrong", (AbsentMembersModel,), {"__annotations__": {"gone": Optional[int]},
                                              "gone": Field(default=None, serialization_alias="goneAlias"),
                                              "absent_members": frozenset({"gone"})})
    with pytest.raises(TypeError, match="AbsentMembersProbe names: \\['gone'\\]"):
        type("Wrong", (AbsentMembersProbe,), {"absent_members": frozenset({"kept"})})
    with pytest.raises(TypeError, match="combines AbsentModel"):
        type("Wrong", (AbsentModel, AbsentMembersModel), {})
    widened = type("Widened", (AbsentMembersProbe,), {"absent_members": frozenset({"gone", "kept"})})
    assert widened().model_dump() == {}, "a subclass may name more members than its base"


def test_observation_media_ids_is_absent_not_null(schema):
    """media_ids is left out without media.view at the post (API.md): optional, never null"""
    observation = schema["components"]["schemas"]["ObservationWithMedia"]
    assert "media_ids" not in observation["required"]
    media_ids = dict(observation["properties"]["media_ids"])
    assert media_ids.pop("description").startswith("Ids of the attached")
    assert media_ids == {"type": "array", "items": {"type": "integer"}, "title": "Media Ids"}
    assert {"comment", "tag_ids", "corps"} <= set(observation["required"])


def _validate(response):
    body = response.json()
    assert all(value is not None for value in body.values()), f"null member in {body}"
    code = next(code for cls in PROBLEM_ENUMS for code in cls if code.value == body["code"])
    problem_models()[code].model_validate(body)
    return body


@pytest.mark.asyncio
async def test_real_bodies_validate_against_their_problem_schema(client, db, headers):
    admin = await make_admin(db)
    viewer = await make_user(db, perms=["tag.view"])

    _validate(await client.get(V1.path(PostRoutes.POST_BY_ID, post_id=999999), headers=headers(admin)))
    _validate(await client.get(V1.path(PostRoutes.ROOT)))
    denied = _validate(await client.post(V1.path(TagRoutes.CREATE), json={"name": "x"}, headers=headers(viewer)))
    assert denied["required"]["all"] and denied["missing"]
    invalid = _validate(await client.put(V1.path(PostRoutes.POST_BY_ID, post_id=1), json={"code": None}, headers=headers(admin)))
    assert invalid["errors"][0]["code"] == "value_null"


@pytest.mark.asyncio
async def test_an_unparsable_body_answers_what_the_operation_declares(client, db, headers, schema):
    admin = await make_admin(db)
    for content in (b"\xff\xfe\xff", b"\x80{"):
        response = await client.post(V1.path(TagRoutes.CREATE), content=content,
                                     headers={**headers(admin), "Content-Type": "application/json"})
        assert response.status_code == 400, response.text
        body = _validate(response)
        assert body["code"] == ErrorCode.BODY_PARSE_ERROR.value
        declared = schema["paths"][V1.path(TagRoutes.CREATE)]["post"]["responses"]["400"]
        assert schema_name(ErrorCode.BODY_PARSE_ERROR) in _codes(declared)


def test_openapi_is_json_serialisable_and_compact(schema):
    size = len(json.dumps(schema, separators=(",", ":")))
    # 1.90 MB; workspace_access_denied joined every guarded operation, workspace_read_only only the writes
    assert size < 2_000_000, f"openapi.json is {size} bytes"


def test_the_stream_of_events_is_one_named_message_schema(schema):
    """FastAPI writes {"type": "string"} next to the model of a non-JSON class; openapi-typescript would give
    string & (union). The media type holds only the $ref (errors/openapi.py _finish)"""
    from app.backend.enums.media_types import ContentType
    from app.backend.enums.routes import EventRoutes
    operation = schema["paths"][V1.path(EventRoutes.STREAM)]["get"]
    media = operation["responses"]["200"]["content"]
    assert list(media) == [ContentType.EVENT_STREAM.value]
    assert media[ContentType.EVENT_STREAM.value]["schema"] == {"$ref": "#/components/schemas/StreamMessage"}
    assert "content" not in operation["responses"]["204"]
    assert "EventStreamCapacityProblem" in _codes(operation["responses"]["503"])
    message = schema["components"]["schemas"]["StreamMessage"]
    assert message["discriminator"]["propertyName"] == "type"
