from django.contrib import admin

from django_bpaml_strava.models import Activity, Event, User, UserEvent

admin.site.register(Activity)
admin.site.register(Event)
admin.site.register(User)
admin.site.register(UserEvent)
