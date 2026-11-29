"""Request and response schemas derived from the approved catalog documents."""

from copy import deepcopy
from typing import Any, Generic, TypeVar

from beanie import PydanticObjectId
from pydantic import BaseModel, ConfigDict, Field, create_model
from pydantic_core import PydanticUndefined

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


class CatalogSchema(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        from_attributes=True,
        populate_by_name=True,
    )


_SERVER_MANAGED_FIELDS = {
    "id",
    "created_at",
    "updated_at",
    "created_by",
    "updated_by",
    "revision",
}


def _copy_field_info(
    field: Any, *, default: Any = PydanticUndefined
) -> Any:
    field_info = deepcopy(field)
    field_info.alias = None
    field_info.validation_alias = None
    field_info.serialization_alias = None
    if default is not PydanticUndefined:
        field_info.default = default
        field_info.default_factory = None
    return field_info


def _build_schemas(
    document_model: type[BaseModel],
) -> tuple[type[BaseModel], type[BaseModel], type[BaseModel]]:
    create_fields: dict[str, tuple[Any, Any]] = {}
    update_fields: dict[str, tuple[Any, Any]] = {}
    response_fields: dict[str, tuple[Any, Any]] = {}

    for name, field in document_model.model_fields.items():
        if name == "id":
            response_fields[name] = (
                PydanticObjectId,
                Field(..., description="MongoDB document identifier."),
            )
            continue

        response_fields[name] = (
            field.annotation,
            _copy_field_info(field),
        )
        if name in _SERVER_MANAGED_FIELDS:
            continue

        create_fields[name] = (field.annotation, _copy_field_info(field))
        update_fields[name] = (
            field.annotation | None,
            _copy_field_info(field, default=None),
        )

    prefix = document_model.__name__
    create_schema = create_model(
        f"{prefix}Create",
        __base__=CatalogSchema,
        **create_fields,
    )
    update_schema = create_model(
        f"{prefix}Update",
        __base__=CatalogSchema,
        **update_fields,
    )
    response_schema = create_model(
        f"{prefix}Response",
        __base__=CatalogSchema,
        **response_fields,
    )
    return create_schema, update_schema, response_schema


CATALOG_SCHEMAS = {
    model: _build_schemas(model)
    for model in (
        Department,
        Program,
        AcademicTerm,
        Section,
        Course,
        CourseOffering,
        Faculty,
        Room,
        RoomAllocation,
        FacultyAvailability,
        SchedulingConstraint,
    )
}

DepartmentCreate, DepartmentUpdate, DepartmentResponse = CATALOG_SCHEMAS[Department]
ProgramCreate, ProgramUpdate, ProgramResponse = CATALOG_SCHEMAS[Program]
AcademicTermCreate, AcademicTermUpdate, AcademicTermResponse = CATALOG_SCHEMAS[AcademicTerm]
SectionCreate, SectionUpdate, SectionResponse = CATALOG_SCHEMAS[Section]
CourseCreate, CourseUpdate, CourseResponse = CATALOG_SCHEMAS[Course]
CourseOfferingCreate, CourseOfferingUpdate, CourseOfferingResponse = CATALOG_SCHEMAS[CourseOffering]
FacultyCreate, FacultyUpdate, FacultyResponse = CATALOG_SCHEMAS[Faculty]
RoomCreate, RoomUpdate, RoomResponse = CATALOG_SCHEMAS[Room]
RoomAllocationCreate, RoomAllocationUpdate, RoomAllocationResponse = CATALOG_SCHEMAS[RoomAllocation]
FacultyAvailabilityCreate, FacultyAvailabilityUpdate, FacultyAvailabilityResponse = CATALOG_SCHEMAS[FacultyAvailability]
SchedulingConstraintCreate, SchedulingConstraintUpdate, SchedulingConstraintResponse = CATALOG_SCHEMAS[SchedulingConstraint]

T = TypeVar("T")


class PageResponse(BaseModel, Generic[T]):
    items: list[T]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
