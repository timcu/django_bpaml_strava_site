import datetime
from importlib import import_module
from unittest import mock

from allauth.socialaccount.models import SocialAccount
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from django_bpaml_strava import views
from django_bpaml_strava.models import Activity, BASE_TZ, Event, User, UserEvent
from django_bpaml_strava.score_factors import ScoreFactors, validate_score_factors
from django_bpaml_strava.scoring import score_for_athlete


class ScoreFactorsTests(SimpleTestCase):
    def test_new_event_uses_recommended_factors(self):
        self.assertEqual(Event().score_factors, ScoreFactors.recommended())

    def test_missing_factors_use_defaults(self):
        factors = Event(score_factors_json={"run": 7}).score_factors
        self.assertEqual(factors, ScoreFactors(run=7))
        self.assertEqual(factors.volunteer, 0)
        self.assertEqual(factors.maximum_runs, 8)

    def test_unknown_factor_is_ignored_when_reading(self):
        with self.assertLogs("django_bpaml_strava.score_factors", "WARNING"):
            self.assertEqual(ScoreFactors.from_dict({"retired": 5, "run": 7}), ScoreFactors(run=7))

    def test_validation(self):
        validate_score_factors(ScoreFactors.recommended().to_dict())
        validate_score_factors({})
        for bad in ([], {"volunter": 1}, {"run": "20"}, {"run": True}, {"maximum_runs": 0}, {"maximum_runs": 2.5}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                validate_score_factors(bad)


class ScoreForAthleteTests(SimpleTestCase):
    def setUp(self):
        self.activities = [
            Activity(date=datetime.date(2027, 1, 2) + datetime.timedelta(weeks=i), location="Here",
                     parkrun_duration=datetime.timedelta(minutes=30 - i))
            for i in range(4)
        ]

    def score(self, goal_minutes=None, **factors):
        goal = None if goal_minutes is None else datetime.timedelta(minutes=goal_minutes)
        return score_for_athlete(self.activities, goal, ScoreFactors(**factors))

    def test_only_supplied_factors_score(self):
        self.assertEqual(self.score()["total"], 0)
        self.assertEqual(self.score(run=10)["total"], 40)

    def test_maximum_runs(self):
        score = self.score(run=10, maximum_runs=3)
        self.assertEqual(score["num_run"], 3)
        self.assertEqual(score["total"], 30)

    def test_goal(self):
        self.assertEqual(self.score(27, goal=1, goal_bonus=30)["total"], 30)
        self.assertEqual(self.score(26, goal=1, goal_bonus=30)["total"], -60)
        self.assertEqual(self.score(None, goal=1, goal_bonus=30)["total"], 0)


def brisbane(*args):
    return datetime.datetime(*args, tzinfo=BASE_TZ)


class EventDatesTests(SimpleTestCase):
    def test_midnight_end_excludes_next_day(self):
        event = Event(earliest_time=brisbane(2027, 1, 1), latest_time=brisbane(2027, 4, 1))
        self.assertEqual((event.first_date, event.last_date), (datetime.date(2027, 1, 1), datetime.date(2027, 3, 31)))
        self.assertTrue(event.includes_date(datetime.date(2027, 3, 31)))
        self.assertFalse(event.includes_date(datetime.date(2027, 4, 1)))

    def test_open_ended(self):
        self.assertTrue(Event().includes_date(datetime.date(1999, 1, 1)))


class EventViewTests(TestCase):
    def setUp(self):
        self.event26 = self.create_event(2026, {"run": 10})
        self.event27 = self.create_event(2027, {"run": 1, "goal_bonus": 100})
        self.user = User.objects.create(username="a", email="a@example.com", first_name="Ann", is_superuser=True)
        SocialAccount.objects.create(user=self.user, provider="strava", uid="11")
        UserEvent.objects.create(athlete=self.user, event=self.event26, goal_duration=datetime.timedelta(minutes=20))
        UserEvent.objects.create(athlete=self.user, event=self.event27, goal_duration=datetime.timedelta(minutes=30))
        # 3 runs in 2026, 2 runs in 2027
        for i, date in enumerate([datetime.date(2026, 1, 3), datetime.date(2026, 1, 10), datetime.date(2026, 1, 17),
                                  datetime.date(2027, 1, 2), datetime.date(2027, 1, 9)]):
            Activity.objects.create(athlete=self.user, activity_id=i + 1, date=date, location="Here", volunteer_event=5,
                                    parkrun_duration=datetime.timedelta(minutes=25))
        self.client.force_login(self.user, backend="django.contrib.auth.backends.ModelBackend")

    @staticmethod
    def create_event(year, factors):
        return Event.objects.create(title=f"Challenge {year}", earliest_time=brisbane(year, 1, 1),
                                    latest_time=brisbane(year, 4, 1), score_factors_json=factors)

    def get(self, name, event, *args):
        return self.client.get(reverse(name, args=[event.id, *args]))

    def test_athlete_can_only_enter_once(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            UserEvent.objects.create(athlete=self.user, event=self.event26)

    def test_scores_use_factors_dates_and_goal_of_event(self):
        for event, total in ((self.event26, 30), (self.event27, 102)):
            athletes = self.get("athletes-scores", event).context["athletes"]
            self.assertEqual([a.score["total"] for a in athletes], [total])

    def test_index_counts_only_event(self):
        for event, count, minutes in ((self.event26, 3, 20), (self.event27, 2, 30)):
            athletes = self.get("index", event).context["athletes"]
            self.assertEqual([a.volunteered for a in athletes], [count])
            self.assertEqual(athletes[0].goal_duration, datetime.timedelta(minutes=minutes))

    def test_index_excludes_athletes_not_entered(self):
        UserEvent.objects.filter(event=self.event27).delete()
        self.assertEqual(len(self.get("index", self.event27).context["athletes"]), 0)

    def test_pages_load(self):
        for url in (reverse("events"), reverse("member-edit"), "/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        for name, *args in (["index"], ["event-member-edit"], ["athletes-scores"], ["athlete", "11"],
                            ["view-activities", 11], ["view-athlete-chart", 11], ["view-activity-map", 11, 4],
                            ["volunteer", 11]):
            with self.subTest(name):
                self.assertContains(self.get(name, self.event27, *args), "Challenge 2027")

    def test_unknown_event(self):
        self.assertEqual(self.client.get(reverse("index", args=[999])).status_code, 404)

    def test_chart_without_runs_redirects(self):
        Activity.objects.filter(date__year=2027).delete()
        self.assertRedirects(self.get("view-athlete-chart", self.event27, 11),
                             reverse("view-activities", args=[self.event27.id, 11]))

    def test_delete_activities_keeps_other_events(self):
        for name, *args in (["delete-activities", 11], ["delete-activities-all"]):
            with self.subTest(name), transaction.atomic():
                self.get(name, self.event27, *args)
                self.assertEqual(Activity.objects.filter(date__year=2027).count(), 0)
                self.assertEqual(Activity.objects.filter(date__year=2026).count(), 3)
                transaction.set_rollback(True)

    def test_member_form_enters_event(self):
        event = self.create_event(2028, {})
        data = {"first-name": "Ann", "last-name": "B", "parkrun-id": "7", "goal-minutes": "24", "goal-seconds": "30"}
        for _ in range(2):  # second save updates
            self.client.post(reverse("event-member-edit", args=[event.id]), data)
        self.assertEqual(UserEvent.objects.get(event=event).goal_duration, datetime.timedelta(minutes=24, seconds=30))
        self.client.post(reverse("event-member-edit", args=[event.id]), data | {"goal-minutes": ""})
        self.assertIsNone(UserEvent.objects.get(event=event).goal_duration)

    def test_member_form_without_event(self):
        self.client.post(reverse("member-edit"), {"first-name": "Zoe", "parkrun-id": ""})
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Zoe")
        self.assertEqual(UserEvent.objects.count(), 2)

    @mock.patch.object(views, "fetch_strava_token")
    @mock.patch.object(views.requests, "get")
    def test_strava_fetch_uses_event_dates_and_all_pages(self, get, _token):
        calls = []

        def respond(url, headers, params):
            calls.append(dict(params))
            return mock.Mock(ok=True, json=lambda: [{"id": 1}] * (200 if params["page"] == 1 else 3))

        get.side_effect = respond
        self.assertEqual(len(views.fetch_activities_from_strava("11", self.event27)), 203)
        self.assertEqual([c["page"] for c in calls], [1, 2])
        self.assertEqual(calls[0]["after"], int(brisbane(2027, 1, 1).timestamp()))
        self.assertEqual(calls[0]["before"], int(brisbane(2027, 4, 1).timestamp()))

    @mock.patch.object(views.requests, "get")
    def test_parkrun_fetch_uses_event_dates(self, get):
        self.user.parkrun_id = 7
        self.user.save()
        rows = "".join(f"<tr><td>New Farm</td><td>{d}</td><td>1</td><td>1</td><td>24:00</td></tr>"
                       for d in ("16/01/2027", "24/01/2026", "03/04/2027"))
        get.return_value = mock.Mock(
            content=f"<table><caption>All  Results</caption><tbody>{rows}</tbody></table>".encode())
        self.get("save-parkruns", self.event27, 11)
        self.assertEqual(list(Activity.objects.filter(location="New Farm").values_list("date", flat=True)),
                         [datetime.date(2027, 1, 16)])


class Event2026MigrationTests(TestCase):
    migration = import_module("django_bpaml_strava.migrations.0009_create_event_2026")

    def test_enters_listed_athletes_with_existing_goals(self):
        goal = datetime.timedelta(minutes=24)
        for username, last_name, provider, goal_duration in (
                ("goal", "A", "strava", goal), ("no goal", "B", "strava", None),
                ("unused", "DON'T USE", "strava", goal), ("other", "C", "google", goal)):
            user = User.objects.create(username=username, last_name=last_name, goal_duration=goal_duration)
            SocialAccount.objects.create(user=user, provider=provider, uid=username)
        self.migration.create_event(apps, None)
        event = Event.objects.get()
        event.full_clean()
        self.assertEqual((event.first_date, event.last_date), (datetime.date(2026, 1, 1), datetime.date(2026, 3, 31)))
        self.assertEqual(dict(UserEvent.objects.values_list("athlete__username", "goal_duration")),
                         {"goal": goal, "no goal": None})

    def test_new_installation_has_no_event(self):
        self.migration.create_event(apps, None)
        self.assertFalse(Event.objects.exists())
