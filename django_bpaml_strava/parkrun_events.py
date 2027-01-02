"""
Cached parkrun results pages, and what is calculated from them: volunteers and influencer points
"""
import datetime
import logging
from collections.abc import Iterable

from django.contrib import messages
from django.utils import timezone

from django_bpaml_strava.models import Activity, ParkrunEvent, User
from django_bpaml_strava.parkrun_fetcher import (EVENT_URL_PATTERN, fetch_parkrun_event_page, parkrun_event_url,
                                                 parse_parkrun_event)

logger = logging.getLogger(__name__)


def get_parkrun_event(request, url: str) -> ParkrunEvent:
    """
    Results of one parkrun, which are only fetched if they are not in the cache

    url: results page with an event number, or for latest results which is always fetched to find the event number
    Raises RequestException if parkrun is not available, or ValueError if the page has no results
    """
    event = ParkrunEvent.objects.filter(url=url).first()
    if event is not None:
        logger.info(f"Parkrun event from cache {url} fetched {event.fetched_time:%Y-%m-%d %H:%M} UTC")
        return event
    logger.info(f"Parkrun event from internet {url}")
    dct_event = parse_parkrun_event(fetch_parkrun_event_page(request, url))
    if not EVENT_URL_PATTERN.match(url):
        url = url.replace("/latestresults/", f"/{dct_event['event_number']}/")
    event, created = ParkrunEvent.objects.get_or_create(url=url, defaults=dct_event)
    logger.info(f"Parkrun event {'saved in' if created else 'was already in'} cache {url} "
                f"with {len(event.results)} finishers and {len(event.volunteer_ids)} volunteers")
    return event


def refresh_parkrun_event(request, event: ParkrunEvent) -> None:
    """
    Fetch results again because parkrun has corrected them
    """
    logger.info(f"Parkrun event from internet to replace cache {event.url}")
    replace_parkrun_event(event, parse_parkrun_event(fetch_parkrun_event_page(request, event.url)))


def replace_parkrun_event(event: ParkrunEvent, dct_event: dict) -> None:
    """
    Replace cached results with newer ones from parse_parkrun_event

    Finishers may have done more parkruns since the event was first fetched, so keep the lowest total for each of them
    """
    original_runs = {r["parkrunner_id"]: r["runs"] for r in event.results if r["runs"] > 0}
    for result in dct_event["results"]:
        if result["runs"] > 0:
            result["runs"] = min(result["runs"], original_runs.get(result["parkrunner_id"], result["runs"]))
    for k, v in dct_event.items():
        setattr(event, k, v)
    event.fetched_time = timezone.now()
    event.save()


def save_uploaded_parkrun_event(url: str, dct_event: dict) -> ParkrunEvent:
    """Cache results from a saved page, or replace them if they are already in the cache"""
    event, created = ParkrunEvent.objects.get_or_create(url=url, defaults=dct_event)
    if not created:
        replace_parkrun_event(event, dct_event)
    logger.info(f"Parkrun event from uploaded page {'saved in' if created else 'replaced in'} cache {url}")
    return event


def save_volunteer(user: User, event: ParkrunEvent) -> bool:
    """Record on the athlete's activity for that day that they volunteered. Return False if they are not a volunteer"""
    if user.parkrun_id is None or user.parkrun_id not in event.volunteer_ids:
        return False
    activity = Activity.objects.filter(athlete=user, date=event.date).first()
    if activity is None:
        activity = Activity(athlete=user, activity_id=int(f"{user.parkrun_id}{event.date:%Y%m%d}"), date=event.date)
    activity.location = event.location
    activity.volunteer_event = event.event_number
    activity.parkrun_url = event.url
    activity.save()
    return True


def influencer_points(event: ParkrunEvent, parkrun_id: int, factor: float) -> float:
    """
    Points for finishing near someone who has done few parkruns

    factor: points if one place away from a first timer. One point less for each extra place, and for each parkrun the
        other finisher had already done. The other finisher who gives the most points is used
    """
    position = next((r["position"] for r in event.results if r["parkrunner_id"] == parkrun_id), None)
    if position is None:
        logger.debug(f"Influencer {parkrun_id=} {event.url}: not in results so 0 points")
        return 0
    # Finishers with 0 runs are unknown so they can't be counted, but they still take up a place
    candidates = [(factor - (abs(r["position"] - position) - 1) - (r["runs"] - 1), r)
                  for r in event.results if r["position"] != position and r["runs"] > 0]
    points, best = max(candidates, key=lambda c: c[0], default=(0, None))
    points = max(0, points)
    if best is None or points == 0:
        logger.debug(f"Influencer {parkrun_id=} {event.url}: position {position}, no one near enough so 0 points")
    else:
        logger.debug(f"Influencer {parkrun_id=} {event.url}: position {position}, {points:g} points from position "
                     f"{best['position']} with {best['runs']} parkruns")
    return points


def influencer_points_by_date(user: User, activities: Iterable[Activity], factor: float) -> dict[datetime.date, float]:
    """Influencer points for each run which has cached results"""
    if not factor or user.parkrun_id is None:
        return {}
    runs = [a for a in activities if a.parkrun_duration]
    dates = {a.parkrun_url: a.date for a in runs if a.parkrun_url}
    points = {dates[event.url]: influencer_points(event, user.parkrun_id, factor)
              for event in ParkrunEvent.objects.filter(url__in=dates)}
    logger.info(f"Influencer for {user.pk=}: {len(points)} of {len(runs)} parkruns from cache. "
                f"{len(runs) - len(dates)} parkruns have no event url")
    return points
