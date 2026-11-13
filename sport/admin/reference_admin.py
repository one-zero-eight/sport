from admin_auto_filters.filters import AutocompleteFilter
from django import forms
from django.contrib import admin
from django.db.models import F
from django.urls import reverse
from django.utils.html import format_html

from sport.admin.admin_utils import DefaultFilterMixIn, custom_order_filter
from sport.models import Reference

from .admin_site import site


class StudentTextFilter(AutocompleteFilter):
    title = "student"
    field_name = "student"


class ReferenceAcceptRejectForm(forms.ModelForm):
    def clean_comment(self):
        if self.cleaned_data["hours"] == 0 and not self.cleaned_data["comment"]:
            raise forms.ValidationError("Please, specify reject reason in the comment field")
        return self.cleaned_data["comment"]

    class Meta:
        model = Reference
        fields = ("student", "semester", "hours", "comment")


@admin.register(Reference, site=site)
class ReferenceAdmin(DefaultFilterMixIn):
    semester_filter = "semester__id__exact"

    form = ReferenceAcceptRejectForm

    list_display = (
        "student",
        "semester",
        "image",
        "uploaded",
        "approval",
        "hours",
    )

    list_filter = (StudentTextFilter, ("semester", custom_order_filter(("-start",))), "approval")

    fields = (
        "student",
        "semester",
        ("start", "end"),
        "uploaded",
        "hours",
        "student_comment",
        "comment",
        "reference_image",
        "attendance_link",
    )

    readonly_fields = ("student", "semester", "uploaded", "reference_image", "attendance_link", "student_comment")

    def attendance_link(self, obj):
        change_url = reverse("admin:sport_attendance_change", args=(obj.attendance.pk,))
        return format_html('<a href="{}">{}</a>', change_url, obj.attendance)

    attendance_link.short_description = "Attendance"

    autocomplete_fields = ("student",)

    ordering = (F("approval").asc(nulls_first=True), "uploaded")  # ty: ignore[invalid-assignment]

    def save_model(self, request, obj, form, change):
        # Mark as approved or rejected
        obj.approval = obj.hours > 0
        super().save_model(request, obj, form, change)

    def reference_image(self, obj):
        return format_html('<a href="{}"><img style="width: 50%" src="{}" /></a>', obj.image.url, obj.image.url)

    reference_image.short_description = "Reference"
    reference_image.allow_tags = True

    class Media:
        pass
