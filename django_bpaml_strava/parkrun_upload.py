"""
Parkrun pages which an administrator has saved from a browser, for when parkrun doesn't allow them to be fetched

Browsers save the page either as parkrun sent it, or as it is after javascript has changed it. Both can be read.
"""
import datetime
import re

from bs4 import BeautifulSoup, Comment

from django_bpaml_strava.parkrun_fetcher import PARKRUNNER_PATTERN, parse_parkrun_event

MAXIMUM_BYTES = 5_000_000

SITE_PATTERN = re.compile(r"^https://www\.parkrun\.[a-z.]+(?=/)")
# Location is before the parkrunner in links on a results page
LOCATION_PATTERN = re.compile(r"/([a-z0-9-]+)/parkrunner/\d+")
EVENT_DATE_PATTERN = re.compile(r"/results/(\d{4}-\d{2}-\d{2})/?$")


class UploadError(ValueError):
    """Page can't be used. The message is suitable for showing to the administrator"""


def read_page(uploaded_file) -> BeautifulSoup:
    if uploaded_file.size > MAXIMUM_BYTES:
        raise UploadError("the file is too big")
    return BeautifulSoup(uploaded_file.read(), "lxml")


def is_event_page(soup) -> bool:
    return soup.find("div", {"class": "Results-header"}) is not None


def saved_from_url(soup) -> str:
    """Address which Chrome and Edge put in a comment when they save a complete page. Empty if there isn't one"""
    comment = soup.find(string=lambda s: isinstance(s, Comment) and "saved from url=" in s)
    match = re.search(r"saved from url=\(\d+\)(\S+)", comment) if comment else None
    return match[1] if match else ""


def parkrunner_id_of_page(soup) -> int:
    """Whose results these are, so that they can't be given to another athlete"""
    match = PARKRUNNER_PATTERN.search(saved_from_url(soup))
    if match:
        return int(match[1])
    for heading in soup.find_all(["h1", "h2", "h3"]):
        match = re.search(r"\(A(\d+)\)", heading.get_text())
        if match:
            return int(match[1])
    ids = {int(PARKRUNNER_PATTERN.search(a["href"])[1]) for a in soup.find_all("a", href=PARKRUNNER_PATTERN)}
    if len(ids) == 1:
        return ids.pop()
    raise UploadError("it doesn't show which parkrunner it belongs to")


def parse_event_page(soup) -> tuple[str, dict]:
    """Address of the results page, in the same format as links from the parkrunner page, and fields of ParkrunEvent"""
    try:
        dct_event = parse_parkrun_event(soup)
    except (AttributeError, KeyError, ValueError) as e:
        raise UploadError("the results can't be read") from e
    # Dates changed by javascript could depend on the browser, so the address is more reliable
    match = EVENT_DATE_PATTERN.search(saved_from_url(soup))
    if match:
        dct_event["date"] = datetime.date.fromisoformat(match[1])
    finishers = number_of_finishers(soup)
    if finishers is not None and finishers != len(dct_event["results"]):
        raise UploadError(f"it has {len(dct_event['results'])} of {finishers} finishers. "
                          "Clear any search or filter before saving the page")
    return event_url(soup, dct_event["event_number"]), dct_event


def number_of_finishers(soup) -> int | None:
    """Total shown at the top of the results page. None if it isn't shown"""
    for card in soup.find_all("div", {"class": "statistics-card"}):
        label, value = card.find(class_="label"), card.find(class_="value")
        if label and value and label.get_text().strip() == "finishers" and value.get_text().strip().isdigit():
            return int(value.get_text())
    return None


def event_url(soup, event_number: int) -> str:
    row_link = soup.select_one("tr.Results-table-row a[href*='/parkrunner/']")
    location = LOCATION_PATTERN.search(row_link["href"]) if row_link else None
    # The first full address is for a file used by this page. Links to parkrun in other countries are at the end
    site_link = soup.find(href=SITE_PATTERN)
    site = SITE_PATTERN.match(saved_from_url(soup)) or (SITE_PATTERN.match(site_link["href"]) if site_link else None)
    if location is None or site is None:
        raise UploadError("it doesn't show which parkrun it belongs to")
    return f"{site[0]}/{location[1]}/results/{event_number}/"
