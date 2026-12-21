from django.contrib import messages
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver

from django_bpaml_strava.goal import update_goals
from django_bpaml_strava.models import Challenge, UserChallenge


@receiver(user_logged_in)
def enter_open_challenges(sender, request, user, **kwargs):
    """
    Enter athlete in all current and future challenges. New users are also logged in when they sign up

    Athletes who have left a challenge still have a UserChallenge so they are not entered again
    """
    if not user.socialaccount_set.filter(provider="strava").exists():
        # e.g. administrator who is not an athlete
        return
    is_newly_entered = False
    for challenge in Challenge.objects.filter(Challenge.open_filter()):
        _, created = UserChallenge.objects.get_or_create(athlete=user, challenge=challenge)
        if created:
            is_newly_entered = True
            messages.info(request, f"You have been entered in {challenge.title}. "
                                   "Go to the challenge to update your details, or to leave the challenge", fail_silently=True)
    if is_newly_entered and user.parkrun_id is not None:
        update_goals(request, user)
