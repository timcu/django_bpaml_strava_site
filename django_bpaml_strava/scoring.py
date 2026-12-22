"""
Calculate scores for athletes' activities using the factors for a challenge
"""
import datetime
import json
import statistics
from collections.abc import Iterable, Mapping
from itertools import combinations
from math import isnan

from scipy import stats

from django_bpaml_strava.models import Activity
from django_bpaml_strava.score_factors import ScoreFactors


def min_sec(duration) -> str:
    if not duration:
        return "0:00"
    if hasattr(duration, "total_seconds"):
        total_seconds = int(duration.total_seconds())
    else:
        total_seconds = int(duration)
    return f"{total_seconds // 60}:{total_seconds % 60:02d}"


def pace_std_dev(activity: Activity):
    if activity is None:
        return {"lst_pace": [], "std_deviation": 0, "html_deviation": "", "strava_activity": {}}
    lst_pace = []
    lst_pace_5km = []
    std_deviation = 0
    html_deviation = ""
    strava_activity = {}
    num_negative_split = 0
    if hasattr(activity, "strava_json") and activity.strava_json is not None:
        strava_activity = json.loads(activity.strava_json)
        # for k in ["best_efforts", "laps", "splits_standard", "segment_efforts"]:
        #     del(strava_activity[k])
        # logger.info(f"{pprint.pformat(strava_activity)}")
        splits = strava_activity.get('splits_metric', [])
        if len(splits) > 0 and splits[-1].get("distance", 0) < 300:
            del(splits[-1])
        if len(splits) > 6:
            # Runner ran more than 5km eg John White running 16km. Choose 5 fastest continuous segments
            # Find the fastest 4 km which will probably be part of the park run
            # Then only add before and after if their elapsed_time == moving_time
            fastest_i = 0
            fastest_elapsed_time = sum(split["elapsed_time"] for split in splits)
            for i in range(len(splits) - 4):
                elapsed_time = sum(split["elapsed_time"] for split in splits[i:i+4])
                if elapsed_time < fastest_elapsed_time:
                    fastest_i = i
                    fastest_elapsed_time = elapsed_time
            splits_5km = []
            if splits[fastest_i]["elapsed_time"] - splits[fastest_i]["moving_time"] < 60:
                # Can take 60 seconds to start moving after gun
                splits_5km.append(splits[fastest_i])
            splits_5km += splits[fastest_i + 1:fastest_i + 5]
            if len(splits_5km) < 5 and fastest_i + 5 < len(splits) and splits[fastest_i + 5]["elapsed_time"] == splits[fastest_i + 5]["moving_time"]:
                splits_5km.append(splits[fastest_i + 5])
        elif len(splits) == 6:
            splits_5km = []
            if splits[0]["elapsed_time"] - splits[0]["moving_time"] < 60:
                # Can take 60 seconds to start moving after gun
                splits_5km.append(splits[0])
            splits_5km += splits[1:5]
            if len(splits_5km) < 5 and splits[5]["elapsed_time"] == splits[5]["moving_time"]:
                splits_5km.append(splits[5])
        else:
            splits_5km = splits
        lst_pace = [1000 / split.get('average_speed', 0) for split in splits if split.get('average_speed', 0) > 0]
        lst_pace_5km = [1000 / split.get('average_speed', 0) for split in splits_5km if split.get('average_speed', 0) > 0]
        if len(lst_pace_5km) > 1:
            pace_prev = lst_pace_5km[0]
            for pace in lst_pace_5km[1:]:
                if pace < pace_prev:
                    num_negative_split += 1
                pace_prev = pace
        if len(lst_pace) > 1:
            std_deviation = statistics.stdev(lst_pace)
            lst_pace_formatted = [min_sec(p) for p in lst_pace]
            html_deviation = "<div>" + ", ".join(lst_pace_formatted) + f"<br>std dev {min_sec(std_deviation)}</div>"
            lst_pace_formatted = [min_sec(p) for p in lst_pace_5km]
            html_deviation += "<div>" + "*, ".join(lst_pace_formatted) + f"<br>neg split {num_negative_split}</div>"


    return {"lst_pace": lst_pace, "lst_pace_5km": lst_pace_5km, "std_deviation": std_deviation,
            "html_deviation": html_deviation, "strava_activity": strava_activity,
            "num_negative_split": num_negative_split}


def score_for_activities(run_activities: list[Activity], volunteer_activities: list[Activity],
                         goal_duration: datetime.timedelta | None, factors: ScoreFactors,
                         influencer_points: Mapping[datetime.date, float]) -> dict[str, float]:
    if len(run_activities) == 0:
        return {"total": 0}

    dates: list[datetime.date] = []  # parkrun dates where athlete ran
    durations: list[float] = []  # number of minutes
    run_locations: list[str] = []
    std_deviations: list[float] = []
    num_negative_splits: list[int] = []
    volunteer_dates: list[datetime.date] = []  # parkrun dates where athlete volunteered
    volunteer_locations: list[str] = []  # locations where athlete volunteered

    for activity in run_activities:
        # Get the fastest duration between the measurements from strava and parkrun
        fastest = activity.get_fastest()
        if fastest is not None:
            dates.append(activity.date)
            total_seconds = int(fastest.total_seconds())
            durations.append(total_seconds / 60)  # Convert to minutes
            run_locations.append(activity.location)
        dct_splits = pace_std_dev(activity)
        std_deviations.append(dct_splits["std_deviation"])
        num_negative_splits.append(dct_splits["num_negative_split"])
    for activity in volunteer_activities:
        if activity.volunteer_event is not None:
            # Can volunteer and run on same day
            # evaluate volunteer activities separately so a run on the same day is not accidentally added to score of run_activities
            volunteer_dates.append(activity.date)
            volunteer_locations.append(activity.location)

    # Set best_dates to dates etc so that if this is the highest score then values will be ready to be used
    dct_score: dict[str, list[datetime.date]|list[float]|float|int] = {
        "best_dates": dates,
        "best_durations": durations,
    }
    # Set volunteer score
    dct_score.update({
        "num_volunteer": len(volunteer_dates),
        "score_num_volunteer": factors.volunteer if len(volunteer_dates) > 0 else 0
    })
    # Set score for number of runs completed
    dct_score.update({"num_run": len(durations), "score_num_run": len(durations) * factors.run})
    # Fastest time
    if goal_duration is None:
        # Athlete has not set a goal so no penalty and no bonus
        shortfall = 0
        goal_bonus = 0
    else:
        shortfall = max(0.0, int((min(durations)) * 60 + 0.5) - goal_duration.total_seconds())
        goal_bonus = factors.goal_bonus if shortfall == 0 else 0
    dct_score.update({"shortfall": shortfall, "score_shortfall": -shortfall * factors.goal, "score_goal_bonus": goal_bonus})

    # Influencer factor is already included in points
    points = [influencer_points.get(date, 0) for date in dates]
    dct_score.update({"num_influencer": sum(p > 0 for p in points), "score_influencer": sum(points)})

    # Calculate climb in times with this set
    y_prev = None
    slowdown = 0
    for i, y in enumerate(durations):
        if y_prev is not None and y_prev < y:
            slowdown += y - y_prev
        y_prev = y
    dct_score.update({"slowdown": slowdown * 60, "score_slowdown": -slowdown * 60 * factors.slowdown})

    num_location = len(set(volunteer_locations + run_locations))
    dct_score.update({"num_location": num_location, "score_num_location": num_location * factors.location})

    days = [(d - dates[0]).days for d in dates]
    dct_score.update({"best_days": days})
    if len(days) > 1:
        reg_result = stats.linregress(days, durations)
        if isnan(reg_result.rvalue):
            slope = 0
            intercept = durations[0]
            r_value = 0
        else:
            slope = reg_result.slope
            intercept = reg_result.intercept
            r_value = reg_result.rvalue
    else:
        slope = 0
        intercept = 0
        r_value = 0
    r_squared = r_value ** 2
    dct_score.update({"sandbagging_slope": slope, "score_sandbagging_slope": slope * factors.sandbagging if slope < 0 else 0})
    dct_score.update({"best_fit_intercept": intercept})
    dct_score.update({"r_value": r_value, "score_r_value": r_squared * factors.straight})

    # Calculate standard deviation of splits
    # num_strava = 0
    num_negative_split = sum(num_negative_splits)
    sum_deviant = sum(std_deviations)
    dct_score.update({"num_negative_split": num_negative_split, "score_num_negative_split": num_negative_split * factors.negative_split})
    # Maximum deviant penalty is bonuses from strava so suppliers of strava data are not penalised for supplying data
    dct_score.update({"sum_deviant": sum_deviant, "score_deviant": -min(sum_deviant * factors.deviant, num_negative_split * factors.negative_split)})
    total = 0
    for k, v in dct_score.items():
        if k.startswith("score"):
            total += v
    dct_score.update({"total": total})
    return dct_score


def score_for_athlete(activities: Iterable[Activity], goal_duration: datetime.timedelta | None,
                      factors: ScoreFactors, influencer_points: Mapping[datetime.date, float] | None = None
                      ) -> dict[str, list[datetime.date|int|float|str] | int | float]:
    """
    Score one athlete in one challenge

    activities: the athlete's activities in the challenge, in date order
    influencer_points: points for each date from influencer_points_by_date
    """
    influencer_points = influencer_points or {}
    # Prepare data for scoring and charting
    run_activities: list[Activity] = []
    volunteer_activities: list[Activity] = []
    dates: list[datetime.date] = []
    durations: list[float] = []
    volunteer_dates: list[datetime.date] = []  # parkrun dates where athlete volunteered
    volunteer_locations: list[str] = []  # locations where athlete volunteered
    for activity in activities:
        # Get the fastest duration between the measurements from strava and parkrun
        fastest = activity.get_fastest()
        if fastest is not None:
            run_activities.append(activity)
            dates.append(activity.date)
            total_seconds = int(fastest.total_seconds())
            durations.append(total_seconds / 60)  # Convert to minutes
        if activity.volunteer_event is not None:
            # Can volunteer and run on same day
            volunteer_activities.append(activity)
            volunteer_dates.append(activity.date)
            volunteer_locations.append(activity.location)
    days = [(d - dates[0]).days for d in dates]

    if len(run_activities) > factors.maximum_runs:
        # Find the highest scoring set of maximum_runs runs
        n_points = factors.maximum_runs
        highest_indices = None
        highest_score = {"total": 0}

        # Try all combinations of n_points to see which ones
        for indices in combinations(range(len(run_activities)), n_points):
            subset_run_activities = [run_activities[i] for i in indices]
            dct_score = score_for_activities(subset_run_activities, volunteer_activities, goal_duration, factors, influencer_points)
            if highest_indices is None or dct_score["total"] > highest_score["total"]:
                highest_score = dct_score
                highest_indices = indices
    else:
        highest_score = score_for_activities(run_activities, volunteer_activities, goal_duration, factors, influencer_points)
        highest_indices = list(range(len(run_activities)))
    return {
        "dates": dates,
        "days": days,
        "durations": durations,
        "best_dates": [dates[i] for i in highest_indices],
        "best_days": [days[i] for i in highest_indices],
        "best_durations": [durations[i] for i in highest_indices],
        "volunteer_dates": volunteer_dates,
        "volunteer_locations": volunteer_locations,
    } | highest_score
