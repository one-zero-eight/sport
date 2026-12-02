import datetime as dtm
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.utils import timezone
from fastapi import HTTPException
from fastapi.testclient import TestClient
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import User
from api_v1.crud.crud_fitness_test import post_student_exercises_result_crud
from api_v1.views.fitness_test import get_result, suggest_fitness_test_student
from api_v3.app import app
from api_v3.dependencies import verify_user
from api_v3.routers.fitness_test import (
    FitnessTestChangesSchema,
    FitnessTestCreateSchema,
    create_session,
    ensure_fitness_exercises,
    fitness_today,
    save_results,
)
from api_v3.routers.students import build_fitness_test_session_result
from sport.models import (
    Attendance,
    FitnessTestExercise,
    FitnessTestGrading,
    FitnessTestResult,
    FitnessTestSession,
    Group,
    MedicalGroup,
    Semester,
    Sport,
    Student,
    StudentStatus,
    Trainer,
    Training,
    TrainingCheckIn,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def setup(freezer):
    freezer.move_to("2026-10-14 07:30:00+00:00")
    semester = Semester.objects.create(name="Fitness F26", start=dtm.date(2026, 8, 24), end=dtm.date(2026, 12, 31))
    previous = Semester.objects.create(name="Fitness S26", start=dtm.date(2026, 1, 1), end=dtm.date(2026, 5, 31))
    admin = User.objects.create_user(email="fitness-admin@example.test", is_staff=True)
    trainer = Trainer.objects.create(user=admin)
    sport = Sport.objects.create(name="Fitness test S26")
    group = Group.objects.create(semester=semester, sport=sport)
    group.trainers.add(trainer)
    training = Training.objects.create(
        group=group, start=timezone.now() + dtm.timedelta(hours=3), end=timezone.now() + dtm.timedelta(hours=4)
    )
    exercise = FitnessTestExercise.objects.create(
        semester=previous, exercise_name="Repetitions", value_unit="rep(s)", threshold=10
    )
    FitnessTestGrading.objects.create(exercise=exercise, gender=-1, start_range=0, end_range=1000, score=40)
    choice = FitnessTestExercise.objects.create(
        semester=previous, exercise_name="Tilt", select="No touch,Fingers,Fists,Palms"
    )
    for value in range(4):
        FitnessTestGrading.objects.create(
            exercise=choice, gender=-1, start_range=value, end_range=value + 1, score=value * 10
        )
    medical, _ = MedicalGroup.objects.get_or_create(pk=1, defaults={"name": "General"})
    status, _ = StudentStatus.objects.get_or_create(pk=0, defaults={"name": "Normal"})
    student_user = User.objects.create_user(email="student@example.test", first_name="Anna", last_name="Student")
    student = Student.objects.create(user=student_user, gender=0, medical_group=medical, student_status=status)
    user = SimpleNamespace(value=admin)

    def verified_user():
        return user.value

    app.dependency_overrides[verify_user] = verified_user
    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            user=user,
            admin=admin,
            student=student,
            training=training,
            group=group,
            semester=semester,
            previous=previous,
        )
    app.dependency_overrides.clear()


def create(setup, standalone=False):
    payload = {} if standalone else {"training_id": setup.training.pk}
    response = setup.client.post("/fitness-test/sessions", json=payload)
    assert response.status_code == 200, response.text
    return response.json()["session_id"]


def add(setup, session_id):
    response = setup.client.put(f"/fitness-test/sessions/{session_id}/students/{setup.student.pk}")
    assert response.status_code == 200, response.text


def patch(setup, session_id, changes, semester_id=None):
    return setup.client.patch(
        f"/fitness-test/sessions/{session_id}/results",
        json={"semester_id": semester_id or setup.semester.pk, "changes": changes},
    )


def cell(setup, exercise, value, expected=None):
    return {"student_id": setup.student.pk, "exercise_id": exercise.pk, "value": value, "expected_value": expected}


def test_list_no_side_effects_and_day_filter(setup):
    response = setup.client.get("/fitness-test/sessions?date=2026-10-14")
    assert response.status_code == 200
    assert response.json()["items"][0]["session_id"] is None
    assert not FitnessTestSession.objects.exists()
    assert not FitnessTestExercise.objects.filter(semester=setup.semester).exists()
    assert setup.client.get("/fitness-test/sessions?date=2026-10-13").json()["items"] == []
    assert setup.client.get("/fitness-test/sessions?date=invalid").status_code == 422


def test_creation_clones_previous_exercises_once_with_grading(setup):
    session_id = create(setup)
    assert create(setup) == session_id
    session = FitnessTestSession.objects.get(pk=session_id)
    assert session.semester_id == setup.semester.pk  # Not S26 from the sport name.
    assert session.date == setup.training.start
    exercises = FitnessTestExercise.objects.filter(semester=setup.semester)
    assert exercises.count() == 2
    assert FitnessTestGrading.objects.filter(exercise__in=exercises).count() == 5
    assert FitnessTestExercise.objects.filter(semester=setup.previous).count() == 2
    assert len(setup.client.get("/fitness-test/sessions").json()["items"]) == 1
    detail = setup.client.get(f"/fitness-test/sessions/{session_id}").json()
    assert detail["students"] == []
    assert len(detail["exercises"]) == 2
    assert detail["session"]["can_edit"] is True


def test_standalone_without_trainer_creates_a_new_session_for_each_request(setup):
    admin = User.objects.create_user(email="standalone@example.test", is_staff=True)
    setup.user.value = admin
    first = setup.client.post("/fitness-test/sessions", json={})
    again = setup.client.post("/fitness-test/sessions", json={})
    assert first.status_code == again.status_code == 200
    assert first.json()["session_id"] != again.json()["session_id"]
    assert FitnessTestSession.objects.count() == 2
    assert first.json()["training_id"] is None
    session = FitnessTestSession.objects.get(pk=first.json()["session_id"])
    assert session.teacher_id is None
    assert session.created_by_id == admin.pk
    create(setup, standalone=True)
    assert len(setup.client.get("/fitness-test/sessions").json()["items"]) == 4
    add(setup, session.pk)
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    assert patch(setup, session.pk, [cell(setup, exercise, 0)]).status_code == 200
    setup.user.value = setup.admin
    assert setup.client.get(f"/fitness-test/sessions/{session.pk}").status_code == 200
    listed_ids = {item["session_id"] for item in setup.client.get("/fitness-test/sessions").json()["items"]}
    assert session.pk in listed_ids
    assert patch(setup, session.pk, [cell(setup, exercise, 1, 0)]).status_code == 200
    assert setup.client.post("/fitness-test/sessions", json={}).status_code == 200


def test_permissions_and_prefix(setup):
    session_id = create(setup)
    trainer_user = User.objects.create_user(email="trainer@example.test")
    setup.group.trainers.add(Trainer.objects.create(user=trainer_user))
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    for user in [setup.student.user, trainer_user]:
        setup.user.value = user
        assert setup.client.get("/fitness-test/sessions").status_code == 403
        assert setup.client.get(f"/fitness-test/sessions/{session_id}").status_code == 403
        assert patch(setup, session_id, [cell(setup, exercise, 0)]).status_code == 403
        assert setup.client.put(f"/fitness-test/sessions/{session_id}/students/{setup.student.pk}").status_code == 403
        assert setup.client.get(f"/fitness-test/sessions/{session_id}/suggest-student?term=Anna").status_code == 403
        assert setup.client.post("/fitness-test/sessions", json={"training_id": setup.training.pk}).status_code == 403
    setup.user.value = setup.admin
    setup.group.sport.name = "Not Fitness test"
    setup.group.sport.save()
    assert setup.client.get("/fitness-test/sessions").json()["items"] == []
    assert setup.client.get(f"/fitness-test/sessions/{session_id}").status_code == 403
    app.dependency_overrides.clear()
    assert setup.client.get("/fitness-test/sessions").status_code == 401


@pytest.mark.parametrize("role", ["is_staff", "is_superuser"])
def test_unassigned_admin_lists_creates_and_edits_training_session(setup, role):
    second = User.objects.create_user(email="second@example.test", **{role: True})
    setup.user.value = second
    items = setup.client.get("/fitness-test/sessions").json()["items"]
    assert [item["training_id"] for item in items] == [setup.training.pk]
    assert items[0]["session_id"] is None
    session_id = create(setup)
    assert FitnessTestSession.objects.get(pk=session_id).teacher_id is None
    # No trainer assignment is needed to access a session created by another admin.
    setup.user.value = User.objects.create_user(email="third@example.test", **{role: True})
    assert create(setup) == session_id
    assert setup.client.get("/fitness-test/sessions").json()["items"][0]["session_id"] == session_id
    assert setup.client.get(f"/fitness-test/sessions/{session_id}").status_code == 200
    assert setup.client.get(f"/fitness-test/sessions/{session_id}/suggest-student?term=Anna").status_code == 200
    add(setup, session_id)
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    assert patch(setup, session_id, [cell(setup, exercise, 0)]).status_code == 200
    assert FitnessTestSession.objects.get(pk=session_id).created_by_id == second.pk


def test_whole_day_before_after_training_and_midnight(setup, freezer):
    session_id = create(setup)  # Before the training starts.
    add(setup, session_id)
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    freezer.move_to("2026-10-14 20:59:59+00:00")
    assert patch(setup, session_id, [cell(setup, exercise, 0)]).status_code == 200
    freezer.move_to("2026-10-14 21:00:00+00:00")
    assert fitness_today() == dtm.date(2026, 10, 15)
    assert patch(setup, session_id, [cell(setup, exercise, 1, 0)]).status_code == 409
    assert setup.client.get(f"/fitness-test/sessions/{session_id}").json()["session"]["can_edit"] is False
    assert setup.client.get("/fitness-test/sessions?date=2026-10-14").json()["items"][0]["can_edit"] is False
    assert setup.client.get("/fitness-test/sessions").json()["items"] == []


def test_roster_union_and_search(setup):
    session_id = create(setup)
    TrainingCheckIn.objects.create(training=setup.training, student=setup.student)
    Attendance.objects.create(training=setup.training, student=setup.student, hours=1)
    add(setup, session_id)
    add(setup, session_id)
    assert len(setup.client.get(f"/fitness-test/sessions/{session_id}").json()["students"]) == 1
    for term in [str(setup.student.pk), "Anna Student", "student@example.test"]:
        response = setup.client.get(f"/fitness-test/sessions/{session_id}/suggest-student", params={"term": term})
        assert response.status_code == 200
        assert response.json()[0]["student_id"] == setup.student.pk
    assert Attendance.objects.count() == 1
    assert TrainingCheckIn.objects.count() == 1


def test_added_student_has_empty_results_and_readding_preserves_values(setup):
    session_id = create(setup, standalone=True)
    add(setup, session_id)
    exercise_ids = set(FitnessTestExercise.objects.filter(semester=setup.semester).values_list("pk", flat=True))
    results = FitnessTestResult.objects.filter(session_id=session_id, student=setup.student)
    assert dict(results.values_list("exercise_id", "value")) == dict.fromkeys(exercise_ids)
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    assert patch(setup, session_id, [cell(setup, exercise, 0)]).status_code == 200
    add(setup, session_id)
    assert results.count() == len(exercise_ids)
    assert results.get(exercise=exercise).value == 0
    assert not Attendance.objects.exists()
    assert not TrainingCheckIn.objects.exists()


def test_adding_student_without_exercises_reports_configuration_error(setup):
    session_id = create(setup)
    FitnessTestExercise.objects.filter(semester=setup.semester).delete()
    response = setup.client.put(f"/fitness-test/sessions/{session_id}/students/{setup.student.pk}")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "no_exercises"
    assert not FitnessTestResult.objects.exists()


def test_empty_save_keeps_student_after_checkin_is_removed(setup):
    session_id = create(setup)
    checkin = TrainingCheckIn.objects.create(training=setup.training, student=setup.student)
    assert len(setup.client.get(f"/fitness-test/sessions/{session_id}").json()["students"]) == 1
    assert not FitnessTestResult.objects.exists()  # GET does not create results.
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    assert patch(setup, session_id, [cell(setup, exercise, None)]).status_code == 200
    checkin.delete()
    assert FitnessTestResult.objects.get(session_id=session_id).value is None
    detail = setup.client.get(f"/fitness-test/sessions/{session_id}").json()
    assert [student["student_id"] for student in detail["students"]] == [setup.student.pk]


def test_empty_results_are_not_graded_in_student_history(setup):
    session_id = create(setup, standalone=True)
    add(setup, session_id)
    setup.user.value = setup.student.user
    response = setup.client.get(f"/students/{setup.student.pk}/semester-history/{setup.semester.pk}")
    assert response.status_code == 200, response.text
    history = response.json()["fitness_tests"][0]
    assert history["exercise_results"] == []
    assert history["total_score"] == 0
    assert history["is_complete"] is False
    assert history["passed"] is False
    request = APIRequestFactory().get("/fitness-test/result")
    force_authenticate(request, user=setup.student.user)
    assert get_result(request).status_code == 404


def test_legacy_suggestions_do_not_treat_empty_results_as_recorded(setup, monkeypatch):
    session_id = create(setup)
    add(setup, session_id)
    old_session = FitnessTestSession.objects.create(semester=setup.previous, date=timezone.now())
    old_exercise = FitnessTestExercise.objects.get(semester=setup.previous, exercise_name="Repetitions")
    FitnessTestResult.objects.create(session=old_session, student=setup.student, exercise=old_exercise, value=20)
    monkeypatch.setattr("api_v1.views.fitness_test.get_ongoing_semester", lambda: setup.semester)
    request = APIRequestFactory().get("/fitness-test/suggest", {"term": "Anna"})
    force_authenticate(request, user=setup.admin)
    response = suggest_fitness_test_student(request)
    assert response.status_code == 200
    assert len(response.data) == 1
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    assert patch(setup, session_id, [cell(setup, exercise, 0)]).status_code == 200
    assert suggest_fitness_test_student(request).data == []


def test_atomic_validation_zero_clear_conflicts_and_retry(setup):
    session_id = create(setup)
    add(setup, session_id)
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    reps = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Repetitions")
    response = patch(setup, session_id, [cell(setup, reps, 20), cell(setup, exercise, 4)])
    assert response.status_code == 422
    assert FitnessTestResult.objects.count() == 2
    assert not FitnessTestResult.objects.filter(value__isnull=False).exists()
    assert patch(setup, session_id, [cell(setup, exercise, 0)]).status_code == 200
    assert patch(setup, session_id, [cell(setup, exercise, 0)]).status_code == 200
    response = patch(setup, session_id, [cell(setup, exercise, 1)])
    assert response.status_code == 409
    assert response.json()["detail"]["cells"][0]["current_value"] == 0
    assert patch(setup, session_id, [cell(setup, exercise, 1, 0), cell(setup, reps, 20)]).status_code == 200
    assert patch(setup, session_id, [cell(setup, exercise, None, 1)]).status_code == 200
    assert FitnessTestResult.objects.count() == 2
    assert FitnessTestResult.objects.get(session_id=session_id, exercise=exercise).value is None
    assert patch(setup, session_id, [cell(setup, reps, None, 20)]).status_code == 200
    assert not FitnessTestResult.objects.filter(value__isnull=False).exists()
    detail = setup.client.get(f"/fitness-test/sessions/{session_id}").json()
    assert [student["student_id"] for student in detail["students"]] == [setup.student.pk]
    assert not Attendance.objects.exists()
    assert not TrainingCheckIn.objects.exists()


@pytest.mark.parametrize("value", [-1, 1.2, "2", True, 2147483648])
def test_invalid_types(setup, value):
    session_id = create(setup)
    add(setup, session_id)
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    assert patch(setup, session_id, [cell(setup, exercise, value)]).status_code == 422


def test_wrong_semester_missing_student_duplicate_and_unknown_grading(setup):
    session_id = create(setup)
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    assert patch(setup, session_id, [cell(setup, exercise, 0)]).status_code == 422  # Not in roster.
    add(setup, session_id)
    assert patch(setup, session_id, [cell(setup, exercise, 0)], semester_id=setup.previous.pk).status_code == 409
    old_exercise = FitnessTestExercise.objects.get(semester=setup.previous, exercise_name="Tilt")
    assert patch(setup, session_id, [cell(setup, old_exercise, 0)]).status_code == 422
    assert patch(setup, session_id, [cell(setup, exercise, 0)] * 2).status_code == 422
    FitnessTestGrading.objects.filter(exercise=exercise).update(gender=1)
    assert patch(setup, session_id, [cell(setup, exercise, 0)]).status_code == 422
    assert setup.client.put(f"/fitness-test/sessions/{session_id}/students/99999999").status_code == 404


def test_missing_defaults_are_explicit_and_partial_clone_rolls_back(setup):
    FitnessTestGrading.objects.all().delete()
    response = setup.client.post("/fitness-test/sessions", json={"training_id": setup.training.pk})
    assert response.status_code == 409
    assert not FitnessTestSession.objects.exists()
    assert not FitnessTestExercise.objects.filter(semester=setup.semester).exists()
    FitnessTestExercise.objects.all().delete()
    assert setup.client.post("/fitness-test/sessions", json={"training_id": setup.training.pk}).status_code == 409


def test_partial_history_cannot_pass_and_old_upload_cannot_bypass(setup):
    session_id = create(setup)
    add(setup, session_id)
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Repetitions")
    assert patch(setup, session_id, [cell(setup, exercise, 20)]).status_code == 200
    session = FitnessTestSession.objects.get(pk=session_id)
    results = list(FitnessTestResult.objects.filter(session=session).select_related("exercise"))
    history = build_fitness_test_session_result(session, results, setup.student, setup.semester.pk)
    assert history.total_score == 40
    assert history.is_complete is False
    assert history.passed is False
    choice = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")
    assert patch(setup, session_id, [cell(setup, choice, 1)]).status_code == 200
    results = list(FitnessTestResult.objects.filter(session=session).select_related("exercise"))
    history = build_fitness_test_session_result(session, results, setup.student, setup.semester.pk)
    assert history.is_complete is True
    assert history.passed is True
    with pytest.raises(PermissionDenied):
        post_student_exercises_result_crud(setup.semester, False, [], session_id, setup.admin)
    assert setup.client.post(f"/fitness-test/sessions/{session_id}", json={}).status_code == 405


def test_admin_semester_change_not_overwritten(setup):
    session_id = create(setup)
    FitnessTestSession.objects.filter(pk=session_id).update(semester=setup.previous, retake=True)
    assert create(setup) == session_id
    detail = setup.client.get(f"/fitness-test/sessions/{session_id}").json()
    assert detail["session"]["semester_id"] == setup.previous.pk
    assert {e["id"] for e in detail["exercises"]} == set(
        FitnessTestExercise.objects.filter(semester=setup.previous).values_list("id", flat=True)
    )


def test_unique_results_and_preflight(setup):
    session_id = create(setup)
    exercise = FitnessTestExercise.objects.filter(semester=setup.semester).first()
    FitnessTestResult.objects.create(session_id=session_id, student=setup.student, exercise=exercise, value=1)
    with pytest.raises(IntegrityError), transaction.atomic():
        FitnessTestResult.objects.create(session_id=session_id, student=setup.student, exercise=exercise, value=2)
    migration = import_module("sport.migrations.0138_fitnesstestsession_created_by_and_more")
    migration.check_duplicate_results(apps, SimpleNamespace(connection=connection))


def test_legacy_upload_preserves_existing_workflow(setup):
    exercise = FitnessTestExercise.objects.get(semester=setup.previous, exercise_name="Repetitions")
    result = {"student_id": setup.student.pk, "exercise_id": exercise.pk, "value": "20"}
    session_id = post_student_exercises_result_crud(setup.previous, False, [result], None, setup.admin)
    result["value"] = "25"
    post_student_exercises_result_crud(setup.previous, False, [result], session_id, setup.admin)
    assert FitnessTestResult.objects.get(session_id=session_id).value == 25
    assert FitnessTestSession.objects.get(pk=session_id).created_by_id is None


def test_requests_release_worker_connections(setup):
    connection.close()  # Release the fixture's connection before checking the pool.

    def request():
        response = setup.client.get("/fitness-test/sessions")
        assert response.status_code == 200
        return len(response.json()["items"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(lambda _: request(), range(16))) == [1] * 16
    stats = connection.pool.get_stats()
    assert stats["pool_available"] == stats["pool_size"]
    assert stats["requests_waiting"] == 0


@pytest.mark.parametrize("standalone", [False, True])
def test_concurrent_session_creation(setup, standalone):
    body = FitnessTestCreateSchema() if standalone else FitnessTestCreateSchema(training_id=setup.training.pk)

    def create_in_thread():
        close_old_connections()
        try:
            return create_session(User.objects.get(pk=setup.admin.pk), body).session_id
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        session_ids = list(pool.map(lambda _: create_in_thread(), range(2)))
    expected_count = 2 if standalone else 1
    assert len(set(session_ids)) == expected_count
    assert FitnessTestSession.objects.count() == expected_count
    assert FitnessTestExercise.objects.filter(semester=setup.semester).count() == 2
    assert FitnessTestGrading.objects.filter(exercise__semester=setup.semester).count() == 5


def test_concurrent_result_updates_conflict_instead_of_overwriting(setup):
    session_id = create(setup)
    add(setup, session_id)
    exercise = FitnessTestExercise.objects.get(semester=setup.semester, exercise_name="Tilt")

    def save_in_thread(value):
        close_old_connections()
        try:
            save_results(
                User.objects.get(pk=setup.admin.pk),
                session_id,
                FitnessTestChangesSchema(semester_id=setup.semester.pk, changes=[cell(setup, exercise, value)]),
            )
            return 200
        except HTTPException as error:
            return error.status_code
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(save_in_thread, [0, 1]))
    assert sorted(statuses) == [200, 409]
    assert FitnessTestResult.objects.count() == 2
    assert FitnessTestResult.objects.filter(value__isnull=False).count() == 1


def test_concurrent_exercise_initialization(setup):
    def initialize():
        close_old_connections()
        try:
            ensure_fitness_exercises(Semester.objects.get(pk=setup.semester.pk))
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: initialize(), range(2)))
    assert FitnessTestExercise.objects.filter(semester=setup.semester).count() == 2
    assert FitnessTestGrading.objects.filter(exercise__semester=setup.semester).count() == 5
