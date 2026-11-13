from django.contrib import admin
from django.utils.html import format_html

from sport.models import Course

from .admin_site import site


@admin.register(Course, site=site)
class CourseAdmin(admin.ModelAdmin):
    autocomplete_fields = ("curator",)
    list_display = ("course", "curator", "curator_telegram_link")
    list_select_related = ("curator__user",)

    def save_model(self, request, obj, form, change):
        if obj.curator_telegram:
            obj.curator_telegram = obj.curator_telegram.strip().removeprefix("@")
        super().save_model(request, obj, form, change)

    def curator_telegram_link(self, obj: Course):
        if not obj.curator_telegram:
            return "—"
        telegram = obj.curator_telegram.removeprefix("@")
        return format_html(
            '<a href="https://t.me/{}" target="_blank" rel="noreferrer">@{}</a>',
            telegram,
            telegram,
        )

    curator_telegram_link.short_description = "curator telegram"
