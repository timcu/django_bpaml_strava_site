import datetime

from django.db import migrations

TITLE = "Pythonator challenge 2026"
# 1 January to 31 March 2026 inclusive in Brisbane (UTC+10)
EARLIEST_TIME = datetime.datetime(2025, 12, 31, 14, tzinfo=datetime.timezone.utc)
LATEST_TIME = datetime.datetime(2026, 3, 31, 14, tzinfo=datetime.timezone.utc)
# The factors which were hard coded in 2026. Not read from ScoreFactors so that these results never change
SCORE_FACTORS = {
    "slowdown": 1,
    "run": 20,
    "volunteer": 50,
    "sandbagging": 100,
    "straight": 15,
    "deviant": 0.2,
    "strava": 0,
    "location": 5,
    "negative_split": 3,
    "goal": 1,
    "goal_bonus": 30,
    "maximum_runs": 8,
    "influencer": 0,  # did not exist in 2026
}


def create_challenge(apps, schema_editor):
    """Create the 2026 challenge and enter every athlete who was listed before there were challenges"""
    User = apps.get_model("django_bpaml_strava", "User")
    Challenge = apps.get_model("django_bpaml_strava", "Challenge")
    UserChallenge = apps.get_model("django_bpaml_strava", "UserChallenge")
    athletes = User.objects.filter(
        socialaccount__provider="strava"
    ).exclude(
        last_name="DON'T USE"
    ).distinct()
    if not athletes.exists():
        # New installation
        return
    challenge = Challenge.objects.create(title=TITLE, earliest_time=EARLIEST_TIME, latest_time=LATEST_TIME,
                                         score_factors_json=SCORE_FACTORS)
    UserChallenge.objects.bulk_create(
        UserChallenge(athlete=athlete, challenge=challenge, goal_duration=athlete.goal_duration) for athlete in athletes
    )


def delete_challenge(apps, schema_editor):
    Challenge = apps.get_model("django_bpaml_strava", "Challenge")
    Challenge.objects.filter(title=TITLE, earliest_time=EARLIEST_TIME).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('django_bpaml_strava', '0008_challenge_userchallenge'),
        ('socialaccount', '0001_initial'),
    ]

    operations = [
        migrations.RunPython(create_challenge, delete_challenge),
    ]
