from django.contrib import messages
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver

from django_bpaml_strava.models import Event, UserEvent


@receiver(user_logged_in)
def enter_open_events(sender, request, user, **kwargs):
    """
    Enter athlete in all current and future events. New users are also logged in when they sign up

    Athletes who have left an event still have a UserEvent so they are not entered again
    """
    if not user.socialaccount_set.filter(provider="strava").exists():
        # e.g. administrator who is not an athlete
        return
    for event in Event.objects.filter(Event.open_filter()):
        _, created = UserEvent.objects.get_or_create(athlete=user, event=event)
        if created:
            messages.info(request, f"You have been entered in {event.title}. "
                                   "Go to the event to set your goal time, or to leave the event", fail_silently=True)
