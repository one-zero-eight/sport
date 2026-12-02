from django.contrib import admin
from django.contrib.auth import get_user_model
from django.db.models import F, ForeignKey, IntegerField
from django.db.models.expressions import ExpressionWrapper, OuterRef
from django.db.models.functions import Coalesce
from django.utils.html import format_html, format_html_join
from hijack.contrib.admin import HijackUserAdminMixin
from import_export import fields, resources
from import_export.admin import ExportActionMixin, ImportExportActionModelAdmin
from import_export.results import RowResult
from import_export.widgets import ForeignKeyWidget

from api_v1.crud import SumSubquery, get_ongoing_semester
from sport.models import (
    Attendance,
    Debt,
    Enroll,
    FitnessTestResult,
    MedicalGroup,
    Sport,
    Student,
    StudentStatus,
)
from sport.signals import get_or_create_student_group

from .admin_inlines import (
    AddAttendanceInline,
    ViewAttendanceInline,
    ViewMedicalGroupHistoryInline,
    ViewTrainingVisitInline,
)
from .admin_site import site
from .admin_utils import DefaultFilterMixIn, user__role


class CollapsedViewAttendanceInline(ViewAttendanceInline):
    classes = ("collapse",)


class CollapsedAddAttendanceInline(AddAttendanceInline):
    classes = ("collapse",)


class FitnessTestExcerciseInline(admin.TabularInline):
    model = FitnessTestResult
    extra = 0
    classes = ("collapse",)

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "semester":
            kwargs["initial"] = get_ongoing_semester()
            return db_field.formfield(**kwargs)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class HoursFilter(admin.SimpleListFilter):
    title = "hours"
    parameter_name = "hours"

    def lookups(self, request, model_admin):
        return (
            ("less", "Less -60"),
            ("-31", "From -60 to -31"),
            ("-1", "From -30 to -1"),
            ("29", "From 0 to 29"),
            ("more", "More 30"),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value == "less":
            return queryset.filter(complex_hours__lt=-60)
        if value == "-31":
            return queryset.filter(complex_hours__lt=-30).filter(complex_hours__gte=-60)
        if value == "-1":
            return queryset.filter(complex_hours__lt=0).filter(complex_hours__gte=-30)
        if value == "29":
            return queryset.filter(complex_hours__lt=30).filter(complex_hours__gte=0)
        elif value == "more":
            return queryset.filter(complex_hours__gte=30)
        return queryset


class StudentResource(resources.ModelResource):
    medical_group = fields.Field(
        column_name="medical_group",
        attribute="medical_group",
        widget=ForeignKeyWidget(MedicalGroup, "name"),
    )

    student_status = fields.Field(
        column_name="student_status",
        attribute="student_status",
        widget=ForeignKeyWidget(StudentStatus, "name"),
    )

    sport = fields.Field(
        column_name="sport",
        attribute="sport",
        widget=ForeignKeyWidget(Sport, "name"),
    )

    complex_hours = fields.Field(attribute="complex_hours", readonly=True)

    def get_or_init_instance(self, instance_loader, row):
        student_group = get_or_create_student_group()
        user_model = get_user_model()
        user, _ = user_model.objects.get_or_create(
            email=row["email"],
            defaults={
                "first_name": row.get("first_name"),
                "last_name": row.get("last_name"),
            },
        )

        student_model_fields = [f.name for f in Student._meta.fields if not isinstance(f, ForeignKey)]

        student_import_fields = row.keys() & student_model_fields

        student, student_created = Student.objects.get_or_create(
            user=user, defaults={key: row[key] for key in student_import_fields}
        )
        if student_created:
            user.groups.add(student_group)

        return student, student_created

    class Meta:
        model = Student
        fields = (
            "user",
            "user__email",
            "user__first_name",
            "user__last_name",
            "enrollment_year",
            "course",
            "has_QR",
            "telegram",
            "is_online",
            "medical_group",
            "gender",
            "student_status",
            "is_college",
            "sport",
            "complex_hours",
        )
        export_order = (
            "user",
            "user__email",
            "user__first_name",
            "user__last_name",
            "enrollment_year",
            "course",
            "has_QR",
            "medical_group",
            "student_status",
            "is_online",
            "sport",
            "complex_hours",
            "telegram",
            "is_college",
        )
        import_id_fields = ("user",)
        skip_unchanged = False
        report_skipped = True
        raise_errors = False

    def before_import(self, dataset, **kwargs):
        if "user" not in dataset.headers:
            # Add field for user id if not present
            dataset.headers.append("user")
        super().before_import(dataset, **kwargs)

    def before_import_row(self, row, **kwargs):
        if not row.get("user") and row.get("email"):
            # Find student ID by email
            user_model = get_user_model()
            try:
                user = user_model.objects.get(email=row.get("email"))
                row["user"] = user.pk
            except user_model.DoesNotExist:
                pass

    def import_row(self, row, instance_loader, **kwargs):
        # overriding import_row to ignore errors and skip rows that fail to import
        # without failing the entire import
        import_result = super().import_row(row, instance_loader, **kwargs)
        if import_result.import_type == RowResult.IMPORT_TYPE_ERROR:
            # Copy the values to display in the preview report
            import_result.diff = [
                None,
                row.get("email"),
                row.get("first_name"),
                row.get("last_name"),
                row.get("enrollment_year"),
                row.get("course"),
                row.get("has_QR"),
                row.get("telegram"),
                row.get("is_online"),
                row.get("medical_group"),
                row.get("gender"),
                row.get("student_status"),
                row.get("is_college"),
            ]
            # Add a column with the error message
            import_result.diff.append(
                format_html(
                    "Errors:<ul>{}</ul>",
                    format_html_join("", "<li>{}</li>", ((err.error,) for err in import_result.errors)),
                )
            )
            # clear errors and mark the record to skip
            import_result.errors = []
            import_result.import_type = RowResult.IMPORT_TYPE_SKIP

        return import_result


@admin.register(Student, site=site)
class StudentAdmin(HijackUserAdminMixin, ImportExportActionModelAdmin, DefaultFilterMixIn):
    default_filters = ["student_status__id__exact=0"]
    resource_class = StudentResource

    def get_fields(self, request, obj=None):
        if obj is None:
            return (
                "user",
                "medical_group",
                "enrollment_year",
                "course",
                "student_status",
                "telegram",
            )
        return (
            "user",
            "gender",
            "has_QR",
            "is_online",
            "medical_group",
            "is_college",
            "enrollment_year",
            "course",
            "sport",
            "student_status",
            "telegram" if obj.telegram is None or len(obj.telegram) == 0 else ("telegram", "write_to_telegram"),
            "comment",
        )

    autocomplete_fields = ("user",)

    search_fields = (
        "user__first_name",
        "user__last_name",
        "user__email",
        "telegram",
    )

    list_filter = (
        "is_college",
        "course",
        "enrollment_year",
        "is_online",
        "medical_group",
        "student_status",
        "sport",
        "has_QR",
        HoursFilter,
    )

    list_display = (
        "__str__",
        "is_college",
        user__role,
        "has_QR",
        "is_online",
        "course",
        "medical_group",
        "sport",
        "complex_hours",
        "student_status",
        "write_to_telegram",
    )

    readonly_fields = (
        "is_college",
        "write_to_telegram",
    )

    def write_to_telegram(self, obj):
        return (
            None
            if obj.telegram is None
            else format_html('<a target="_blank" href="https://t.me/{}">{}</a>', obj.telegram[1:], obj.telegram)
        )

    def complex_hours(self, obj: Student):
        return obj.complex_hours

    complex_hours.admin_order_field = "complex_hours"

    ordering = ("user__first_name", "user__last_name")

    inlines = (
        ViewMedicalGroupHistoryInline,
        CollapsedViewAttendanceInline,
        CollapsedAddAttendanceInline,
        FitnessTestExcerciseInline,
        ViewTrainingVisitInline,
    )

    # https://stackoverflow.com/a/66730984
    def change_view(self, request, object_id, form_url="", extra_context=None):
        try:
            obj = self.model.objects.get(pk=object_id)
        except self.model.DoesNotExist:
            pass
        else:
            if obj.medical_group.name == "Medical checkup not passed":
                self.inlines = (CollapsedViewAttendanceInline, ViewTrainingVisitInline)  # ty: ignore[invalid-attribute-access]
        return super().change_view(request, object_id, form_url, extra_context)

    def get_queryset(self, request):
        qs = super().get_queryset(request)

        qs = qs.annotate(
            _debt=Coalesce(
                SumSubquery(
                    Debt.objects.filter(semester_id=get_ongoing_semester().pk, student_id=OuterRef("pk")), "debt"
                ),
                0,
            )
        )
        qs = qs.annotate(
            _ongoing_semester_hours=Coalesce(
                SumSubquery(
                    Attendance.objects.filter(
                        training__group__semester_id=get_ongoing_semester().pk, student_id=OuterRef("pk")
                    ),
                    "hours",
                ),
                0,
            )
        )
        qs = qs.annotate(
            complex_hours=ExpressionWrapper(F("_ongoing_semester_hours") - F("_debt"), output_field=IntegerField())
        )

        return qs

    def get_hijack_user(self, obj):
        return obj.user

    def delete_sport(self, request, queryset):
        queryset.update(sport=None)
        Enroll.objects.filter(student__in=queryset, group__semester=get_ongoing_semester()).delete()

    delete_sport.short_description = "Deselect sport type and group"

    def increase_course(self, request, queryset):
        queryset.filter(student_status_id=0, course__gte=4).update(course=None, student_status_id=3)
        queryset.filter(student_status_id=0, course__lte=3).update(course=F("course") + 1)

    actions = [ExportActionMixin.export_admin_action, delete_sport, increase_course]  # ty: ignore[invalid-assignment]

    list_select_related = (
        "user",
        "medical_group",
    )

    class Media:
        js = ("admin/js/admin/CopyEmail.js",)
