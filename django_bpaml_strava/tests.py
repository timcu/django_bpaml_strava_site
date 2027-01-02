import datetime
from importlib import import_module
from unittest import mock

from allauth.socialaccount.models import SocialAccount, SocialApp
from bs4 import BeautifulSoup
from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone
import requests

from django_bpaml_strava import views
from django_bpaml_strava.age_grade import age_grade_percent, duration_for_age_grade, estimate_age
from django_bpaml_strava.goal import GoalError, calculate_goal_duration, estimate_age_on, goal_age_grade
from django_bpaml_strava.models import Activity, BASE_TZ, Challenge, ParkrunEvent, User, UserChallenge
from django_bpaml_strava.parkrun_events import influencer_points
from django_bpaml_strava.parkrun_fetcher import parse_age_category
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

    def test_specified_score_factors_leaves_out_defaults(self):
        challenge = Challenge(score_factors_json={"volunteer": 40, "run": 7})
        self.assertEqual(challenge.specified_score_factors, [
            ("run", 7, ScoreFactors.help_texts()["run"]),
            ("volunteer", 40, ScoreFactors.help_texts()["volunteer"]),
        ])

    def test_specified_score_factors_leaves_out_unknown(self):
        with self.assertLogs("django_bpaml_strava.score_factors", "WARNING"):
            specified = Challenge(score_factors_json={"retired": 5, "run": 7}).specified_score_factors
        self.assertEqual([name for name, _, _ in specified], ["run"])

    def test_specified_score_factors_for_new_challenge_lists_all(self):
        specified = Challenge().specified_score_factors
        self.assertEqual([name for name, _, _ in specified], list(ScoreFactors.help_texts()))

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

    def test_parkrun_dates_move_to_saturdays_inside_challenge(self):
        # Friday 1 January to midnight at the end of Wednesday 31 March
        challenge = Challenge(earliest_time=brisbane(2027, 1, 1), latest_time=brisbane(2027, 4, 1))
        self.assertEqual(challenge.first_parkrun_date, datetime.date(2027, 1, 2))
        self.assertEqual(challenge.last_parkrun_date, datetime.date(2027, 3, 27))

    def test_parkrun_dates_on_saturdays_are_kept(self):
        # Saturday 2 January after parkrun starts to midnight at the end of Saturday 3 April
        challenge = Challenge(earliest_time=brisbane(2027, 1, 2, 10), latest_time=brisbane(2027, 4, 4))
        self.assertEqual(challenge.first_parkrun_date, datetime.date(2027, 1, 2))
        self.assertEqual(challenge.last_parkrun_date, datetime.date(2027, 4, 3))

    def test_last_parkrun_date_excludes_saturday_when_challenge_ends_at_its_start(self):
        challenge = Challenge(earliest_time=brisbane(2027, 1, 1), latest_time=brisbane(2027, 4, 3))
        self.assertEqual(challenge.last_parkrun_date, datetime.date(2027, 3, 27))

    def test_parkrun_dates_use_brisbane_date_not_utc_date(self):
        utc = datetime.timezone.utc
        # Saturday 2 January 15:00 UTC is Sunday 3 January in Brisbane,
        # Friday 8 January 15:00 UTC is Saturday 9 January in Brisbane
        challenge = Challenge(earliest_time=datetime.datetime(2027, 1, 2, 15, tzinfo=utc),
                              latest_time=datetime.datetime(2027, 1, 8, 15, tzinfo=utc))
        self.assertEqual(challenge.first_parkrun_date, datetime.date(2027, 1, 9))
        self.assertEqual(challenge.last_parkrun_date, datetime.date(2027, 1, 9))

    def test_parkrun_dates_without_saturday_in_challenge(self):
        # Sunday 3 January to midnight at the end of Friday 8 January
        challenge = Challenge(earliest_time=brisbane(2027, 1, 3), latest_time=brisbane(2027, 1, 9))
        self.assertEqual(challenge.first_parkrun_date, datetime.date(2027, 1, 9))
        self.assertEqual(challenge.last_parkrun_date, datetime.date(2027, 1, 2))
        self.assertGreater(challenge.first_parkrun_date, challenge.last_parkrun_date)

    def test_parkrun_dates_open_ended(self):
        challenge = Challenge()
        self.assertIsNone(challenge.first_parkrun_date)
        self.assertIsNone(challenge.last_parkrun_date)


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

    def test_index_links_to_pages_of_logged_in_athlete(self):
        # Anonymous visitors see a Strava login link, which needs the app to be configured
        SocialApp.objects.create(provider="strava", name="Strava", client_id="test", secret="test")
        entered = User.objects.create(username="b", email="b@example.com", parkrun_id=123)
        SocialAccount.objects.create(user=entered, provider="strava", uid="22")
        UserChallenge.objects.create(athlete=entered, challenge=self.challenge27)
        not_entered = User.objects.create(username="c", email="c@example.com")
        SocialAccount.objects.create(user=not_entered, provider="strava", uid="33")
        no_strava = User.objects.create(username="d", email="d@example.com", parkrun_id=456)
        for user, uid, can_volunteer in ((entered, "22", True), (not_entered, "33", False),
                                         (no_strava, None, False), (None, None, False)):
            with self.subTest(user=user):
                self.client.logout()
                if user:
                    self.client.force_login(user, backend="django.contrib.auth.backends.ModelBackend")
                response = self.get("index", self.challenge27)
                self.assertEqual(response.status_code, 200)
                athlete = response.context["logged_in_athlete"]
                self.assertEqual(athlete.uid if athlete else None, uid)
                # Only the logged in athlete's own pages are linked, never those of others in the table
                for link_uid in ("11", "22", "33"):
                    args = [self.challenge27.id, link_uid]
                    own = link_uid == uid
                    for name, expected in (("view-activities", own),
                                           ("view-unsaved-activities-available-on-strava", own),
                                           ("volunteer", own and can_volunteer)):
                        check = self.assertContains if expected else self.assertNotContains
                        check(response, f'href="{reverse(name, args=args)}"')
                if uid is None:
                    self.assertContains(response, "[view unsaved activities available on strava]")

    def test_pages_load(self):
        for url in (reverse("challenges"), reverse("member-edit"), "/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)
        for name, *args in (["index"], ["challenge-member-edit"], ["athletes-scores"], ["athlete", "11"],
                            ["view-activities", 11], ["view-athlete-chart", 11], ["view-activity-map", 11, 4],
                            ["volunteer", 11]):
            with self.subTest(name):
                self.assertContains(self.get(name, self.challenge27, *args), "Challenge 2027")

    def test_map_sends_referrer_to_openstreetmap(self):
        Activity.objects.filter(activity_id=4).update(polyline="_p~iF~ps|U_ulLnnqC")
        response = self.get("view-activity-map", self.challenge27, 11, 4)
        self.assertContains(response, "https://tile.openstreetmap.org/")
        self.assertContains(response, '"referrerPolicy": "strict-origin-when-cross-origin"')
        self.assertContains(response, "L.tileLayer(", count=1)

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

    @mock.patch("requests.get", side_effect=requests.exceptions.ConnectionError)
    def test_member_form_enters_challenge(self, _get):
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
            <table><tr class="Results-table-row" data-position="1" data-runs="0"><td></td></tr></table>
            <div id="content"><table class="Volunteers-table"><tr><td><a href="/parkrunner/7">Ann</a></td></tr></table></div>""")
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

    def test_administrator_makes_athlete_leave(self):
        UserChallenge.objects.create(athlete=self.user, challenge=self.current)
        leave_url = reverse("athlete-leave-challenge", args=[self.current.id, 11])
        activities_url = reverse("view-activities", args=[self.current.id, 11])
        other = PermissionTests.create_athlete("b", "22")
        self.client.force_login(other, backend=BACKEND)
        self.assertNotContains(self.client.get(activities_url), leave_url)
        self.assertEqual(self.client.post(leave_url).status_code, 403)
        self.login()  # athletes leave from their member details page instead
        self.assertNotContains(self.client.get(activities_url), leave_url)
        self.assertEqual(self.client.post(leave_url).status_code, 403)
        self.assertEqual(self.entered(), {"Current", "Future"})
        listed = self.listed()
        for admin in (dict(is_staff=True), dict(is_superuser=True)):
            with self.subTest(**admin), transaction.atomic():
                user = User.objects.create(username="admin", email="admin@example.com", **admin)
                self.client.force_login(user, backend=BACKEND)
                self.assertContains(self.client.get(activities_url), leave_url)
                self.assertEqual(self.client.get(leave_url).status_code, 405)
                self.assertRedirects(self.client.post(leave_url), activities_url)
                self.assertEqual(self.entered(), {"Future"})
                self.assertEqual(self.listed(), listed - 1)
                response = self.client.get(activities_url)
                self.assertNotContains(response, leave_url)
                self.assertContains(response, "Left ")
                transaction.set_rollback(True)

    def test_previous_goal_is_suggested(self):
        UserChallenge.objects.create(athlete=self.user, challenge=self.past, goal_duration=datetime.timedelta(minutes=23))
        self.login()
        self.assertContains(self.client.get(reverse("challenge-member-edit", args=[self.current.id])),
                            "Your previous goal was 23:00")


def minutes(m, s=0):
    return datetime.timedelta(minutes=m, seconds=s)


class AgeGradeTests(SimpleTestCase):
    def test_standards(self):
        self.assertEqual(age_grade_percent("M", 25, minutes(12, 54)), 100)
        self.assertEqual(age_grade_percent("W", 60, minutes(19, 8) * 2), 50)

    def test_reverse_calculations(self):
        for sex, age, duration in (("M", 62, minutes(26, 31)), ("W", 45, minutes(31, 2)), ("M", 80, minutes(58, 1))):
            with self.subTest(sex=sex, age=age):
                percent = round(age_grade_percent(sex, age, duration), 2)
                self.assertEqual(estimate_age(sex, duration, percent, min_age=20), age)
                self.assertEqual(duration_for_age_grade(sex, age, percent), duration)

    def test_age_range_separates_children_from_adults(self):
        # Standard is 851 seconds for men aged 14 and 45
        percent = age_grade_percent("M", 14, minutes(25))
        self.assertEqual(estimate_age("M", minutes(25), percent, 11, 18), 14)
        self.assertEqual(estimate_age("M", minutes(25), percent, 40, 49), 45)


class GoalCalculationTests(SimpleTestCase):
    challenge = Challenge(title="2027", earliest_time=brisbane(2027, 1, 1), latest_time=brisbane(2027, 4, 1))
    category = ("M", 60, 64)

    @staticmethod
    def parkruns(age_grades, last=datetime.date(2026, 12, 1)):
        """Weekly parkruns, latest first"""
        return [{"date": last - datetime.timedelta(weeks=i), "age_grade": g, "parkrun_duration": minutes(25)}
                for i, g in enumerate(age_grades)]

    def test_rank(self):
        for count, expected in ((100, 95), (97, 95), (95, 95), (50, 50), (1, 1)):
            with self.subTest(count):
                self.assertEqual(goal_age_grade(self.parkruns(range(1, count + 1)), self.challenge), expected)

    def test_only_last_100_before_cutoff(self):
        # 2 Dec 2026 is 30 days before the challenge so is not included. Nor is the 101st latest
        parkruns = (self.parkruns([99], datetime.date(2026, 12, 2)) + self.parkruns(list(range(1, 101)) + [98] * 20))
        self.assertEqual(goal_age_grade(parkruns, self.challenge), 95)

    def test_no_parkruns(self):
        with self.assertRaises(GoalError):
            calculate_goal_duration(self.parkruns([60], datetime.date(2026, 12, 2)), self.category, self.challenge)

    def run_at(self, date, age, duration=minutes(26, 31)):
        return {"date": date, "parkrun_duration": duration, "age_grade": round(age_grade_percent("M", age, duration), 2)}

    def test_age_uses_parkrun_closest_to_one_year_before_end(self):
        parkruns = [self.run_at(datetime.date(2026, 11, 28), 62), self.run_at(datetime.date(2026, 4, 4), 61),
                    self.run_at(datetime.date(2025, 6, 7), 61)]
        self.assertEqual(estimate_age_on(datetime.date(2027, 3, 31), parkruns, self.category), 62)

    def test_age_when_closest_parkrun_is_years_earlier(self):
        parkruns = [self.run_at(datetime.date(2023, 4, 1), 60)]
        self.assertEqual(estimate_age_on(datetime.date(2027, 3, 31), parkruns, self.category), 64)

    def test_goal(self):
        parkruns = [self.run_at(datetime.date(2026, 4, 4), 61)]
        # Same age grade one year older: 26:31 * 979 / 971
        self.assertEqual(calculate_goal_duration(parkruns, self.category, self.challenge), minutes(26, 44))

    def test_missing_information(self):
        parkruns = [self.run_at(datetime.date(2026, 4, 4), 61)]
        for category, challenge in ((None, self.challenge), (self.category, Challenge(title="Open"))):
            with self.assertRaises(GoalError):
                calculate_goal_duration(parkruns, category, challenge)

    def test_category(self):
        for text, expected in (("VM60-64", ("M", 60, 64)), ("SW25-29", ("W", 25, 29)), ("JM10", ("M", 5, 10)),
                               ("JW11-14", ("W", 11, 14)), ("", None)):
            with self.subTest(text):
                soup = BeautifulSoup(f"<p>\n  Most recent age category was {text}\n</p>", "lxml")
                self.assertEqual(parse_age_category(soup), expected)


@mock.patch("requests.get")
class GoalEntryTests(TestCase):
    def setUp(self):
        self.challenge = self.create_challenge("Next", 60)
        self.user = PermissionTests.create_athlete("a", "11", parkrun_id=7)
        # One parkrun a year before the end of the challenge, when athlete was 61
        self.date = self.challenge.last_date - datetime.timedelta(days=365)
        self.expected = minutes(26, 44)

    @staticmethod
    def create_challenge(title, days):
        start = timezone.now() + datetime.timedelta(days=days)
        return Challenge.objects.create(title=title, earliest_time=start, latest_time=start + datetime.timedelta(days=90))

    def page(self):
        return mock.Mock(content=f"""<p>Most recent age category was VM60-64</p>
            <table><caption>All  Results</caption><tbody><tr><td>Here</td><td>{self.date:%d/%m/%Y}</td><td>1</td>
            <td>1</td><td>26:31</td><td>{age_grade_percent("M", 61, minutes(26, 31)):.2f}%</td><td></td></tr>
            </tbody></table>""".encode())

    def goal(self, challenge=None):
        user_challenge = UserChallenge.objects.get(athlete=self.user, challenge=challenge or self.challenge)
        return user_challenge.goal_duration, user_challenge.goal_is_override

    def login(self):
        self.client.force_login(self.user, backend=BACKEND)

    def save(self, challenge=True, **data):
        url = reverse("challenge-member-edit", args=[self.challenge.id]) if challenge else reverse("member-edit")
        return self.client.post(url, {"parkrun-id": "7"} | {k.replace("_", "-"): v for k, v in data.items()})

    def make_superuser(self):
        self.user.is_superuser = self.user.is_staff = True
        self.user.save()

    def enter(self, **kwargs):
        """Enter without logging in, which would calculate the goal"""
        UserChallenge.objects.create(athlete=self.user, challenge=self.challenge, **kwargs)

    def test_athlete_goal_is_calculated_and_typed_goal_ignored(self, get):
        get.return_value = self.page()
        self.enter()
        self.login()
        get.assert_not_called()
        self.save(goal_minutes="50", goal_seconds="0")
        self.assertEqual(self.goal(), (self.expected, False))
        response = self.client.get(reverse("challenge-member-edit", args=[self.challenge.id]))
        self.assertContains(response, "26:44")
        self.assertNotContains(response, "goal-minutes")

    def test_entering_parkrun_id_calculates_goals_of_open_challenges(self, get):
        get.return_value = self.page()
        self.user.parkrun_id = None
        self.user.save()
        past = self.create_challenge("Past", -200)
        self.enter()
        UserChallenge.objects.create(athlete=self.user, challenge=past, goal_duration=minutes(20))
        self.login()
        self.save(parkrun_id="")
        self.assertEqual(self.goal(), (None, False))
        get.assert_not_called()
        self.save(challenge=False)
        self.assertEqual(self.goal(), (self.expected, False))
        self.assertEqual(self.goal(past), (minutes(20), False))

    def test_login_calculates_goal_when_entered(self, get):
        get.return_value = self.page()
        # A browser login, because messages need a complete request
        self.user.set_password("pw")
        self.make_superuser()
        self.client.post(reverse("admin:login"), {"username": "a", "password": "pw"})
        self.assertEqual(self.goal(), (self.expected, False))
        self.client.post(reverse("admin:login"), {"username": "a", "password": "pw"})
        self.assertEqual(get.call_count, 1)

    def test_parkrun_unavailable_keeps_goal(self, get):
        get.side_effect = requests.exceptions.Timeout
        self.enter(goal_duration=minutes(24))
        self.login()
        with self.assertLogs("django_bpaml_strava.goal", "ERROR"):
            self.assertEqual(self.save().status_code, 302)
        self.assertEqual(self.goal(), (minutes(24), False))
        with self.assertLogs("django_bpaml_strava.goal", "ERROR"):
            self.save(parkrun_id="8")  # goal belonged to another parkrunner
        self.assertEqual(self.goal(), (None, False))

    def test_superuser_override(self, get):
        get.return_value = self.page()
        self.make_superuser()
        self.enter()
        self.login()
        self.save(goal_minutes="", goal_seconds="")
        self.assertEqual(self.goal(), (self.expected, False))
        self.save(goal_minutes="26", goal_seconds="44", parkrun_id="8")  # not changed so not an override
        self.assertEqual(self.goal(), (self.expected, False))
        self.save(goal_minutes="24", goal_seconds="30")
        self.assertEqual(self.goal(), (minutes(24, 30), True))
        self.save(goal_minutes="24", goal_seconds="30")
        self.assertEqual(self.goal(), (minutes(24, 30), True))
        self.save(goal_minutes="", goal_seconds="")
        self.assertEqual(self.goal(), (self.expected, False))

    def test_override_in_admin_is_kept_when_athlete_saves(self, get):
        get.return_value = self.page()
        self.enter()
        admin = User.objects.create(username="admin", email="ad@example.com", is_superuser=True, is_staff=True)
        self.client.force_login(admin, backend=BACKEND)
        user_challenge = UserChallenge.objects.get(athlete=self.user)
        self.client.post(reverse("admin:django_bpaml_strava_userchallenge_change", args=[user_challenge.pk]),
                         {"athlete": self.user.pk, "challenge": self.challenge.pk, "goal_duration": "00:23:00"})
        self.assertEqual(self.goal(), (minutes(23), True))
        self.login()
        self.save()
        self.assertEqual(self.goal(), (minutes(23), True))


def event_page(results, volunteers=(), number=300, date="2027-01-02"):
    """results: (parkrunner_id, runs) in order of position"""
    rows = "".join(f'<tr class="Results-table-row" data-position="{i}" data-runs="{runs}"><td>'
                   f'<a href="/newfarm/parkrunner/{pk}">x</a></td></tr>' for i, (pk, runs) in enumerate(results, 1))
    links = "".join(f'<tr><td><a href="/newfarm/parkrunner/{pk}">x</a></td></tr>' for pk in volunteers)
    return mock.Mock(content=f"""<div class="Results-header"><h1>New Farm parkrun</h1><h3>
        <span class="format-date">{date}</span><span class="spacer"> | </span><span>#{number}</span></h3></div>
        <table>{rows}</table><table class="Volunteers-table">{links}</table>""".encode())


class InfluencerPointsTests(SimpleTestCase):
    def points(self, runs, factor=40):
        """runs: number of runs of finishers in order. None is the athlete being scored"""
        results = [{"position": i, "parkrunner_id": 7 if r is None else 100 + i, "runs": 500 if r is None else r}
                   for i, r in enumerate(runs, 1)]
        return influencer_points(ParkrunEvent(results=results), 7, factor)

    def test_points(self):
        for runs, expected in (
                ([None, 1], 40), ([1, None], 40), ([None, 90, 1], 39), ([1, 90, 90, None], 38),
                ([None, 11], 30), ([None, 90, 11], 29), ([None, 40], 1), ([None, 41], 0), ([None, 300], 0), ([None], 0),
                ([11, None, 90, 1], 39),  # best of several, not the sum
                ([None, 0, 1], 39),  # unknown finisher is not a first timer
                ([None] + [90] * 39 + [1], 1), ([None] + [90] * 40 + [1], 0)):
            with self.subTest(runs):
                self.assertEqual(self.points(runs), expected)

    def test_factor(self):
        self.assertEqual(self.points([None, 1], factor=5), 5)
        self.assertEqual(self.points([None, 1], factor=0), 0)

    def test_points_are_logged(self):
        with self.assertLogs("django_bpaml_strava.parkrun_events", "DEBUG") as logs:
            self.points([None, 90, 11])
            self.points([None, 300])
        self.assertIn("position 1, 29 points from position 3 with 11 parkruns", logs.output[0])
        self.assertIn("position 1, no one near enough so 0 points", logs.output[1])

    def test_athlete_not_in_results(self):
        self.assertEqual(influencer_points(ParkrunEvent(results=[{"position": 1, "parkrunner_id": 8, "runs": 1}]), 7, 40), 0)


@mock.patch("requests.get")
class ParkrunEventTests(TestCase):
    url = "https://www.parkrun.com.au/newfarm/results/300/"

    def setUp(self):
        self.challenge = ChallengeViewTests.create_challenge(2027, {"influencer": 40})
        self.ann = PermissionTests.create_athlete("ann", "11", parkrun_id=7, is_superuser=True, is_staff=True)
        self.bob = PermissionTests.create_athlete("bob", "22", parkrun_id=8)
        self.vic = PermissionTests.create_athlete("vic", "33", parkrun_id=9)
        for user in (self.ann, self.bob, self.vic):
            UserChallenge.objects.create(athlete=user, challenge=self.challenge)
        for i, user in enumerate((self.ann, self.bob)):
            Activity.objects.create(athlete=user, activity_id=i, date=datetime.date(2027, 1, 2), location="New Farm",
                                    parkrun_duration=minutes(25), parkrun_url=self.url)
        self.client.force_login(self.ann, backend=BACKEND)
        self.page = event_page([(7, 200), (50, 11), (8, 90), (51, 1)], volunteers=[9])

    def fetch(self):
        return self.client.get(reverse("save-parkrun-events", args=[self.challenge.id]))

    def scores(self):
        athletes = self.client.get(reverse("athletes-scores", args=[self.challenge.id])).context["athletes"]
        return {a.user.username: a.score.get("score_influencer") for a in athletes}

    def test_page_is_fetched_once_for_all_athletes(self, get):
        get.return_value = self.page
        with self.assertLogs("django_bpaml_strava.parkrun_events", "INFO") as logs:
            self.fetch()
            self.fetch()
        self.assertEqual([line.split(" http")[0] for line in logs.output],
                         ["INFO:django_bpaml_strava.parkrun_events:Parkrun event from internet",
                          "INFO:django_bpaml_strava.parkrun_events:Parkrun event saved in cache",
                          "INFO:django_bpaml_strava.parkrun_events:Parkrun event from cache"])
        self.client.post(reverse("volunteer", args=[self.challenge.id, 33]),
                         {"volunteer-location": "New Farm", "volunteer-event": "300"})
        self.assertEqual([c.args[0] for c in get.call_args_list], [self.url])
        volunteer = Activity.objects.get(volunteer_event=300)
        self.assertEqual((volunteer.athlete, volunteer.location), (self.vic, "New Farm"))
        self.assertEqual(self.scores(), {"ann": 38, "bob": 40, "vic": None})
        self.assertEqual(self.client.get(reverse("view-athlete-chart", args=[self.challenge.id, 11])).status_code, 200)

    def test_latest_results_are_cached_with_event_number(self, get):
        get.return_value = self.page
        for _ in range(2):
            self.client.post(reverse("volunteer", args=[self.challenge.id, 33]), {"volunteer-location": "New Farm"})
        self.assertEqual(ParkrunEvent.objects.get().url, self.url)

    def test_only_superuser_can_fetch(self, get):
        self.client.force_login(self.bob, backend=BACKEND)
        self.fetch()
        get.assert_not_called()

    def test_unavailable_or_empty_page_is_not_cached(self, get):
        get.side_effect = requests.exceptions.Timeout
        self.assertEqual(self.fetch().status_code, 302)
        get.side_effect = None
        get.return_value = event_page([])
        with self.assertLogs("django_bpaml_strava.views", "WARNING"):
            self.fetch()
        self.assertFalse(ParkrunEvent.objects.exists())

    def admin_action(self, action, **data):
        self.client.post(reverse("admin:django_bpaml_strava_parkrunevent_changelist"),
                         {"action": action, "_selected_action": [ParkrunEvent.objects.get().pk]} | data)

    def test_refresh_keeps_original_runs(self, get):
        get.return_value = self.page
        self.fetch()
        # 51 has now done 5 more parkruns, and 52 has been added to the results
        get.return_value = event_page([(7, 201), (52, 3), (50, 12), (8, 91), (51, 6)], volunteers=[9])
        self.admin_action("refresh")
        self.assertEqual([r["runs"] for r in ParkrunEvent.objects.get().results], [200, 3, 11, 90, 1])
        self.assertEqual(self.scores()["ann"], 38)

    def test_deleted_event_is_fetched_again(self, get):
        get.return_value = self.page
        self.fetch()
        self.admin_action("delete_selected", post="yes")
        self.assertFalse(ParkrunEvent.objects.exists())
        self.fetch()
        self.assertEqual(get.call_count, 2)

    def test_parkrun_results_save_event_url(self, get):
        Activity.objects.all().delete()
        get.return_value = mock.Mock(content=f"""<table><caption>All  Results</caption><tbody><tr>
            <td><a href="https://www.parkrun.com.au/newfarm/results/">New Farm</a></td>
            <td><a href="{self.url}">02/01/2027</a></td><td><a href="{self.url}">300</a></td><td>1</td><td>24:00</td>
            <td>60.00%</td><td></td></tr></tbody></table>""".encode())
        self.client.get(reverse("save-parkruns", args=[self.challenge.id, 11]))
        self.assertEqual(Activity.objects.get().parkrun_url, self.url)

    def test_human_verification_stops_fetching(self, get):
        get.return_value = mock.Mock(status_code=405, headers={"x-amzn-waf-action": "captcha"})
        for name, *args in (["save-parkruns", 11], ["save-parkruns-all"], ["save-parkrun-events"]):
            with self.subTest(name), self.assertLogs("django_bpaml_strava.parkrun_fetcher", "WARNING"):
                get.reset_mock()
                response = self.client.get(reverse(name, args=[self.challenge.id, *args]), follow=True)
                self.assertContains(response, "Parkrun is asking for human verification")
                self.assertContains(response, '<a href="https://www.parkrun.com.au/')
                self.assertNotContains(response, "parkruns fetched and saved")
                self.assertEqual(get.call_count, 1)

    def upload(self, *pages):
        files = [SimpleUploadedFile(f"{i}.html", page.encode()) for i, page in enumerate(pages)]
        response = self.client.post(reverse("upload-parkrun-pages", args=[self.challenge.id]), {"parkrun-pages": files}, follow=True)
        return [str(m) for m in response.context["messages"]]

    @staticmethod
    def saved_event_page(results, date, saved_from="", finishers=None):
        """Links are complete in saved pages"""
        html = event_page(results, volunteers=[9], date=date).content.decode()
        html = html.replace('href="/', 'href="https://www.parkrun.com.au/')
        card = f'<div class="statistics-card"><div class="value">{finishers}</div><div class="label">finishers</div></div>'
        return f"<!DOCTYPE html>\n{saved_from}<html><body>{html}{card if finishers else ''}</body></html>"

    def test_upload_event_before_and_after_javascript(self, get):
        saved_from = "<!-- saved from url=(0054)https://www.parkrun.com.au/newfarm/results/2027-01-02/ -->\n"
        for date, comment in (("2027-01-02", ""), ("02/01/27", ""), ("01/02/27", saved_from)):
            with self.subTest(date), transaction.atomic():
                self.upload(self.saved_event_page([(7, 200), (50, 11), (8, 90), (51, 1)], date, comment, 4))
                event = ParkrunEvent.objects.get()
                self.assertEqual((event.url, event.date), (self.url, datetime.date(2027, 1, 2)))
                self.assertEqual(Activity.objects.get(volunteer_event=300).athlete, self.vic)
                self.assertEqual(self.scores(), {"ann": 38, "bob": 40, "vic": None})
                transaction.set_rollback(True)
        get.assert_not_called()

    def test_upload_event_again_keeps_original_runs(self, _get):
        self.upload(self.saved_event_page([(7, 200), (51, 1)], "2027-01-02"))
        self.upload(self.saved_event_page([(7, 201), (51, 6)], "02/01/27"))
        self.assertEqual([r["runs"] for r in ParkrunEvent.objects.get().results], [200, 1])

    def test_upload_filtered_event_is_rejected(self, _get):
        with self.assertLogs("django_bpaml_strava.views", "WARNING"):
            self.assertIn("1 of 195 finishers", self.upload(self.saved_event_page([(7, 200)], "02/01/27", finishers=195))[0])
        self.assertFalse(ParkrunEvent.objects.exists())

    def parkrunner_page(self, parkrun_id, date="02/01/2027"):
        return f"""<h2>Name <span>(A{parkrun_id})</span></h2><table><caption>All  Results</caption><tbody><tr>
            <td>New Farm</td><td><a href="{self.url}">{date}</a></td><td>300</td><td>1</td><td>24:00</td>
            <td>60.00%</td><td></td></tr></tbody></table>"""

    def test_upload_parkrunner_is_matched_to_athlete(self, get):
        for date in ("02/01/2027", "02/01/27"):
            with self.subTest(date), transaction.atomic():
                self.upload(self.parkrunner_page(8, date), self.parkrunner_page(9, date), self.parkrunner_page(9, date))
                self.assertEqual({a.athlete.username: a.parkrun_duration for a in Activity.objects.all()},
                                 {"ann": minutes(25), "bob": minutes(24), "vic": minutes(24)})
                transaction.set_rollback(True)
        get.assert_not_called()

    def test_upload_problems(self, _get):
        for page, expected in ((self.parkrunner_page(999), "no athlete in"), ("<p>Human Verification</p>", "which parkrunner"),
                               ("<h2>Ann (A7)</h2>", "can't be read")):
            with self.subTest(expected), self.assertLogs("django_bpaml_strava.views", "WARNING"):
                self.assertIn(expected, self.upload(page)[-1])

    def test_upload_lists_pages_to_save(self, _get):
        url = reverse("upload-parkrun-pages", args=[self.challenge.id])
        response = self.client.get(url)
        self.assertContains(response, "https://www.parkrun.com.au/parkrunner/8/all/")
        self.assertContains(response, self.url)
        self.upload(self.saved_event_page([(7, 200)], "02/01/27"))
        self.assertNotContains(self.client.get(url), self.url)

    def test_only_superuser_can_upload(self, _get):
        self.client.force_login(self.bob, backend=BACKEND)
        url = reverse("upload-parkrun-pages", args=[self.challenge.id])
        for method in (self.client.get, self.client.post):
            self.assertEqual(method(url).status_code, 403)
