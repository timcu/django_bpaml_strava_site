"""
Age grading of 5 km runs using the 2010 WMA road standards, which are the ones used by parkrun.

    age grade % = 100 * standard for age and sex / time

Standards come from sheet AgeStdSec of MaleRoadStd2010.xls and FemaleRoadStd2010.xls (public domain, CC0) in
https://github.com/AlanLyttonJones/Age-Grade-Tables
parkrun uses these whole second standards, rather than calculating them from the age factors.
"""
import datetime

MIN_AGE = 5
MAX_AGE = 100

# Standard for 5 km in seconds for each age from MIN_AGE to MAX_AGE
STANDARD_SECONDS = {
    "M": (
        1186, 1122, 1068, 1021, 981, 947, 918, 892, 870, 851,  # 5-14
        835, 822, 810, 800, 791, 782, 777, 774, 774, 774,  # 15-24
        774, 774, 774, 774, 775, 776, 778, 780, 783, 787,  # 25-34
        791, 796, 801, 807, 813, 819, 825, 831, 838, 844,  # 35-44
        851, 857, 864, 871, 878, 885, 892, 899, 907, 914,  # 45-54
        922, 930, 938, 946, 954, 962, 971, 979, 988, 997,  # 55-64
        1006, 1016, 1025, 1035, 1046, 1058, 1071, 1085, 1101, 1118,  # 65-74
        1137, 1157, 1180, 1205, 1232, 1261, 1293, 1329, 1367, 1410,  # 75-84
        1458, 1511, 1569, 1635, 1708, 1791, 1886, 1994, 2119, 2266,  # 85-94
        2439, 2645, 2898, 3213, 3613, 4143,  # 95-100
    ),
    "W": (
        1225, 1172, 1126, 1087, 1053, 1024, 998, 977, 958, 943,  # 5-14
        930, 918, 907, 898, 891, 888, 888, 888, 888, 888,  # 15-24
        888, 888, 888, 888, 888, 888, 889, 890, 892, 894,  # 25-34
        897, 900, 903, 908, 912, 918, 923, 930, 937, 944,  # 35-44
        953, 962, 972, 982, 994, 1006, 1018, 1031, 1045, 1058,  # 45-54
        1072, 1086, 1101, 1116, 1132, 1148, 1164, 1181, 1198, 1216,  # 55-64
        1235, 1254, 1273, 1293, 1314, 1336, 1358, 1381, 1405, 1429,  # 65-74
        1455, 1481, 1509, 1537, 1567, 1599, 1637, 1680, 1729, 1786,  # 75-84
        1851, 1926, 2013, 2114, 2233, 2373, 2541, 2744, 2995, 3311,  # 85-94
        3720, 4269, 5043, 6210, 8169, 12131,  # 95-100
    ),
}


def standard_seconds(sex: str, age: int) -> int:
    """Time in seconds which has an age grade of 100%. Ages outside the tables use the nearest age"""
    return STANDARD_SECONDS[sex][min(max(age, MIN_AGE), MAX_AGE) - MIN_AGE]


def age_grade_percent(sex: str, age: int, duration: datetime.timedelta) -> float:
    return 100 * standard_seconds(sex, age) / duration.total_seconds()


def duration_for_age_grade(sex: str, age: int, percent: float) -> datetime.timedelta:
    """Time, to the nearest second, which has this age grade"""
    return datetime.timedelta(seconds=round(100 * standard_seconds(sex, age) / percent))


def estimate_age(sex: str, duration: datetime.timedelta, percent: float,
                 min_age: int = MIN_AGE, max_age: int = MAX_AGE) -> int:
    """
    Age of an athlete who was given this age grade for this time

    min_age, max_age: range to search, because a child and an older adult can have the same standard.
    Standards are the same for all ages in the twenties. Then the middle one of the possible ages is returned
    """
    min_age = min(max(min_age, MIN_AGE), MAX_AGE)
    max_age = min(max(max_age, min_age), MAX_AGE)
    errors = {age: abs(age_grade_percent(sex, age, duration) - percent) for age in range(min_age, max_age + 1)}
    smallest = min(errors.values())
    ages = [age for age, error in errors.items() if error == smallest]
    return ages[len(ages) // 2]
