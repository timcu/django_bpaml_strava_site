import datetime
import zoneinfo

from django.db import models
from django.contrib.auth.models import AbstractUser
from django.utils import timezone

from django_bpaml_strava.score_factors import ScoreFactors, recommended_score_factors, validate_score_factors

BASE_TZ = zoneinfo.ZoneInfo("Australia/Brisbane")
SATURDAY = 5  # datetime.date.weekday() value for Saturday


class User(AbstractUser):
    """
    Extends Django User class and provides extra field for parkrun_id
    Strava ID also required but will be handled by allauth[socialaccount]
    """
    # add extra fields to AbstractUser to make User
    # null=True means field can be empty in database
    # blank=True means field can be empty in django forms
    parkrun_id = models.BigIntegerField(null=True, blank=True)
    goal_duration = models.DurationField(default=None, null=True, blank=True)

    def __str__(self):
        return f"{self.email}<{self.first_name} {self.last_name}>"

# Need to define Activity second because it refers to User
class Activity(models.Model):
    athlete = models.ForeignKey(User, on_delete=models.CASCADE)
    activity_id = models.BigIntegerField(null=True)
    date = models.DateField("date of activity")
    start_time = models.DateTimeField("start date and time in UTC", null=True)
    start_time_local = models.DateTimeField("start date and time in local timezone", null=True, blank=True)
    timezone = models.CharField(max_length=200, default="UTC")
    title = models.CharField(max_length=200)
    location = models.CharField("Parkrun location", max_length=200)
    description = models.CharField(max_length=4000)
    parkrun_duration = models.DurationField(default=None, null=True, blank=True)
    strava_duration = models.DurationField(default=None, null=True, blank=True)
    distance = models.FloatField(default=0, null=True, blank=True)  # metres
    polyline = models.CharField(max_length=4000)
    parkrun_url = models.URLField("Parkrun results page for this location and day", max_length=200, blank=True, default="")
    volunteer_event = models.BigIntegerField("Event number volunteered at that parkrun location", null=True, blank=True)
    device_name = models.CharField(max_length=200, null=True, blank=True)
    strava_json = models.TextField(null=True, blank=True)

    def __str__(self):
        return self.title

    def get_fastest(self):
        """Return the fastest of parkrun duration or strava duration"""
        if self.parkrun_duration and self.strava_duration:
            return min(self.parkrun_duration, self.strava_duration)
        elif self.parkrun_duration:
            return self.parkrun_duration
        elif self.strava_duration:
            return self.strava_duration
        else:
            return None


class ParkrunEvent(models.Model):
    """
    Cached results page of one parkrun location on one day, used for finding volunteers and scoring influencers

    Parkrun shows the total runs of each finisher on the day the page is fetched, not on the day of the parkrun. So pages
    should be fetched soon after the parkrun, and if fetched again the original totals need to be kept.
    Only stores what is needed for scoring, so no names of people who are not in the challenge.
    """
    url = models.URLField(max_length=200, unique=True)
    location = models.CharField(max_length=200)
    event_number = models.IntegerField()
    date = models.DateField()
    results = models.JSONField("finishers, each with position, parkrunner_id and runs", default=list)
    volunteer_ids = models.JSONField("parkrun ids of volunteers", default=list, blank=True)
    fetched_time = models.DateTimeField("time in UTC when fetched from parkrun", default=timezone.now)

    class Meta:
        ordering = ["-date", "location"]

    def __str__(self):
        return f"{self.location} #{self.event_number} on {self.date:%d %b %Y}"


class Challenge(models.Model):
    """
    Each year is a new challenge with
        title (e.g. "Pythonator Challenge 2027"),
        earliest_time, latest_time for activities,
        score_factors_json to include all the factors which are used in scoring the challenge.
            Code should read them using the score_factors property which fills in defaults for missing factors
    """
    title = models.CharField(max_length=200)
    earliest_time = models.DateTimeField("earliest start date and time in UTC of first activity", null=True)
    latest_time = models.DateTimeField("latest start date and time in UTC of last activity", null=True)
    score_factors_json = models.JSONField(default=recommended_score_factors, validators=[validate_score_factors])

    def __str__(self):
        return self.title

    @property
    def score_factors(self) -> ScoreFactors:
        return ScoreFactors.from_dict(self.score_factors_json)

    @property
    def specified_score_factors(self) -> list[tuple[str, float, str]]:
        """(name, value, help_text) for each factor specified in this challenge, leaving out those using defaults"""
        return self.score_factors.with_help_texts(self.score_factors_json.keys())

    @property
    def first_date(self) -> datetime.date | None:
        """First day of challenge. None if challenge has no start"""
        return self.earliest_time and self.earliest_time.astimezone(BASE_TZ).date()

    @property
    def last_date(self) -> datetime.date | None:
        """Last day of challenge. None if challenge has no end. A challenge which ends at midnight does not include the next day"""
        return self.latest_time and (self.latest_time - datetime.timedelta(microseconds=1)).astimezone(BASE_TZ).date()

    @property
    def first_parkrun_date(self) -> datetime.date | None:
        """First Saturday in Brisbane on or after earliest_time. None if challenge has no start"""
        first_date = self.first_date
        return first_date and first_date + datetime.timedelta(days=(SATURDAY - first_date.weekday()) % 7)

    @property
    def last_parkrun_date(self) -> datetime.date | None:
        """Last Saturday in Brisbane on or before latest_time. None if challenge has no end"""
        last_date = self.last_date
        return last_date and last_date - datetime.timedelta(days=(last_date.weekday() - SATURDAY) % 7)

    @property
    def presentation_date(self) -> datetime.date | None:
        """One week after last_parkrun_date. None if challenge has no end"""
        last_parkrun_date = self.last_parkrun_date
        return last_parkrun_date and last_parkrun_date + datetime.timedelta(days=7)

    @staticmethod
    def open_filter() -> models.Q:
        """Select current and future challenges"""
        return models.Q(latest_time__isnull=True) | models.Q(latest_time__gt=timezone.now())

    def includes_date(self, date: datetime.date) -> bool:
        return ((self.first_date is None or self.first_date <= date)
                and (self.last_date is None or date <= self.last_date))

    def activity_filter(self, prefix: str = "") -> models.Q:
        """
        Select activities in this challenge by date, because parkrun results don't have a start time

        prefix: path to activity when filtering another model e.g. "user__activity__"
        """
        q = models.Q()
        if self.first_date is not None:
            q &= models.Q(**{f"{prefix}date__gte": self.first_date})
        if self.last_date is not None:
            q &= models.Q(**{f"{prefix}date__lte": self.last_date})
        return q


class UserChallenge(models.Model):
    """
    User specific details for each challenge, such as goal duration
    User is entered in the challenge if this record exists and cancel_time is empty.
    """
    athlete = models.ForeignKey(User, on_delete=models.CASCADE)
    challenge = models.ForeignKey(Challenge, on_delete=models.CASCADE)
    goal_duration = models.DurationField(default=None, null=True, blank=True)
    goal_is_override = models.BooleanField("goal was set by an administrator so don't calculate it", default=False)
    cancel_time = models.DateTimeField("time in UTC when athlete left the challenge", default=None, null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["athlete", "challenge"], name="unique_athlete_challenge"),
        ]

    def __str__(self):
        return f"{self.athlete} in {self.challenge}"
