import datetime as dtm
import json

from django.db.models import Prefetch, Q
from django.forms.utils import to_current_timezone
from django.http import HttpRequest, JsonResponse
from django.shortcuts import redirect, render

from config.settings import SPORT_COMPLEX_EMAIL
from sport.models import Student, Trainer, Training, TrainingCheckIn, TrainingVisit


def can_access_sport_complex(user):
    return user.is_authenticated and (user.is_staff or user.email == SPORT_COMPLEX_EMAIL)


def _format_person(user):
    return f"{user.get_full_name()} ({user.email})"


def _format_visit_time(visit):
    return to_current_timezone(visit.visited_at).strftime("%Y-%m-%d %H:%M:%S") if visit else None


def sport_complex_view(request, **kwargs):
    if not can_access_sport_complex(request.user):
        return redirect("/admin/login/?next=/sport-complex/")

    now = dtm.datetime.now(tz=dtm.UTC)
    today_end = dtm.datetime(now.year, now.month, now.day, 23, 59, 59, tzinfo=dtm.UTC)

    today_trainings = (
        Training.objects.filter(
            ~Q(group__sport=None),  # Do not show 'Self training', 'Extra sport events', 'Medical leave', etc. trainings
            start__lte=today_end,  # Starts today
            end__gte=now,  # And not finished yet
        )
        .order_by("start")
        .select_related(
            "group",
            "group__sport",
            "training_class",
        )
        .prefetch_related(
            Prefetch("group__trainers", queryset=Trainer.objects.select_related("user", "user__student")),
            "checkins__student__user",
            "group__always_allow_students__user",
            "visits",
        )
    )

    today_schedule_with_checkins = []
    for training in today_trainings:
        visits_by_student = {visit.student_id: visit for visit in training.visits.all()}
        checkins = list(training.checkins.all())
        always_allow_students = list(training.group.always_allow_students.all())
        always_allow_student_ids = {student.pk for student in always_allow_students}

        students_by_id = {}
        for checkin in checkins:
            student = checkin.student
            visit = visits_by_student.get(student.pk)
            students_by_id[student.pk] = {
                "id": student.pk,
                "name": _format_person(student.user),
                "visited": visit is not None,
                "visited_at": _format_visit_time(visit),
                "is_always_allow": student.pk in always_allow_student_ids,
            }
        for student in always_allow_students:
            if student.pk in students_by_id:
                students_by_id[student.pk]["is_always_allow"] = True
                continue
            visit = visits_by_student.get(student.pk)
            students_by_id[student.pk] = {
                "id": student.pk,
                "name": _format_person(student.user),
                "visited": visit is not None,
                "visited_at": _format_visit_time(visit),
                "is_always_allow": True,
            }

        trainers = []
        for trainer in training.group.trainers.all():
            student = getattr(trainer.user, "student", None)
            trainer_info = {
                "name": _format_person(trainer.user),
                "student_id": student.pk if student else None,
                "visited": False,
                "visited_at": None,
                "is_always_allow": False,
            }
            if student is not None:
                visit = visits_by_student.get(student.pk)
                trainer_info.update(
                    {
                        "visited": visit is not None,
                        "visited_at": _format_visit_time(visit),
                        "is_always_allow": student.pk in always_allow_student_ids,
                    }
                )
                # A trainer who is also a student is shown in the trainers list only.
                students_by_id.pop(student.pk, None)
            trainers.append(trainer_info)

        today_schedule_with_checkins.append(
            {
                "training_id": training.id,
                "title": training.group.to_frontend_name(),
                "location": training.training_class.name if training.training_class else "",
                "formatted_timerange": (
                    f"{to_current_timezone(training.start).time().strftime('%H:%M')}-"
                    f"{to_current_timezone(training.end).time().strftime('%H:%M')}"
                ),
                "trainers": sorted(trainers, key=lambda trainer: str(trainer["name"])),
                "students": sorted(students_by_id.values(), key=lambda student: str(student["name"])),
            }
        )

    return render(
        request,
        "sport_complex.html",
        context={
            "formatted_now": to_current_timezone(now).strftime("%Y-%m-%d %H:%M:%S"),
            "today_schedule_with_checkins": today_schedule_with_checkins,
        },
    )


def sport_complex_visit_view(request: HttpRequest, **kwargs) -> JsonResponse:
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Method not allowed"}, status=405)

    if not can_access_sport_complex(request.user):
        return JsonResponse({"ok": False, "error": "Forbidden"}, status=403)

    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "Invalid JSON"}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({"ok": False, "error": "Invalid request payload"}, status=400)

    training_id = payload.get("training_id")
    student_id = payload.get("student_id")
    visited = payload.get("visited")
    if type(training_id) is not int or type(student_id) is not int or not isinstance(visited, bool):
        return JsonResponse({"ok": False, "error": "Invalid request payload"}, status=400)

    now = dtm.datetime.now(tz=dtm.UTC)
    today_end = dtm.datetime(now.year, now.month, now.day, 23, 59, 59, tzinfo=dtm.UTC)

    try:
        training = Training.objects.select_related("group").get(pk=training_id)
    except Training.DoesNotExist:
        return JsonResponse({"ok": False, "error": "Training not found"}, status=404)

    if not (training.start <= today_end and training.end >= now):
        return JsonResponse({"ok": False, "error": "Training is not available for marking"}, status=400)

    try:
        student = Student.objects.select_related("user").get(pk=student_id)
    except Student.DoesNotExist:
        return JsonResponse({"ok": False, "error": "Student not found"}, status=404)

    is_expected = (
        TrainingCheckIn.objects.filter(training=training, student=student).exists()
        or training.group.always_allow_students.filter(pk=student.pk).exists()
        or training.group.trainers.filter(pk=student.pk).exists()
    )
    if not is_expected:
        return JsonResponse({"ok": False, "error": "Student is not expected at this training"}, status=400)

    if visited:
        visit, _ = TrainingVisit.objects.get_or_create(training=training, student=student)
        visited_at = visit.visited_at
    else:
        TrainingVisit.objects.filter(training=training, student=student).delete()
        visited_at = None

    return JsonResponse(
        {
            "ok": True,
            "visited": visited,
            "visited_at": visited_at.isoformat() if visited_at else None,
        }
    )
