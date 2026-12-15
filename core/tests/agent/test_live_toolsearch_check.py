"""scripts/dev/live_toolsearch_check.py: the one-turn live check of Connor's local tool search on DeepSeek. These run
its --dry flows (a scripted stub client, or the real anthropic SDK over an in-process fake HTTP layer): no key is
read and nothing leaves the process. The live run itself is not tested here, and has to be run by hand."""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "dev" / "live_toolsearch_check.py"


def load():
    spec = importlib.util.spec_from_file_location("live_toolsearch_check", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lt = load()


# ----------------------------------------------------------------------------------------- the checks
def req(n, names, *, calls=(), found=(), stop="tool_use", cost=0.001):
    return {"n": n, "tools": len(names), "chars": 1000, "names": list(names), "messages": 2 * n - 1, "found": list(found),
            "calls": list(calls), "stop": stop, "usage": {}, "cost": cost}


BASE = [f"eager_{i}" for i in range(45)] + ["tool_search"]


def good_run():
    return [req(1, BASE, calls=["tool_search"]),
            req(2, BASE + ["mcp_a_one", "mcp_a_two"], found=["mcp_a_one", "mcp_a_two"], calls=["mcp_a_one"]),
            req(3, BASE + ["mcp_a_one", "mcp_a_two"], calls=[], stop="end_turn")]


def failed(checks):
    return [n for n, ok, _ in checks if not ok]


def test_a_good_run_passes_every_check():
    assert failed(lt.evaluate(good_run(), "It looks good.", 130)) == []


def test_a_first_request_with_every_tool_fails():
    reqs = good_run()
    reqs[0] = req(1, [f"t{i}" for i in range(130)] + ["tool_search"], calls=["tool_search"])
    assert "first request is small, with tool_search" in failed(lt.evaluate(reqs, "ok", 131))


def test_a_first_request_without_the_search_tool_fails():
    reqs = good_run()
    reqs[0]["names"] = reqs[0]["names"][:-1]
    assert "first request is small, with tool_search" in failed(lt.evaluate(reqs, "ok", 130))


def test_no_search_call_fails():
    reqs = [req(1, BASE, stop="end_turn")]
    assert failed(lt.evaluate(reqs, "I can't.", 130)) == ["tool_search was called", "found tools appended after an unchanged prefix"]


def test_a_changed_prefix_fails():
    reqs = good_run()
    reqs[1]["names"] = ["mcp_a_one", "mcp_a_two"] + BASE            # found tools put in front of the others
    assert failed(lt.evaluate(reqs, "ok", 130)) == ["found tools appended after an unchanged prefix"]
    reqs = good_run()
    reqs[2]["names"] = reqs[2]["names"][:-1]                         # a tool dropped from the end
    assert failed(lt.evaluate(reqs, "ok", 130)) == ["found tools appended after an unchanged prefix"]


def test_found_tools_that_never_reach_the_next_request_fail():
    reqs = good_run()
    reqs[1]["names"] = list(BASE)
    assert failed(lt.evaluate(reqs, "ok", 130)) == ["found tools appended after an unchanged prefix"]
    reqs = good_run()
    reqs[1]["names"] = BASE + ["mcp_a_one"]                         # one of the two found
    assert failed(lt.evaluate(reqs, "ok", 130)) == ["found tools appended after an unchanged prefix"]


def test_a_search_that_found_nothing_is_not_evidence_of_appending():
    reqs = good_run()
    reqs[1]["found"], reqs[1]["names"], reqs[2]["names"] = [], list(BASE), list(BASE)
    assert failed(lt.evaluate(reqs, "ok", 130)) == ["found tools appended after an unchanged prefix"]


def test_no_answer_fails_and_so_does_an_answer_cut_off_by_a_tool_call():
    assert failed(lt.evaluate(good_run(), "  ", 130)) == ["a final text answer"]
    reqs = good_run()
    reqs[2]["calls"], reqs[2]["stop"] = ["mcp_a_one"], "tool_use"
    assert failed(lt.evaluate(reqs, "text", 130)) == ["a final text answer"]


@pytest.mark.parametrize("extra,name", [
    ({"aborted": "stopped before request 7"}, "within the caps and no error"),
    ({"errors": ["boom"]}, "within the caps and no error"),
    ({"web_tools": ["web_search"]}, "no web tool sent"),
    ({"real_data_changed": ["settings.json"]}, "the real data folder is untouched"),
    ({"handlers_all_stubs": False}, "every tool handler is a stub")])
def test_the_guards_fail_the_run(extra, name):
    assert failed(lt.evaluate(good_run(), "ok", 130, **extra)) == [name]


def test_more_requests_or_more_cost_than_the_caps_fail():
    reqs = good_run() + [req(i, BASE + ["mcp_a_one", "mcp_a_two"]) for i in range(4, 8)]
    assert "within the caps and no error" in failed(lt.evaluate(reqs, "ok", 130))
    pricey = good_run()
    pricey[0]["cost"] = 0.06
    assert failed(lt.evaluate(pricey, "ok", 130)) == ["within the caps and no error"]


# ----------------------------------------------------------------------------------------- the recorder
class Inner:
    def __init__(self):
        self.messages = self
        self.sent = []

    def stream(self, **kw):
        self.sent.append(kw)
        return NS()


def recorder(inner=None, **kw):
    inner = inner or Inner()
    args = dict(max_requests=3, cost_cap=0.05)
    args.update(kw)
    return inner, lt.Recorder(inner, "m", lambda m, u: (0.0, {}), 0.15, 1.0, **args)


def test_the_recorder_passes_a_request_through_unchanged_and_notes_its_tools():
    inner, rec = recorder()
    tools = [{"name": "a"}, {"type": "web_search_20250305", "name": "web_search"}]
    msgs = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    rec.stream(model="m", tools=tools, messages=msgs, system=[])
    assert inner.sent[0]["tools"] is tools and inner.sent[0]["messages"] is msgs
    r = rec.reqs[0]
    assert r["tools"] == 2 and r["names"] == ["a", "web_search"] and r["messages"] == 1 and r["chars"] > 10


def test_the_recorder_refuses_the_request_after_the_cap_and_one_for_another_model():
    inner, rec = recorder()
    for _ in range(3):
        rec.stream(model="m", tools=[], messages=[], system=[])
    with pytest.raises(lt.CapExceeded):
        rec.stream(model="m", tools=[], messages=[], system=[])
    assert len(inner.sent) == 3 and "cap is 3 model requests" in rec.aborted
    inner, rec = recorder()
    with pytest.raises(lt.CapExceeded):
        rec.stream(model="claude-haiku-5-5", tools=[], messages=[], system=[])
    assert not inner.sent


def test_the_recorder_refuses_a_request_once_the_money_is_spent_or_would_be():
    inner, rec = recorder()
    rec.stream(model="m", tools=[], messages=[], system=[])
    rec.reqs[0]["cost"] = 0.06
    with pytest.raises(lt.CapExceeded):
        rec.stream(model="m", tools=[], messages=[], system=[])
    inner, rec = recorder(cost_cap=0.001)                              # 100k characters of input would cost 0.005
    with pytest.raises(lt.CapExceeded):
        rec.stream(model="m", tools=[], messages=[{"role": "user", "content": "x" * 100_000}], system=[])
    assert not inner.sent


def test_a_search_result_is_read_from_the_newest_message():
    msgs = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": [
        {"type": "text", "text": "Loaded, call them now:\n- one_tool: Does one.\n- two_tool: Does two. (already loaded)"}]}]}]
    assert lt.search_result_names(msgs) == ["one_tool", "two_tool"]
    msgs[0]["content"][0]["content"][0]["text"] = "- not_a_search_result: text"
    assert lt.search_result_names(msgs) == [] and lt.search_result_names([]) == []


# ----------------------------------------------------------------------------------------- the whole script, --dry
SCENARIOS = ("good", "sdk", "no_search", "loop", "expensive")


def run_scenario(scenario):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CONNOR_DEEPSEEK")}
    env["CONNOR_NO_BG_INDEX"] = "1"
    p = subprocess.run([sys.executable, "-I", "-X", "utf8", str(SCRIPT), "--dry", "--scenario", scenario], env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=240)
    return p.returncode, p.stdout, p.stderr


@pytest.fixture(scope="module")
def runs():
    with ThreadPoolExecutor(len(SCENARIOS)) as ex:
        return dict(zip(SCENARIOS, ex.map(run_scenario, SCENARIOS)))


@pytest.mark.parametrize("scenario", ["good", "sdk"])
def test_the_dry_run_passes_every_check_and_reports_the_turn(runs, scenario):
    code, out, err = runs[scenario]
    assert code == 0, out + err
    assert "RESULT: all checks pass" in out and "FAIL" not in out
    assert "DRY" in out and "LIVE" not in out
    first = next(l for l in out.splitlines() if l.startswith("#1:"))
    assert "tool_search in the list" in first and 40 <= int(first.split()[1]) <= 60
    assert "earlier 46 tools an unchanged prefix: yes" in out
    assert "mcp_skyview_get_air_quality" in out and "read-only, canned" in out
    assert "-- answer --\nTomorrow in Oslo" in out
    assert "\ntool search: 1 search" in out and "local (3 loaded)" in out
    assert "web search off" in out and "$0.00" in out


def test_a_model_that_never_searches_fails_the_check_and_the_exit_code(runs):
    code, out, err = runs["no_search"]
    assert code == 1 and "FAIL  tool_search was called" in out and "RESULT: A CHECK FAILED" in out


def test_a_model_that_searches_forever_stops_at_six_requests(runs):
    code, out, err = runs["loop"]
    assert code == 1 and "6 model requests" in out and out.count("\n#") == 6 and "FAIL  within the caps" in out


def test_a_turn_that_costs_too_much_stops_before_the_next_request(runs):
    code, out, err = runs["expensive"]
    assert code == 1 and "over the $0.05 cap" in out and out.count("\n#") == 1 and "FAIL  within the caps" in out


def test_the_dry_runs_read_no_key_and_leave_nothing_behind(runs):
    for scenario, (code, out, err) in runs.items():
        assert "must not read a secret" not in out + err, scenario
        assert "the real data folder is untouched" in out and "FAIL  the real data folder" not in out, scenario


def test_the_script_is_not_in_a_release_zip():
    """scripts/dev is export-ignored (.gitattributes), which is what keeps every dev script out of the zip."""
    root = SCRIPT.parents[2]
    assert "scripts/dev export-ignore" in (root / ".gitattributes").read_text(encoding="utf-8")
    assert SCRIPT.parent.name == "dev" and SCRIPT.parent.parent.name == "scripts"
