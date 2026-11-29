"""Paginated CRUD endpoints for catalog and scheduling policy records."""

from dataclasses import dataclass
from inspect import Parameter, Signature, signature
from typing import Any

from beanie import Document, PydanticObjectId
from fastapi import APIRouter, Query, Request, Response
from pydantic import TypeAdapter, ValidationError

from app.core.exceptions import CatalogServiceError
from app.models.catalog import (
    AcademicTerm,
    Course,
    CourseOffering,
    Department,
    Faculty,
    FacultyAvailability,
    Program,
    Room,
    RoomAllocation,
    SchedulingConstraint,
    Section,
)
from app.schemas.catalog import CATALOG_SCHEMAS, PageResponse
from app.services.catalog import CatalogService, DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE


@dataclass(frozen=True)
class CatalogResource:
    slug: str
    model: type[Document]
    filters: frozenset[str]


RESOURCES = (
    CatalogResource(
        "departments",
        Department,
        frozenset({"code", "name", "is_active"}),
    ),
    CatalogResource(
        "programs",
        Program,
        frozenset({"department_id", "code", "is_active", "degree_level"}),
    ),
    CatalogResource(
        "academic-terms",
        AcademicTerm,
        frozenset({"code", "status", "start_date", "end_date"}),
    ),
    CatalogResource(
        "sections",
        Section,
        frozenset(
            {
                "program_id",
                "academic_term_id",
                "semester_number",
                "section_code",
                "is_active",
            }
        ),
    ),
    CatalogResource(
        "courses",
        Course,
        frozenset({"course_code", "title", "course_type", "is_active"}),
    ),
    CatalogResource(
        "course-offerings",
        CourseOffering,
        frozenset({"section_id", "course_id", "component_code", "status"}),
    ),
    CatalogResource(
        "faculty",
        Faculty,
        frozenset({"employee_code", "department_id", "is_active"}),
    ),
    CatalogResource(
        "rooms",
        Room,
        frozenset(
            {
                "room_type",
                "department_id",
                "campus_code",
                "building_code",
                "is_active",
            }
        ),
    ),
    CatalogResource(
        "room-allocations",
        RoomAllocation,
        frozenset(
            {
                "room_id",
                "academic_term_id",
                "department_id",
                "allocation_policy",
                "status",
            }
        ),
    ),
    CatalogResource(
        "faculty-availability",
        FacultyAvailability,
        frozenset(
            {
                "faculty_id",
                "academic_term_id",
                "availability_type",
                "status",
            }
        ),
    ),
    CatalogResource(
        "scheduling-constraints",
        SchedulingConstraint,
        frozenset(
            {
                "constraint_code",
                "scope_type",
                "scope_key",
                "effective_term_id",
                "status",
                "kind",
                "strength",
            }
        ),
    ),
)


def build_catalog_router(service: CatalogService | None = None) -> APIRouter:
    catalog_service = service or CatalogService()
    root = APIRouter(tags=["catalog"])
    for resource in RESOURCES:
        create_schema, update_schema, response_schema = CATALOG_SCHEMAS[
            resource.model
        ]
        page_schema = PageResponse[response_schema]
        resource_router = APIRouter(prefix=f"/catalog/{resource.slug}")

        async def list_records(
            request: Request,
            page: int = Query(default=1, ge=1),
            page_size: int = Query(
                default=DEFAULT_PAGE_SIZE,
                ge=1,
                le=MAX_PAGE_SIZE,
            ),
            *,
            _resource: CatalogResource = resource,
            _service: CatalogService = catalog_service,
        ) -> Any:
            filters = _parse_filters(request, _resource)
            items, total = await _service.list(
                _resource.model,
                filters=filters,
                page=page,
                page_size=page_size,
            )
            return {
                "items": items,
                "total": total,
                "page": page,
                "page_size": page_size,
            }

        list_records.__name__ = f"list_{resource.slug.replace('-', '_')}"
        _set_public_signature(list_records)
        resource_router.add_api_route(
            "",
            list_records,
            methods=["GET"],
            response_model=page_schema,
            name=list_records.__name__,
            summary=f"List {resource.slug}",
        )

        async def create_record(
            payload: Any,
            *,
            _resource: CatalogResource = resource,
            _service: CatalogService = catalog_service,
        ) -> Any:
            return await _service.create(_resource.model, payload)

        create_record.__name__ = f"create_{resource.slug.replace('-', '_')}"
        _set_public_signature(
            create_record,
            annotations={"payload": create_schema},
        )
        resource_router.add_api_route(
            "",
            create_record,
            methods=["POST"],
            status_code=201,
            response_model=response_schema,
            name=create_record.__name__,
            summary=f"Create {resource.slug[:-1] if resource.slug.endswith('s') else resource.slug}",
        )

        async def get_record(
            document_id: PydanticObjectId,
            *,
            _resource: CatalogResource = resource,
            _service: CatalogService = catalog_service,
        ) -> Any:
            return await _service.get(_resource.model, document_id)

        get_record.__name__ = f"get_{resource.slug.replace('-', '_')}"
        _set_public_signature(get_record)
        resource_router.add_api_route(
            "/{document_id}",
            get_record,
            methods=["GET"],
            response_model=response_schema,
            name=get_record.__name__,
            summary=f"Get {resource.slug} record",
        )

        async def update_record(
            document_id: PydanticObjectId,
            payload: Any,
            *,
            _resource: CatalogResource = resource,
            _service: CatalogService = catalog_service,
        ) -> Any:
            return await _service.update(_resource.model, document_id, payload)

        update_record.__name__ = f"update_{resource.slug.replace('-', '_')}"
        _set_public_signature(
            update_record,
            annotations={"payload": update_schema},
        )
        resource_router.add_api_route(
            "/{document_id}",
            update_record,
            methods=["PATCH"],
            response_model=response_schema,
            name=update_record.__name__,
            summary=f"Update {resource.slug} record",
        )

        async def deactivate_record(
            document_id: PydanticObjectId,
            response: Response,
            *,
            _resource: CatalogResource = resource,
            _service: CatalogService = catalog_service,
        ) -> None:
            await _service.deactivate(_resource.model, document_id)
            response.status_code = 204
            return None

        deactivate_record.__name__ = f"deactivate_{resource.slug.replace('-', '_')}"
        _set_public_signature(deactivate_record)
        resource_router.add_api_route(
            "/{document_id}",
            deactivate_record,
            methods=["DELETE"],
            status_code=204,
            response_model=None,
            name=deactivate_record.__name__,
            summary=f"Deactivate {resource.slug} record",
        )

        root.include_router(resource_router)
    return root


def _parse_filters(
    request: Request, resource: CatalogResource
) -> dict[str, Any]:
    filters: dict[str, Any] = {}
    pagination_keys = {"page", "page_size"}
    for key in request.query_params.keys():
        if key in pagination_keys:
            continue
        if key not in resource.filters:
            raise CatalogServiceError(
                422,
                f"Filtering by '{key}' is not supported for this resource.",
            )
        values = request.query_params.getlist(key)
        if len(values) != 1:
            raise CatalogServiceError(
                422, f"Filter '{key}' must be supplied only once."
            )
        try:
            annotation = resource.model.model_fields[key].annotation
            filters[key] = TypeAdapter(annotation).validate_python(values[0])
        except ValidationError as exc:
            raise CatalogServiceError(
                422, f"Invalid value for filter '{key}'."
            ) from exc
    return filters


def _set_public_signature(
    endpoint: Any,
    *,
    annotations: dict[str, Any] | None = None,
) -> None:
    endpoint_signature = signature(endpoint)
    parameters = []
    for parameter in endpoint_signature.parameters.values():
        if parameter.name.startswith("_"):
            continue
        if annotations and parameter.name in annotations:
            parameter = parameter.replace(
                annotation=annotations[parameter.name]
            )
        parameters.append(parameter)
    endpoint.__signature__ = Signature(parameters)


router = build_catalog_router()
