import math
from datetime import date

import pytest

from connor.tools.info import calc
from connor.tools.info.calc import CalcError, convert, safe_eval

from .conftest import call, text_of

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("expr,val", [
    ("2+2", 4), ("2^10", 1024), ("(1+2)*3", 9), ("10/4", 2.5), ("7//2", 3), ("7 mod 3", 1),
    ("15% of 80", 12), ("200 + 10%", 200.1), ("sqrt(16)", 4), ("sind(30)", 0.5), ("log(8, 2)", 3),
    ("ln(e)", 1), ("factorial(5)", 120), ("1,234,567 + 1", 1234568), ("max(3, 9, 2)", 9), ("-3**2", -9),
    ("3 x 4", 12), ("2π", None), ("cbrt(-27)", -3), ("comb(5,2)", 10), ("avg(1,2,3)", 2),
])
async def test_safe_eval(expr, val):
    if val is None:
        with pytest.raises(CalcError):
            safe_eval(expr)
        return
    assert math.isclose(safe_eval(expr), val, rel_tol=1e-9)


@pytest.mark.parametrize("expr", [
    "__import__('os').system('echo hi')", "().__class__", "open('x')", "lambda: 1", "[x for x in (1,2)]",
    "a", "'str'", "9**99999", "factorial(10**6)", "True + 1",
])
async def test_safe_eval_rejects(expr):
    with pytest.raises((CalcError, OverflowError, ValueError)):
        safe_eval(expr)


async def test_calculate_tool(core):
    r = await call(core, "calculate", expression="1/3")
    assert not r.is_error and text_of(r) == "1/3 = 0.333333333333"
    r = await call(core, "calculate", expression="1/0")
    assert r.is_error and "zero" in text_of(r)
    r = await call(core, "calculate", expression="2**0.5 * 1e20")
    assert "e+20" in text_of(r)


@pytest.mark.parametrize("v,f,t,exp", [
    (1, "mi", "km", 1.609344), (100, "F", "C", 37.7777777778), (0, "celsius", "kelvin", 273.15),
    (1, "GiB", "MB", 1073.741824), (100, "Mbps".replace("ps", ""), "MB", 12.5), (2, "cups", "ml", 473.176473),
    (60, "mph", "km/h", 96.56064), (1, "acre", "m2", 4046.8564224), (3, "feet", "inches", 36),
    (1, "kWh", "kcal", 860.420650096), (1, "hour", "seconds", 3600), (1, "lb", "oz", 16), (1, "atm", "psi", 14.6959488),
    (5, "kilometers per hour", "m/s", 1.3888888889),
])
async def test_convert(v, f, t, exp):
    assert math.isclose(convert(v, f, t), exp, rel_tol=1e-6)


async def test_convert_errors(core):
    r = await call(core, "convert_units", value=1, from_unit="kg", to_unit="m")
    assert r.is_error and "mass" in text_of(r)
    r = await call(core, "convert_units", value=1, from_unit="blarg", to_unit="m")
    assert r.is_error and "unknown unit" in text_of(r)
    r = await call(core, "convert_units", value=10, from_unit="km", to_unit="mi")
    assert text_of(r) == "10 km = 6.213711922 mi"


async def test_date_math(core, monkeypatch):
    class FakeDT(calc.datetime):
        @classmethod
        def now(cls, tz=None):
            return calc.datetime(2026, 11, 1, 12, 0, tzinfo=tz)
    monkeypatch.setattr(calc, "datetime", FakeDT)
    r = await call(core, "date_math", end="Dec 25")
    assert "54 days" in text_of(r)
    r = await call(core, "date_math", start="2026-01-31", add_months=1)
    assert "February 28, 2026" in text_of(r)
    r = await call(core, "date_math", start="2026-11-02", end="2026-11-09")
    assert "7 days" in text_of(r) and "5 weekdays" in text_of(r)
    r = await call(core, "date_math", start="garbage!!", end="2026-01-01")
    assert r.is_error
    assert calc._weekdays_between(date(2026, 11, 2), date(2026, 11, 16)) == 10


async def test_world_time_offline(core, http):
    r = await call(core, "world_time", places=["Asia/Tokyo", "PST", "london"])
    t = text_of(r)
    assert "Asia/Tokyo" in t and "UTC+9" in t and "PST" in t and "london" in t.lower()
    assert core.hub.kinds() == ["list"]
    assert not http.calls  # all resolved without geocoding


async def test_world_time_geocode(core, http):
    http.add("geocoding-api", {"results": [{"name": "Reykjavik", "country_code": "IS", "admin1": "Capital Region",
                                            "latitude": 64.1, "longitude": -21.9, "timezone": "Atlantic/Reykjavik"}]})
    r = await call(core, "world_time", places=["Reykjavik Iceland"])
    assert "Reykjavik" in text_of(r) and "UTC+0" in text_of(r)
    r = await call(core, "world_time", places=[])
    assert "Local time" in text_of(r)
