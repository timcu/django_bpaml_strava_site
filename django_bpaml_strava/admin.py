from django.contrib import admin

from django_bpaml_strava.models import Activity, Challenge, User, UserChallenge

admin.site.register(Activity)
admin.site.register(Challenge)
admin.site.register(User)


@admin.register(UserChallenge)
class UserChallengeAdmin(admin.ModelAdmin):
    list_display = ["athlete", "challenge", "goal_duration", "goal_is_override", "cancel_time"]
    list_filter = ["challenge"]

    def save_model(self, request, obj, form, change):
        """A goal typed here is an override, unless the administrator also changed goal_is_override"""
        if "goal_duration" in form.changed_data and "goal_is_override" not in form.changed_data:
            obj.goal_is_override = obj.goal_duration is not None
        super().save_model(request, obj, form, change)
