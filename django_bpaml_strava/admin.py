from django.contrib import admin

from django_bpaml_strava.models import Activity, Challenge, User, UserChallenge

admin.site.register(Activity)
admin.site.register(Challenge)
admin.site.register(User)
admin.site.register(UserChallenge)
