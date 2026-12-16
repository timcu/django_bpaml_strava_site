import datetime
import functools
import json
import logging
import pprint
import re
from zoneinfo import ZoneInfoNotFoundError

import requests
import zoneinfo
from allauth.socialaccount.models import SocialAccount
from bs4 import BeautifulSoup
from django.shortcuts import get_object_or_404, render, redirect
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

from django_bpaml_strava.models import Activity, Event, UserEvent
from django_bpaml_strava.scoring import min_sec, pace_std_dev, score_for_athlete
from django_bpaml_strava.strava_token import fetch_strava_token

logger = logging.getLogger(__name__)
# Headers required by parkrun to validate source
HEADERS_PARKRUN = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.5',
    'Accept-Encoding': 'gzip, deflate, br',
    'Connection': 'keep-alive',
    'Upgrade-Insecure-Requests': '1'
}


def can_change_athlete(user, social_account: SocialAccount) -> bool:
    """Athletes can change their own activities. Administrators can change anyone's"""
    return user.is_staff or user.is_superuser or user == social_account.user


def athlete_or_admin_required(view):
    """Decorator for views which change activities, or use the Strava token, of the athlete with strava_id"""
    @login_required
    @functools.wraps(view)
    def wrapper(request, event_id, strava_id, *args, **kwargs):
        social_account = get_object_or_404(SocialAccount.objects.select_related("user"), uid=strava_id, provider="strava")
        if not can_change_athlete(request.user, social_account):
            raise PermissionDenied("You can only change your own activities")
        return view(request, event_id, strava_id, *args, **kwargs)
    return wrapper


def list_active_strava_accounts(event: Event):
    """Athletes entered in event with their activities in the event and their goal_duration for the event"""
    return SocialAccount.objects.filter(
        provider='strava',
        user__userevent__event=event,
        user__userevent__cancel_time__isnull=True,
    ).select_related('user').prefetch_related(
        Prefetch("user__activity_set", queryset=Activity.objects.filter(event.activity_filter()).order_by("date"))
    ).annotate(
        goal_duration=F("user__userevent__goal_duration"),
        volunteered=Count('user__activity', filter=(Q(user__activity__volunteer_event__isnull=False)
                                                    & event.activity_filter("user__activity__"))),
    ).order_by(
        Lower('user__last_name'), Lower('user__first_name')
    )


def events_page(request):
    """List all events, latest first"""
    context = {'events': Event.objects.order_by(F("earliest_time").desc(nulls_last=True), "title")}
    return render(request, 'django_bpaml_strava/events.html', context)


def index_page(request, event_id):
    """Find all athletes """
    event = get_object_or_404(Event, pk=event_id)
    list_social_accounts = list_active_strava_accounts(event)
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
    context = {'event': event, 'athletes': list_social_accounts}
    return render(request, 'django_bpaml_strava/athletes.html', context)


@login_required
def calculate_deviations(request, event_id):
    """Fetch full activity for every strava activity for all active strava id so that splits and standard deviations can be calculated"""
    event = get_object_or_404(Event, pk=event_id)
    if not request.user.is_superuser:
        messages.info(request, "Superuser access required to calculate deviations for all users")
        return redirect("index", event_id=event_id)
    list_social_accounts = list_active_strava_accounts(event)
    for social_account in list_social_accounts:
        for activity in social_account.user.activity_set.all():
            if activity.strava_duration and activity.activity_id and activity.strava_json is None:
                save_activity_from_id(social_account.uid, activity.activity_id)
    return redirect("athletes-scores", event_id=event_id)


def athletes_scores(request, event_id):
    """Find all athletes scores and render sorted by place"""
    event = get_object_or_404(Event, pk=event_id)
    factors = event.score_factors
    list_social_accounts = list_active_strava_accounts(event)
    for sa in list_social_accounts:
        sa.score = score_for_athlete(sa.user.activity_set.all(), sa.goal_duration, factors)
    list_social_accounts = sorted(list_social_accounts, key=lambda a: a.score.get('total', -1000), reverse=True)
    for i, sa in enumerate(list_social_accounts):
        sa.score['place'] = i + 1
    context = {'event': event, 'athletes': list_social_accounts}
    return render(request, 'django_bpaml_strava/athletes_scores.html', context)


def athlete_page(request, event_id, strava_id):
    """Find just the one athlete with the supplied strava id"""
    event = get_object_or_404(Event, pk=event_id)
    a = social_account_with_sorted_activities(strava_id, event)
    context = {'event': event, 'athlete': a, 'can_change': can_change_athlete(request.user, a)}
    return render(request, 'django_bpaml_strava/athlete.html', context)


def social_account_with_sorted_activities(strava_id: str, event: Event | None = None):
    """
    Athlete with activities in date order

    event: limit activities to this event and set goal_duration for it. Omit when saving or deleting
        so that existing activities are always found
    """
    activities = Activity.objects.order_by("date")
    if event is not None:
        activities = activities.filter(event.activity_filter())
    social_account = (SocialAccount.objects.filter(uid=strava_id, provider='strava')
                      .select_related("user")
                      .prefetch_related(
                          Prefetch(
                            "user__activity_set",
                            queryset=activities
                          )
                        )
                      .first())
    if event is not None:
        user_event = UserEvent.objects.filter(athlete=social_account.user, event=event).first()
        social_account.goal_duration = user_event.goal_duration if user_event else None
    for a in social_account.user.activity_set.all():
        if a.volunteer_event is not None:
            location = re.sub(r'[^a-z]', '', a.location.lower())
            a.volunteer_url = f"https://www.parkrun.com.au/{location}/results/{a.volunteer_event}/"
        dct = pace_std_dev(a)
        a.html_deviation = dct["html_deviation"]
        a.strava_activity = dct["strava_activity"]
    return social_account


@login_required
def view_activities(request, event_id, strava_id):
    event = get_object_or_404(Event, pk=event_id)
    # Get the stored, and possibly refreshed, access token for this athlete
    social_account = social_account_with_sorted_activities(strava_id, event)
    context = {'event': event, 'athlete': social_account,
               'can_change': can_change_athlete(request.user, social_account)}
    return render(request, 'django_bpaml_strava/athlete.html', context)


def fetch_activities_from_strava(strava_id, event: Event):
    """Fetch all the strava activities for a user during event without saving them"""
    social_token = fetch_strava_token(strava_id)

    # Define the endpoint and headers
    url = 'https://www.strava.com/api/v3/athlete/activities'
    headers = {'Authorization': f'Bearer {social_token.token}'}

    # Define parameters for the request
    params = {
        'page': 1,
        'per_page': 200,
    }
    if event.earliest_time is not None:
        params['after'] = int(event.earliest_time.timestamp())
    if event.latest_time is not None:
        params['before'] = int(event.latest_time.timestamp())

    # Long events can have more than one page of activities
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
def fetch_and_view_activities(request, event_id, strava_id):
    """Fetch activities from strava, no filtering, and display asking user which ones should be saved

    Triggered by URL 'bpaml-strava/show-unsaved-activities-available-on-strava'
    """
    event = get_object_or_404(Event, pk=event_id)
    list_strava_activities = fetch_activities_from_strava(strava_id, event)
    if list_strava_activities is None:
        return index_page(request, event_id)
    social_account = social_account_with_sorted_activities(strava_id, event)
    # omit the ones already saved
    set_activity_id = set(Activity.objects.filter(athlete=social_account.user).values_list('activity_id', flat=True))
    list_new_strava_activities = [d for d in list_strava_activities if d['id'] not in set_activity_id]
    for a in list_new_strava_activities:
        if 'start_date_local' in a:
            a['start_time_local'] = datetime.datetime.strptime(a["start_date_local"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=None)
            logger.debug(f"{a['start_date_local']=} on {a['start_time_local']=}")
    # display the results
    context = {'event': event, 'athlete': social_account, 'can_change': True,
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
def save_activity(request, event_id, strava_id, activity_id):
    save_activity_from_id(strava_id, activity_id)
    # requery db to include new activity
    return redirect("view-activities", event_id=event_id, strava_id=strava_id)


@athlete_or_admin_required
@require_POST
def delete_activity(request, event_id, strava_id, activity_id):
    social_account = social_account_with_sorted_activities(strava_id)
    for a in social_account.user.activity_set.all():
        if a.activity_id == activity_id:
            a.delete()
            logger.info(f"Deleted activity {a.activity_id}")
            break
        logger.info(f"activity {a.activity_id} != {activity_id}")
    else:
        logger.error("Activity not found")
    return redirect('view-activities', event_id=event_id, strava_id=strava_id)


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
def fetch_and_save_activities(request, event_id, strava_id):
    """Fetch activities from strava, filter out non-parkrun events and save the rest if nothing else
    already saved for that date"""
    event = get_object_or_404(Event, pk=event_id)
    lst_strava_activities = fetch_activities_from_strava(strava_id, event)
    if lst_strava_activities is None:
        return index_page(request, event_id)
    save_activities(strava_id, lst_strava_activities)
    return redirect('view-activities', event_id=event_id, strava_id=strava_id)


@login_required
def fetch_and_save_activities_all(request, event_id):
    """Fetch activities from strava, filter out non-parkrun events and save the rest if nothing else
    already saved for that date for all users. Requires admin access"""
    event = get_object_or_404(Event, pk=event_id)
    if request.user.is_superuser:
        list_social_accounts = list_active_strava_accounts(event)
        for sa in list_social_accounts:
            list_strava_activities = fetch_activities_from_strava(sa.uid, event)
            if list_strava_activities:
                save_activities(sa.uid, list_strava_activities)
        messages.info(request, "All users' activities fetched")
    else:
        messages.info(request, "Superuser access required to fetch all users' activities")
    return redirect('index', event_id=event_id)


def fetch_parkruns(request, social_account, event: Event):
    """Fetch all the parkrun results for a user during event without saving them"""
    parkrun_id = social_account.user.parkrun_id
    if parkrun_id is None:
        messages.error(request, f"Parkrun id not found for user {social_account.user.get_full_name()}")
        raise TypeError(f"Parkrun id not found for user {social_account.user.get_full_name()}")
    url = f"https://www.parkrun.com.au/parkrunner/{parkrun_id}/all/"

    response = requests.get(url, headers=HEADERS_PARKRUN, timeout=10)
    try:
        # fetch HTML from parkrun or raise timeout exception if no response
        response.raise_for_status()
        soup = BeautifulSoup(response.content, 'lxml')
    except requests.exceptions.Timeout:
        messages.error(request, "The request timed out. Please try again later.")
        raise

    except requests.exceptions.HTTPError as e:
        if response.status_code == 404:
            messages.error(request, f"{response.status_code} The requested page was not found. {url}")
        elif response.status_code == 403:
            messages.error(request, f"{response.status_code} Access to this resource is forbidden. {url}")
        elif response.status_code >= 500:
            messages.error(request, f"{response.status_code} The server is experiencing issues. Please try again later. {url}")
        else:
            messages.error(request, f"{response.status_code} An error occurred: {url} {e}")
        raise

    except requests.exceptions.ConnectionError:
        messages.error(request, "Unable to connect to the server. Please check your internet connection.")
        raise

    except requests.exceptions.RequestException:
        messages.error(request, "An unexpected error occurred. Please try again.")
        raise

    tables = soup.find_all("table")
    for table in tables:
        caption_text = table.find("caption").get_text()
        if caption_text and caption_text.strip() == "All  Results":
            t = table
            break
    else:
        messages.info(request, "No parkrun results found")
        raise ValueError("No parkrun results found in html")

    trs = t.tbody.find_all("tr")
    messages.info(request, f"Found {len(trs)} parkrun results")
    logger.info(f"Found {len(trs)} parkrun results")
    dct_parkruns_by_date = {}
    for tr in trs:
        tds = tr.find_all("td")
        parkrun_date = datetime.datetime.strptime(tds[1].get_text(), "%d/%m/%Y").date()
        if event.includes_date(parkrun_date) and parkrun_date.weekday() == 5:
            time_parts = tds[4].get_text().split(":")
            part_seconds = 1
            total_seconds = 0
            # total the seconds, minutes and, if exists, hours
            for t in time_parts[::-1]:
                total_seconds += int(t) * part_seconds
                part_seconds *= 60
            dct_parkrun = {"location": tds[0].get_text(),
                           "date": parkrun_date,
                           "parkrun_duration": datetime.timedelta(seconds=total_seconds)}
            dct_parkruns_by_date[parkrun_date] = dct_parkrun
            logger.info(f"Save dict {dct_parkrun=}")
        else:
            logger.debug(f"Reject Location: {tds[0].get_text()}, Date: {parkrun_date}, Time: {tds[4].get_text()}")
    return dct_parkruns_by_date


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
    else:
        logger.info(f"Create {dct_parkrun['date']=} {dct_parkrun['location']}")
        a = Activity.objects.create(
            athlete=social_account.user,
            activity_id=int(f"{social_account.user.parkrun_id}{dct_parkrun['date']:%Y%m%d}"),
            date=dct_parkrun["date"],
            parkrun_duration=dct_parkrun["parkrun_duration"],
            location=dct_parkrun["location"],
            distance=5000,
        )
    a.save()
    return a


@athlete_or_admin_required
def fetch_and_save_parkruns(request, event_id, strava_id):
    """Fetch all the parkrun results for a user during event and save them"""
    event = get_object_or_404(Event, pk=event_id)
    social_account = social_account_with_sorted_activities(strava_id)
    try:
        dct_parkruns_by_date = fetch_parkruns(request, social_account, event)
    except (TypeError, requests.exceptions.Timeout, HTTPError, requests.exceptions.ConnectionError, requests.exceptions.RequestException):
        return redirect('view-activities', event_id=event_id, strava_id=strava_id)
    for dct_parkrun in dct_parkruns_by_date.values():
        create_activity_from_parkrun(social_account, dct_parkrun)
    return redirect('view-activities', event_id=event_id, strava_id=strava_id)


@login_required
def fetch_and_save_parkruns_all(request, event_id):
    """Delete activities for all users - requires admin access"""
    event = get_object_or_404(Event, pk=event_id)
    if request.user.is_superuser:
        list_social_accounts = list_active_strava_accounts(event)
        for sa in list_social_accounts:
            try:
                dct_parkruns_by_date = fetch_parkruns(request, sa, event)
                for dct_parkrun in dct_parkruns_by_date.values():
                    create_activity_from_parkrun(sa, dct_parkrun)
            except (TypeError, requests.exceptions.Timeout, HTTPError, requests.exceptions.ConnectionError,
                    requests.exceptions.RequestException):
                pass
        messages.info(request, "All users' parkruns fetched and saved")
    else:
        messages.info(request, "Superuser access required to fetch all users' parkruns")
    return redirect('index', event_id=event_id)


@athlete_or_admin_required
@require_POST
def delete_activities(request, event_id, strava_id):
    event = get_object_or_404(Event, pk=event_id)
    social_account = social_account_with_sorted_activities(strava_id)
    Activity.objects.filter(event.activity_filter(), athlete=social_account.user).delete()
    return redirect('view-activities', event_id=event_id, strava_id=strava_id)


@login_required
@require_POST
def delete_activities_all(request, event_id):
    """Delete activities in event for all users - requires admin access"""
    event = get_object_or_404(Event, pk=event_id)
    if request.user.is_superuser:
        Activity.objects.filter(event.activity_filter(), athlete__socialaccount__provider='strava').delete()
        messages.info(request, "All users' activities in this event deleted")
    else:
        messages.info(request, "Superuser access required to delete all users' activities")
    return redirect('index', event_id=event_id)


@login_required()
def member(request, event_id=None):
    """Update member details for currently logged-in user

    First name
    Last name
    Parkrun ID
    Goal Duration - only if event_id supplied. Saving enters the user in the event, or enters them again if they had left
    """
    event = None if event_id is None else get_object_or_404(Event, pk=event_id)
    user = request.user
    if request.method == "POST":
        user.first_name = request.POST.get("first-name", user.first_name)
        user.last_name = request.POST.get("last-name", user.last_name)
        user.parkrun_id = request.POST.get("parkrun-id") or None  # converts empty string to None
        user.save()
        if event is None:
            return redirect("events")
        if request.POST.get("goal-minutes") == "":
            goal_duration = None
        else:
            seconds = int(request.POST.get("goal-minutes")) * 60
            if request.POST.get("goal-seconds") != "":
                seconds += int(request.POST.get("goal-seconds"))
            goal_duration = datetime.timedelta(seconds=seconds)
        UserEvent.objects.update_or_create(athlete=user, event=event,
                                           defaults={"goal_duration": goal_duration, "cancel_time": None})
        return redirect("index", event_id=event_id)
    context = {"event": event}
    if event is not None:
        user_event = UserEvent.objects.filter(athlete=user, event=event).first()
        previous = (UserEvent.objects.filter(athlete=user, goal_duration__isnull=False).exclude(event=event)
                    .order_by(F("event__earliest_time").desc(nulls_last=True)).first())
        # User.goal_duration is the goal saved before there were events
        previous_goal = previous.goal_duration if previous else user.goal_duration
        if user_event:
            goal_duration = user_event.goal_duration
        else:
            goal_duration = previous_goal or datetime.timedelta(minutes=25)
        context["is_entered"] = user_event is not None and user_event.cancel_time is None
        if goal_duration is None and previous_goal is not None:
            context["previous_goal"] = min_sec(previous_goal)
        if goal_duration is not None:
            context["goal_minutes"] = int(goal_duration.total_seconds() // 60)
            context["goal_seconds"] = int(goal_duration.total_seconds() % 60)
    return render(request, "django_bpaml_strava/member.html", context=context)


@login_required
@require_POST
def leave_event(request, event_id):
    """Logged-in user leaves the event. Activities and goal are kept in case they enter again"""
    event = get_object_or_404(Event, pk=event_id)
    updated = UserEvent.objects.filter(
        athlete=request.user, event=event, cancel_time__isnull=True
    ).update(cancel_time=timezone.now())
    if updated:
        messages.info(request, f"You have left {event.title}")
    return redirect("index", event_id=event_id)


@athlete_or_admin_required
def volunteer(request, event_id, strava_id):
    """Update member details for currently logged-in user

    First name
    Last name
    Parkrun ID
    Goal Duration
    """
    event = get_object_or_404(Event, pk=event_id)
    social_account = social_account_with_sorted_activities(strava_id, event)
    if request.method == "POST":
        parkrun_id = str(social_account.user.parkrun_id)
        location = request.POST.get("volunteer-location")
        # Convert to lower case and remove all characters which are not letter of the alphabet
        location = re.sub(r'[^a-z]', '', location.lower())
        # If event number missing (empty str), check latest results
        event = request.POST.get("volunteer-event") or "latestresults"
        url = f"https://www.parkrun.com.au/{location}/results/{event}/"
        logger.info(f"Volunteer {location=} {event=} {url=}")
        response = requests.get(url, headers=HEADERS_PARKRUN, timeout=10)
        try:
            # fetch HTML from parkrun or raise timeout exception if no response
            response.raise_for_status()
            soup = BeautifulSoup(response.content, 'lxml')
        except requests.exceptions.Timeout:
            messages.error(request, "The request timed out. Please try again later.")
            return redirect('view-activities', event_id=event_id, strava_id=strava_id)

        except requests.exceptions.HTTPError as e:
            if response.status_code == 404:
                messages.error(request, f"{response.status_code} The requested page was not found. {url}")
            elif response.status_code == 403:
                messages.error(request, f"{response.status_code} Access to parkrun is forbidden.")
            elif response.status_code >= 500:
                messages.error(request, f"{response.status_code} The parkrun server is experiencing issues. Please try again later.")
            else:
                messages.error(request, f"{response.status_code} An error occurred: {e}")
            return redirect('view-activities', event_id=event_id, strava_id=strava_id)

        except requests.exceptions.ConnectionError:
            messages.error(request, "Unable to connect to parkrun server. Please check your internet connection.")
            return redirect('view-activities', event_id=event_id, strava_id=strava_id)

        except requests.exceptions.RequestException:
            messages.error(request, "An unexpected error occurred. Please try again.")
            return redirect('view-activities', event_id=event_id, strava_id=strava_id)
        print(soup)
        # return redirect('view-activities', event_id=event_id, strava_id=strava_id)
        div_content = soup.find("div", {"id": "content"})
        table = div_content.find("table", {"class": "Volunteers-table"})
        volunteer_links = table.find_all("a", href=True)
        volunteer_ids = [link["href"].split('/')[-1] for link in volunteer_links if "parkrunner" in link["href"]]
        logger.info(f"{volunteer_ids=}")
        if parkrun_id in volunteer_ids:
            div_results_header = soup.find("div", {"class": "Results-header"})
            location = div_results_header.find("h1").get_text().replace(" parkrun", "")
            span_date = div_results_header.find("span", {"class": "format-date"})
            parkrun_date = datetime.datetime.strptime(span_date.get_text(), "%Y-%m-%d").date()
            span_event = div_results_header.find_all("span")[-1]
            volunteer_event = int(span_event.get_text().replace("#", ""))
            if not event.includes_date(parkrun_date):
                messages.warning(request, f"Saved, but {parkrun_date:%d %b %Y} is not in {event.title}")
            for a in Activity.objects.filter(athlete=social_account.user):
                if parkrun_date == a.date:
                    a.location = location
                    a.volunteer_event = volunteer_event
                    a.save()
                    break
            else:
                a = Activity.objects.create(
                    athlete=social_account.user,
                    activity_id=int(f"{parkrun_id}{parkrun_date:%Y%m%d}"),
                    date=parkrun_date,
                    volunteer_event=volunteer_event,
                    location=location,
                )
                a.save()
        else:
            messages.warning(request, "You are not listed as a volunteer at that event.")
        return redirect('view-activities', event_id=event_id, strava_id=strava_id)
    else:
        context = {'event': event, 'athlete': social_account}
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
def view_athlete_activity_chart(request, event_id, strava_id):
    event = get_object_or_404(Event, pk=event_id)
    # Get activities for the user
    social_account = social_account_with_sorted_activities(strava_id, event)

    # Prepare data for the chart
    dct_score = score_for_athlete(social_account.user.activity_set.all(), social_account.goal_duration,
                                  event.score_factors)
    if not dct_score["dates"]:
        messages.info(request, f"No runs to chart yet in {event.title}")
        return redirect('view-activities', event_id=event_id, strava_id=strava_id)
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
        'event': event,
        'athlete': social_account,
        'chart_htmls': [fig.to_html(config={"responsive": True}, full_html=False, default_width='100%', **cdn)]
    }

    return render(request, 'django_bpaml_strava/athlete_chart.html', context)


@login_required()
def view_athlete_activity_map(request, event_id, strava_id, activity_id):
    event = get_object_or_404(Event, pk=event_id)
    # Get activities for the user
    social_account = social_account_with_sorted_activities(strava_id, event)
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

            m = folium.Map(location=[map_center[0], map_center[1]],
                           width=1200, height=600,
                           zoom_start=15, tiles="OpenStreetMap"
                           )
            # Add the polyline to the map
            folium.PolyLine(decoded_coords, color="blue", weight=2.5, opacity=1).add_to(m)

            m.add_to(figure)

    # Render and send to template
    figure.render()
    context = {
        'event': event,
        'athlete': social_account,
        'activity': activity,
        'map': figure,
    }
    return render(request, 'django_bpaml_strava/athlete_map.html', context)


@athlete_or_admin_required
def calculate_deviation(request, event_id, strava_id):
    """Fetch full activity for every strava activity for this strava id so that splits and standard deviations can be calculated"""
    event = get_object_or_404(Event, pk=event_id)
    social_account = social_account_with_sorted_activities(strava_id, event)
    for activity in social_account.user.activity_set.all():
        if activity.strava_duration and activity.activity_id and activity.strava_json is None:
            save_activity_from_id(strava_id, activity.activity_id)
    return redirect("view-activities", event_id=event_id, strava_id=strava_id)
