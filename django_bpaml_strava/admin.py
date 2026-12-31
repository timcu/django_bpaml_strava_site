import requests
from django.contrib import admin, messages
from django.contrib.auth.admin import UserAdmin

from django_bpaml_strava.models import Activity, Challenge, ParkrunEvent, User, UserChallenge
from django_bpaml_strava.parkrun_events import refresh_parkrun_event

admin.site.register(Activity)
admin.site.register(Challenge)

@admin.register(User)
class CustomUserAdmin(UserAdmin):
    # Fields shown when editing an existing user
    fieldsets = UserAdmin.fieldsets + (
        ("Athlete Profile", {"fields": ("parkrun_id", "goal_duration")}),
    )

    # Fields shown when creating a new user
    add_fieldsets = UserAdmin.add_fieldsets + (
        ("Athlete Profile", {"fields": ("parkrun_id", "goal_duration")}),
    )

@admin.register(UserChallenge)
class UserChallengeAdmin(admin.ModelAdmin):
    list_display = ["athlete", "challenge", "goal_duration", "goal_is_override", "cancel_time"]
    list_filter = ["challenge"]

    def save_model(self, request, obj, form, change):
        """A goal typed here is an override, unless the administrator also changed goal_is_override"""
        if "goal_duration" in form.changed_data and "goal_is_override" not in form.changed_data:
            obj.goal_is_override = obj.goal_duration is not None
        super().save_model(request, obj, form, change)


@admin.register(ParkrunEvent)
class ParkrunEventAdmin(admin.ModelAdmin):
    """Cached parkrun results. If an event is deleted it will be fetched again when next needed"""
    list_display = ["location", "event_number", "date", "fetched_time"]
    list_filter = ["date"]
    search_fields = ["location", "event_number"]
    actions = ["refresh"]

    @admin.action(description="Fetch selected results again, keeping original numbers of runs", permissions=["change"])
    def refresh(self, request, queryset):
        for event in queryset:
            try:
                refresh_parkrun_event(request, event)
            except requests.exceptions.RequestException:
                return  # the fetcher has told the user
            except ValueError:
                messages.error(request, f"No parkrun results found at {event.url}")
            else:
                messages.info(request, f"Fetched {event}")
