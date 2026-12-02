import datetime as dtm
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from fastapi import HTTPException, Query
from pydantic import BaseModel, Field, StrictInt, field_validator

from accounts.models import User
from api_v3.database import DatabaseAPIRouter
from api_v3.dependencies import VerifiedDep
from api_v3.permissions import is_admin
from api_v3.utils.semester import get_current_semester
from sport.models import (
    FitnessTestExercise,
    FitnessTestGrading,
    FitnessTestResult,
    FitnessTestSession,
    Semester,
    Student,
    Training,
)

router = DatabaseAPIRouter(
    tags=["Fitness test"],
    responses={401: {"description": "Invalid token"}, 403: {"description": "Unauthorized"}},
)


MOSCOW = ZoneInfo("Europe/Moscow")


def fitness_today() -> dtm.date:
    return timezone.now().astimezone(MOSCOW).date()


def fitness_day_bounds(date: dtm.date) -> tuple[dtm.datetime, dtm.datetime]:
    start = dtm.datetime.combine(date, dtm.time.min, MOSCOW)
    return start, start + dtm.timedelta(days=1)


def require_fitness_admin(user: User) -> None:
    if not is_admin(user):
        raise HTTPException(403, "Only sport administrators can conduct fitness tests")


def require_fitness_training(user: User, training: Training) -> None:
    require_fitness_admin(user)
    if not training.group.sport or not training.group.sport.name.startswith("Fitness test"):
        raise HTTPException(403, "This is not a fitness test training")


def session_date(session: FitnessTestSession) -> dtm.datetime:
    return session.training.start if session.training_id else session.date


def require_fitness_today(date: dtm.datetime) -> None:
    if date.astimezone(MOSCOW).date() != fitness_today():
        raise HTTPException(
            409, {"code": "read_only", "message": "Results can only be changed on the day of the session"}
        )


def get_fitness_session(user: User, session_id: int, *, write: bool = False) -> FitnessTestSession:
    require_fitness_admin(user)
    sessions = FitnessTestSession.objects.select_related(
        "semester", "teacher__user", "training__group__sport", "training__training_class"
    )
    if write:
        # Lock only the session: nullable outer joins cannot be locked in PostgreSQL.
        sessions = sessions.select_for_update(of=("self",))
    try:
        session = sessions.get(pk=session_id)
    except FitnessTestSession.DoesNotExist as exc:
        raise HTTPException(404, "Fitness test session not found") from exc
    if session.training_id:
        require_fitness_training(user, session.training)
    if write:
        require_fitness_today(session_date(session))
    return session


def fitness_students(session: FitnessTestSession):
    members = Q(fitnesstestresult__session=session)
    if session.training_id:
        members |= Q(checkins__training_id=session.training_id) | Q(attendance__training_id=session.training_id)
    return (
        Student.objects.filter(members)
        .select_related("user")
        .distinct()
        .order_by("user__first_name", "user__last_name", "pk")
    )


@transaction.atomic
def ensure_fitness_exercises(semester: Semester) -> None:
    """Initialize an empty semester from the previous test's complete exercise/grade set."""
    Semester.objects.select_for_update().get(pk=semester.pk)
    if FitnessTestExercise.objects.filter(semester=semester).exists():
        return

    previous_semester = (
        Semester.objects.filter(start__lt=semester.start, fitnesstestexercise__isnull=False)
        .order_by("-start", "-pk")
        .first()
    )
    if previous_semester is None:
        raise HTTPException(
            409,
            {
                "code": "no_exercises",
                "message": "No previous fitness test exercises. Configure them in the sport admin.",
            },
        )
    exercises = list(
        FitnessTestExercise.objects.filter(semester=previous_semester)
        .prefetch_related("fitnesstestgrading_set")
        .order_by("pk")
    )
    for exercise in exercises:
        grades = list(exercise.fitnesstestgrading_set.all())
        if not grades:
            raise HTTPException(
                409,
                {"code": "no_grading", "message": f"Configure grading for {exercise.exercise_name} in the sport admin"},
            )
        copied = FitnessTestExercise.objects.create(
            semester=semester,
            exercise_name=exercise.exercise_name,
            value_unit=exercise.value_unit,
            threshold=exercise.threshold,
            select=exercise.select,
        )
        FitnessTestGrading.objects.bulk_create(
            [
                FitnessTestGrading(
                    exercise=copied,
                    gender=grade.gender,
                    score=grade.score,
                    start_range=grade.start_range,
                    end_range=grade.end_range,
                )
                for grade in grades
            ]
        )


def exercise_options(exercise: FitnessTestExercise) -> list[str]:
    # Indices are stored in the database; never remove empty options and shift them.
    return exercise.select.split(",") if exercise.select else []


def validate_fitness_value(
    student: Student, exercise: FitnessTestExercise, value: int, grades: list[FitnessTestGrading]
) -> str | None:
    if value < 0:
        return "The result must not be negative"
    options = exercise_options(exercise)
    if options and value >= len(options):
        return "Choose one of the available options"
    applicable = [grade for grade in grades if grade.gender in (-1, student.gender)]
    matching = [grade for grade in applicable if grade.start_range <= value < grade.end_range]
    if len(matching) != 1:
        return "No unambiguous grading for this result and student gender. Check the sport admin."
    return None


def fitness_result_map(session: FitnessTestSession) -> dict[int, dict[int, int | None]]:
    values: dict[int, dict[int, int | None]] = {}
    for student_id, exercise_id, value in FitnessTestResult.objects.filter(session=session).values_list(
        "student_id", "exercise_id", "value"
    ):
        values.setdefault(student_id, {})[exercise_id] = value
    return values


class FitnessTestExerciseSchema(BaseModel):
    id: int
    name: str
    unit: str | None
    threshold: int
    select: list[str]

    @classmethod
    def from_model(cls, exercise: FitnessTestExercise):
        return cls(
            id=exercise.pk,
            name=exercise.exercise_name,
            unit=exercise.value_unit,
            threshold=exercise.threshold,
            select=exercise_options(exercise),
        )


class FitnessTestSessionSchema(BaseModel):
    """The session metadata also used in student history."""

    id: int
    semester_id: int
    retake: bool
    date: dtm.datetime
    teacher: str

    @field_validator("teacher", mode="before")
    @classmethod
    def teacher_to_str(cls, value: Any) -> str:
        return str(value) if value is not None else ""


class FitnessTestListItemSchema(BaseModel):
    session_id: int | None
    training_id: int | None
    title: str | None
    date: dtm.datetime
    end: dtm.datetime | None
    location: str | None
    semester_id: int
    semester_name: str
    can_edit: bool
    editable_until: dtm.datetime

    @classmethod
    def from_models(cls, session: FitnessTestSession | None, training: Training | None):
        date = training.start if training else session.date
        semester = session.semester if session else training.group.semester
        day = date.astimezone(MOSCOW).date()
        return cls(
            session_id=session.pk if session else None,
            training_id=training.pk if training else None,
            title=(training.custom_name or training.group.to_frontend_name()) if training else None,
            date=date,
            end=training.end if training else None,
            location=str(training.training_class) if training and training.training_class else None,
            semester_id=semester.pk,
            semester_name=semester.name,
            can_edit=day == fitness_today(),
            editable_until=fitness_day_bounds(day)[1],
        )


class FitnessTestListSchema(BaseModel):
    date: dtm.date
    server_now: dtm.datetime
    timezone: str = "Europe/Moscow"
    items: list[FitnessTestListItemSchema]


class FitnessTestCreateSchema(BaseModel):
    training_id: int | None = Field(default=None, gt=0)


class FitnessTestStudentSchema(BaseModel):
    student_id: int
    first_name: str
    last_name: str
    email: str
    values: dict[int, int | None]

    @classmethod
    def from_model(cls, student: Student, values: dict[int, int | None]):
        return cls(
            student_id=student.pk,
            first_name=student.user.first_name,
            last_name=student.user.last_name,
            email=student.user.email,
            values=values,
        )


class FitnessTestDetailSchema(BaseModel):
    session: FitnessTestListItemSchema
    server_now: dtm.datetime
    exercises: list[FitnessTestExerciseSchema]
    students: list[FitnessTestStudentSchema]


class FitnessTestCellSchema(BaseModel):
    student_id: int = Field(gt=0)
    exercise_id: int = Field(gt=0)
    value: StrictInt | None = Field(ge=0, le=2147483647)


class FitnessTestChangeSchema(FitnessTestCellSchema):
    expected_value: StrictInt | None


class FitnessTestChangesSchema(BaseModel):
    semester_id: int
    changes: list[FitnessTestChangeSchema] = Field(min_length=1, max_length=100)


class FitnessTestCellErrorSchema(BaseModel):
    student_id: int
    exercise_id: int
    message: str
    current_value: int | None = None


class FitnessTestErrorDetailSchema(BaseModel):
    code: str
    message: str
    cells: list[FitnessTestCellErrorSchema] = Field(default_factory=list)


class FitnessTestErrorSchema(BaseModel):
    detail: FitnessTestErrorDetailSchema


class FitnessTestRequestValidationErrorSchema(BaseModel):
    detail: list[dict[str, Any]]


@router.get("/fitness-test/exercises")
def get_exercises(
    user: VerifiedDep,
    semester_id: Annotated[int | None, Query(description="Defaults to the current semester")] = None,
) -> list[FitnessTestExerciseSchema]:
    semester_id = semester_id if semester_id is not None else get_current_semester().pk
    return [
        FitnessTestExerciseSchema.from_model(e)
        for e in FitnessTestExercise.objects.filter(semester_id=semester_id).order_by("pk")
    ]


@router.get("/fitness-test/sessions")
def get_sessions(
    user: VerifiedDep,
    date: Annotated[dtm.date | None, Query(description="Date in Europe/Moscow; defaults to today")] = None,
) -> FitnessTestListSchema:
    require_fitness_admin(user)
    date = date or fitness_today()
    start, end = fitness_day_bounds(date)
    trainings = (
        Training.objects.filter(start__gte=start, start__lt=end, group__sport__name__startswith="Fitness test")
        .select_related("group__sport", "group__semester", "training_class")
        .order_by("start", "pk")
    )
    sessions = FitnessTestSession.objects.filter(
        Q(training__in=trainings) | Q(training__isnull=True, date__gte=start, date__lt=end)
    ).select_related("semester")
    by_training = {s.training_id: s for s in sessions if s.training_id}
    items = [FitnessTestListItemSchema.from_models(by_training.get(t.pk), t) for t in trainings]
    items.extend(FitnessTestListItemSchema.from_models(s, None) for s in sessions if not s.training_id)
    items.sort(key=lambda item: (item.date, item.training_id or 0, item.session_id or 0))
    return FitnessTestListSchema(date=date, server_now=timezone.now(), items=items)


@router.post("/fitness-test/sessions", responses={409: {"model": FitnessTestErrorSchema}})
def create_session(user: VerifiedDep, body: FitnessTestCreateSchema) -> FitnessTestListItemSchema:
    require_fitness_admin(user)
    with transaction.atomic():
        training = None
        if body.training_id is not None:
            try:
                training = (
                    Training.objects.select_for_update(of=("self",))
                    .select_related("group__sport", "group__semester", "training_class")
                    .get(pk=body.training_id)
                )
            except Training.DoesNotExist as exc:
                raise HTTPException(404, "Training not found") from exc
            require_fitness_training(user, training)
            existing = FitnessTestSession.objects.select_related("semester").filter(training=training).first()
            if existing:
                return FitnessTestListItemSchema.from_models(existing, training)
            require_fitness_today(training.start)
            semester = training.group.semester
        else:
            semester = get_current_semester()
        ensure_fitness_exercises(semester)
        session = FitnessTestSession.objects.create(
            training=training,
            semester=semester,
            created_by=user,
            teacher=user.trainer_or_none,
            date=training.start if training else timezone.now(),
        )
        return FitnessTestListItemSchema.from_models(session, training)


@router.get("/fitness-test/sessions/{session_id}")
def get_session(user: VerifiedDep, session_id: int) -> FitnessTestDetailSchema:
    session = get_fitness_session(user, session_id)
    values = fitness_result_map(session)
    return FitnessTestDetailSchema(
        session=FitnessTestListItemSchema.from_models(session, session.training),
        server_now=timezone.now(),
        exercises=[
            FitnessTestExerciseSchema.from_model(e)
            for e in FitnessTestExercise.objects.filter(semester=session.semester).order_by("pk")
        ],
        students=[FitnessTestStudentSchema.from_model(s, values.get(s.pk, {})) for s in fitness_students(session)],
    )


@router.get("/fitness-test/sessions/{session_id}/suggest-student")
def suggest_student(
    user: VerifiedDep, session_id: int, term: Annotated[str, Query(min_length=1, max_length=200)]
) -> list[FitnessTestStudentSchema]:
    session = get_fitness_session(user, session_id)
    require_fitness_today(session_date(session))
    term = term.strip()
    if not term:
        return []
    students = Student.objects.select_related("user")
    if term.isascii() and term.isdigit():
        students = students.filter(pk=int(term)) if len(term) <= 10 else students.none()
    else:
        for word in term.split():
            students = students.filter(
                Q(user__first_name__icontains=word)
                | Q(user__last_name__icontains=word)
                | Q(user__email__icontains=word)
            )
    return [
        FitnessTestStudentSchema.from_model(s, {})
        for s in students.order_by("user__first_name", "user__last_name", "pk")[:10]
    ]


@router.put(
    "/fitness-test/sessions/{session_id}/students/{student_id}", responses={409: {"model": FitnessTestErrorSchema}}
)
def add_student(user: VerifiedDep, session_id: int, student_id: int) -> FitnessTestStudentSchema:
    with transaction.atomic():
        session = get_fitness_session(user, session_id, write=True)
        try:
            student = Student.objects.select_related("user").get(pk=student_id)
        except Student.DoesNotExist as exc:
            raise HTTPException(404, "Student not found") from exc
        exercise_ids = list(FitnessTestExercise.objects.filter(semester=session.semester).values_list("pk", flat=True))
        if not exercise_ids:
            raise HTTPException(
                409,
                {
                    "code": "no_exercises",
                    "message": "Configure fitness test exercises in the sport admin before adding students.",
                },
            )
        FitnessTestResult.objects.bulk_create(
            [
                FitnessTestResult(session=session, student=student, exercise_id=exercise_id, value=None)
                for exercise_id in exercise_ids
            ],
            ignore_conflicts=True,
        )
        values = dict(
            FitnessTestResult.objects.filter(session=session, student=student).values_list("exercise_id", "value")
        )
        return FitnessTestStudentSchema.from_model(student, values)


@router.patch(
    "/fitness-test/sessions/{session_id}/results",
    responses={
        409: {"model": FitnessTestErrorSchema},
        422: {"model": FitnessTestErrorSchema | FitnessTestRequestValidationErrorSchema},
    },
)
def save_results(user: VerifiedDep, session_id: int, body: FitnessTestChangesSchema) -> list[FitnessTestCellSchema]:
    with transaction.atomic():
        session = get_fitness_session(user, session_id, write=True)
        if session.semester_id != body.semester_id:
            raise HTTPException(
                409,
                {
                    "code": "semester_changed",
                    "message": "The semester changed in the sport admin. Reload the session before editing.",
                },
            )
        coordinates = [(c.student_id, c.exercise_id) for c in body.changes]
        if len(set(coordinates)) != len(coordinates):
            raise HTTPException(422, {"code": "duplicate_cell", "message": "A cell may only occur once per request"})
        students = {s.pk: s for s in fitness_students(session).filter(pk__in=[c.student_id for c in body.changes])}
        exercises = {
            e.pk: e
            for e in FitnessTestExercise.objects.filter(semester=session.semester).prefetch_related(
                "fitnesstestgrading_set"
            )
        }
        existing = {
            (r.student_id, r.exercise_id): r.value
            for r in FitnessTestResult.objects.filter(session=session, student_id__in=students)
        }
        invalid = []
        conflicts = []
        for change in body.changes:
            student = students.get(change.student_id)
            exercise = exercises.get(change.exercise_id)
            message = None
            if student is None:
                message = "Add this student to the session first"
            elif exercise is None:
                message = "This exercise is not part of the session semester. Reload the session."
            elif change.value is not None:
                message = validate_fitness_value(
                    student, exercise, change.value, list(exercise.fitnesstestgrading_set.all())
                )
            if message:
                invalid.append(
                    FitnessTestCellErrorSchema(
                        student_id=change.student_id, exercise_id=change.exercise_id, message=message
                    )
                )
                continue
            current = existing.get((change.student_id, change.exercise_id))
            if current != change.expected_value and current != change.value:
                conflicts.append(
                    FitnessTestCellErrorSchema(
                        student_id=change.student_id,
                        exercise_id=change.exercise_id,
                        current_value=current,
                        message="Another trainer changed this result",
                    )
                )
        if invalid or conflicts:
            detail = FitnessTestErrorDetailSchema(
                code="invalid_value" if invalid else "conflict",
                message="Check the highlighted cells" if invalid else "Another trainer changed these results",
                cells=invalid or conflicts,
            )
            raise HTTPException(422 if invalid else 409, detail.model_dump())
        for change in body.changes:
            FitnessTestResult.objects.update_or_create(
                session=session,
                student_id=change.student_id,
                exercise_id=change.exercise_id,
                defaults={"value": change.value},
            )
        return [
            FitnessTestCellSchema(student_id=c.student_id, exercise_id=c.exercise_id, value=c.value)
            for c in body.changes
        ]
