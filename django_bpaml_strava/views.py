import datetime
import functools
import json
import logging
import re
from zoneinfo import ZoneInfoNotFoundError

import requests
import zoneinfo
from allauth.socialaccount.models import SocialAccount
from django.shortcuts import get_object_or_404, render, redirect
from django.db import transaction
from django.db.models import Prefetch, Count, F, Q
from django.db.models.functions import Lower
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.utils import timezone
from django.views.decorators.http import require_POST
import folium
import polyline
import plotly.graph_objects as go
from requests import HTTPError

from django_bpaml_strava import score_factors
from django_bpaml_strava.goal import challenges_needing_goal, save_goals, update_goals
from django_bpaml_strava.models import Activity, Challenge, ParkrunEvent, UserChallenge
from django_bpaml_strava.parkrun_events import (get_parkrun_event, influencer_points_by_date,
                                                save_uploaded_parkrun_event, save_volunteer)
from django_bpaml_strava.parkrun_fetcher import (ParkrunVerificationRequired, fetch_all_parkruns_for_parkrunner,
                                                 parkrun_event_url, parkrunner_url, parse_age_category, parse_parkruns,
                                                 saturday_parkruns_by_date)
from django_bpaml_strava.parkrun_upload import (UploadError, is_event_page, parkrunner_id_of_page, parse_event_page,
                                                read_page)
from django_bpaml_strava.scoring import min_sec, pace_std_dev, score_for_athlete
from django_bpaml_strava.strava_token import fetch_strava_token

logger = logging.getLogger(__name__)


def is_administrator(user) -> bool:
    return user.is_staff or user.is_superuser


def can_change_athlete(user, social_account: SocialAccount) -> bool:
    """Athletes can change their own activities. Administrators can change anyone's"""
    return is_administrator(user) or user == social_account.user


def athlete_or_admin_required(view):
    """Decorator for views which change activities, or use the Strava token, of the athlete with strava_id"""
    @login_required
    @functools.wraps(view)
    def wrapper(request, challenge_id, strava_id, *args, **kwargs):
        social_account = get_object_or_404(SocialAccount.objects.select_related("user"), uid=strava_id, provider="strava")
        if not can_change_athlete(request.user, social_account):
            raise PermissionDenied("You can only change your own activities")
        return view(request, challenge_id, strava_id, *args, **kwargs)
    return wrapper


def list_active_strava_accounts(challenge: Challenge):
    """Athletes entered in challenge with their activities in the challenge and their goal_duration for the challenge"""
    return SocialAccount.objects.filter(
        provider='strava',
        user__userchallenge__challenge=challenge,
        user__userchallenge__cancel_time__isnull=True,
    ).select_related('user').prefetch_related(
        Prefetch("user__activity_set", queryset=Activity.objects.filter(challenge.activity_filter()).order_by("date"))
    ).annotate(
        goal_duration=F("user__userchallenge__goal_duration"),
        volunteered=Count('user__activity', filter=(Q(user__activity__volunteer_event__isnull=False)
                                                    & challenge.activity_filter("user__activity__"))),
    ).order_by(
        Lower('user__last_name'), Lower('user__first_name')
    )


def challenges_page(request):
    """List all challenges, latest first"""
    context = {'challenges': Challenge.objects.order_by(F("earliest_time").desc(nulls_last=True), "title")}
    return render(request, 'django_bpaml_strava/challenges.html', context)


def index_page(request, challenge_id):
    """Find all athletes """
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    list_social_accounts = list_active_strava_accounts(challenge)
    for sa in list_social_accounts:
        if sa.user == request.user or request.user.is_staff:
            sa.is_authenticated = request.user.is_authenticated
        else:
            sa.is_authenticated = False
        fastest = None
        sa.num_strava = 0
        sa.num_parkrun = 0
        sa.latest_strava = None
        sa.latest_parkrun = None
        for a in sa.user.activity_set.all():
            if a.parkrun_duration:
                sa.num_parkrun += 1
                if sa.latest_parkrun is None or a.date > sa.latest_parkrun:
                    sa.latest_parkrun = a.date
                if fastest is None or a.parkrun_duration < fastest:
                   fastest = a.parkrun_duration
            if a.strava_duration:
                sa.num_strava += 1
                if sa.latest_strava is None or a.date > sa.latest_strava:
                    sa.latest_strava = a.date
                if fastest is None or a.strava_duration < fastest:
                   fastest = a.strava_duration
        sa.fastest = fastest
    # The logged-in user's own strava account, whether or not they have entered this challenge
    logged_in_athlete = None
    if request.user.is_authenticated:
        logged_in_athlete = SocialAccount.objects.filter(user=request.user, provider='strava').first()
    context = {'challenge': challenge, 'athletes': list_social_accounts, 'score_factors': challenge.score_factors,
               'logged_in_athlete': logged_in_athlete}
    return render(request, 'django_bpaml_strava/athletes.html', context)


@login_required
def calculate_deviations(request, challenge_id):
    """Fetch full activity for every strava activity for all active strava id so that splits and standard deviations can be calculated"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    if not request.user.is_superuser:
        messages.info(request, "Superuser access required to calculate deviations for all users")
        return redirect("index", challenge_id=challenge_id)
    list_social_accounts = list_active_strava_accounts(challenge)
    for social_account in list_social_accounts:
        for activity in social_account.user.activity_set.all():
            if activity.strava_duration and activity.activity_id and activity.strava_json is None:
                save_activity_from_id(social_account.uid, activity.activity_id)
    return redirect("athletes-scores", challenge_id=challenge_id)


def athletes_scores(request, challenge_id):
    """Find all athletes scores and render sorted by place"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    factors = challenge.score_factors
    list_social_accounts = list_active_strava_accounts(challenge)
    for sa in list_social_accounts:
        activities = sa.user.activity_set.all()
        sa.score = score_for_athlete(activities, sa.goal_duration, factors,
                                     influencer_points_by_date(sa.user, activities, factors.influencer))
    list_social_accounts = sorted(list_social_accounts, key=lambda a: a.score.get('total', -1000), reverse=True)
    for i, sa in enumerate(list_social_accounts):
        sa.score['place'] = i + 1
    context = {'challenge': challenge, 'athletes': list_social_accounts}
    return render(request, 'django_bpaml_strava/athletes_scores.html', context)


def athlete_page(request, challenge_id, strava_id):
    """Find just the one athlete with the supplied strava id"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    a = social_account_with_sorted_activities(strava_id, challenge)
    if a is None:
        messages.info(request, "No athlete found for this strava id")
        return index_page(request, challenge_id)
    context = {'challenge': challenge, 'athlete': a, 'can_change': can_change_athlete(request.user, a)}
    return render(request, 'django_bpaml_strava/athlete.html', context)


def social_account_with_sorted_activities(strava_id: str, challenge: Challenge | None = None):
    """
    Athlete with activities in date order

    challenge: limit activities to this challenge and set goal_duration for it. Omit when saving or deleting
        so that existing activities are always found
    """
    activities = Activity.objects.order_by("date")
    if challenge is not None:
        activities = activities.filter(challenge.activity_filter())
    social_account = (SocialAccount.objects.filter(uid=strava_id, provider='strava')
                      .select_related("user")
                      .prefetch_related(
                          Prefetch(
                            "user__activity_set",
                            queryset=activities
                          )
                        )
                      .first())
    if challenge is not None:
        user_challenge = UserChallenge.objects.filter(athlete=social_account.user, challenge=challenge).first()
        social_account.goal_duration = user_challenge.goal_duration if user_challenge else None
    for a in social_account.user.activity_set.all():
        if a.volunteer_event is not None:
            location = re.sub(r'[^a-z]', '', a.location.lower())
            a.volunteer_url = f"https://www.parkrun.com.au/{location}/results/{a.volunteer_event}/"
        dct = pace_std_dev(a)
        a.html_deviation = dct["html_deviation"]
        a.strava_activity = dct["strava_activity"]
    return social_account


@login_required
def view_activities(request, challenge_id, strava_id):
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    # Get the stored, and possibly refreshed, access token for this athlete
    social_account = social_account_with_sorted_activities(strava_id, challenge)
    user_challenge = UserChallenge.objects.filter(athlete=social_account.user, challenge=challenge).first()
    context = {'challenge': challenge, 'athlete': social_account,
               'can_change': can_change_athlete(request.user, social_account),
               'is_administrator': is_administrator(request.user),
               'user_challenge': user_challenge}
    return render(request, 'django_bpaml_strava/athlete.html', context)


def fetch_activities_from_strava(strava_id, challenge: Challenge):
    """Fetch all the strava activities for a user during challenge without saving them"""
    social_token = fetch_strava_token(strava_id)

    # Define the endpoint and headers
    url = 'https://www.strava.com/api/v3/athlete/activities'
    headers = {'Authorization': f'Bearer {social_token.token}'}

    # Define parameters for the request
    params = {
        'page': 1,
        'per_page': 200,
    }
    if challenge.earliest_time is not None:
        params['after'] = int(challenge.earliest_time.timestamp())
    if challenge.latest_time is not None:
        params['before'] = int(challenge.latest_time.timestamp())

    # Long challenges can have more than one page of activities
    activity_data = []
    while True:
        response = requests.get(url, headers=headers, params=params)
        if not response.ok:
            logger.warning(f"Error requesting activities from strava {response.status_code}: {response.text}")
            return None
        page = response.json()
        activity_data += page
        if len(page) < params['per_page']:
            break
        params['page'] += 1
    logger.info(f"Athlete activities for authorized user: {len(activity_data)}")
    return activity_data


@athlete_or_admin_required
def fetch_and_view_activities(request, challenge_id, strava_id):
    """Fetch activities from strava, no filtering, and display asking user which ones should be saved

    Triggered by URL 'betty/challenge/nn/view-unsaved-activities-available-on-strava/athlete/nnnnnnn'
    """
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    list_strava_activities = fetch_activities_from_strava(strava_id, challenge)
    if list_strava_activities is None:
        messages.info(request, "No Strava activities available")
        return index_page(request, challenge_id)
    social_account = social_account_with_sorted_activities(strava_id, challenge)
    # omit the ones already saved
    set_activity_id = set(Activity.objects.filter(athlete=social_account.user).values_list('activity_id', flat=True))
    list_new_strava_activities = [d for d in list_strava_activities if d['id'] not in set_activity_id]
    for a in list_new_strava_activities:
        if 'start_date_local' in a:
            a['start_time_local'] = datetime.datetime.strptime(a["start_date_local"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=None)
            logger.debug(f"{a['start_date_local']=} on {a['start_time_local']=}")
    # display the results
    context = {'challenge': challenge, 'athlete': social_account, 'can_change': True,
               'list_strava_activities': list_new_strava_activities}
    return render(request, 'django_bpaml_strava/athlete.html', context)


def create_activity_from_strava(social_account: SocialAccount, dct_activity):
    """
    Given the JSON data for a single activity from Strava (already converted to a dict)
    create an Activity record linked to the correct User and save in the database.
    Checks first if an activity exists for that date and modifies it if so.
    """
    # timezone looks like '(GMT+10:00) Australia/Brisbane'
    zi = zi_from_strava_timezone(dct_activity["timezone"])
    start_time = datetime.datetime.strptime(dct_activity["start_date"], "%Y-%m-%dT%H:%M:%SZ").astimezone(zi)
    start_time_local = datetime.datetime.strptime(dct_activity["start_date_local"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=zi)
    start_date = start_time.date()
    logger.info(f'{start_time:%d-%b-%Y %H:%M} {start_time_local:%d-%b-%Y %H:%M %z} {dct_activity["distance"] / 1000:6.1f}km {dct_activity["name"]}')
    dct_activity_by_date = {a.date: a for a in social_account.user.activity_set.all()}
    if 'splits_metric' in dct_activity:
        try:
            strava_json = json.dumps(dct_activity)
        except TypeError:
            # probably caused by datetime in dct_activity
            logger.warning(f"Could not serialize activity json for {dct_activity}")
            strava_json = None
    else:
        strava_json = None
    if start_date in dct_activity_by_date:
        logger.info("updating existing activity")
        a = dct_activity_by_date[start_date]
        a.athlete=social_account.user
        a.activity_id=dct_activity["id"]
        a.start_time=start_time
        a.start_time_local=start_time_local.replace(tzinfo=None)
        a.timezone=str(zi)
        a.distance=dct_activity["distance"]
        a.title=dct_activity["name"]
        a.strava_duration=datetime.timedelta(seconds=dct_activity["elapsed_time"])
        a.polyline=dct_activity["map"]["summary_polyline"]
        a.device_name=dct_activity.get("device_name", "no device")
        if strava_json is not None:
            a.strava_json=strava_json
    else:
        logger.info("creating new activity")
        a = Activity.objects.create(
            athlete=social_account.user,
            activity_id=dct_activity["id"],
            date=start_date,
            start_time=start_time,
            start_time_local=start_time_local.replace(tzinfo=None),
            timezone=str(zi),
            distance=dct_activity["distance"],
            title=dct_activity["name"],
            strava_duration=datetime.timedelta(seconds=dct_activity["elapsed_time"]),
            polyline=dct_activity["map"]["summary_polyline"],
            device_name=dct_activity.get("device_name", "no device"),
            strava_json=strava_json,
        )
    a.save()
    return a


def save_activity_from_id(strava_id, activity_id):
    social_account: SocialAccount = social_account_with_sorted_activities(strava_id)
    social_token = fetch_strava_token(strava_id)
    # Define the endpoint and headers to fetch a single activity
    url = f'https://www.strava.com/api/v3/activities/{activity_id}'
    headers = {'Authorization': f'Bearer {social_token.token}'}

    # Define parameters for the request. We don't need all efforts for this activity
    params = {
        'include_all_efforts': True,
    }

    # Make the GET request with parameters for single activity
    response = requests.get(url, headers=headers, params=params)

    # Check if the request was successful
    if response.ok:
        dct_activity = response.json()
        logger.info(f"Activity for authorized user: {dct_activity}")
        # add activity to user
        create_activity_from_strava(social_account, dct_activity)
    else:
        logger.warning(f"Error requesting activities from strava {response.status_code}: {response.text}")
    return


@athlete_or_admin_required
def save_activity(request, challenge_id, strava_id, activity_id):
    save_activity_from_id(strava_id, activity_id)
    # requery db to include new activity
    return redirect("view-activities", challenge_id=challenge_id, strava_id=strava_id)


@athlete_or_admin_required
@require_POST
def delete_activity(request, challenge_id, strava_id, activity_id):
    social_account = social_account_with_sorted_activities(strava_id)
    for a in social_account.user.activity_set.all():
        if a.activity_id == activity_id:
            a.delete()
            logger.info(f"Deleted activity {a.activity_id}")
            break
        logger.info(f"activity {a.activity_id} != {activity_id}")
    else:
        logger.error("Activity not found")
    return redirect('view-activities', challenge_id=challenge_id, strava_id=strava_id)


def save_activities(strava_id, list_strava_activities):
    social_account = social_account_with_sorted_activities(strava_id)
    set_saturday = set(a.date for a in social_account.user.activity_set.all() if len(str(a.activity_id)) > 8)
    for dct_activity in list_strava_activities:
        # timezone looks like '(GMT+10:00) Australia/Brisbane'
        zi = zi_from_strava_timezone(dct_activity["timezone"])
        start_time = datetime.datetime.strptime(dct_activity["start_date"],"%Y-%m-%dT%H:%M:%SZ").astimezone(zi)
        start_time_local = datetime.datetime.strptime(dct_activity["start_date_local"],"%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=zi)
        start_date = start_time_local.date()
        latest_start_time = start_time.replace(hour=7, minute=10, second=0, microsecond=0)
        # Find last start on each Saturday before 7:10am local time that is between 4.7km and 5.3km
        if start_date not in set_saturday and start_time.weekday() == 5 and start_time < latest_start_time and 4700 < dct_activity["distance"] < 5300:
            create_activity_from_strava(social_account, dct_activity)
            set_saturday.add(start_date)


@athlete_or_admin_required
def fetch_and_save_activities(request, challenge_id, strava_id):
    """Fetch activities from strava, filter out non-parkrun challenges and save the rest if nothing else
    already saved for that date"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    lst_strava_activities = fetch_activities_from_strava(strava_id, challenge)
    if lst_strava_activities is None:
        return index_page(request, challenge_id)
    save_activities(strava_id, lst_strava_activities)
    return redirect('view-activities', challenge_id=challenge_id, strava_id=strava_id)


@login_required
def fetch_and_save_activities_all(request, challenge_id):
    """Fetch activities from strava, filter out non-parkrun challenges and save the rest if nothing else
    already saved for that date for all users. Requires admin access"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    if request.user.is_superuser:
        list_social_accounts = list_active_strava_accounts(challenge)
        for sa in list_social_accounts:
            list_strava_activities = fetch_activities_from_strava(sa.uid, challenge)
            if list_strava_activities:
                save_activities(sa.uid, list_strava_activities)
        messages.info(request, "All users' activities fetched")
    else:
        messages.info(request, "Superuser access required to fetch all users' activities")
    return redirect('index', challenge_id=challenge_id)


def create_activity_from_parkrun(social_account: SocialAccount, dct_parkrun):
    """
    Given the JSON data for a single activity from Strava (already converted to a dict)
    create an Activity record linked to the correct User and save in the database.
    Checks first if an activity exists for that date and modifies it if so.
    """
    dct_activity_by_date = {a.date: a for a in social_account.user.activity_set.all()}
    if dct_parkrun["date"] in dct_activity_by_date:
        a = dct_activity_by_date[dct_parkrun["date"]]
        logger.info(f"Link {dct_parkrun['date']=} {dct_parkrun['location']} to {a.date=} ")
        a.location = dct_parkrun["location"]
        a.parkrun_duration = dct_parkrun["parkrun_duration"]
        a.parkrun_url = dct_parkrun["url"]
    else:
        logger.info(f"Create {dct_parkrun['date']=} {dct_parkrun['location']}")
        a = Activity.objects.create(
            athlete=social_account.user,
            activity_id=int(f"{social_account.user.parkrun_id}{dct_parkrun['date']:%Y%m%d}"),
            date=dct_parkrun["date"],
            parkrun_duration=dct_parkrun["parkrun_duration"],
            location=dct_parkrun["location"],
            parkrun_url=dct_parkrun["url"],
            distance=5000,
        )
    a.save()
    return a


@athlete_or_admin_required
def fetch_and_save_parkruns(request, challenge_id, strava_id):
    """Fetch all the parkrun results for a user during challenge and save them"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    social_account = social_account_with_sorted_activities(strava_id)
    try:
        dct_parkruns_by_date = fetch_all_parkruns_for_parkrunner(request, social_account, challenge)
    except (TypeError, requests.exceptions.Timeout, HTTPError, requests.exceptions.ConnectionError, requests.exceptions.RequestException):
        return redirect('view-activities', challenge_id=challenge_id, strava_id=strava_id)
    for dct_parkrun in dct_parkruns_by_date.values():
        create_activity_from_parkrun(social_account, dct_parkrun)
    return redirect('view-activities', challenge_id=challenge_id, strava_id=strava_id)


@login_required
def fetch_and_save_parkruns_all(request, challenge_id):
    """Fetch results from parkrun.com.au for all users - requires admin access"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    if request.user.is_superuser:
        list_social_accounts = list_active_strava_accounts(challenge)
        for sa in list_social_accounts:
            try:
                dct_parkruns_by_date = fetch_all_parkruns_for_parkrunner(request, sa, challenge)
                for dct_parkrun in dct_parkruns_by_date.values():
                    create_activity_from_parkrun(sa, dct_parkrun)
            except ParkrunVerificationRequired:
                messages.warning(request, "Stopped fetching parkruns. Upload saved parkrun pages instead")
                return redirect('index', challenge_id=challenge_id)
            except (TypeError, requests.exceptions.Timeout, HTTPError, requests.exceptions.ConnectionError,
                    requests.exceptions.RequestException):
                pass
        messages.info(request, "All users' parkruns fetched and saved")
    else:
        messages.info(request, "Superuser access required to fetch all users' parkruns")
    return redirect('index', challenge_id=challenge_id)


def import_parkrunner_page(request, challenge: Challenge, soup) -> str:
    """Save the parkruns and goals of the athlete whose page this is. Return description of what was saved"""
    parkrun_id = parkrunner_id_of_page(soup)
    strava_ids = [sa.uid for sa in list_active_strava_accounts(challenge) if sa.user.parkrun_id == parkrun_id]
    if not strava_ids:
        raise UploadError(f"no athlete in {challenge.title} has Parkrun ID A{parkrun_id}")
    try:
        parkruns = parse_parkruns(request, soup)
    except (AttributeError, IndexError, ValueError) as e:
        raise UploadError('the results can\'t be read. Save the page which shows "All Results"') from e
    dct_parkruns_by_date = saturday_parkruns_by_date(parkruns, challenge)
    names = []
    for strava_id in strava_ids:
        social_account = social_account_with_sorted_activities(strava_id)
        for dct_parkrun in dct_parkruns_by_date.values():
            create_activity_from_parkrun(social_account, dct_parkrun)
        name = f"{social_account.user.first_name} {social_account.user.last_name}"
        save_goals(request, challenges_needing_goal(social_account.user), parkruns, parse_age_category(soup), f"{name}'s")
        names.append(name)
    return f"{len(dct_parkruns_by_date)} parkruns in {challenge.title} for {', '.join(names)}"


def import_event_page(challenge: Challenge, soup) -> str:
    """Cache event results and save which athletes volunteered. Return description of what was saved"""
    event = save_uploaded_parkrun_event(*parse_event_page(soup))
    num_volunteers = sum(save_volunteer(sa.user, event) for sa in list_active_strava_accounts(challenge))
    return (f"{event.location} #{event.event_number} on {event.date:%d %b %Y} with {len(event.results)} finishers "
            f"and {num_volunteers} volunteers in this challenge")


@login_required
def upload_parkrun_pages(request, challenge_id):
    """
    Import parkrunner and event results pages saved from a browser - requires admin access

    parkrun-pages: one or more html files. Each is recognised by its contents
    """
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    if not request.user.is_superuser:
        raise PermissionDenied("Superuser access required to upload parkrun pages")
    if request.method == "POST":
        files = request.FILES.getlist("parkrun-pages")
        if not files:
            messages.warning(request, "Choose at least one file")
        for file in files:
            try:
                with transaction.atomic():
                    soup = read_page(file)
                    saved = (import_event_page(challenge, soup) if is_event_page(soup)
                             else import_parkrunner_page(request, challenge, soup))
            except UploadError as e:
                logger.warning(f"Unable to import {file.name}: {e}", exc_info=True)
                messages.error(request, f"{file.name} was not imported because {e}")
            else:
                messages.info(request, f"{file.name}: saved {saved}")
        return redirect('upload-parkrun-pages', challenge_id=challenge_id)
    users = [sa.user for sa in list_active_strava_accounts(challenge)]
    event_urls = {a.parkrun_url for user in users for a in user.activity_set.all() if a.parkrun_url}
    event_urls -= set(ParkrunEvent.objects.filter(url__in=event_urls).values_list("url", flat=True))
    context = {
        "challenge": challenge,
        "parkrunners": [(user, parkrunner_url(user.parkrun_id)) for user in users if user.parkrun_id is not None],
        "event_urls": sorted(event_urls),
    }
    return render(request, "django_bpaml_strava/upload_parkrun_pages.html", context=context)


@login_required
def fetch_parkrun_events(request, challenge_id):
    """
    Cache the results page of every parkrun run by athletes in the challenge, and save which athletes volunteered at them

    Each page is only fetched once. If parkrun stops responding, the pages fetched so far are kept - requires admin access
    """
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    if not request.user.is_superuser:
        messages.info(request, "Superuser access required to fetch parkrun event results")
        return redirect('index', challenge_id=challenge_id)
    users = [sa.user for sa in list_active_strava_accounts(challenge)]
    dates = {a.parkrun_url: a.date for user in users for a in user.activity_set.all() if a.parkrun_url}
    num_without_url = sum(1 for user in users for a in user.activity_set.all() if a.parkrun_duration and not a.parkrun_url)
    if num_without_url:
        logger.info(f"{num_without_url} parkruns have no event url. Fetch all Parkrun results to get them")
    num_events = num_volunteers = 0
    # Latest first because the total runs shown by parkrun become out of date
    for url in sorted(dates, key=dates.get, reverse=True):
        try:
            event = get_parkrun_event(request, url)
        except ValueError as e:
            logger.warning(f"Unable to read {url} {e}")
            messages.warning(request, f"No parkrun results found at {url}")
            continue
        except HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                logger.info(f"No parkrun results found at {url} 404")
                continue
            logger.info(f"No parkrun results found at {url} HTTPError")
            break
        except requests.exceptions.RequestException:
            logger.warning(f"Unable to fetch parkrun results at {url} RequestException")
            break
        num_events += 1
        num_volunteers += sum(save_volunteer(user, event) for user in users)
    messages.info(request, f"{num_events} of {len(dates)} parkrun events are available, with {num_volunteers} volunteers in this challenge")
    return redirect('index', challenge_id=challenge_id)


@athlete_or_admin_required
@require_POST
def delete_activities(request, challenge_id, strava_id):
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    social_account = social_account_with_sorted_activities(strava_id)
    Activity.objects.filter(challenge.activity_filter(), athlete=social_account.user).delete()
    return redirect('view-activities', challenge_id=challenge_id, strava_id=strava_id)


@login_required
@require_POST
def delete_activities_all(request, challenge_id):
    """Delete activities in challenge for all users - requires admin access"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    if request.user.is_superuser:
        Activity.objects.filter(challenge.activity_filter(), athlete__socialaccount__provider='strava').delete()
        messages.info(request, "All users' activities in this challenge deleted")
    else:
        messages.info(request, "Superuser access required to delete all users' activities")
    return redirect('index', challenge_id=challenge_id)


def save_goal_override(user_challenge: UserChallenge, minutes: str, seconds: str | None) -> None:
    """Save the goal typed by a superuser. If minutes are blank, or not changed from the calculated goal, then it is not an override"""
    if minutes:
        goal_duration = datetime.timedelta(minutes=int(minutes), seconds=int(seconds or 0))
        if goal_duration == user_challenge.goal_duration:
            return
        user_challenge.goal_is_override = True
    else:
        goal_duration = None
        user_challenge.goal_is_override = False
    user_challenge.goal_duration = goal_duration
    user_challenge.save(update_fields=["goal_duration", "goal_is_override"])


@login_required()
def member(request, challenge_id=None):
    """Update member details for currently logged-in user

    First name
    Last name
    Parkrun ID
    Goal Duration - only for superusers and if challenge_id supplied. Leave blank to calculate it from parkrun results

    If challenge_id is supplied, saving enters the user in the challenge, or enters them again if they had left
    """
    challenge = None if challenge_id is None else get_object_or_404(Challenge, pk=challenge_id)
    user = request.user
    if request.method == "POST":
        user.first_name = request.POST.get("first-name", user.first_name)
        user.last_name = request.POST.get("last-name", user.last_name)
        previous_parkrun_id = user.parkrun_id
        user.parkrun_id = int(request.POST.get("parkrun-id") or 0) or None  # converts empty string to None
        user.save()
        is_new_parkrun_id = user.parkrun_id != previous_parkrun_id
        if challenge is not None:
            user_challenge, _ = UserChallenge.objects.update_or_create(athlete=user, challenge=challenge,
                                                                       defaults={"cancel_time": None})
            if user.is_superuser and "goal-minutes" in request.POST:
                save_goal_override(user_challenge, request.POST["goal-minutes"], request.POST.get("goal-seconds"))
        if is_new_parkrun_id:
            # Goals calculated from another parkrunner's results are not valid
            UserChallenge.objects.filter(
                athlete=user, goal_is_override=False, challenge__in=Challenge.objects.filter(Challenge.open_filter())
            ).update(goal_duration=None)
        if challenge is not None or is_new_parkrun_id:
            update_goals(request, user)
        if challenge is None:
            return redirect("challenges")
        return redirect("index", challenge_id=challenge_id)
    context = {"challenge": challenge}
    if challenge is not None:
        user_challenge = UserChallenge.objects.filter(athlete=user, challenge=challenge).first()
        previous = (UserChallenge.objects.filter(athlete=user, goal_duration__isnull=False).exclude(challenge=challenge)
                    .order_by(F("challenge__earliest_time").desc(nulls_last=True)).first())
        # User.goal_duration is the goal saved before there were challenges
        previous_goal = previous.goal_duration if previous else user.goal_duration
        goal_duration = user_challenge.goal_duration if user_challenge else None
        context["goal_is_override"] = user_challenge is not None and user_challenge.goal_is_override
        context["is_entered"] = user_challenge is not None and user_challenge.cancel_time is None
        if goal_duration is None and previous_goal is not None:
            context["previous_goal"] = min_sec(previous_goal)
        if goal_duration is not None:
            context["goal"] = min_sec(goal_duration)
            context["goal_minutes"] = int(goal_duration.total_seconds() // 60)
            context["goal_seconds"] = int(goal_duration.total_seconds() % 60)
    return render(request, "django_bpaml_strava/member.html", context=context)


@login_required
@require_POST
def leave_challenge(request, challenge_id):
    """Logged-in user leaves the challenge. Activities and goal are kept in case they enter again"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    updated = UserChallenge.objects.filter(
        athlete=request.user, challenge=challenge, cancel_time__isnull=True
    ).update(cancel_time=timezone.now())
    if updated:
        messages.info(request, f"You have left {challenge.title}")
    return redirect("index", challenge_id=challenge_id)


@login_required
@require_POST
def athlete_leave_challenge(request, challenge_id, strava_id):
    """Administrator takes an athlete out of the challenge. Activities and goal are kept in case they enter again"""
    if not is_administrator(request.user):
        raise PermissionDenied("Only administrators can make other athletes leave a challenge")
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    social_account = get_object_or_404(SocialAccount.objects.select_related("user"), uid=strava_id, provider="strava")
    updated = UserChallenge.objects.filter(
        athlete=social_account.user, challenge=challenge, cancel_time__isnull=True
    ).update(cancel_time=timezone.now())
    if updated:
        user = social_account.user
        logger.info(f"{request.user} made {user.pk=} {user} leave {challenge}")
        messages.info(request, f"{user.first_name} {user.last_name} has left {challenge.title}")
    return redirect("view-activities", challenge_id=challenge_id, strava_id=strava_id)


@athlete_or_admin_required
def volunteer(request, challenge_id, strava_id):
    """Add manually entered volunteer details for currently logged-in user

    volunteer-location
    volunteer-event
    """
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    social_account = social_account_with_sorted_activities(strava_id, challenge)
    if request.method == "POST":
        # If event number missing (empty str), check latest results
        url = parkrun_event_url(request.POST.get("volunteer-location"), request.POST.get("volunteer-event") or "latestresults")
        try:
            event = get_parkrun_event(request, url)
        except requests.exceptions.RequestException:
            return redirect('view-activities', challenge_id=challenge_id, strava_id=strava_id)
        except ValueError:
            logger.exception(f"Unable to read {url}")
            messages.error(request, f"No parkrun results found at {url}")
            return redirect('view-activities', challenge_id=challenge_id, strava_id=strava_id)
        if not save_volunteer(social_account.user, event):
            messages.warning(request, "You are not listed as a volunteer at that event.")
        elif not challenge.includes_date(event.date):
            messages.warning(request, f"Saved, but {event.date:%d %b %Y} is not in {challenge.title}")
        return redirect('view-activities', challenge_id=challenge_id, strava_id=strava_id)
    else:
        context = {'challenge': challenge, 'athlete': social_account}
        return render(request, "django_bpaml_strava/volunteer.html", context=context)


def zi_from_strava_timezone(strava_timezone) -> zoneinfo.ZoneInfo | datetime.timezone:
    list_timezone = strava_timezone.split(' ')
    timezone_name = list_timezone[1]
    try:
        return zoneinfo.ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        logger.warning(f"Timezone not found for {strava_timezone} in strava activity")
        # Parse the offset from the string
        match = re.search(r'GMT([+-])(\d+):(\d+)', list_timezone[0])
        if match:
            sign = 1 if match.group(1) == '+' else -1
            hours = int(match.group(2))
            minutes = int(match.group(3))
            offset = datetime.timedelta(hours=sign * hours, minutes=sign * minutes)
            logger.info(f"Using offset {offset}")
            return datetime.timezone(offset)
        else:
            # Fallback to UTC if parsing fails
            logger.warning("Using UTC")
            return datetime.timezone.utc


@login_required()
def view_athlete_activity_chart(request, challenge_id, strava_id):
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    # Get activities for the user
    social_account = social_account_with_sorted_activities(strava_id, challenge)

    # Prepare data for the chart
    activities = social_account.user.activity_set.all()
    factors = challenge.score_factors
    dct_score = score_for_athlete(activities, social_account.goal_duration, factors,
                                  influencer_points_by_date(social_account.user, activities, factors.influencer))
    if not dct_score["dates"]:
        messages.info(request, f"No runs to chart yet in {challenge.title}")
        return redirect('view-activities', challenge_id=challenge_id, strava_id=strava_id)
    dates = dct_score["dates"]
    days: list[int] = dct_score["days"]
    durations = dct_score["durations"]
    labels = []
    volunteer_dates = dct_score["volunteer_dates"]
    volunteer_locations = dct_score["volunteer_locations"]
    # If not enough datapoints for a line of best fit then plot on horizontal line through goal time
    slope = dct_score["sandbagging_slope"]
    intercept = dct_score["best_fit_intercept"]  # social_account.goal_duration.total_seconds()/60
    shortfall: int = dct_score["shortfall"]  # number of seconds shortfall
    slowdown: float = dct_score["slowdown"]  # number of seconds slowdown
    r_value = dct_score["r_value"]

    for activity in social_account.user.activity_set.all():
        # Get the fastest duration between the two measurements strava and parkrun
        fastest = activity.get_fastest()
        if fastest is not None:
            if activity.location:
                labels.append(activity.location + "<br>" + min_sec(fastest))
            else:
                labels.append(min_sec(fastest))

    # Create the Plotly figure
    fig = go.Figure()
    fig.add_trace(go.Scatter(
        x=dates,
        y=durations,
        mode='markers+text',
        name='All runs',  # f'{social_account.user.get_full_name()}',
        text=labels,
        textposition='top center',
        textfont=dict(size=10),
    ))

    if len(dates) > 0 and social_account.goal_duration:
        if len(dates) == 1:
            # Single data point for goal time
            fig.add_trace(go.Scatter(
                x=[dates[0]],
                y=[social_account.goal_duration.total_seconds() / 60] * 1,
                mode='lines',
                name=f'Goal {min_sec(social_account.goal_duration)} (shortfall={shortfall}s)',
            ))
        else:
            # horizontal line for goal time
            fig.add_trace(go.Scatter(
                x=[dates[0], dates[-1]],
                y=[social_account.goal_duration.total_seconds() / 60] * 2,
                mode='lines',
                name=f'Goal {min_sec(social_account.goal_duration)} (shortfall={shortfall}s)',
            ))

    # Convert dates to numeric values (days since first date)
    best_dates = dct_score["best_dates"]
    best_durations = dct_score["best_durations"]
    best_days = dct_score["best_days"]
    if len(dates) > 1:
        # Create points for the line of best fit across entire date range
        line_x = [best_dates[0], best_dates[-1]]
        line_y = [intercept, slope * best_days[-1] + intercept]

        # Add line of best fit
        fig.add_trace(go.Scatter(
            x=line_x,
            y=line_y,
            mode='lines',
            name=f'Line of best fit (r={r_value:.3f}), {dct_score["num_run"]} best points, {dct_score["num_location"]} locations',
            line=dict(dash='dash', color='green')
        ))
        # Highlight the 8 points used
        fig.add_trace(go.Scatter(
            x=best_dates,
            y=best_durations,
            mode='lines+markers',
            name=f'Points used for fit (slowdown={int(slowdown+0.5)}s)',
            marker=dict(size=12, color='green', symbol='circle-open', line=dict(width=2))
        ))

    if len(volunteer_locations) > 0:
        # Highlight volunteered
        volunteer_durations = [slope * (d - best_dates[0]).days + intercept for d in volunteer_dates]
        fig.add_trace(go.Scatter(
            x=volunteer_dates,
            y=volunteer_durations,
            text=volunteer_locations,
            textposition='top center',
            mode='markers+text',
            name=f'Volunteered {len(volunteer_dates)} times',
            marker=dict(size=12, line_color='midnightblue', color='lightskyblue', symbol='triangle-down-dot', line=dict(width=2))
        ))

    # Set up x-axis to show every Saturday
    if dates:
        first_date = dates[0]
        fig.update_xaxes(
            tick0=first_date,
            dtick=7 * 24 * 60 * 60 * 1000,  # 7 days in milliseconds
            tickformat='%Y-%m-%d',
            tickangle=-45
        )

    fig.update_layout(
        title=f'Activity times {social_account.user.get_full_name()}',
        xaxis_title='Date',
        yaxis_title='Parkrun time (minutes)',
        hovermode='x unified',
        width=1200,
        height=600,
    )

    cdn = {'include_plotlyjs': 'cdn'}

    context = {
        'challenge': challenge,
        'athlete': social_account,
        'chart_htmls': [fig.to_html(config={"responsive": True}, full_html=False, default_width='100%', **cdn)]
    }

    return render(request, 'django_bpaml_strava/athlete_chart.html', context)


@login_required()
def view_athlete_activity_map(request, challenge_id, strava_id, activity_id):
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    # Get activities for the user
    social_account = social_account_with_sorted_activities(strava_id, challenge)
    for activity in social_account.user.activity_set.all():
        if activity.activity_id == activity_id:
            break
    else:
        raise Http404()

    figure = folium.Figure()
    if activity.polyline:
        # Decode the polyline
        decoded_coords = polyline.decode(activity.polyline)
        # Create a map centered around the center of the polyline
        if decoded_coords:
            max_lat = max(decoded_coords, key=lambda x: x[0])[0]
            min_lat = min(decoded_coords, key=lambda x: x[0])[0]
            max_lon = max(decoded_coords, key=lambda x: x[1])[1]
            min_lon = min(decoded_coords, key=lambda x: x[1])[1]
            map_center = (max_lat + min_lat) / 2, (max_lon + min_lon) / 2

            # OpenStreetMap refuses tiles (403) without a Referer. Django's default Referrer-Policy "same-origin"
            # sends none to other sites, so allow the tiles to be sent this site's origin, but not the page path
            m = folium.Map(location=[map_center[0], map_center[1]],
                           width=1200, height=600, zoom_start=15,
                           tiles=folium.TileLayer("OpenStreetMap", referrerPolicy="strict-origin-when-cross-origin"))
            # Add the polyline to the map
            folium.PolyLine(decoded_coords, color="blue", weight=2.5, opacity=1).add_to(m)

            m.add_to(figure)

    # Render and send to template
    figure.render()
    context = {
        'challenge': challenge,
        'athlete': social_account,
        'activity': activity,
        'map': figure,
    }
    return render(request, 'django_bpaml_strava/athlete_map.html', context)


@athlete_or_admin_required
def calculate_deviation(request, challenge_id, strava_id):
    """Fetch full activity for every strava activity for this strava id so that splits and standard deviations can be calculated"""
    challenge = get_object_or_404(Challenge, pk=challenge_id)
    social_account = social_account_with_sorted_activities(strava_id, challenge)
    for activity in social_account.user.activity_set.all():
        if activity.strava_duration and activity.activity_id and activity.strava_json is None:
            save_activity_from_id(strava_id, activity.activity_id)
    return redirect("view-activities", challenge_id=challenge_id, strava_id=strava_id)
