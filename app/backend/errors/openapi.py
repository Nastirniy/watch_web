"""Problems (RFC 9457) in OpenAPI, the FastAPI way.

- problem_models(): one pydantic model per problem type of enums/errors.py: const code / title / status and
  typed params; an optional param is absent from the body, never null, and its schema says so.
- absent_not_null(schema), from utils/validators.py: the schema rule of optional members (AbsentModel there is the
  base of the response models that leave them out).
- problems(*codes): the `responses=` of a route, a router or the app. A route declares the codes it answers
  on its decorator; generic ones are declared once: internal_error on the app, the 401 set and
  validation_error on each version router (FastAPI merges them per status).
- openapi_document(): FastAPI's get_openapi() over the routes of one API version (see versioning.py), finished
  only for what FastAPI cannot express itself: error content under application/problem+json, and the schemas
  of the framework problems. body_parse_error (400, raised by FastAPI while it reads the body, before any
  dependency) is added at 400 to every operation with a requestBody, merged with the operation's own 400
  problems (one code: its model; several: the union discriminated by code, as problems() builds it); an
  operation without a body never gets it. The other framework problems (unknown route, wrong method, unknown
  problem page) belong to no operation and are only components.

tests/api/test_openapi.py checks the document; tests/conftest.py checks that every problem the test suite makes
the app answer is declared on its operation.
"""
from functools import lru_cache
from typing import (
    Annotated,
    Any,
    Callable,
    Dict,
    List,
    Literal,
    Optional,
    Set,
    Tuple,
    Type,
    Union,
    get_args,
    get_origin,
)

from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel, ConfigDict, Field, create_model

from app.backend.enums.errors import (
    PROBLEM_ENUMS,
    AccessErrorCode,
    AuthErrorCode,
    ErrorCode,
    FieldErrorCode,
    ProblemType,
)
from app.backend.enums.general import MovePlace
from app.backend.enums.media_types import ContentType
from app.backend.enums.routes import APIVersionRoutes
from app.backend.errors.coded import is_optional
from app.backend.errors.problems import PROBLEM_JSON
from app.backend.utils.validators import absent_not_null

# Answered by the framework; their schemas are added to the components by _finish(). Only body_parse_error is
# declared on operations (every one with a requestBody, _declare_body_parse_error); the others belong to no operation
FRAMEWORK_PROBLEMS = (ErrorCode.ROUTE_NOT_FOUND, ErrorCode.METHOD_NOT_ALLOWED, ErrorCode.BODY_PARSE_ERROR,
                      ErrorCode.PROBLEM_TYPE_NOT_FOUND)


# ============================================================ models

def _camel(code: str) -> str:
    return "".join(part.capitalize() for part in code.split("_"))


def schema_name(code: ProblemType) -> str:
    return f"{_camel(code.value)}Problem"


class FieldError(BaseModel):
    """One invalid value of a validation_error. Codes of the API are listed in FieldErrorCode; built-in
    checks keep pydantic's codes (missing, string_too_short, int_parsing, json_invalid, ...). Other
    members are the params of the code (min_length, max_length, accepted, ...)."""
    model_config = ConfigDict(extra="allow", json_schema_extra=lambda schema, cls: absent_not_null(schema))

    # FieldErrorCode lists the codes of the API (a component of its own in OpenAPI); pydantic's come on top
    code: Union[FieldErrorCode, str] = Field(description="Key of exactly this message in the localization package")
    detail: str = Field(description="English text of the message")
    pointer: Optional[str] = Field(default=None, description='JSON Pointer (RFC 6901) into the body, e.g. "#/username"')
    parameter: Optional[str] = Field(default=None, description="Name of the query, path, header or cookie parameter")
    location: Optional[Literal["query", "path", "header", "cookie"]] = Field(default=None, description="Where parameter is")


_PARAM_TYPES = {"errors": List[FieldError], "current_place": MovePlace}

_EXAMPLE_VALUES: Dict[str, Any] = {
    "error_count": 1,
    "errors": [{"code": "string_too_short", "detail": "String should have at least 3 characters", "pointer": "#/username", "min_length": 3}],
    "error_id": "3f1c2a9b7d8e4f60a1b2c3d4e5f60718",
    "missing": ["post.view"],
    "required": {"all": ["post.view"], "any": []},
    "accepted_content_types": [ContentType.IMAGE_JPEG.value, ContentType.IMAGE_PNG.value],
    "accepted_extensions": [".jpg", ".png"],
    "tag_ids": [7, 9],
    "extensions": [".png"],
    "content_types": [ContentType.IMAGE_PNG.value],
    "assigned_users": [{"id": 3, "username": "operator1"}],
    "assignments": [{"id": 12, "role": {"id": 9, "name": "media_editors", "display_name": "Media editors"},
                     "scope": {"kind": "post", "id": 7, "name": "Post 7"}, "excess_permissions": ["media.update"]}],
    "users": [{"id": 3, "username": "viewer1", "user_type": "viewer", "excess_permissions": ["observation.update"]}],
    "user_type": "operator",
    "candidates": [{"id": 14, "name": "Kamianka", "level": "settlement", "path": ["Vinnytsia oblast", "Vinnytskyi", "Ivanivska"]}],
}
for _name in ("post_id", "role_id", "format_id", "offset", "sent_offset", "expected_size", "missing_bytes",
              "max_chunk_bytes", "max_bytes", "max_file_size_bytes", "ceiling_bytes", "max_requests",
              "window_seconds", "max_days", "attempts", "place_id"):
    _EXAMPLE_VALUES.setdefault(_name, 1024)


def _example(code: ProblemType) -> Dict[str, Any]:
    params = {}
    for name, annotation in code.params.items():
        if is_optional(annotation):
            continue
        params[name] = _EXAMPLE_VALUES.get(name, f"<{name}>")
    try:
        detail = code.render(params)
    except (KeyError, IndexError, ValueError):
        detail = code.detail_template
    return {"type": f"https://example.org/problems/{code.value}", "title": code.problem_title, "status": code.status,
            "detail": detail, "instance": f"{APIVersionRoutes.V1.value}/...", "code": code.value, **params}


def _problem_schema_extra(code: ProblemType) -> Callable[[Dict[str, Any], type], None]:
    def extra(schema: Dict[str, Any], cls: type) -> None:
        absent_not_null(schema)
        schema["examples"] = [_example(code)]
    return extra


def _problem_model(code: ProblemType) -> Type[BaseModel]:
    fields: Dict[str, Any] = {
        "type": (str, Field(description="URI of the problem type; dereference it for its documentation",
                            json_schema_extra={"format": "uri"})),
        "title": (Literal[code.problem_title], Field(description="Summary of the problem type")),
        "status": (Literal[code.status], Field(description="HTTP status code")),
        "detail": (str, Field(description="Explanation of this occurrence", examples=[code.detail_template])),
        "instance": (str, Field(description="Path of the request that failed")),
        "code": (Literal[code.value], Field(description="Key of exactly this problem in the localization package")),
    }
    for name, annotation in code.params.items():
        annotation = _PARAM_TYPES.get(name, annotation)
        fields[name] = (annotation, None) if is_optional(annotation) else (annotation, ...)
    model = create_model(schema_name(code), __config__=ConfigDict(extra="forbid", json_schema_extra=_problem_schema_extra(code)),
                         **fields)
    model.__doc__ = f"{code.problem_title} (HTTP {code.status}). Problem type {code.value}."
    return model


@lru_cache(maxsize=None)
def problem_models() -> Dict[ProblemType, Type[BaseModel]]:
    return {code: _problem_model(code) for cls in PROBLEM_ENUMS for code in cls}


# ============================================================ declaring the problems of a route

# the type of FastAPI's `responses=` (status code -> description, model, content, headers)
Responses = Dict[Union[int, str], Dict[str, Any]]

# 401 of every route behind require(): the version routers declare it (login and refresh declare their own)
AUTHENTICATED = (AuthErrorCode.CREDENTIALS_REQUIRED, AuthErrorCode.INVALID_TOKEN, AuthErrorCode.SESSION_EXPIRED,
                 AuthErrorCode.TOKEN_CERTIFICATE_MISMATCH, AuthErrorCode.ACCOUNT_NOT_FOUND,
                 AuthErrorCode.ACCOUNT_DEACTIVATED, AuthErrorCode.ACCOUNT_DELETED)
# 403 of every route behind require() that reads a workspace header: the node cannot be opened, or the view mode
# refuses a request that is not a declared read (auth/dependencies.py, get_auth_context)
WORKSPACE_PROBLEMS = (AccessErrorCode.WORKSPACE_ACCESS_DENIED, AccessErrorCode.WORKSPACE_READ_ONLY)
# 403 of require(all=[...], any=[...]), and of the workspace headers
GUARDED = (AccessErrorCode.PERMISSION_DENIED, *WORKSPACE_PROBLEMS)

# FastAPI merges responses per status by replacement (app, version router, route): a route that declares
# its own 500, 503 or 422 keeps the generic members of that status
_KEPT_IN_STATUS: Dict[int, Tuple[ProblemType, ...]] = {
    500: (ErrorCode.INTERNAL_ERROR,),
    503: (ErrorCode.DATABASE_BUSY, ErrorCode.DATABASE_CONFLICT),
    422: (ErrorCode.VALIDATION_ERROR,),
}


def problems(*codes: ProblemType) -> Responses:
    """`responses=` of a route, app or router: the problem types it answers, grouped by status.

        @router.put(PostRoutes.POST_BY_ID.value, response_model=PostResponse,
                    responses=problems(ErrorCode.POST_NOT_FOUND, ErrorCode.POST_CODE_TAKEN, *GUARDED))

    One code per status is its model, several are a union discriminated by "code"; FastAPI registers the
    component schemas itself. Combine with success helpers: responses={**file_response(...), **problems(...)}."""
    by_status: Dict[int, set] = {}
    for code in codes:
        by_status.setdefault(code.status, set()).add(code)
    for status, kept in _KEPT_IN_STATUS.items():
        if status in by_status:
            by_status[status].update(kept)
    responses: Responses = {}
    for status in sorted(by_status):
        group = sorted(by_status[status], key=lambda c: c.value)
        models = tuple(problem_models()[code] for code in group)
        model = models[0] if len(models) == 1 else Annotated[Union[models], Field(discriminator="code")]
        responses[status] = {"description": "; ".join(f"`{code.value}`: {code.problem_title}" for code in group), "model": model}
    return responses


def declared_problems(responses: Dict[Any, Dict[str, Any]]) -> Set[ProblemType]:
    """The problem types in a `responses=` dict built by problems() (route.responses holds the merged one)"""
    by_model = {model: code for code, model in problem_models().items()}
    found: Set[ProblemType] = set()
    for response in responses.values():
        model = response.get("model")
        if model is None:
            continue
        for candidate in get_args(get_args(model)[0]) if get_origin(model) is Annotated else (model,):
            if candidate in by_model:
                found.add(by_model[candidate])
    return found


def operation_problems(operation: Dict[str, Any]) -> Dict[str, List[str]]:
    """status -> problem codes of one operation of the OpenAPI document"""
    code_of = {schema_name(code): code.value for code in problem_models()}
    found: Dict[str, List[str]] = {}
    for status, response in operation.get("responses", {}).items():
        schema = response.get("content", {}).get(PROBLEM_JSON, {}).get("schema", {})
        refs = [item["$ref"] for item in schema.get("oneOf", [schema]) if "$ref" in item]
        codes = sorted(code_of[ref.rsplit("/", 1)[1]] for ref in refs if ref.rsplit("/", 1)[1] in code_of)
        if codes:
            found[str(status)] = codes
    return found


# ============================================================ the OpenAPI document

def _add_component(schemas: Dict[str, Any], model: Type[BaseModel]) -> None:
    model_schema = model.model_json_schema(ref_template="#/components/schemas/{model}", mode="serialization")
    for name, definition in model_schema.pop("$defs", {}).items():
        schemas.setdefault(name, definition)
    schemas.setdefault(model.__name__, model_schema)


_READ_METHODS = ("get", "head", "options")


def _drop_read_only_where_unanswerable(operation_method: str, operation: Dict[str, Any]) -> None:
    """workspace_read_only is answered only to a request that is not a read: a GET / HEAD / OPTIONS operation and one
    marked x-workspace-read never answer it, so the document does not declare it there (the 403 stays whole for
    every other operation). Written once here, not on each of the routes."""
    if operation_method in _READ_METHODS or operation.get("x-workspace-read"):
        response = operation.get("responses", {}).get("403")
        if response is None or "content" not in response:
            return
        code = AccessErrorCode.WORKSPACE_READ_ONLY
        ref = "#/components/schemas/" + schema_name(code)
        media = next(iter(response["content"].values()))
        body = media.get("schema", {})
        members = [item for item in body.get("oneOf", []) if item.get("$ref") != ref]
        if len(members) == len(body.get("oneOf", [])):
            return
        mapping = body.get("discriminator", {}).get("mapping", {})
        mapping.pop(code.value, None)
        if len(members) == 1:
            media["schema"] = members[0]
        else:
            body["oneOf"] = members
        parts = [part for part in response.get("description", "").split("; ") if not part.startswith(f"`{code.value}`")]
        response["description"] = "; ".join(parts)


def _declare_body_parse_error(operation: Dict[str, Any]) -> None:
    """400 body_parse_error on an operation with a request body, merged with its own 400 problems"""
    if "requestBody" not in operation:
        return
    code = ErrorCode.BODY_PARSE_ERROR
    prefix = "#/components/schemas/"
    responses = operation.setdefault("responses", {})
    response = responses.get("400")
    if response is None:
        responses["400"] = {"description": f"`{code.value}`: {code.problem_title}",
                            "content": {PROBLEM_JSON: {"schema": {"$ref": prefix + schema_name(code)}}}}
        return
    media = response["content"][PROBLEM_JSON]
    body = media["schema"]
    refs = [item["$ref"] for item in body.get("oneOf", [body])]
    if prefix + schema_name(code) in refs:
        return
    by_schema = {prefix + schema_name(c): c for c in problem_models()}
    codes = sorted([code, *(by_schema[ref] for ref in refs)], key=lambda c: c.value)
    descriptions = {part.split("`")[1]: part for part in response.get("description", "").split("; ") if part}
    descriptions[code.value] = f"`{code.value}`: {code.problem_title}"
    response["description"] = "; ".join(descriptions[c.value] for c in codes)
    members = [{"$ref": prefix + schema_name(c)} for c in codes]
    media["schema"] = {"oneOf": members, "discriminator": {
        "propertyName": "code", "mapping": {c.value: prefix + schema_name(c) for c in codes}}}


def _finish(schema: Dict[str, Any]) -> None:
    for path_item in schema.get("paths", {}).values():
        for method, operation in path_item.items():
            for status, response in operation.get("responses", {}).items():
                for media_type, media in response.get("content", {}).items():
                    # FastAPI writes {"type": "string"} next to the model of any non-JSON response class, and
                    # openapi-typescript then gives string & (union): the stream's schema is one message
                    if media_type == ContentType.EVENT_STREAM.value:
                        media.get("schema", {}).pop("type", None)
                if str(status)[:1] not in ("4", "5") or "content" not in response:
                    continue
                # FastAPI puts additional responses under the route's media type; errors are problem+json
                media = next(iter(response["content"].values()))
                media.get("schema", {}).pop("title", None)  # FastAPI names each union after the route
                response["content"] = {PROBLEM_JSON: media}
            _declare_body_parse_error(operation)
            _drop_read_only_where_unanswerable(method, operation)
    schemas = schema.setdefault("components", {}).setdefault("schemas", {})
    for code in FRAMEWORK_PROBLEMS:
        _add_component(schemas, problem_models()[code])


def openapi_document(app: FastAPI, routes: List[Any]) -> Dict[str, Any]:
    """What app.openapi() builds, over the given routes only ("Extending OpenAPI"), then finished"""
    document = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version=app.openapi_version,
        summary=app.summary,
        description=app.description,
        terms_of_service=app.terms_of_service,
        contact=app.contact,
        license_info=app.license_info,
        routes=routes,
        webhooks=app.webhooks.routes,
        tags=app.openapi_tags,
        servers=app.servers,
        separate_input_output_schemas=app.separate_input_output_schemas,
    )
    _finish(document)
    return document
