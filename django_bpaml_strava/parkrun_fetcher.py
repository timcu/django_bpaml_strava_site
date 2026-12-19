import datetime
import logging
import re

from bs4 import BeautifulSoup
from django.contrib import messages
import requests

from django_bpaml_strava.models import Challenge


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


def fetch_all_parkruns_for_parkrunner(request, social_account, challenge: Challenge):
    """Fetch all the parkrun results for a user during challenge without saving them"""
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
        if challenge.includes_date(parkrun_date) and parkrun_date.weekday() == 5:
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


def fetch_parkrun_at_location(request, location: str, event_number: str):
    """Fetch parkrun results page for a single location on single day

    event_number: parkrun's number for that day at location, or "latestresults"
    """
    # Convert to lower case and remove all characters which are not letter of the alphabet
    location = re.sub(r'[^a-z]', '', location.lower())
    url = f"https://www.parkrun.com.au/{location}/results/{event_number}/"
    logger.info(f"Volunteer {location=} {event_number=} {url=}")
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
