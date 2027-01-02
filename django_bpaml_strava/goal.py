"""
Calculate the goal duration of an athlete in a challenge from their parkrun history
"""
import datetime
import logging

import requests
from django.contrib import messages

from django_bpaml_strava.age_grade import duration_for_age_grade, estimate_age
from django_bpaml_strava.models import Challenge, UserChallenge
from django_bpaml_strava.parkrun_fetcher import fetch_parkrunner_page, parse_age_category, parse_parkruns
from django_bpaml_strava.scoring import min_sec

logger = logging.getLogger(__name__)

# Parkruns must be this long before the challenge starts to count towards the goal
DAYS_BEFORE_CHALLENGE = 30
MAXIMUM_PARKRUNS = 100
# Goal is the 95th lowest age grade i.e. 6th highest of 100, or the highest if there are 95 or fewer
AGE_GRADE_RANK = 95
DAYS_PER_YEAR = 365.25


class GoalError(Exception):
    """Goal can't be calculated. The message is suitable for showing to the athlete"""


def goal_age_grade(parkruns: list[dict], challenge: Challenge) -> float:
    """Age grade percent which the athlete should aim for in the challenge"""
    cutoff = challenge.first_date - datetime.timedelta(days=DAYS_BEFORE_CHALLENGE)
    eligible = sorted((p for p in parkruns if p["date"] < cutoff), key=lambda p: p["date"])[-MAXIMUM_PARKRUNS:]
    if not eligible:
        raise GoalError(f"you have no parkruns with an age grade before {cutoff:%d %b %Y}")
    age_grades = sorted(p["age_grade"] for p in eligible)
    return age_grades[min(AGE_GRADE_RANK, len(age_grades)) - 1]


def estimate_age_on(date: datetime.date, parkruns: list[dict], category: tuple[str, int, int]) -> int:
    """
    Estimate age on date from the parkrun closest to one year earlier

    That parkrun is at the same time of year so the athlete has normally had one birthday since. If the closest is
    in another year, add the number of years to the nearest whole year.
    """
    sex, category_min, category_max = category
    year_earlier = date - datetime.timedelta(days=DAYS_PER_YEAR)
    parkrun = min(parkruns, key=lambda p: abs(p["date"] - year_earlier))
    # The category is for the most recent parkrun, so the athlete may have been younger. Allow one year for birthdays
    years_before_category = (max(p["date"] for p in parkruns) - parkrun["date"]).days / DAYS_PER_YEAR
    age = estimate_age(sex, parkrun["parkrun_duration"], parkrun["age_grade"],
                       min_age=int(category_min - years_before_category - 1),
                       max_age=int(category_max - years_before_category + 1))
    return age + round((date - parkrun["date"]).days / DAYS_PER_YEAR)


def calculate_goal_duration(parkruns: list[dict], category: tuple[str, int, int] | None,
                            challenge: Challenge) -> datetime.timedelta:
    """
    Time which gives the athlete their goal age grade at the age they will be at the end of the challenge

    parkruns: from parse_parkruns
    category: from parse_age_category
    """
    if challenge.first_date is None or challenge.last_date is None:
        raise GoalError("the challenge doesn't have a start and an end")
    if category is None:
        raise GoalError("parkrun doesn't show your age category")
    parkruns = [p for p in parkruns if p["age_grade"] and p["parkrun_duration"]]
    percent = goal_age_grade(parkruns, challenge)
    age = estimate_age_on(challenge.last_date, parkruns, category)
    duration = duration_for_age_grade(category[0], age, percent)
    logger.info(f"Goal for {challenge} is {percent}% at age {age} = {duration}")
    return duration


def challenges_needing_goal(user) -> list[UserChallenge]:
    """Current and future challenges the athlete is entered in, except where an administrator set the goal"""
    return list(UserChallenge.objects.filter(
        athlete=user, cancel_time__isnull=True, goal_is_override=False,
        challenge__in=Challenge.objects.filter(Challenge.open_filter())).select_related("challenge"))


def update_goals(request, user) -> None:
    """
    Calculate the goals of athlete for all the current and future challenges they are entered in

    Goals set by an administrator are not changed. If there is a problem the existing goals are kept and the athlete is told
    """
    user_challenges = challenges_needing_goal(user)
    if not user_challenges:
        return
    if user.parkrun_id is None:
        messages.warning(request, "Enter your Parkrun ID in your member details so that your goal time can be calculated")
        return
    try:
        soup = fetch_parkrunner_page(request, user)
        parkruns = parse_parkruns(request, soup)
    except (requests.exceptions.RequestException, ValueError):
        logger.exception(f"Unable to fetch parkruns for goal of {user.pk=}")
        messages.warning(request, "Your goal time could not be calculated because your parkrun results are not available. "
                                  "Save your member details to try again")
        return
    save_goals(request, user_challenges, parkruns, parse_age_category(soup))


def save_goals(request, user_challenges: list[UserChallenge], parkruns: list[dict],
               category: tuple[str, int, int] | None, whose: str = "Your") -> None:
    """Calculate and save goals from the contents of the parkrunner page. whose: start of the messages to the user"""
    for user_challenge in user_challenges:
        title = user_challenge.challenge.title
        try:
            user_challenge.goal_duration = calculate_goal_duration(parkruns, category, user_challenge.challenge)
        except GoalError as e:
            messages.warning(request, f"{whose} goal time for {title} could not be calculated because {e}")
            continue
        user_challenge.save(update_fields=["goal_duration"])
        messages.info(request, f"{whose} goal time for {title} is {min_sec(user_challenge.goal_duration)}")
