from django.contrib import admin
from rangefilter.filters import DateRangeFilter

from sport.models import TrainingVisit

from .admin_site import site


@admin.register(TrainingVisit, site=site)
class TrainingVisitAdmin(admin.ModelAdmin):
    autocomplete_fields = ("student", "training")
    list_display = ("student", "training", "visited_at")
    list_filter = (
        ("visited_at", DateRangeFilter),
        "training__group__sport",
    )
    list_select_related = (
        "student__user",
        "training__group",
        "training__group__semester",
        "training__group__sport",
    )
    readonly_fields = ("visited_at",)
    ordering = ("-visited_at",)
    search_fields = (
        "student__user__first_name",
        "student__user__last_name",
        "student__user__email",
        "training__group__name",
        "training__group__sport__name",
    )
