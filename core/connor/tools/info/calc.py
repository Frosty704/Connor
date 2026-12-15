"""Calculator (safe AST evaluator), unit conversion, world clock and date math."""
from __future__ import annotations

import ast
import logging
import math
import operator
import re
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, available_timezones

from ..base import ToolContext, ToolResult, tool
from ._common import FetchError, local_tz

log = logging.getLogger(__name__)


# =========================================================================== calculator
class CalcError(Exception):
    pass


def _fact(n):
    if not float(n).is_integer() or n < 0:
        return math.gamma(n + 1)
    if n > 2000:
        raise CalcError("factorial argument too large")
    return math.factorial(int(n))


def _deg(f):
    return lambda x: f(math.radians(x))


FUNCS = {
    "sqrt": math.sqrt, "cbrt": lambda x: math.copysign(abs(x) ** (1 / 3), x), "abs": abs, "round": round,
    "floor": math.floor, "ceil": math.ceil, "trunc": math.trunc,
    "sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": math.asin, "acos": math.acos, "atan": math.atan,
    "atan2": math.atan2, "sinh": math.sinh, "cosh": math.cosh, "tanh": math.tanh,
    "sind": _deg(math.sin), "cosd": _deg(math.cos), "tand": _deg(math.tan),
    "asind": lambda x: math.degrees(math.asin(x)), "acosd": lambda x: math.degrees(math.acos(x)),
    "atand": lambda x: math.degrees(math.atan(x)),
    "log": lambda x, b=math.e: math.log(x, b), "ln": math.log, "log10": math.log10, "log2": math.log2,
    "exp": math.exp, "pow": pow, "hypot": math.hypot, "degrees": math.degrees, "radians": math.radians,
    "factorial": _fact, "fact": _fact, "gamma": math.gamma, "comb": math.comb, "perm": math.perm,
    "gcd": math.gcd, "lcm": math.lcm, "min": min, "max": max, "sum": lambda *a: sum(a[0] if len(a) == 1 and isinstance(a[0], (list, tuple)) else a),
    "avg": lambda *a: (lambda v: sum(v) / len(v))(a[0] if len(a) == 1 and isinstance(a[0], (list, tuple)) else a),
    "mean": lambda *a: (lambda v: sum(v) / len(v))(a[0] if len(a) == 1 and isinstance(a[0], (list, tuple)) else a),
}
CONSTS = {"pi": math.pi, "π": math.pi, "e": math.e, "tau": math.tau, "inf": math.inf, "phi": (1 + 5 ** 0.5) / 2}
BINOPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
          ast.FloorDiv: operator.floordiv, ast.Mod: operator.mod, ast.Pow: operator.pow}
UNOPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}


def _preprocess(expr: str) -> str:
    s = expr.strip().rstrip("=").strip()
    s = (s.replace("×", "*").replace("·", "*").replace("÷", "/").replace("−", "-").replace("^", "**")
         .replace("√", "sqrt").replace("²", "**2").replace("³", "**3"))
    s = re.sub(r"(?i)\bwhat\s+is\b|\bcalculate\b", "", s).strip()
    # thousands separators, only when no function calls could be confused
    if not re.search(r"[A-Za-z_]\s*\(", s):
        s = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", s)
    # "15% of 80" -> (15/100)*80 ; "200 + 10%" -> 200 + (10/100)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*%\s*of\b", r"(\1/100)*", s, flags=re.I)
    s = re.sub(r"(\d+(?:\.\d+)?)\s*%(?!\s*[\d(.a-zA-Z])", r"(\1/100)", s)
    s = re.sub(r"(?<=\d)\s*[x]\s*(?=\d)", "*", s)  # "3 x 4"
    s = re.sub(r"\bmod\b", "%", s)
    return s


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float, complex)):
            raise CalcError(f"unsupported constant {node.value!r}")
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in BINOPS:
        a, b = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow):
            if isinstance(b, (int, float)) and abs(b) > 10000:
                raise CalcError("exponent too large")
            if isinstance(a, int) and isinstance(b, int) and b > 0 and abs(a) > 1 and b * math.log2(abs(a)) > 4000:
                a = float(a)  # avoid giant ints; may raise OverflowError
        return BINOPS[type(node.op)](a, b)
    if isinstance(node, ast.UnaryOp) and type(node.op) in UNOPS:
        return UNOPS[type(node.op)](_eval(node.operand))
    if isinstance(node, ast.Name):
        if node.id in CONSTS:
            return CONSTS[node.id]
        raise CalcError(f"unknown name '{node.id}'")
    if isinstance(node, (ast.Tuple, ast.List)):
        return tuple(_eval(e) for e in node.elts)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        fn = FUNCS.get(node.func.id)
        if fn is None:
            raise CalcError(f"unknown function '{node.func.id}'")
        return fn(*[_eval(a) for a in node.args])
    raise CalcError(f"unsupported syntax: {type(node).__name__}")


def safe_eval(expr: str):
    s = _preprocess(expr)
    if not s:
        raise CalcError("empty expression")
    if len(s) > 500:
        raise CalcError("expression too long")
    try:
        tree = ast.parse(s, mode="eval")
    except SyntaxError as e:
        raise CalcError(f"can't parse '{s}'") from e
    return _eval(tree)


def fmt_result(x) -> str:
    if isinstance(x, complex):
        return f"{x.real:.10g}{x.imag:+.10g}i"
    if isinstance(x, tuple):
        return ", ".join(fmt_result(v) for v in x)
    if isinstance(x, int):
        return f"{x:,}" if abs(x) < 10**30 else f"{x:.6e}"
    if isinstance(x, float):
        if math.isinf(x) or math.isnan(x):
            return str(x)
        if x.is_integer() and abs(x) < 1e15:
            return f"{int(x):,}"
        return f"{x:.12g}" if (abs(x) >= 1e-4 and abs(x) < 1e15) else f"{x:.10e}"
    return str(x)


@tool(
    name="calculate",
    description=(
        "Exact arithmetic / scientific calculator. Use for any non-trivial math instead of computing in your "
        "head. Supports + - * / // % ** (or ^), parentheses, percentages ('15% of 80'), constants pi e tau phi, "
        "and functions sqrt cbrt abs round floor ceil sin cos tan (radians) sind cosd tand (degrees) asin acos atan "
        "log(x[,base]) ln log10 log2 exp factorial comb perm gcd lcm hypot min max sum avg. Returns 'expr = result'."
    ),
    params={
        "type": "object",
        "properties": {"expression": {"type": "string", "description": "e.g. '(1.07^10 - 1) * 2500' or '15% of 80'"}},
        "required": ["expression"],
    },
    category="info",
)
def calculate(ctx: ToolContext, expression: str) -> ToolResult:
    try:
        val = safe_eval(expression)
    except CalcError as e:
        return ToolResult.error(f"Calculation error: {e}")
    except ZeroDivisionError:
        return ToolResult.error("Calculation error: division by zero")
    except OverflowError:
        return ToolResult.error("Calculation error: result too large")
    except (ValueError, TypeError) as e:
        return ToolResult.error(f"Calculation error: {e}")
    return ToolResult.text(f"{expression.strip()} = {fmt_result(val)}")


# =========================================================================== units
# dimension -> {alias: factor to SI base}. Lookup tries exact, then lowercase, then singular.
UNITS: dict[str, dict[str, float]] = {
    "length": {
        "m": 1, "meter": 1, "metre": 1, "km": 1e3, "kilometer": 1e3, "kilometre": 1e3, "cm": 0.01,
        "centimeter": 0.01, "centimetre": 0.01, "mm": 1e-3, "millimeter": 1e-3, "millimetre": 1e-3,
        "um": 1e-6, "µm": 1e-6, "micron": 1e-6, "micrometer": 1e-6, "nm": 1e-9, "nanometer": 1e-9,
        "mi": 1609.344, "mile": 1609.344, "yd": 0.9144, "yard": 0.9144, "ft": 0.3048, "foot": 0.3048,
        "feet": 0.3048, "'": 0.3048, "in": 0.0254, "inch": 0.0254, "inches": 0.0254, '"': 0.0254,
        "nmi": 1852, "nautical mile": 1852, "au": 1.495978707e11, "ly": 9.4607304725808e15,
        "light year": 9.4607304725808e15, "lightyear": 9.4607304725808e15, "pc": 3.0856775814913673e16,
        "parsec": 3.0856775814913673e16, "furlong": 201.168,
    },
    "mass": {
        "kg": 1, "kilogram": 1, "kilo": 1, "g": 1e-3, "gram": 1e-3, "gramme": 1e-3, "mg": 1e-6, "milligram": 1e-6,
        "ug": 1e-9, "µg": 1e-9, "mcg": 1e-9, "microgram": 1e-9, "t": 1000, "tonne": 1000, "metric ton": 1000,
        "lb": 0.45359237, "lbs": 0.45359237, "pound": 0.45359237, "oz": 0.028349523125, "ounce": 0.028349523125,
        "st": 6.35029318, "stone": 6.35029318, "ton": 907.18474, "short ton": 907.18474, "us ton": 907.18474,
        "long ton": 1016.0469088, "carat": 2e-4, "ct": 2e-4, "grain": 6.479891e-5,
    },
    "volume": {
        "l": 1, "liter": 1, "litre": 1, "ml": 1e-3, "milliliter": 1e-3, "millilitre": 1e-3, "cl": 0.01,
        "dl": 0.1, "m3": 1000, "cubic meter": 1000, "cm3": 1e-3, "cc": 1e-3, "gal": 3.785411784,
        "gallon": 3.785411784, "us gallon": 3.785411784, "qt": 0.946352946, "quart": 0.946352946,
        "pt": 0.473176473, "pint": 0.473176473, "cup": 0.2365882365, "floz": 0.0295735295625,
        "fl oz": 0.0295735295625, "fluid ounce": 0.0295735295625, "tbsp": 0.01478676478125,
        "tablespoon": 0.01478676478125, "tsp": 0.00492892159375, "teaspoon": 0.00492892159375,
        "imp gal": 4.54609, "imperial gallon": 4.54609, "uk gallon": 4.54609, "imp pint": 0.56826125,
        "imperial pint": 0.56826125, "uk pint": 0.56826125, "ft3": 28.316846592, "cubic foot": 28.316846592,
        "cubic feet": 28.316846592, "in3": 0.016387064, "cubic inch": 0.016387064, "barrel": 158.987294928,
        "bbl": 158.987294928,
    },
    "area": {
        "m2": 1, "sq m": 1, "square meter": 1, "square metre": 1, "km2": 1e6, "sq km": 1e6, "square kilometer": 1e6,
        "cm2": 1e-4, "square centimeter": 1e-4, "mm2": 1e-6, "ft2": 0.09290304, "sqft": 0.09290304,
        "sq ft": 0.09290304, "square foot": 0.09290304, "square feet": 0.09290304, "in2": 0.00064516,
        "sq in": 0.00064516, "square inch": 0.00064516, "yd2": 0.83612736, "square yard": 0.83612736,
        "mi2": 2589988.110336, "sq mi": 2589988.110336, "square mile": 2589988.110336, "acre": 4046.8564224,
        "ac": 4046.8564224, "hectare": 1e4, "ha": 1e4,
    },
    "speed": {
        "m/s": 1, "mps": 1, "meters per second": 1, "km/h": 1 / 3.6, "kmh": 1 / 3.6, "kph": 1 / 3.6,
        "kmph": 1 / 3.6, "kilometers per hour": 1 / 3.6, "mph": 0.44704, "mi/h": 0.44704, "miles per hour": 0.44704,
        "kn": 0.514444, "kt": 0.514444, "knot": 0.514444, "ft/s": 0.3048, "fps": 0.3048, "feet per second": 0.3048,
        "mach": 343.0, "c": 299792458.0, "speed of light": 299792458.0,
    },
    "data": {
        "bit": 0.125, "b": 0.125, "byte": 1, "B": 1, "kB": 1e3, "KB": 1e3, "kb": 1e3, "kilobyte": 1e3,
        "MB": 1e6, "mb": 1e6, "megabyte": 1e6, "GB": 1e9, "gb": 1e9, "gigabyte": 1e9, "TB": 1e12, "tb": 1e12,
        "terabyte": 1e12, "PB": 1e15, "pb": 1e15, "petabyte": 1e15, "KiB": 1024, "kib": 1024, "kibibyte": 1024,
        "MiB": 1024**2, "mib": 1024**2, "mebibyte": 1024**2, "GiB": 1024**3, "gib": 1024**3, "gibibyte": 1024**3,
        "TiB": 1024**4, "tib": 1024**4, "tebibyte": 1024**4, "PiB": 1024**5, "pib": 1024**5,
        "Kb": 125, "kbit": 125, "kilobit": 125, "Mb": 1.25e5, "mbit": 1.25e5, "megabit": 1.25e5,
        "Gb": 1.25e8, "gbit": 1.25e8, "gigabit": 1.25e8, "Tb": 1.25e11, "tbit": 1.25e11, "terabit": 1.25e11,
    },
    "time": {
        "s": 1, "sec": 1, "second": 1, "ms": 1e-3, "millisecond": 1e-3, "us": 1e-6, "µs": 1e-6,
        "microsecond": 1e-6, "ns": 1e-9, "nanosecond": 1e-9, "min": 60, "minute": 60, "h": 3600, "hr": 3600,
        "hour": 3600, "d": 86400, "day": 86400, "wk": 604800, "week": 604800, "fortnight": 1209600,
        "month": 2629746, "mo": 2629746, "yr": 31556952, "year": 31556952, "decade": 315569520,
        "century": 3155695200, "centuries": 3155695200, "millennium": 31556952000,
    },
    "energy": {
        "j": 1, "joule": 1, "kj": 1e3, "kilojoule": 1e3, "mj": 1e6, "cal": 4.184, "calorie": 4.184,
        "kcal": 4184, "kilocalorie": 4184, "food calorie": 4184, "wh": 3600, "watt hour": 3600, "kwh": 3.6e6,
        "kilowatt hour": 3.6e6, "btu": 1055.05585262, "ev": 1.602176634e-19, "electronvolt": 1.602176634e-19,
        "therm": 1.05505585262e8,
    },
    "power": {"w": 1, "watt": 1, "kw": 1e3, "kilowatt": 1e3, "mw": 1e6, "megawatt": 1e6, "hp": 745.69987158227,
              "horsepower": 745.69987158227, "ps": 735.49875, "btu/h": 0.29307107},
    "pressure": {"pa": 1, "pascal": 1, "kpa": 1e3, "hpa": 100, "mbar": 100, "millibar": 100, "bar": 1e5,
                 "psi": 6894.757293168, "atm": 101325, "atmosphere": 101325, "mmhg": 133.322387415,
                 "torr": 133.322368421, "inhg": 3386.389},
}
TEMPS = {"c": "c", "°c": "c", "celsius": "c", "centigrade": "c", "f": "f", "°f": "f", "fahrenheit": "f",
         "k": "k", "kelvin": "k", "r": "r", "rankine": "r", "°r": "r"}


def _lookup(unit: str) -> tuple[str, str, float] | None:
    """-> (dimension, canonical alias, factor)."""
    raw = unit.strip().replace("²", "2").replace("³", "3").replace("degrees ", "").replace("degree ", "")
    cands = [raw, raw.lower()]
    low = raw.lower()
    for suf in ("es", "s"):
        if low.endswith(suf) and len(low) > len(suf) + 1:
            cands.append(low[: -len(suf)])
    cands += [c.replace("square ", "sq ").replace("cubic ", "") + ("3" if "cubic " in c else "") for c in list(cands)]
    cands += [c.replace(" ", "") for c in list(cands)]
    cands += [c.replace("per", "/").replace(" ", "") for c in list(cands)]
    for c in cands:
        for dim, table in UNITS.items():
            if c in table:
                return dim, c, table[c]
    return None


def _temp_to_k(v: float, u: str) -> float:
    return {"c": v + 273.15, "f": (v - 32) * 5 / 9 + 273.15, "k": v, "r": v * 5 / 9}[u]


def _k_to_temp(k: float, u: str) -> float:
    return {"c": k - 273.15, "f": (k - 273.15) * 9 / 5 + 32, "k": k, "r": k * 9 / 5}[u]


def convert(value: float, from_unit: str, to_unit: str) -> float:
    fu, tu = from_unit.strip().lower(), to_unit.strip().lower()
    fu_t, tu_t = TEMPS.get(fu.replace("degrees ", "")), TEMPS.get(tu.replace("degrees ", ""))
    if fu_t and tu_t:
        return _k_to_temp(_temp_to_k(value, fu_t), tu_t)
    a, b = _lookup(from_unit), _lookup(to_unit)
    if a is None:
        raise ValueError(f"unknown unit '{from_unit}'")
    if b is None:
        raise ValueError(f"unknown unit '{to_unit}'")
    if a[0] != b[0]:
        raise ValueError(f"can't convert {a[0]} ({from_unit}) to {b[0]} ({to_unit})")
    return value * a[2] / b[2]


@tool(
    name="convert_units",
    description=(
        "Convert a quantity between units: length, mass/weight, temperature (C/F/K), volume (incl. cooking "
        "cups/tbsp/tsp, US & imperial gallons), area, speed, data sizes (KB/MB/GB decimal, KiB/MiB/GiB binary, "
        "Mb/Gb bits), time, energy (J, kcal, kWh, BTU), power (W, hp) and pressure (psi, bar, atm). "
        "Not for currencies. Returns 'value from = result to'."
    ),
    params={
        "type": "object",
        "properties": {
            "value": {"type": "number"},
            "from_unit": {"type": "string", "description": "e.g. 'mi', 'pounds', 'F', 'GiB', 'cups'"},
            "to_unit": {"type": "string", "description": "e.g. 'km', 'kg', 'C', 'GB', 'ml'"},
        },
        "required": ["value", "from_unit", "to_unit"],
    },
    category="info",
)
def convert_units(ctx: ToolContext, value: float, from_unit: str, to_unit: str) -> ToolResult:
    try:
        v = float(value)
        out = convert(v, from_unit, to_unit)
    except (TypeError, ValueError) as e:
        return ToolResult.error(f"Conversion error: {e}")
    return ToolResult.text(f"{fmt_result(v)} {from_unit} = {fmt_result(float(f'{out:.10g}'))} {to_unit}")


# =========================================================================== world time
TZ_ABBR = {
    "utc": "UTC", "gmt": "UTC", "z": "UTC", "zulu": "UTC", "est": "America/New_York", "edt": "America/New_York",
    "eastern": "America/New_York", "et": "America/New_York", "cst": "America/Chicago", "cdt": "America/Chicago",
    "central": "America/Chicago", "ct": "America/Chicago", "mst": "America/Denver", "mdt": "America/Denver",
    "mountain": "America/Denver", "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles",
    "pacific": "America/Los_Angeles", "pt": "America/Los_Angeles", "akst": "America/Anchorage",
    "hst": "Pacific/Honolulu", "bst": "Europe/London", "cet": "Europe/Paris", "cest": "Europe/Paris",
    "eet": "Europe/Athens", "msk": "Europe/Moscow", "ist": "Asia/Kolkata", "jst": "Asia/Tokyo",
    "kst": "Asia/Seoul", "aest": "Australia/Sydney", "aedt": "Australia/Sydney", "nzst": "Pacific/Auckland",
    "sgt": "Asia/Singapore", "hkt": "Asia/Hong_Kong",
}
_TZ_NAMES: dict[str, str] | None = None


def _tz_by_name(q: str) -> str | None:
    global _TZ_NAMES
    key = q.strip()
    if key.lower() in TZ_ABBR:
        return TZ_ABBR[key.lower()]
    if "/" in key or key.upper() == "UTC":
        try:
            ZoneInfo(key)
            return key
        except Exception:
            pass
    if _TZ_NAMES is None:
        _TZ_NAMES = {}
        for z in available_timezones():
            city = z.rsplit("/", 1)[-1].replace("_", " ").lower()
            _TZ_NAMES.setdefault(city, z)
            _TZ_NAMES.setdefault(z.lower(), z)
    return _TZ_NAMES.get(key.lower())


def _offset(dt: datetime) -> str:
    off = dt.utcoffset() or timedelta(0)
    mins = int(off.total_seconds() // 60)
    sign = "+" if mins >= 0 else "-"
    h, m = divmod(abs(mins), 60)
    return f"UTC{sign}{h}" + (f":{m:02d}" if m else "")


@tool(
    name="world_time",
    description=(
        "Current local time in one or more places: cities/countries ('Tokyo', 'London', 'Sydney'), IANA zones "
        "('Europe/Berlin') or abbreviations (PST, CET, JST). Empty list = the user's own local time. Returns each "
        "place's day, time, UTC offset and difference from the user's time."
    ),
    params={
        "type": "object",
        "properties": {"places": {"type": "array", "items": {"type": "string"}, "maxItems": 12,
                                  "description": "e.g. ['Tokyo', 'New York']"}},
        "required": [],
    },
    category="info",
)
async def world_time(ctx: ToolContext, places: list[str] | str | None = None) -> ToolResult:
    if isinstance(places, str):
        places = [places]
    places = [p for p in (places or []) if str(p).strip()][:12]
    here = datetime.now(local_tz(ctx))
    lines = []
    if not places:
        lines.append(f"Local time: {here.strftime('%a %b')} {here.day}, {here.strftime('%I:%M %p').lstrip('0')} "
                     f"({here.tzname()}, {_offset(here)})")
    from .weather import GeoError, geocode, place_label
    for p in places:
        zone, label = _tz_by_name(p), p
        if zone is None:
            try:
                g = await geocode(ctx, p)
                zone, label = g.get("timezone"), place_label(g)
            except (GeoError, FetchError) as e:
                lines.append(f"{p}: not found ({e})")
                continue
        try:
            t = datetime.now(ZoneInfo(zone))
        except Exception:
            lines.append(f"{p}: unknown time zone")
            continue
        diff_h = ((t.utcoffset() or timedelta(0)) - (here.utcoffset() or timedelta(0))).total_seconds() / 3600
        rel = "same time as you" if diff_h == 0 else (
            f"{abs(diff_h):g}h {'ahead of' if diff_h > 0 else 'behind'} you")
        lines.append(f"{label}: {t.strftime('%a')} {t.strftime('%I:%M %p').lstrip('0')} "
                     f"({t.tzname()}, {_offset(t)}; {rel})")
    if places:
        await ctx.card("list", {"title": "World time", "items": lines})
    return ToolResult.text("\n".join(lines))


# =========================================================================== date math
def _parse_date(s: str | None, today: date) -> date:
    if not s or not str(s).strip():
        return today
    t = str(s).strip().lower()
    if t in ("today", "now"):
        return today
    if t == "tomorrow":
        return today + timedelta(days=1)
    if t == "yesterday":
        return today - timedelta(days=1)
    try:
        return date.fromisoformat(t[:10])
    except ValueError:
        pass
    from dateutil import parser as dparser
    try:
        return dparser.parse(str(s), fuzzy=True, default=datetime(today.year, today.month, today.day)).date()
    except (ValueError, OverflowError) as e:
        raise ValueError(f"can't parse date '{s}'") from e


def _weekdays_between(a: date, b: date) -> int:
    if b < a:
        a, b = b, a
    days = (b - a).days
    full, rem = divmod(days, 7)
    count = full * 5
    for i in range(rem):
        if (a + timedelta(days=i)).weekday() < 5:
            count += 1
    return count


@tool(
    name="date_math",
    description=(
        "Calendar arithmetic. Give `end` to get the number of days (and weeks, weekdays) from `start` "
        "(default today) to `end` - e.g. days until Christmas, age in days. Or give add_days/add_weeks/"
        "add_months/add_years (negative to subtract) to get the resulting date and weekday. Dates: ISO "
        "'2026-12-25', 'Dec 25 2026', 'today', 'tomorrow'."
    ),
    params={
        "type": "object",
        "properties": {
            "start": {"type": "string", "description": "Start date (default today)"},
            "end": {"type": "string", "description": "End date for a difference"},
            "add_days": {"type": "integer"}, "add_weeks": {"type": "integer"},
            "add_months": {"type": "integer"}, "add_years": {"type": "integer"},
        },
        "required": [],
    },
    category="info",
)
def date_math(ctx: ToolContext, start: str = "", end: str = "", add_days: int = 0, add_weeks: int = 0,
              add_months: int = 0, add_years: int = 0) -> ToolResult:
    from dateutil.relativedelta import relativedelta
    today = datetime.now(local_tz(ctx)).date()
    try:
        a = _parse_date(start, today)
        if end:
            b = _parse_date(end, today)
            # bare "Dec 25" in the past this year -> next year when start is today
            if not start and b < today and not re.search(r"\d{4}", end):
                b = b.replace(year=b.year + 1)
            days = (b - a).days
            w, d = divmod(abs(days), 7)
            return ToolResult.text(
                f"From {a:%a %b %d %Y} to {b:%a %b %d %Y}: {days} days ({w} weeks {d} days; "
                f"{_weekdays_between(a, b)} weekdays{' — end is in the past' if days < 0 else ''}).")
        if not any((add_days, add_weeks, add_months, add_years)):
            return ToolResult.text(f"{a:%A, %B} {a.day}, {a.year} (day {a.timetuple().tm_yday} of the year, "
                                   f"ISO week {a.isocalendar()[1]}).")
        r = a + relativedelta(days=int(add_days or 0), weeks=int(add_weeks or 0), months=int(add_months or 0),
                              years=int(add_years or 0))
        return ToolResult.text(f"{a:%a %b %d %Y} {'+' if r >= a else '-'} offset = {r:%A, %B} {r.day}, {r.year} "
                               f"({(r - a).days:+d} days).")
    except (ValueError, OverflowError) as e:
        return ToolResult.error(f"Date error: {e}")
