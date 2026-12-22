import datetime
import logging
import re

from bs4 import BeautifulSoup
from django.contrib import messages
import requests

from django_bpaml_strava.age_grade import MAX_AGE, MIN_AGE
from django_bpaml_strava.models import Challenge


logger = logging.getLogger(__name__)

# Page for one location on one day in any country
EVENT_URL_PATTERN = re.compile(r"^https://www\.parkrun\.[a-z.]+/[a-z0-9-]+/results/\d+/$")
PARKRUNNER_PATTERN = re.compile(r"/parkrunner/(\d+)")

# Headers required by parkrun to validate source
HEADERS_PARKRUN = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.5',
    'Accept-Encoding': 'gzip, deflate, br',
    'Connection': 'keep-alive',
    'Upgrade-Insecure-Requests': '1'
}


def fetch_parkrunner_page(request, user):
    """Fetch the page which has all the parkrun results for a user"""
    parkrun_id = user.parkrun_id
    if parkrun_id is None:
        messages.error(request, f"Parkrun id not found for user {user.get_full_name()}")
        raise TypeError(f"Parkrun id not found for user {user.get_full_name()}")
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

    return soup


def parse_duration(text: str) -> datetime.timedelta:
    """Convert mm:ss or h:mm:ss"""
    total_seconds = 0
    for part in text.strip().split(":"):
        total_seconds = total_seconds * 60 + int(part)
    return datetime.timedelta(seconds=total_seconds)


def parse_parkruns(request, soup) -> list[dict]:
    """All the results on the parkrunner page, on any day of the week. age_grade is None if parkrun doesn't show one"""
    for table in soup.find_all("table"):
        caption = table.find("caption")
        if caption and caption.get_text().strip() == "All  Results":
            break
    else:
        messages.info(request, "No parkrun results found")
        raise ValueError("No parkrun results found in html")

    trs = table.tbody.find_all("tr")
    messages.info(request, f"Found {len(trs)} parkrun results")
    logger.info(f"Found {len(trs)} parkrun results")
    parkruns = []
    for tr in trs:
        # Event, Run Date, Run Number, Pos, Time, AgeGrade, PB?
        texts = [td.get_text().strip() for td in tr.find_all("td")]
        age_grade = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", texts[5]) if len(texts) > 5 else None
        event_link = tr.find("a", href=EVENT_URL_PATTERN)
        parkruns.append({"location": texts[0],
                         "url": event_link["href"] if event_link else "",
                         "date": datetime.datetime.strptime(texts[1], "%d/%m/%Y").date(),
                         "parkrun_duration": parse_duration(texts[4]),
                         "age_grade": float(age_grade[1]) if age_grade else None})
    return parkruns


def parse_age_category(soup) -> tuple[str, int, int] | None:
    """
    Sex (M or W), youngest age and oldest age of the most recent age category on the parkrunner page

    e.g. VM60-64 is ("M", 60, 64). JM10 is for children up to 10. None if there isn't a category with a sex
    """
    match = re.search(r"Most recent age category was\s+[JSV]([MW])(\d+)(?:-(\d+))?", soup.get_text())
    if match is None:
        return None
    sex, first, last = match[1], int(match[2]), match[3]
    if last is not None:
        return sex, first, int(last)
    return (sex, MIN_AGE, first) if first <= 10 else (sex, first, MAX_AGE)


def fetch_all_parkruns_for_parkrunner(request, social_account, challenge: Challenge):
    """Fetch all the parkrun results for a user during challenge without saving them"""
    dct_parkruns_by_date = {}
    for dct_parkrun in parse_parkruns(request, fetch_parkrunner_page(request, social_account.user)):
        parkrun_date = dct_parkrun["date"]
        if challenge.includes_date(parkrun_date) and parkrun_date.weekday() == 5:
            dct_parkruns_by_date[parkrun_date] = dct_parkrun
            logger.info(f"Save dict {dct_parkrun=}")
        else:
            logger.debug(f"Reject {dct_parkrun=}")
    return dct_parkruns_by_date


def parkrun_event_url(location: str, event_number: str) -> str:
    """
    Results page for a single Australian location on single day

    event_number: parkrun's number for that day at location, or "latestresults"
    """
    # Convert to lower case and remove all characters which are not letter of the alphabet
    location = re.sub(r'[^a-z]', '', location.lower())
    return f"https://www.parkrun.com.au/{location}/results/{event_number}/"


def fetch_parkrun_event_page(request, url: str):
    """Fetch parkrun results page for a single location on single day"""
    logger.info(f"Fetch {url=}")
    try:
        response = requests.get(url, headers=HEADERS_PARKRUN, timeout=10)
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
            messages.error(request, f"{response.status_code} Access to parkrun is forbidden.")
        elif response.status_code >= 500:
            messages.error(request, f"{response.status_code} The parkrun server is experiencing issues. Please try again later.")
        else:
            messages.error(request, f"{response.status_code} An error occurred: {e}")
        raise

    except requests.exceptions.ConnectionError:
        messages.error(request, "Unable to connect to parkrun server. Please check your internet connection.")
        raise

    except requests.exceptions.RequestException:
        messages.error(request, "An unexpected error occurred. Please try again.")
        raise
    return soup


def parse_parkrunner_id(tag) -> int | None:
    """Parkrun id from the first link to a parkrunner"""
    link = tag.find("a", href=PARKRUNNER_PATTERN)
    return int(PARKRUNNER_PATTERN.search(link["href"])[1]) if link else None


def parse_parkrun_event(soup) -> dict:
    """Fields of ParkrunEvent, except for the url, from a parkrun results page"""
    header = soup.find("div", {"class": "Results-header"})
    rows = soup.find_all("tr", {"class": "Results-table-row"})
    if header is None or not rows:
        raise ValueError("No parkrun results found in html")
    volunteers = soup.find("table", {"class": "Volunteers-table"})
    volunteer_links = volunteers.find_all("a", href=PARKRUNNER_PATTERN) if volunteers else []
    return {
        "location": header.find("h1").get_text().strip().replace(" parkrun", ""),
        "date": datetime.date.fromisoformat(header.find("span", {"class": "format-date"}).get_text().strip()),
        "event_number": int(header.find("span", string=re.compile(r"^\s*#\d+\s*$")).get_text().strip(" \n#")),
        # Finishers without a barcode have 0 runs
        "results": [{"position": int(tr["data-position"]), "parkrunner_id": parse_parkrunner_id(tr),
                     "runs": int(tr.get("data-runs") or 0)} for tr in rows],
        "volunteer_ids": sorted({int(PARKRUNNER_PATTERN.search(a["href"])[1]) for a in volunteer_links}),
    }
