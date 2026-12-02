import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

try:
    from curl_cffi import requests as cf_requests
except ImportError:
    cf_requests = None

NTFY_TOPIC = os.environ["NTFY_TOPIC"]

# --- 1. Skill Level Settings (Put your Playtomic rating here) ---
YOUR_LEVEL = 4.5
MIN_MATCH_LEVEL = 3.5
MAX_MATCH_LEVEL = 7.5

# --- 2. Location & Club Settings ---
LAT, LON = 52.3508, 5.2647          # Centered on Almere
RADIUS_METERS = 30000               # 30 km covers Almere, Laren, and Amsterdam-Duivendrecht
SPORT_ID = "PADEL"
DAYS_AHEAD = 7
LOCAL_TZ = ZoneInfo("Europe/Amsterdam")

ALLOWED_CLUBS = [
    "xnrgy",              # XNRGY Almere & XNRGY Amsterdam
    "poort padel",        # Poort Padel (Almere Poort)
    "plaza padel laren",  # Plaza Padel Laren
]

# --- 3. Schedule Settings (Anytime, every day) ---
PREFERRED_DAYS = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
START_HOUR = 0
END_HOUR = 23

SEEN_FILE = "seen_playtomic_matches.json"

CANDIDATE_BASE_URLS = [
    "https://playtomic.com/api",
    "https://api.app.playtomic.io",
]

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://playtomic.com",
    "Referer": "https://playtomic.com/",
}


def load_seen_ids() -> set[str]:
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen_ids(seen_ids: set[str]) -> None:
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(sorted(seen_ids), f, indent=2)


def send_phone_notification(title: str, message: str, click_url: str) -> None:
    url = f"https://ntfy.sh/{urllib.parse.quote(NTFY_TOPIC)}"
    req = urllib.request.Request(
        url,
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Click": click_url,
            "Tags": "tennis",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def get_json(base_url: str, path: str, params: dict) -> list | dict:
    clean_params = {k: v for k, v in params.items() if v is not None}
    url = f"{base_url}{path}?{urllib.parse.urlencode(clean_params, doseq=True)}"

    if cf_requests is not None:
        resp = cf_requests.get(url, headers=HEADERS, impersonate="chrome", timeout=15)
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(url, resp.status_code, resp.reason, resp.headers, None)
        return resp.json()

    fallback_headers = {
        **HEADERS,
        "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36",
    }
    req = urllib.request.Request(url, headers=fallback_headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def find_clubs_with_fallback() -> tuple[str | None, list]:
    params = {
        "coordinate": f"{LAT},{LON}",
        "radius": RADIUS_METERS,
        "sport_id": SPORT_ID,
        "playtomic_status": "ACTIVE",
        "size": 100,
    }
    for base_url in CANDIDATE_BASE_URLS:
        try:
            data = get_json(base_url, "/v1/tenants", params)
            if isinstance(data, list):
                print(f"Connected successfully using: {base_url}")
                return base_url, data
        except urllib.error.HTTPError as e:
            print(f"Tried {base_url}/v1/tenants -> HTTP {e.code} ({e.reason})")
        except Exception as e:
            print(f"Tried {base_url}/v1/tenants -> {e}")
    return None, []


def is_allowed_club(club_name: str) -> bool:
    if not ALLOWED_CLUBS:
        return True
    name_lower = club_name.lower()
    return any(keyword.lower() in name_lower for keyword in ALLOWED_CLUBS)


def parse_local_start(start_str: str) -> datetime:
    dt = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(LOCAL_TZ)


def count_open_spots(match: dict) -> tuple[int, int]:
    teams = match.get("teams") or []
    current = sum(len(t.get("players") or []) for t in teams)
    capacity = sum((t.get("max_players") or 2) for t in teams) or (match.get("max_players") or 4)
    return current, capacity


def check_and_notify() -> None:
    base_url, clubs = find_clubs_with_fallback()
    if not base_url:
        print("Could not reach a working Playtomic clubs endpoint.")
        return

    club_lookup = {
        c["tenant_id"]: c.get("tenant_name", "Unknown Club")
        for c in clubs
        if "tenant_id" in c and is_allowed_club(c.get("tenant_name", ""))
    }
    if not club_lookup:
        print("Connected to Playtomic, but none of your selected clubs matched.")
        return

    print("Checking clubs:", ", ".join(club_lookup.values()))

    now = datetime.now(timezone.utc)
    try:
        raw_matches = get_json(base_url, "/v1/matches", {
            "sport_id": SPORT_ID,
            "tenant_ids": ",".join(club_lookup.keys()),
            "visibility": "PUBLIC",
            "has_players": "true",
            "match_status": "PENDING",
            "from_start_date": now.strftime("%Y-%m-%dT%H:%M:%S"),
            "to_start_date": (now + timedelta(days=DAYS_AHEAD)).strftime("%Y-%m-%dT%H:%M:%S"),
            "sort": "start_date,ASC",
            "size": 100,
        })
    except urllib.error.HTTPError as e:
        print(f"Matches endpoint returned HTTP {e.code} ({e.reason})")
        return

    seen_ids = load_seen_ids()
    new_alerts = 0

    for m in raw_matches:
        match_id = m.get("match_id")
        if not match_id or match_id in seen_ids:
            continue

        current, capacity = count_open_spots(m)
        if current >= capacity:
            continue

        m_min, m_max = m.get("min_level"), m.get("max_level")
        if m_min is not None and (YOUR_LEVEL < float(m_min) or float(m_min) < MIN_MATCH_LEVEL):
            continue
        if m_max is not None and (YOUR_LEVEL > float(m_max) or float(m_max) > MAX_MATCH_LEVEL):
            continue

        raw_start = m.get("start_date")
        if not raw_start:
            continue

        local_dt = parse_local_start(raw_start)
        if PREFERRED_DAYS and local_dt.strftime("%a") not in PREFERRED_DAYS:
            continue
        if not (START_HOUR <= local_dt.hour <= END_HOUR):
            continue

        tenant_id = m.get("tenant_id") or (m.get("tenant") or {}).get("tenant_id")
        club_name = club_lookup.get(tenant_id, "Unknown Club")
        when = local_dt.strftime("%a %d %b at %H:%M")
        link = f"https://app.playtomic.io/matches/{match_id}"

        title = f"Padel Spot: {club_name}"
        body = f"{when} | Spots: {current}/{capacity} | Level: {m_min}-{m_max}"

        send_phone_notification(title, body, link)
        seen_ids.add(match_id)
        new_alerts += 1
        print(f"Sent notification for {club_name} ({when})")

    save_seen_ids(seen_ids)
    if new_alerts == 0:
        print("No new matching open matches found right now.")


if __name__ == "__main__":
    check_and_notify()
