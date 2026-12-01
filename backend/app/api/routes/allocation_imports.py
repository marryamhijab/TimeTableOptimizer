"""HTTP endpoints for allocation uploads and editable draft previews."""

from uuid import UUID

from beanie import PydanticObjectId
from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile

from app.core.exceptions import AllocationImportServiceError
from app.schemas.allocation_import import (
    AllocationConfirmationRequest,
    AllocationConfirmationResponse,
    AllocationDraftValidationResponse,
    AllocationDraftMutationResponse,
    AllocationDraftPreviewResponse,
    AllocationGeneralRoomSettingsRequest,
    AllocationDraftRowCreateRequest,
    AllocationDraftRowPatchRequest,
    AllocationImportResponse,
    AllocationImportSummaryResponse,
    AllocationUnmatchedHallRecordsResponse,
    ConfirmedAllocationSnapshotResponse,
)
from app.services.allocation_import.confirmation import (
    AllocationConfirmationService,
)
from app.services.allocation_import.service import AllocationImportService


def get_allocation_import_service(request: Request) -> AllocationImportService:
    service = getattr(
        request.app.state,
        "allocation_import_service",
        None,
    )
    if service is None:
        raise AllocationImportServiceError(
            503,
            "The allocation import service is unavailable.",
        )
    return service


def get_allocation_confirmation_service(
    request: Request,
) -> AllocationConfirmationService:
    service = getattr(
        request.app.state,
        "allocation_confirmation_service",
        None,
    )
    if service is None:
        raise AllocationImportServiceError(
            503,
            "The allocation confirmation service is unavailable.",
        )
    return service


router = APIRouter(
    prefix="/allocation-imports",
    tags=["allocation-imports"],
)


@router.post(
    "",
    response_model=AllocationImportResponse,
    status_code=201,
    summary="Upload department and hall allocation files",
    description=(
        "Uploads a required Department Allocation File and an optional Hall "
        "Allocation File, matches their source records when supplied, and "
        "creates the first editable draft revision. This endpoint currently "
        "has no authentication or department-level authorization and is not "
        "production/public-ready."
    ),
)
async def upload_allocation_file(
    department_file: UploadFile = File(...),
    department_id: PydanticObjectId = Form(...),
    academic_term_id: PydanticObjectId = Form(...),
    hall_file: UploadFile | None = File(default=None),
    service: AllocationImportService = Depends(get_allocation_import_service),
) -> AllocationImportResponse:
    return await service.upload(
        department_file,
        hall_file,
        department_id=department_id,
        academic_term_id=academic_term_id,
    )


@router.get(
    "/{import_id}",
    response_model=AllocationImportResponse,
    summary="Get allocation import status",
)
async def get_allocation_import(
    import_id: PydanticObjectId,
    service: AllocationImportService = Depends(get_allocation_import_service),
) -> AllocationImportResponse:
    return await service.get_import(import_id)


@router.get(
    "/{import_id}/preview",
    response_model=AllocationDraftPreviewResponse,
    summary="Get paginated allocation preview",
)
async def get_allocation_preview(
    import_id: PydanticObjectId,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    service: AllocationImportService = Depends(get_allocation_import_service),
) -> AllocationDraftPreviewResponse:
    return await service.get_preview(
        import_id,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{import_id}/unmatched-hall-records",
    response_model=AllocationUnmatchedHallRecordsResponse,
    summary="Get unmatched Hall Allocation source records",
)
async def get_unmatched_hall_records(
    import_id: PydanticObjectId,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    service: AllocationImportService = Depends(get_allocation_import_service),
) -> AllocationUnmatchedHallRecordsResponse:
    return await service.get_unmatched_hall_records(
        import_id,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{import_id}/summary",
    response_model=AllocationImportSummaryResponse,
    summary="Get allocation semester summary",
)
async def get_allocation_summary(
    import_id: PydanticObjectId,
    service: AllocationImportService = Depends(get_allocation_import_service),
) -> AllocationImportSummaryResponse:
    return await service.get_summary(import_id)


@router.put(
    "/{import_id}/general-rooms",
    response_model=AllocationDraftMutationResponse,
    summary="Save general candidate rooms",
)
async def update_general_room_settings(
    import_id: PydanticObjectId,
    payload: AllocationGeneralRoomSettingsRequest,
    service: AllocationImportService = Depends(get_allocation_import_service),
) -> AllocationDraftMutationResponse:
    return await service.update_general_rooms(
        import_id,
        room_ids=payload.room_ids,
        expected_revision=payload.expected_revision,
    )


@router.post(
    "/{import_id}/validate",
    response_model=AllocationDraftValidationResponse,
    summary="Validate the current allocation draft",
)
async def validate_allocation_draft(
    import_id: PydanticObjectId,
    payload: AllocationConfirmationRequest,
    service: AllocationConfirmationService = Depends(
        get_allocation_confirmation_service
    ),
) -> AllocationDraftValidationResponse:
    return await service.validate_draft(import_id, payload)


@router.post(
    "/{import_id}/confirm",
    response_model=AllocationConfirmationResponse,
    summary="Confirm an allocation draft",
)
async def confirm_allocation_draft(
    import_id: PydanticObjectId,
    payload: AllocationConfirmationRequest,
    service: AllocationConfirmationService = Depends(
        get_allocation_confirmation_service
    ),
) -> AllocationConfirmationResponse:
    return await service.confirm(import_id, payload)


@router.get(
    "/{import_id}/confirmed",
    response_model=ConfirmedAllocationSnapshotResponse,
    summary="Retrieve a confirmed allocation snapshot",
)
async def get_confirmed_allocation_snapshot(
    import_id: PydanticObjectId,
    snapshot_revision: int | None = Query(default=None, ge=1),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    service: AllocationConfirmationService = Depends(
        get_allocation_confirmation_service
    ),
) -> ConfirmedAllocationSnapshotResponse:
    return await service.get_confirmed_snapshot(
        import_id,
        snapshot_revision=snapshot_revision,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/{import_id}/rows",
    response_model=AllocationDraftMutationResponse,
    status_code=201,
    summary="Add a draft allocation row",
)
async def add_allocation_row(
    import_id: PydanticObjectId,
    payload: AllocationDraftRowCreateRequest,
    service: AllocationImportService = Depends(get_allocation_import_service),
) -> AllocationDraftMutationResponse:
    return await service.add_row(import_id, payload)


@router.patch(
    "/{import_id}/rows/{row_id}",
    response_model=AllocationDraftMutationResponse,
    summary="Edit a draft allocation row",
)
async def update_allocation_row(
    import_id: PydanticObjectId,
    row_id: UUID,
    payload: AllocationDraftRowPatchRequest,
    service: AllocationImportService = Depends(get_allocation_import_service),
) -> AllocationDraftMutationResponse:
    return await service.update_row(import_id, row_id, payload)


@router.delete(
    "/{import_id}/rows/{row_id}",
    response_model=AllocationDraftMutationResponse,
    summary="Delete a draft allocation row",
)
async def delete_allocation_row(
    import_id: PydanticObjectId,
    row_id: UUID,
    expected_revision: int = Query(ge=1),
    service: AllocationImportService = Depends(get_allocation_import_service),
) -> AllocationDraftMutationResponse:
    return await service.delete_row(
        import_id,
        row_id,
        expected_revision=expected_revision,
    )
