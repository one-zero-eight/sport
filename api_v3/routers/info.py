from fastapi import HTTPException
from pydantic import BaseModel
from starlette import status

from api_v3.database import DatabaseAPIRouter
from api_v3.dependencies import VerifiedDep
from sport.models import Course, MedicalGroup, StudentStatus, TrainingClass

router = DatabaseAPIRouter(
    tags=["Info"],
    responses={
        401: {"description": "Invalid token"},
        403: {"description": "Unauthorized"},
    },
)


class TrainingLocationSchema(BaseModel):
    id: int
    name: str


@router.get(
    "/training-locations",
    responses={
        200: {"description": "Get training locations"},
    },
)
def list_training_locations(_user: VerifiedDep) -> list[TrainingLocationSchema]:
    """
    Retrieve list of all training classes.
    """
    classes = list(TrainingClass.objects.all())
    return [TrainingLocationSchema.model_validate(c, from_attributes=True) for c in classes]


class MedicalGroupSchema(BaseModel):
    id: int
    name: str
    description: str


@router.get(
    "/medical-groups",
    responses={
        200: {"description": "Get medical groups"},
    },
)
def list_medical_groups(_user: VerifiedDep) -> list[MedicalGroupSchema]:
    """
    Retrieve list of all medical groups.
    """
    medical_groups = MedicalGroup.objects.all()
    return [MedicalGroupSchema.model_validate(mg, from_attributes=True) for mg in medical_groups]


class CourseCuratorSchema(BaseModel):
    course: int
    curator_name: str | None
    curator_telegram: str | None


def get_curator_name(course: Course) -> str | None:
    if course.curator is None:
        return None
    return course.curator.user.get_full_name() or course.curator.user.email


@router.get(
    "/info/curators",
    responses={
        200: {"description": "Get course curators"},
    },
)
def list_course_curators(_user: VerifiedDep) -> list[CourseCuratorSchema]:
    """
    Retrieve course curators with their Telegram usernames.
    """
    courses = Course.objects.select_related("curator__user").order_by("course")
    return [
        CourseCuratorSchema(
            course=course.course,
            curator_name=get_curator_name(course),
            curator_telegram=course.curator_telegram or None,
        )
        for course in courses
    ]


class StudentStatusSchema(BaseModel):
    id: int
    name: str
    description: str


@router.get(
    "/student-statuses",
    responses={
        200: {"description": "Get all student statuses"},
        404: {"description": "No student statuses found"},
    },
)
def get_student_statuses(_user: VerifiedDep) -> list[StudentStatusSchema]:
    """
    Retrieve a list of all possible student statuses.
    """
    statuses = list(StudentStatus.objects.all())
    if not statuses:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No student statuses found",
        )
    return [StudentStatusSchema.model_validate(s, from_attributes=True) for s in statuses]
