import datetime as dtm
import json
import re
from types import SimpleNamespace

import pytest
from django.urls import reverse

from sport.models import Training, TrainingCheckIn, TrainingVisit

now = dtm.datetime(2026, 12, 2, 10, 30, 0, tzinfo=dtm.UTC)
training_start = dtm.datetime(2026, 12, 2, 10, 0, 0, tzinfo=dtm.UTC)
training_end = dtm.datetime(2026, 12, 2, 12, 0, 0, tzinfo=dtm.UTC)

pytestmark = [pytest.mark.django_db, pytest.mark.freeze_time(now)]


@pytest.fixture
def setup(
    semester_factory,
    sport_factory,
    group_factory,
    student_factory,
    trainer_factory,
    student_group,
    user_factory,
):
    semester = semester_factory("S1", dtm.date(2026, 9, 1), dtm.date(2026, 12, 31))
    sport = sport_factory("Football")

    trainer_user = trainer_factory(email="trainer@example.com", first_name="Trainer", last_name="Student")
    trainer_user.groups.add(student_group)

    group = group_factory(
        "G1",
        capacity=20,
        sport=sport,
        semester=semester,
        trainer=trainer_user.trainer,
    )
    training = Training.objects.create(group=group, start=training_start, end=training_end)

    student_user = student_factory(email="student@example.com", first_name="Student", last_name="One")
    checkin = TrainingCheckIn.objects.create(student=student_user.student, training=training)

    always_allow_user = student_factory(email="always@example.com", first_name="Always", last_name="Allowed")
    group.always_allow_students.add(always_allow_user.student)

    staff_user = user_factory(
        email="staff@example.com",
        password="password",
        is_staff=True,
        is_superuser=True,
    )

    return SimpleNamespace(
        semester=semester,
        sport=sport,
        group=group,
        training=training,
        trainer_user=trainer_user,
        student_user=student_user,
        always_allow_user=always_allow_user,
        checkin=checkin,
        staff_user=staff_user,
    )


def post_visit(client, training: Training, student_user, visited: bool):
    return client.post(
        reverse("sport-complex-visit"),
        data=json.dumps(
            {
                "training_id": training.pk,
                "student_id": student_user.pk,
                "visited": visited,
            }
        ),
        content_type="application/json",
    )


def test_page_requires_access(client, setup):
    response = client.get(reverse("sport-complex"))
    assert response.status_code == 302
    assert response.url == "/admin/login/?next=/sport-complex/"

    client.force_login(setup.student_user)
    response = client.get(reverse("sport-complex"))
    assert response.status_code == 302


def test_page_renders_checkboxes_for_expected_people(client, setup):
    client.force_login(setup.staff_user)

    response = client.get(reverse("sport-complex"))
    content = response.content.decode()

    assert response.status_code == 200
    assert content.count(f'data-student-id="{setup.student_user.pk}"') == 1
    assert content.count(f'data-student-id="{setup.always_allow_user.pk}"') == 1
    assert content.count(f'data-student-id="{setup.trainer_user.pk}"') == 1
    assert "основная команда" in content


def test_page_renders_existing_visit_as_checked(client, setup):
    TrainingVisit.objects.create(student=setup.student_user.student, training=setup.training)
    client.force_login(setup.staff_user)

    response = client.get(reverse("sport-complex"))
    content = response.content.decode()

    assert re.search(rf'data-student-id="{setup.student_user.pk}"\s+checked', content)
    assert not re.search(rf'data-student-id="{setup.always_allow_user.pk}"\s+checked', content)


def test_visit_is_created_with_training_and_time(client, setup):
    client.force_login(setup.staff_user)

    response = post_visit(client, setup.training, setup.student_user, True)

    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "visited": True,
        "visited_at": now.isoformat(),
    }
    visit = TrainingVisit.objects.get()
    assert visit.student == setup.student_user.student
    assert visit.training == setup.training
    assert visit.visited_at == now


def test_repeated_visit_does_not_change_time(client, setup):
    client.force_login(setup.staff_user)

    first_response = post_visit(client, setup.training, setup.student_user, True)
    second_response = post_visit(client, setup.training, setup.student_user, True)

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert first_response.json()["visited_at"] == second_response.json()["visited_at"]
    assert TrainingVisit.objects.count() == 1


def test_visit_can_be_removed(client, setup):
    TrainingVisit.objects.create(student=setup.student_user.student, training=setup.training)
    client.force_login(setup.staff_user)

    response = post_visit(client, setup.training, setup.student_user, False)

    assert response.status_code == 200
    assert response.json() == {"ok": True, "visited": False, "visited_at": None}
    assert not TrainingVisit.objects.exists()


def test_trainer_with_student_profile_can_be_marked(client, setup):
    client.force_login(setup.staff_user)

    response = post_visit(client, setup.training, setup.trainer_user, True)

    assert response.status_code == 200
    assert TrainingVisit.objects.filter(student=setup.trainer_user.student, training=setup.training).exists()


def test_unexpected_student_is_rejected(client, setup, student_factory):
    unexpected_user = student_factory(email="unexpected@example.com")
    client.force_login(setup.staff_user)

    response = post_visit(client, setup.training, unexpected_user, True)

    assert response.status_code == 400
    assert response.json()["ok"] is False
    assert not TrainingVisit.objects.exists()


def test_invalid_payload_is_rejected(client, setup):
    client.force_login(setup.staff_user)

    response = client.post(
        reverse("sport-complex-visit"),
        data=json.dumps({"training_id": str(setup.training.pk), "student_id": setup.student_user.pk}),
        content_type="application/json",
    )

    assert response.status_code == 400
    assert response.json()["ok"] is False


def test_invalid_json_is_rejected(client, setup):
    client.force_login(setup.staff_user)

    response = client.post(
        reverse("sport-complex-visit"),
        data="{",
        content_type="application/json",
    )

    assert response.status_code == 400
    assert response.json()["ok"] is False


def test_unknown_training_and_student_return_404(client, setup):
    client.force_login(setup.staff_user)

    response = client.post(
        reverse("sport-complex-visit"),
        data=json.dumps({"training_id": 999999, "student_id": setup.student_user.pk, "visited": True}),
        content_type="application/json",
    )
    assert response.status_code == 404

    response = client.post(
        reverse("sport-complex-visit"),
        data=json.dumps({"training_id": setup.training.pk, "student_id": 999999, "visited": True}),
        content_type="application/json",
    )
    assert response.status_code == 404


def test_endpoint_requires_access(client, setup):
    response = post_visit(client, setup.training, setup.student_user, True)
    assert response.status_code == 403

    client.force_login(setup.student_user)
    response = post_visit(client, setup.training, setup.student_user, True)
    assert response.status_code == 403
    assert not TrainingVisit.objects.exists()


def test_endpoint_rejects_non_post(client, setup):
    client.force_login(setup.staff_user)

    response = client.get(reverse("sport-complex-visit"))

    assert response.status_code == 405


def test_admin_student_page_shows_visit_history(client, setup):
    TrainingVisit.objects.create(student=setup.student_user.student, training=setup.training)
    client.force_login(setup.staff_user)

    response = client.get(reverse("admin:sport_student_change", args=[setup.student_user.pk]))
    content = response.content.decode()

    assert response.status_code == 200
    assert "Training visits" in content
    assert str(setup.training) in content
