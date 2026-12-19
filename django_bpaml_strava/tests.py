import datetime
from importlib import import_module
from unittest import mock

from allauth.socialaccount.models import SocialAccount
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from django_bpaml_strava import views
from django_bpaml_strava.models import Activity, BASE_TZ, Challenge, User, UserChallenge
from django_bpaml_strava.score_factors import ScoreFactors, validate_score_factors
from django_bpaml_strava.scoring import score_for_athlete


class ScoreFactorsTests(SimpleTestCase):
    def test_new_challenge_uses_recommended_factors(self):
        self.assertEqual(Challenge().score_factors, ScoreFactors.recommended())

    def test_missing_factors_use_defaults(self):
        factors = Challenge(score_factors_json={"run": 7}).score_factors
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


class ChallengeDatesTests(SimpleTestCase):
    def test_midnight_end_excludes_next_day(self):
        challenge = Challenge(earliest_time=brisbane(2027, 1, 1), latest_time=brisbane(2027, 4, 1))
        self.assertEqual((challenge.first_date, challenge.last_date), (datetime.date(2027, 1, 1), datetime.date(2027, 3, 31)))
        self.assertTrue(challenge.includes_date(datetime.date(2027, 3, 31)))
        self.assertFalse(challenge.includes_date(datetime.date(2027, 4, 1)))

    def test_open_ended(self):
        self.assertTrue(Challenge().includes_date(datetime.date(1999, 1, 1)))


class ChallengeViewTests(TestCase):
    def setUp(self):
        self.challenge26 = self.create_challenge(2026, {"run": 10})
        self.challenge27 = self.create_challenge(2027, {"run": 1, "goal_bonus": 100})
        self.user = User.objects.create(username="a", email="a@example.com", first_name="Ann", is_superuser=True)
        SocialAccount.objects.create(user=self.user, provider="strava", uid="11")
        UserChallenge.objects.create(athlete=self.user, challenge=self.challenge26, goal_duration=datetime.timedelta(minutes=20))
        UserChallenge.objects.create(athlete=self.user, challenge=self.challenge27, goal_duration=datetime.timedelta(minutes=30))
        # 3 runs in 2026, 2 runs in 2027
        for i, date in enumerate([datetime.date(2026, 1, 3), datetime.date(2026, 1, 10), datetime.date(2026, 1, 17),
                                  datetime.date(2027, 1, 2), datetime.date(2027, 1, 9)]):
            Activity.objects.create(athlete=self.user, activity_id=i + 1, date=date, location="Here", volunteer_event=5,
                                    parkrun_duration=datetime.timedelta(minutes=25))
        self.client.force_login(self.user, backend="django.contrib.auth.backends.ModelBackend")

    @staticmethod
    def create_challenge(year, factors):
        return Challenge.objects.create(title=f"Challenge {year}", earliest_time=brisbane(year, 1, 1),
                                        latest_time=brisbane(year, 4, 1), score_factors_json=factors)

    def get(self, name, challenge, *args):
        return self.client.get(reverse(name, args=[challenge.id, *args]))

    def test_athlete_can_only_enter_once(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            UserChallenge.objects.create(athlete=self.user, challenge=self.challenge26)

    def test_scores_use_factors_dates_and_goal_of_challenge(self):
        for challenge, total in ((self.challenge26, 30), (self.challenge27, 102)):
            athletes = self.get("athletes-scores", challenge).context["athletes"]
            self.assertEqual([a.score["total"] for a in athletes], [total])

    def test_index_counts_only_challenge(self):
        for challenge, count, minutes in ((self.challenge26, 3, 20), (self.challenge27, 2, 30)):
            athletes = self.get("index", challenge).context["athletes"]
            self.assertEqual([a.volunteered for a in athletes], [count])
            self.assertEqual(athletes[0].goal_duration, datetime.timedelta(minutes=minutes))

    def test_index_excludes_athletes_not_entered(self):
        UserChallenge.objects.filter(challenge=self.challenge27).delete()
        self.assertEqual(len(self.get("index", self.challenge27).context["athletes"]), 0)

    def test_pages_load(self):
        for url in (reverse("challenges"), reverse("member-edit"), "/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        for name, *args in (["index"], ["challenge-member-edit"], ["athletes-scores"], ["athlete", "11"],
                            ["view-activities", 11], ["view-athlete-chart", 11], ["view-activity-map", 11, 4],
                            ["volunteer", 11]):
            with self.subTest(name):
                self.assertContains(self.get(name, self.challenge27, *args), "Challenge 2027")

    def test_unknown_challenge(self):
        self.assertEqual(self.client.get(reverse("index", args=[999])).status_code, 404)

    def test_chart_without_runs_redirects(self):
        Activity.objects.filter(date__year=2027).delete()
        self.assertRedirects(self.get("view-athlete-chart", self.challenge27, 11),
                             reverse("view-activities", args=[self.challenge27.id, 11]))

    def test_delete_activities_keeps_other_challenges(self):
        for name, *args in (["delete-activities", 11], ["delete-activities-all"]):
            with self.subTest(name), transaction.atomic():
                self.client.post(reverse(name, args=[self.challenge27.id, *args]))
                self.assertEqual(Activity.objects.filter(date__year=2027).count(), 0)
                self.assertEqual(Activity.objects.filter(date__year=2026).count(), 3)
                transaction.set_rollback(True)

    def test_member_form_enters_challenge(self):
        challenge = self.create_challenge(2028, {})
        data = {"first-name": "Ann", "last-name": "B", "parkrun-id": "7", "goal-minutes": "24", "goal-seconds": "30"}
        for _ in range(2):  # second save updates
            self.client.post(reverse("challenge-member-edit", args=[challenge.id]), data)
        self.assertEqual(UserChallenge.objects.get(challenge=challenge).goal_duration, datetime.timedelta(minutes=24, seconds=30))
        self.client.post(reverse("challenge-member-edit", args=[challenge.id]), data | {"goal-minutes": ""})
        self.assertIsNone(UserChallenge.objects.get(challenge=challenge).goal_duration)

    def test_member_form_without_challenge(self):
        self.client.post(reverse("member-edit"), {"first-name": "Zoe", "parkrun-id": ""})
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Zoe")
        self.assertEqual(UserChallenge.objects.count(), 2)

    @mock.patch("django_bpaml_strava.views.fetch_strava_token")
    @mock.patch("requests.get")
    def test_strava_fetch_uses_challenge_dates_and_all_pages(self, get, _token):
        calls = []

        def respond(*_args, params, **_kwargs):
            calls.append(dict(params))
            return mock.Mock(ok=True, json=lambda: [{"id": 1}] * (200 if params["page"] == 1 else 3))

        get.side_effect = respond
        self.assertEqual(len(views.fetch_activities_from_strava("11", self.challenge27)), 203)
        self.assertEqual([c["page"] for c in calls], [1, 2])
        self.assertEqual(calls[0]["after"], int(brisbane(2027, 1, 1).timestamp()))
        self.assertEqual(calls[0]["before"], int(brisbane(2027, 4, 1).timestamp()))

    @mock.patch("requests.get")
    def test_volunteer_claim(self, get):
        self.user.parkrun_id = 7
        self.user.save()
        get.return_value = mock.Mock(content=b"""
            <div class="Results-header"><h1>New Farm parkrun</h1>
                <span class="format-date">2027-01-16</span><span>#300</span></div>
            <div id="content"><table class="Volunteers-table"><a href="/parkrunner/7">Ann</a></table></div>""")
        response = self.client.post(reverse("volunteer", args=[self.challenge27.id, 11]),
                                    {"volunteer-location": "New Farm", "volunteer-event": "300"})
        self.assertRedirects(response, reverse("view-activities", args=[self.challenge27.id, 11]))
        self.assertEqual(get.call_args.args[0], "https://www.parkrun.com.au/newfarm/results/300/")
        activity = Activity.objects.get(date=datetime.date(2027, 1, 16))
        self.assertEqual((activity.location, activity.volunteer_event), ("New Farm", 300))

    @mock.patch("requests.get")
    def test_parkrun_fetch_uses_challenge_dates(self, get):
        self.user.parkrun_id = 7
        self.user.save()
        rows = "".join(f"<tr><td>New Farm</td><td>{d}</td><td>1</td><td>1</td><td>24:00</td></tr>"
                       for d in ("16/01/2027", "24/01/2026", "03/04/2027"))
        get.return_value = mock.Mock(
            content=f"<table><caption>All  Results</caption><tbody>{rows}</tbody></table>".encode())
        self.get("save-parkruns", self.challenge27, 11)
        self.assertEqual(list(Activity.objects.filter(location="New Farm").values_list("date", flat=True)),
                         [datetime.date(2027, 1, 16)])


class Challenge2026MigrationTests(TestCase):
    migration = import_module("django_bpaml_strava.migrations.0009_create_challenge_2026")

    def test_enters_listed_athletes_with_existing_goals(self):
        goal = datetime.timedelta(minutes=24)
        for username, last_name, provider, goal_duration in (
                ("goal", "A", "strava", goal), ("no goal", "B", "strava", None),
                ("unused", "DON'T USE", "strava", goal), ("other", "C", "google", goal)):
            user = User.objects.create(username=username, last_name=last_name, goal_duration=goal_duration)
            SocialAccount.objects.create(user=user, provider=provider, uid=username)
        self.migration.create_challenge(apps, None)
        challenge = Challenge.objects.get()
        challenge.full_clean()
        self.assertEqual((challenge.first_date, challenge.last_date), (datetime.date(2026, 1, 1), datetime.date(2026, 3, 31)))
        self.assertEqual(dict(UserChallenge.objects.values_list("athlete__username", "goal_duration")),
                         {"goal": goal, "no goal": None})

    def test_new_installation_has_no_challenge(self):
        self.migration.create_challenge(apps, None)
        self.assertFalse(Challenge.objects.exists())


BACKEND = "django.contrib.auth.backends.ModelBackend"


class PermissionTests(TestCase):
    def setUp(self):
        self.challenge = Challenge.objects.create(title="Open")
        self.owner, self.other = (self.create_athlete(name, uid) for name, uid in (("owner", "11"), ("other", "22")))
        self.activity = Activity.objects.create(athlete=self.owner, activity_id=5, date=datetime.date(2027, 1, 2),
                                                parkrun_duration=datetime.timedelta(minutes=25))

    @staticmethod
    def create_athlete(username, uid, **kwargs):
        user = User.objects.create(username=username, email=f"{username}@example.com", **kwargs)
        SocialAccount.objects.create(user=user, provider="strava", uid=uid)
        return user

    def url(self, name, *args):
        return reverse(name, args=[self.challenge.id, *args])

    @mock.patch("django_bpaml_strava.views.fetch_strava_token")
    @mock.patch("requests.get")
    def test_other_athlete_is_forbidden(self, get, token):
        self.client.force_login(self.other, backend=BACKEND)
        for name, *args in (["delete-activity", 11, 5], ["delete-activities", 11], ["save-activity", 11, 9],
                            ["save-activities", 11], ["save-parkruns", 11], ["volunteer", 11],
                            ["calculate-deviation", 11], ["view-unsaved-activities-available-on-strava", 11]):
            for method in (self.client.get, self.client.post):
                with self.subTest(name, method=method.__name__):
                    self.assertEqual(method(self.url(name, *args)).status_code, 403)
        self.client.get(self.url("calculate-deviations-all"))
        self.client.post(self.url("delete-activities-all"))
        get.assert_not_called()
        token.assert_not_called()
        self.assertTrue(Activity.objects.filter(pk=self.activity.pk).exists())

    def test_anonymous_is_sent_to_login(self):
        self.assertEqual(self.client.post(self.url("delete-activities", 11)).status_code, 302)
        self.assertTrue(Activity.objects.exists())

    def test_owner_and_administrators_can_delete(self):
        staff = User.objects.create(username="staff", email="s@example.com", is_staff=True)
        superuser = User.objects.create(username="super", email="su@example.com", is_superuser=True)
        for user in (self.owner, staff, superuser):
            with self.subTest(user.username), transaction.atomic():
                self.client.force_login(user, backend=BACKEND)
                self.client.post(self.url("delete-activity", 11, 5))
                self.assertFalse(Activity.objects.exists())
                transaction.set_rollback(True)

    def test_visiting_delete_link_does_not_delete(self):
        self.client.force_login(self.owner, backend=BACKEND)
        for name, *args in (["delete-activity", 11, 5], ["delete-activities", 11], ["delete-activities-all"]):
            self.assertEqual(self.client.get(self.url(name, *args)).status_code, 405)
        self.assertTrue(Activity.objects.exists())

    def test_change_links_hidden_from_others(self):
        delete_url = self.url("delete-activity", 11, 5)
        self.client.force_login(self.other, backend=BACKEND)
        self.assertNotContains(self.client.get(self.url("view-activities", 11)), delete_url)
        self.client.force_login(self.owner, backend=BACKEND)
        self.assertContains(self.client.get(self.url("view-activities", 11)), delete_url)


class ChallengeEntryTests(TestCase):
    def setUp(self):
        now = timezone.now()
        day = datetime.timedelta(days=1)
        self.past = Challenge.objects.create(title="Past", earliest_time=now - 2 * day, latest_time=now - day)
        self.current = Challenge.objects.create(title="Current", earliest_time=now - day, latest_time=now + day)
        self.future = Challenge.objects.create(title="Future", earliest_time=now + day, latest_time=now + 2 * day)
        self.user = PermissionTests.create_athlete("a", "11")

    def login(self):
        self.client.force_login(self.user, backend=BACKEND)

    def entered(self):
        return set(UserChallenge.objects.filter(athlete=self.user, cancel_time=None).values_list("challenge__title", flat=True))

    def listed(self):
        return len(self.client.get(reverse("index", args=[self.current.id])).context["athletes"])

    def test_login_enters_current_and_future_challenges(self):
        self.login()
        self.assertEqual(self.entered(), {"Current", "Future"})
        Challenge.objects.create(title="New")
        self.login()
        self.assertEqual(self.entered(), {"Current", "Future", "New"})

    def test_user_without_strava_is_not_entered(self):
        SocialAccount.objects.all().delete()
        self.login()
        self.assertEqual(self.entered(), set())

    def test_login_keeps_goal(self):
        goal = datetime.timedelta(minutes=24)
        UserChallenge.objects.create(athlete=self.user, challenge=self.current, goal_duration=goal)
        self.login()
        self.assertEqual(UserChallenge.objects.get(challenge=self.current).goal_duration, goal)

    def test_leave_and_enter_again(self):
        self.login()
        self.assertEqual(self.listed(), 1)
        self.client.get(reverse("leave-challenge", args=[self.current.id]))
        self.assertEqual(self.listed(), 1)
        self.client.post(reverse("leave-challenge", args=[self.current.id]))
        self.assertIsNotNone(UserChallenge.objects.get(challenge=self.current).cancel_time)
        self.assertEqual(self.listed(), 0)
        self.login()  # does not enter again
        self.assertEqual(self.entered(), {"Future"})
        self.client.post(reverse("challenge-member-edit", args=[self.current.id]), {"goal-minutes": "24", "goal-seconds": ""})
        self.assertEqual(self.listed(), 1)

    def test_previous_goal_is_suggested(self):
        UserChallenge.objects.create(athlete=self.user, challenge=self.past, goal_duration=datetime.timedelta(minutes=23))
        self.login()
        self.assertContains(self.client.get(reverse("challenge-member-edit", args=[self.current.id])),
                            "Your previous goal was 23:00")
