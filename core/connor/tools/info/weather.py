"""Weather via Open-Meteo (no key). Also hosts the shared Open-Meteo geocoder."""
from __future__ import annotations

import logging
import re
from datetime import date

from ..base import ToolContext, ToolResult, tool
from ._common import FetchError, get_json

log = logging.getLogger(__name__)

GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"
IP_GEO = "http://ip-api.com/json/"

US_STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
    "CT": "Connecticut", "DE": "Delaware", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
    "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
    "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
COUNTRY_ALIASES = {"usa": "us", "united states": "us", "america": "us", "uk": "gb", "england": "gb",
                   "britain": "gb", "great britain": "gb", "scotland": "gb", "wales": "gb"}

# WMO weather interpretation codes -> (description, day icon, night icon)
WMO = {
    0: ("clear sky", "☀️", "🌙"), 1: ("mainly clear", "🌤️", "🌙"), 2: ("partly cloudy", "⛅", "☁️"),
    3: ("overcast", "☁️", "☁️"), 45: ("fog", "🌫️", "🌫️"), 48: ("freezing fog", "🌫️", "🌫️"),
    51: ("light drizzle", "🌦️", "🌧️"), 53: ("drizzle", "🌦️", "🌧️"), 55: ("heavy drizzle", "🌧️", "🌧️"),
    56: ("light freezing drizzle", "🌧️", "🌧️"), 57: ("freezing drizzle", "🌧️", "🌧️"),
    61: ("light rain", "🌦️", "🌧️"), 63: ("rain", "🌧️", "🌧️"), 65: ("heavy rain", "🌧️", "🌧️"),
    66: ("light freezing rain", "🌧️", "🌧️"), 67: ("freezing rain", "🌧️", "🌧️"),
    71: ("light snow", "🌨️", "🌨️"), 73: ("snow", "🌨️", "🌨️"), 75: ("heavy snow", "❄️", "❄️"),
    77: ("snow grains", "🌨️", "🌨️"), 80: ("light showers", "🌦️", "🌧️"), 81: ("showers", "🌧️", "🌧️"),
    82: ("violent showers", "⛈️", "⛈️"), 85: ("snow showers", "🌨️", "🌨️"), 86: ("heavy snow showers", "❄️", "❄️"),
    95: ("thunderstorm", "⛈️", "⛈️"), 96: ("thunderstorm with hail", "⛈️", "⛈️"),
    99: ("thunderstorm with heavy hail", "⛈️", "⛈️"),
}


def wmo(code, is_day: bool = True) -> tuple[str, str]:
    try:
        d, day_i, night_i = WMO[int(code)]
    except (KeyError, TypeError, ValueError):
        return "unknown", "🌡️"
    return d, day_i if is_day else night_i


class GeoError(Exception):
    pass


def place_label(p: dict) -> str:
    parts = [p.get("name")]
    if p.get("admin1") and p.get("admin1") != p.get("name"):
        parts.append(p["admin1"])
    cc = p.get("country_code") or ""
    parts.append(cc.upper() if cc else p.get("country"))
    return ", ".join(x for x in parts if x)


async def geocode(ctx, query: str) -> dict:
    """'Seattle, WA' / 'Paris, France' / '47.6,-122.3' -> {name, latitude, longitude, timezone, ...}."""
    q = (query or "").strip()
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", q)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        return {"name": f"{lat:.3f},{lon:.3f}", "latitude": lat, "longitude": lon, "timezone": "auto"}
    parts = [p.strip() for p in q.split(",") if p.strip()]
    if not parts:
        raise GeoError("empty location")
    name, quals = parts[0], [p.lower() for p in parts[1:]]
    data = await get_json(ctx, GEOCODE, params={"name": name, "count": "10", "language": "en", "format": "json"})
    results = (data or {}).get("results") or []
    if not results and " " in name and not quals:
        # "Springfield Illinois" style: retry with the first word(s) as the name.
        head, tail = name.rsplit(" ", 1)
        data = await get_json(ctx, GEOCODE, params={"name": head, "count": "10", "language": "en", "format": "json"})
        results, quals = (data or {}).get("results") or [], [tail.lower()]
    if not results:
        raise GeoError(f"couldn't find a place called '{query}'")

    def matches(r: dict, qual: str) -> bool:
        qual = COUNTRY_ALIASES.get(qual, qual)
        state = US_STATES.get(qual.upper(), "").lower()
        fields = [str(r.get(k, "")).lower() for k in ("admin1", "admin2", "country", "country_code")]
        return qual in fields or (state and state in fields) or any(qual and f.startswith(qual) for f in fields if len(qual) > 3)

    if quals:
        filtered = [r for r in results if all(matches(r, ql) for ql in quals)]
        if filtered:
            results = filtered
    return results[0]


async def ip_location(ctx) -> dict | None:
    try:
        d = await get_json(ctx, IP_GEO, timeout=5)
    except FetchError:
        return None
    if not d or d.get("status") != "success":
        return None
    return {"name": d.get("city"), "admin1": d.get("regionName"), "country_code": d.get("countryCode"),
            "latitude": d.get("lat"), "longitude": d.get("lon"), "timezone": d.get("timezone"), "approx": True}


@tool(
    name="weather",
    description=(
        "Current weather and a daily forecast (Open-Meteo). `location` is a city/place ('Tokyo', "
        "'Portland, OR', 'Paris, France') or 'lat,lon'; omit it for the user's home location. "
        "Returns current temp, conditions, feels-like, wind, humidity and per-day high/low, conditions and "
        "precipitation chance, and shows a weather card. Units follow the user's setting unless overridden."
    ),
    params={
        "type": "object",
        "properties": {
            "location": {"type": "string", "description": "Place name or 'lat,lon'. Omit for home location"},
            "days": {"type": "integer", "minimum": 1, "maximum": 16, "default": 3,
                     "description": "Forecast days including today (1-16, default 3)"},
            "units": {"type": "string", "enum": ["metric", "imperial"], "description": "Override units"},
        },
        "required": [],
    },
    category="info",
)
async def weather(ctx: ToolContext, location: str = "", days: int = 3, units: str = "") -> ToolResult:
    days = max(1, min(int(days or 3), 16))
    units = units if units in ("metric", "imperial") else ctx.settings.general.units
    loc = (location or "").strip() or (ctx.settings.general.location or "").strip()
    try:
        if loc:
            place = await geocode(ctx, loc)
        else:
            place = await ip_location(ctx)
            if not place:
                return ToolResult.error("No location given and no home location set (Settings > General > location).")
    except GeoError as e:
        return ToolResult.error(str(e))
    except FetchError as e:
        return ToolResult.error(f"Geocoding failed: {e}")
    imperial = units == "imperial"
    params = {
        "latitude": str(place["latitude"]), "longitude": str(place["longitude"]),
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m,is_day,precipitation",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,sunrise,sunset",
        "timezone": "auto", "forecast_days": str(days),
    }
    if imperial:
        params.update(temperature_unit="fahrenheit", wind_speed_unit="mph", precipitation_unit="inch")
    try:
        data = await get_json(ctx, FORECAST, params=params)
    except FetchError as e:
        return ToolResult.error(f"Open-Meteo forecast failed: {e}")
    cur = (data or {}).get("current") or {}
    daily = (data or {}).get("daily") or {}
    if not cur:
        return ToolResult.error("Open-Meteo returned no current conditions")
    t_u, w_u = ("°F", "mph") if imperial else ("°C", "km/h")
    desc, icon = wmo(cur.get("weather_code"), bool(cur.get("is_day", 1)))
    label = place_label(place) + (" (approx. from IP)" if place.get("approx") else "")
    now = {"temp": cur.get("temperature_2m"), "feels_like": cur.get("apparent_temperature"), "desc": desc,
           "icon": icon, "wind": cur.get("wind_speed_10m"), "humidity": cur.get("relative_humidity_2m")}
    day_rows = []
    for i, d in enumerate(daily.get("time") or []):
        def at(key):
            arr = daily.get(key) or []
            return arr[i] if i < len(arr) else None
        ddesc, dicon = wmo(at("weather_code"))
        day_rows.append({"date": d, "hi": at("temperature_2m_max"), "lo": at("temperature_2m_min"), "desc": ddesc,
                         "icon": dicon, "precip_pct": at("precipitation_probability_max"),
                         "sunrise": (at("sunrise") or "")[11:], "sunset": (at("sunset") or "")[11:]})
    await ctx.card("weather", {"location": label, "now": now, "days": day_rows, "units": units,
                               "temp_unit": t_u, "wind_unit": w_u, "timezone": data.get("timezone")})

    def r(x):
        return "?" if x is None else f"{round(x)}"
    text = (f"{label}: {r(now['temp'])}{t_u}, {desc}, feels {r(now['feels_like'])}{t_u}, "
            f"wind {r(now['wind'])} {w_u}, humidity {r(now['humidity'])}%.")
    names = []
    for i, d in enumerate(day_rows):
        try:
            dn = "Today" if i == 0 else ("Tomorrow" if i == 1 else date.fromisoformat(d["date"]).strftime("%a"))
        except ValueError:
            dn = d["date"]
        pp = f", {d['precip_pct']}% precip" if d.get("precip_pct") is not None else ""
        names.append(f"{dn}: {d['desc']}, hi {r(d['hi'])} lo {r(d['lo'])}{pp}")
    if names:
        text += " " + "; ".join(names) + "."
    return ToolResult.text(text)
