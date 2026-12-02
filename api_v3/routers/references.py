import datetime as dtm
from typing import Annotated, Any, Literal

from django.core.files.base import ContentFile
from django.db import DatabaseError, transaction
from django.utils.timezone import make_naive
from fastapi import File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field
from starlette import status

from api_v3.database import DatabaseAPIRouter
from api_v3.dependencies import VerifiedDep
from api_v3.permissions import is_student
from api_v3.utils.semester import get_current_semester
from sport.models import (
    MedicalGroupHistory,
    MedicalGroupReference,
    MedicalGroupReferenceImage,
    Reference,
)

router = DatabaseAPIRouter(
    tags=["References"],
    responses={
        401: {"description": "Invalid token"},
        403: {"description": "Unauthorized"},
    },
)


class ReferenceUploadResponseSchema(BaseModel):
    id: int
    student_id: int
    semester: int = Field(validation_alias="semester_id")
    hours: int
    start: dtm.date
    end: dtm.date
    uploaded: Any
    message: str = "Medical certificate uploaded successfully"


class MedicalGroupReferenceUploadResponseSchema(BaseModel):
    id: int
    student_id: int
    semester: int = Field(validation_alias="semester_id")
    uploaded: Any


ReferenceStatus = Literal["in_review", "approved", "rejected"]


def get_reference_status(approval: bool | None) -> ReferenceStatus:
    if approval is None:
        return "in_review"
    return "approved" if approval else "rejected"


class MedicalLeaveReferenceSchema(BaseModel):
    id: int
    semester_id: int
    semester_name: str
    start: dtm.date
    end: dtm.date
    hours: int
    uploaded: dtm.datetime
    status: ReferenceStatus
    comment: str | None
    student_comment: str | None


class MedicalGroupReferenceSchema(BaseModel):
    id: int
    semester_id: int
    semester_name: str
    uploaded: dtm.datetime
    status: ReferenceStatus
    comment: str | None
    student_comment: str | None


class MedicalGroupHistorySchema(BaseModel):
    id: int
    medical_group_id: int
    medical_group_name: str
    changed: dtm.datetime


class ReferenceErrors:
    TOO_MUCH_UPLOADS_PER_DAY = (
        3,
        "Only 1 reference upload per day is allowed",
    )


@router.post(
    "/references/medical-leave",
    responses={
        200: {"description": "Upload medical certificate"},
        400: {"description": "Too many uploads per day or invalid data"},
    },
)
def reference_upload(
    user: VerifiedDep,
    image: Annotated[UploadFile, File()],
    start: Annotated[dtm.date, Form()],
    end: Annotated[dtm.date, Form()],
    student_comment: Annotated[str | None, Form()] = None,
) -> ReferenceUploadResponseSchema:
    """
    Upload a medical certificate for sick leave. Only one upload per day is allowed.
    """
    if not is_student(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only students can upload references",
        )

    semester = get_current_semester()

    with transaction.atomic():
        ref = Reference(
            start=start,
            end=end,
            student_comment=student_comment or "",
            semester=semester,
            student_id=user.pk,
            hours=((end - start).days // 7 * semester.number_hours_one_week_ill),
        )
        ref.image.save(image.filename, ContentFile(image.file.read()), save=True)

        count = Reference.objects.filter(
            student_id=user.pk,
            uploaded__date=make_naive(ref.uploaded).date(),
        ).count()
        if count != 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ReferenceErrors.TOO_MUCH_UPLOADS_PER_DAY[1],
            )

    return ReferenceUploadResponseSchema.model_validate(ref, from_attributes=True)


@router.post(
    "/references/medical-group",
    responses={
        200: {"description": "Upload medical group reference"},
        400: {"description": "Invalid data"},
    },
    openapi_extra={
        "requestBody": {
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["images"],
                        "properties": {
                            "images": {
                                "type": "array",
                                "items": {"type": "string", "format": "binary"},
                                "description": "Image files to upload",
                            },
                            "student_comment": {"type": "string"},
                        },
                    }
                }
            }
        }
    },
)
def medical_group_upload(
    user: VerifiedDep,
    images: Annotated[list[UploadFile], File(description="Image files to upload")],
    student_comment: Annotated[str | None, Form()] = "",
) -> MedicalGroupReferenceUploadResponseSchema:
    """
    Upload medical group reference with multiple images.
    """
    if not is_student(user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only students can upload medical group references",
        )

    semester = get_current_semester()

    try:
        with transaction.atomic():
            reference = MedicalGroupReference.objects.create(
                student_id=user.pk,
                semester=semester,
                student_comment=student_comment or "",
            )

            objs: list[MedicalGroupReferenceImage] = []
            for img in images:
                ref_img = MedicalGroupReferenceImage(reference=reference)
                # assign file to model field if exists
                ref_img.image.save(img.filename, img.file, save=False)
                objs.append(ref_img)
            MedicalGroupReferenceImage.objects.bulk_create(objs)

    except (OSError, ValueError, TypeError, DatabaseError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    return MedicalGroupReferenceUploadResponseSchema.model_validate(reference, from_attributes=True)


@router.get(
    "/references/medical-leave",
    responses={
        200: {"description": "Get medical leave references"},
    },
)
def get_medical_leave_references(user: VerifiedDep) -> list[MedicalLeaveReferenceSchema]:
    """
    Retrieve the current student's medical leave references.
    """
    student = user.student_or_none
    if student is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only students have medical references",
        )

    references = Reference.objects.filter(student=student).select_related("semester").order_by("-uploaded", "-id")
    return [
        MedicalLeaveReferenceSchema(
            id=reference.id,
            semester_id=reference.semester_id,
            semester_name=reference.semester.name,
            start=reference.start,
            end=reference.end,
            hours=reference.hours,
            uploaded=reference.uploaded,
            status=get_reference_status(reference.approval),
            comment=reference.comment,
            student_comment=reference.student_comment,
        )
        for reference in references
    ]


@router.get(
    "/references/medical-group",
    responses={
        200: {"description": "Get medical group references"},
    },
)
def get_medical_group_references(user: VerifiedDep) -> list[MedicalGroupReferenceSchema]:
    """
    Retrieve the current student's medical group references.
    """
    student = user.student_or_none
    if student is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only students have medical references",
        )

    references = (
        MedicalGroupReference.objects.filter(student=student).select_related("semester").order_by("-uploaded", "-id")
    )
    return [
        MedicalGroupReferenceSchema(
            id=reference.id,
            semester_id=reference.semester_id,
            semester_name=reference.semester.name,
            uploaded=reference.uploaded,
            status=get_reference_status(reference.resolved),
            comment=reference.comment,
            student_comment=reference.student_comment,
        )
        for reference in references
    ]


@router.get(
    "/medical-group-history",
    responses={
        200: {"description": "Get medical group history"},
    },
)
def get_medical_group_history(user: VerifiedDep) -> list[MedicalGroupHistorySchema]:
    """
    Retrieve the current student's medical group history.
    """
    student = user.student_or_none
    if student is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only students have medical references",
        )

    history = (
        MedicalGroupHistory.objects.filter(student=student).select_related("medical_group").order_by("-changed", "-id")
    )
    return [
        MedicalGroupHistorySchema(
            id=entry.id,
            medical_group_id=entry.medical_group_id,
            medical_group_name=entry.medical_group.name,
            changed=entry.changed,
        )
        for entry in history
    ]
