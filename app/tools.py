import logging
import os
import requests
from dotenv import load_dotenv
from typing import List
from app.schemas import Place, TravelInfo,WeatherInfo
from agents import function_tool
load_dotenv()

GOOGLE_MAPS_KEY = os.getenv("GOOGLE_MAPS_KEY")
OPENWEATHER_KEY = os.getenv("OPENWEATHER_KEY")

logger = logging.getLogger(__name__)
_warned: set = set()
_coords_cache: dict = {}


def _google_status(data: dict, api: str) -> str:
    """Return Google's status and log failures (once per API and status).

    Google reports errors such as REQUEST_DENIED (API not enabled for the key)
    inside a 200 response, so without this they look like "no results".
    """
    status = data.get("status", "UNKNOWN")
    if status not in ("OK", "ZERO_RESULTS") and (api, status) not in _warned:
        _warned.add((api, status))
        logger.warning("Google %s API returned %s: %s", api, status, data.get("error_message", ""))
    return status


def get_location_coords(location):
    """City or place name -> (lat, lng), or (None, None) if it can't be found.

    Uses the Geocoding API and falls back to Places Text Search, so a key that
    only has the Places API enabled still works. Successful lookups are cached.
    """
    key = location.strip().lower()
    if key in _coords_cache:
        return _coords_cache[key]

    lookups = [
        ("Geocoding", "https://maps.googleapis.com/maps/api/geocode/json", {"address": location}),
        ("Places Text Search", "https://maps.googleapis.com/maps/api/place/textsearch/json", {"query": location}),
    ]
    for api, url, params in lookups:
        try:
            data = requests.get(url, params={**params, "key": GOOGLE_MAPS_KEY}, timeout=10).json()
        except (requests.RequestException, ValueError):
            logger.warning("Google %s request for %r failed", api, location, exc_info=True)
            continue
        if _google_status(data, api) == "OK" and data.get("results"):
            loc = data["results"][0]["geometry"]["location"]
            _coords_cache[key] = (loc["lat"], loc["lng"])
            return _coords_cache[key]

    return None, None




@function_tool
def search_places(query: str, location: str) -> List[Place]:
    """
    Search Google Places for attractions, restaurants, or hotels.

    Args:
        query: "attractions", "hotels" or "restaurants", or a keyword such as "gelato".
        location: the city, e.g. "Turin".

    Returns up to 6 places. An empty list means nothing was found or the search
    failed: don't repeat the same search. Try one different query at most, then
    use your own knowledge.
    """

    url = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"

    lat, lng = get_location_coords(location)
    if lat is None:
        logger.warning("search_places: could not locate %r", location)
        return []

    # Map query to Google place types
    type_map = {
        "restaurant": "restaurant",
        "restaurants": "restaurant",
        "food": "restaurant",
        "hotel": "lodging",
        "hotels": "lodging",
        "attraction": "tourist_attraction",
        "attractions": "tourist_attraction"
    }

    place_type = type_map.get(query.lower())

    params = {
    "location": f"{lat},{lng}",
    "radius": 6000,
    #"keyword": query,
    "key": GOOGLE_MAPS_KEY
    }
    if place_type:
        params["type"] = place_type
    else:
        params["keyword"] = query

    try:

        r = requests.get(url, params=params, timeout=10)
        data = r.json()
        _google_status(data, "Places Nearby Search")

        places = []

        for p in data.get("results", [])[:6]:

            # photo_url = None
            # photos = p.get("photos")
            # if photos:
            #     first_photo = photos[0]
            #     if isinstance(first_photo, dict):
            #         photo_ref = first_photo.get("photo_reference")
            
            #         if photo_ref:
            #             photo_url = (
            #                 "https://maps.googleapis.com/maps/api/place/photo"
            #                 f"?maxwidth=600"
            #                 f"&photo_reference={photo_ref}"
            #                 f"&key={GOOGLE_MAPS_KEY}"
            #             )
            map_url = f"https://www.google.com/maps/place/?q=place_id:{p['place_id']}"
            places.append(
                Place(
                    place_id=p["place_id"],
                    name=p["name"],
                    address=p.get("vicinity", ""),
                    lat=p["geometry"]["location"]["lat"],
                    lng=p["geometry"]["location"]["lng"],
                    rating=p.get("rating"),
                    types=p.get("types", []),
                    map_url=map_url
                    #photo_url=photo_url
                )
            )

        return places

    except Exception:
        logger.warning("search_places failed for %r in %r", query, location, exc_info=True)
        return []

@function_tool
def travel_time(origin: str, destination: str) -> TravelInfo:

    url = "https://maps.googleapis.com/maps/api/distancematrix/json"

    params = {
        "origins": origin,
        "destinations": destination,
        "key": GOOGLE_MAPS_KEY
    }

    #r = requests.get(url, params=params)

    try:
        r = requests.get(url, params=params, timeout=10)
        data = r.json()
        _google_status(data, "Distance Matrix")

        if data.get("rows"):
            element = data["rows"][0]["elements"][0]

            if element.get("status") == "OK":
                return TravelInfo(
                    origin=origin,
                    destination=destination,
                    distance=element["distance"]["text"],
                    duration=element["duration"]["text"]
                )

        # fallback if API fails
        return TravelInfo(
            origin=origin,
            destination=destination,
            distance="unknown",
            duration="unknown"
        )

    except Exception:
        return TravelInfo(
            origin=origin,
            destination=destination,
            distance="error",
            duration="error"
        )


@function_tool
def get_weather(location: str) -> WeatherInfo:
    """
    Get current weather conditions for a location.

    Useful for deciding outdoor vs indoor activities
    when planning itineraries.
    """

    url = "https://api.openweathermap.org/data/2.5/weather"

    params = {
        "q": location,
        "appid": OPENWEATHER_KEY,
        "units": "metric"
    }

    try:

        r = requests.get(url, params=params, timeout=10)

        data = r.json()

        return WeatherInfo(
            location=location,
            description=data["weather"][0]["description"],
            temperature=data["main"]["temp"],
            humidity=data["main"]["humidity"],
            wind_speed=data["wind"]["speed"]
        )

    except Exception:

        return WeatherInfo(
            location=location,
            description="unknown",
            temperature=0,
            humidity=0,
            wind_speed=0
        )