"""What Connor costs this PC and unloading its models (connor/resources.py, voice/holders.py, translate/service.py).

Fake psutil, fake NVML, fake Windows counters: nothing here reads this PC's processes or its graphics card, starts a
program or loads a model. The one real read of this PC is scripts/dev/resources_probe.py."""
import asyncio
import json
import types
from pathlib import Path

import pytest

from connor import resources
from connor.config import SettingsStore
from connor.hub import Client, Hub
from connor.resources import Holder, Meter, NvmlReader, PdhReader, ProcessMeter, ResourcesService, parse_pdh

MB = 1024 * 1024
ROOT = Path("C:/fake/Connor")


# --------------------------------------------------------------------------- fake psutil
class _Error(Exception):
    pass


class _Gone(_Error):
    pass


class FakePs:
    """psutil as far as ProcessMeter uses it. `table`: pid -> {parent, exe, cpu (seconds so far), rss (bytes)}."""
    Error = _Error
    NoSuchProcess = _Gone
    AccessDenied = _Error

    def __init__(self, table: dict, cpus: int = 4):
        self.table, self.cpus = table, cpus
        self.scans = 0

    def cpu_count(self):
        return self.cpus

    def Process(self, pid):
        if pid not in self.table:
            raise _Gone(pid)
        return _FakeProc(self, pid)


class _FakeProc:
    def __init__(self, ps, pid):
        self.ps, self.pid = ps, pid

    def _row(self):
        if self.pid not in self.ps.table:
            raise _Gone(self.pid)
        return self.ps.table[self.pid]

    def parent(self):
        p = self._row().get("parent")
        return self.ps.Process(p) if p in self.ps.table else None

    def exe(self):
        return self._row()["exe"]

    def children(self, recursive=True):
        self.ps.scans += 1
        out, todo = [], [self.pid]
        while todo:
            cur = todo.pop()
            for pid, row in self.ps.table.items():
                if row.get("parent") == cur:
                    out.append(self.ps.Process(pid))
                    todo.append(pid)
        return out

    def oneshot(self):
        return _Ctx()

    def cpu_times(self):
        return types.SimpleNamespace(user=self._row()["cpu"], system=0.0)

    def memory_info(self):
        return types.SimpleNamespace(rss=self._row()["rss"])


class _Ctx:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def tree(core_cpu=0.0):
    """Terminal (outside Connor) -> Electron main -> venv launcher -> core -> {pocket worker, gsv server}; one stranger."""
    inside = str(ROOT / "app" / "electron.exe")
    return {
        10: {"parent": None, "exe": "C:/Windows/System32/cmd.exe", "cpu": 0.0, "rss": 5 * MB},
        20: {"parent": 10, "exe": inside, "cpu": 0.0, "rss": 100 * MB},                         # Electron main
        21: {"parent": 20, "exe": inside, "cpu": 0.0, "rss": 50 * MB},                          # a renderer
        30: {"parent": 20, "exe": str(ROOT / "core/.venv/Scripts/python.exe"), "cpu": 0.0, "rss": 10 * MB},  # launcher
        31: {"parent": 30, "exe": "C:/Python/python.exe", "cpu": core_cpu, "rss": 300 * MB},    # the core
        40: {"parent": 31, "exe": "C:/x/pocket.exe", "cpu": 0.0, "rss": 500 * MB},             # pocket worker
        41: {"parent": 31, "exe": "C:/x/gsv.exe", "cpu": 0.0, "rss": 800 * MB},                # gpt-sovits
        99: {"parent": None, "exe": "C:/Other/other.exe", "cpu": 0.0, "rss": 9999 * MB},        # not Connor's
    }


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def meter_for(table, clock=None, own=31, cpus=4):
    clock = clock or Clock()
    ps = FakePs(table, cpus)
    return ProcessMeter(ps=ps, own_pid=own, root=ROOT, ncpu=cpus, clock=clock), ps, clock


# --------------------------------------------------------------------------- the process tree
def test_the_tree_climbs_to_electron_and_goes_down_through_every_child():
    m, ps, _ = meter_for(tree())
    r = m.read()
    assert r["pids"] == [20, 21, 30, 31, 40, 41]            # not the terminal above it, not the stranger
    assert r["ram_mb"] == pytest.approx((100 + 50 + 10 + 300 + 500 + 800))
    assert r["cpu_pct"] is None                              # nothing earlier to compare with


def test_a_core_started_by_hand_measures_itself_and_its_children_only():
    table = tree()
    table[30]["exe"] = "C:/Python/python.exe"                # the launcher isn't in Connor's folder either
    m, _, _ = meter_for(table)
    assert m.read()["pids"] == [31, 40, 41]


def test_cpu_is_a_share_of_the_whole_machine_not_of_one_core():
    table = tree()
    m, _, clock = meter_for(table, cpus=4)
    m.read()
    clock.t += 2.0
    table[31]["cpu"] += 2.0                                  # two cores' worth for two seconds on a 4-core PC...
    table[41]["cpu"] += 2.0
    assert m.read()["cpu_pct"] == pytest.approx(50.0)        # ...is half the machine (4 core-seconds of 8)


def test_cpu_is_clamped_and_never_negative():
    table = tree()
    m, _, clock = meter_for(table, cpus=2)
    m.read()
    clock.t += 1.0
    table[31]["cpu"] += 50.0
    assert m.read()["cpu_pct"] == 100.0
    clock.t += 1.0
    table[31]["cpu"] -= 10.0                                 # a counter that went backwards
    assert m.read()["cpu_pct"] == 0.0


def test_a_process_that_ends_is_dropped_and_a_new_child_is_found_at_the_next_scan():
    table = tree()
    m, ps, clock = meter_for(table)
    m.read()
    del table[40]                                            # the Pocket worker ends
    clock.t += 1.0
    assert 40 not in m.read()["pids"]
    table[50] = {"parent": 31, "exe": "C:/x/new.exe", "cpu": 0.0, "rss": 70 * MB}
    clock.t += 1.0
    assert 50 not in m.read()["pids"]                        # not looked for every sample...
    clock.t += resources.TREE_RESCAN_S
    assert 50 in m.read()["pids"]                            # ...but within TREE_RESCAN_S


def test_the_tree_is_not_rescanned_every_sample():
    m, ps, clock = meter_for(tree())
    m.read()
    scans = ps.scans
    for _ in range(4):
        clock.t += 2.0
        m.read()
    assert ps.scans == scans                                 # the process list is the expensive part


def test_the_first_cpu_reading_waits_for_a_second_one(monkeypatch):
    m, _, clock = meter_for(tree())
    slept = []
    monkeypatch.setattr(resources.time, "sleep", lambda s: (slept.append(s), setattr(clock, "t", clock.t + s)))
    r = m.read_blocking()
    assert r["cpu_pct"] == 0.0 and slept == [0.25]
    clock.t += 2.0                                           # the next sample, two seconds later
    m.read_blocking()
    assert slept == [0.25]                                   # only the first time


# --------------------------------------------------------------------------- fake NVML
class FakeNvml:
    """nvidia-ml-py as far as NvmlReader uses it."""

    def __init__(self, *, card=True, per_process=None, util=None, util_supported=True):
        self.card, self.per_process = card, per_process       # per_process: {pid: bytes} or None = the WDDM answer
        self.util, self.util_supported = util or {}, util_supported
        self.calls = []
        self.used, self.total = 6000 * MB, 16000 * MB

    def nvmlInit(self):
        self.calls.append("init")
        if not self.card:
            raise RuntimeError("no driver")

    def nvmlShutdown(self):
        self.calls.append("shutdown")

    def nvmlDeviceGetCount(self):
        return 1

    def nvmlDeviceGetHandleByIndex(self, i):
        return "h0"

    def nvmlDeviceGetName(self, h):
        return b"Fake RTX"

    def nvmlDeviceGetMemoryInfo(self, h):
        return types.SimpleNamespace(total=self.total, used=self.used, free=self.total - self.used)

    def nvmlDeviceGetUtilizationRates(self, h):
        return types.SimpleNamespace(gpu=37, memory=10)

    def _procs(self):
        if self.per_process is None:                          # WDDM: processes listed, memory "not available"
            return [types.SimpleNamespace(pid=p, usedGpuMemory=None) for p in (31, 777, 888)]
        return [types.SimpleNamespace(pid=p, usedGpuMemory=b) for p, b in self.per_process.items()]

    def nvmlDeviceGetComputeRunningProcesses(self, h):
        return self._procs()

    def nvmlDeviceGetGraphicsRunningProcesses(self, h):
        return self._procs()

    def nvmlDeviceGetProcessUtilization(self, h, ts):
        self.calls.append("util")
        if not self.util_supported:
            raise RuntimeError("Not Supported")
        return [types.SimpleNamespace(pid=p, smUtil=u, timeStamp=ts + 1) for p, u in self.util.items()]


def test_nvml_gives_the_card_as_a_whole_under_its_own_names():
    n = NvmlReader(FakeNvml())
    assert n.open()
    w = n.whole()
    assert w == {"name": "Fake RTX", "total_bytes": 16000 * MB, "used_bytes": 6000 * MB, "util_pct": 37}


def test_no_nvidia_card_means_every_card_field_is_none_and_it_is_not_retried():
    lib = FakeNvml(card=False)
    n = NvmlReader(lib)
    assert n.open() is False and n.open() is False
    assert n.whole() is None and n.process_vram() is None and n.process_util() is None
    assert lib.calls == ["init"]                              # asked once, not every sample


def test_wddm_says_not_available_per_process_and_nvml_then_reports_none_not_zero():
    n = NvmlReader(FakeNvml(per_process=None))
    n.open()
    assert n.process_vram() is None


def test_per_process_memory_where_the_driver_gives_it():
    n = NvmlReader(FakeNvml(per_process={31: 1000 * MB, 777: 5 * MB}))
    n.open()
    assert n.process_vram() == {31: 1000 * MB, 777: 5 * MB}


def test_nvml_utilisation_not_supported_is_asked_once():
    lib = FakeNvml(util_supported=False)
    n = NvmlReader(lib)
    n.open()
    assert n.process_util() is None and n.process_util() is None
    assert lib.calls.count("util") == 1


def test_nvml_utilisation_is_the_mean_of_a_processs_samples():
    lib = FakeNvml(util={31: 10})
    lib.nvmlDeviceGetProcessUtilization = lambda h, ts: [types.SimpleNamespace(pid=31, smUtil=u, timeStamp=ts + i + 1)
                                                         for i, u in enumerate((10, 30))]
    n = NvmlReader(lib)
    n.open()
    assert n.process_util() == {31: 20.0}


# --------------------------------------------------------------------------- fake Windows counters
LUID_A, LUID_B = "0x00000000_0x0002951F", "0x00000000_0x0002A95A"


def pdh_rows(mem=None, util=None, adapters=None):
    return {"mem": mem or {}, "util": util or {}, "adapters": adapters if adapters is not None else {LUID_A: 2000 * MB}}


class FakePdh:
    def __init__(self, rows):
        self.rows = rows
        self.closed = False

    def read(self):
        return self.rows

    def close(self):
        self.closed = True


def test_pdh_instance_names_are_read_into_pid_adapter_and_engine():
    r = parse_pdh(
        mem=[(f"pid_31_luid_{LUID_A}_phys_0", 100.0), (f"pid_31_luid_{LUID_B}_phys_0", 5.0)],
        util=[(f"pid_31_luid_{LUID_A}_phys_0_eng_0_engtype_3D", 12.0), (f"pid_31_luid_{LUID_A}_phys_0_eng_3_engtype_3D", 3.0),
              (f"pid_31_luid_{LUID_A}_phys_0_eng_7_engtype_Copy", 40.0)],
        adapters=[(f"luid_{LUID_A}_phys_0", 2000.0)])
    assert r["mem"] == {(31, LUID_A): 100.0, (31, LUID_B): 5.0}
    assert r["util"] == {(31, LUID_A, "3D"): 15.0, (31, LUID_A, "Copy"): 40.0}      # one engine type: its engines add up
    assert r["adapters"] == {LUID_A: 2000.0}


def test_the_nvidia_adapter_is_the_one_with_the_memory_nvml_says_is_in_use():
    assert resources.pick_luid({LUID_A: 1963.0, LUID_B: 0.0}, 2273) == LUID_A
    assert resources.pick_luid({LUID_A: 5.0, LUID_B: 2000.0}, 2273) == LUID_B
    assert resources.pick_luid({LUID_A: 5.0}, None) == LUID_A
    assert resources.pick_luid({LUID_A: 5.0, LUID_B: 2000.0}, None) is None          # can't tell: all of them


class FakeQuery:
    made: list = []

    def __init__(self, lib):
        self.collects, self.closed, self.n = 0, False, len(FakeQuery.made)
        FakeQuery.made.append(self)

    def collect(self):
        self.collects += 1
        return True

    def rows(self):
        return {"mem": {(31, LUID_A): 1.0}, "util": {(31, LUID_A, "3D"): 2.0}, "adapters": {LUID_A: 3.0}}

    def close(self):
        self.closed = True


def test_a_rate_needs_two_readings_so_the_first_has_no_utilisation():
    FakeQuery.made = []
    p = PdhReader(lib=object(), query=FakeQuery)
    first, second = p.read(), p.read()
    assert first["util"] == {} and first["mem"]
    assert second["util"] == {(31, LUID_A, "3D"): 2.0}


def test_the_counters_are_built_again_now_and_then_without_a_gap_in_the_numbers():
    FakeQuery.made = []
    clock = Clock()
    p = PdhReader(lib=object(), query=FakeQuery, clock=clock, rebuild_s=60.0)
    p.read()
    p.read()
    assert len(FakeQuery.made) == 1
    clock.t += 61
    r = p.read()                                            # the new one is built and collected once...
    assert len(FakeQuery.made) == 2 and r["util"]            # ...while the old one still answers
    r = p.read()                                            # and takes over with a rate of its own
    assert r["util"] and FakeQuery.made[0].closed and not FakeQuery.made[1].closed


def test_counters_that_cannot_be_opened_give_none_and_are_not_tried_again():
    class Broken:
        n = 0

        def __init__(self, lib):
            Broken.n += 1
            raise OSError("the GPU counters aren't on this PC")

    p = PdhReader(lib=object(), query=Broken)
    assert p.read() is None and p.read() is None
    assert Broken.n == 1


# --------------------------------------------------------------------------- one measurement
def make_meter(*, per_process=None, util=None, util_supported=False, card=True, pdh=None, table=None):
    proc, _, clock = meter_for(table or tree())
    proc.read()
    clock.t += 2.0
    lib = FakeNvml(card=card, per_process=per_process, util=util, util_supported=util_supported)
    return Meter(proc=proc, nvml=NvmlReader(lib), pdh=pdh or FakePdh(None)), lib


def test_wddm_with_the_windows_counters_gives_connors_own_vram_and_share():
    rows = pdh_rows(mem={(31, LUID_A): 900 * MB, (41, LUID_A): 1100 * MB, (20, LUID_A): 70 * MB, (99, LUID_A): 4000 * MB,
                         (31, LUID_B): 7 * MB},
                    util={(31, LUID_A, "3D"): 4.0, (31, LUID_A, "Copy"): 9.0, (41, LUID_A, "3D"): 20.0,
                          (99, LUID_A, "3D"): 50.0},
                    adapters={LUID_A: 5900 * MB, LUID_B: 0})
    m, _ = make_meter(pdh=FakePdh(rows))
    s = m.measure()
    assert s["vram_mb"] == 900 + 1100 + 70                    # Connor's three processes on the NVIDIA adapter, not pid 99
    assert s["vram_source"] == "windows" and s["gpu_source"] == "windows"
    assert s["gpu_pct"] == 9.0 + 20.0                         # a process's busiest engine, added over processes
    assert s["vram_by_pid"] == {31: 900, 41: 1100, 20: 70}
    # the card as a whole is its own, differently named, numbers
    assert (s["gpu_name"], s["gpu_vram_total_mb"], s["gpu_vram_used_mb"], s["gpu_total_pct"]) == ("Fake RTX", 16000, 6000, 37)
    assert s["vram_mb"] != s["gpu_vram_used_mb"]


def test_wddm_with_no_counters_leaves_vram_and_share_none_and_never_borrows_the_whole_card():
    m, _ = make_meter(per_process=None, util_supported=False, pdh=FakePdh(None))
    s = m.measure()
    assert s["vram_mb"] is None and s["gpu_pct"] is None and s["vram_source"] is None and s["gpu_source"] is None
    assert s["vram_by_pid"] == {}
    assert s["gpu_vram_used_mb"] == 6000 and s["gpu_total_pct"] == 37          # the card's own numbers are still there
    assert s["cpu_pct"] is not None and s["ram_mb"] > 0                        # and the processor and memory figures


def test_per_process_memory_from_the_driver_wins_over_the_counters():
    rows = pdh_rows(mem={(31, LUID_A): 111 * MB})
    m, _ = make_meter(per_process={31: 800 * MB, 40: 200 * MB, 777: 3000 * MB}, pdh=FakePdh(rows))
    s = m.measure()
    assert s["vram_mb"] == 1000 and s["vram_source"] == "nvml"                 # pid 777 isn't Connor's
    assert s["vram_by_pid"] == {31: 800, 40: 200}


def test_nvml_utilisation_is_used_when_the_counters_have_none():
    m, _ = make_meter(util={31: 10, 41: 5, 777: 80}, util_supported=True, pdh=FakePdh(pdh_rows(mem={(31, LUID_A): MB})))
    s = m.measure()
    assert s["gpu_pct"] == 15.0 and s["gpu_source"] == "nvml"


def test_no_nvidia_card_no_card_fields_but_the_counters_still_count_connors_own():
    rows = pdh_rows(mem={(31, LUID_A): 64 * MB}, util={(31, LUID_A, "3D"): 2.0})
    m, _ = make_meter(card=False, pdh=FakePdh(rows))
    s = m.measure()
    assert s["gpu_name"] is None and s["gpu_vram_total_mb"] is None and s["gpu_vram_used_mb"] is None
    assert s["gpu_total_pct"] is None
    assert s["vram_mb"] == 64 and s["gpu_pct"] == 2.0


def test_no_gpu_at_all_is_all_none_and_a_valid_sample():
    m, _ = make_meter(card=False, pdh=FakePdh(None))
    s = m.measure()
    assert [s[k] for k in ("vram_mb", "gpu_pct", "gpu_name", "gpu_vram_total_mb", "gpu_vram_used_mb", "gpu_total_pct")] == [None] * 6
    assert json.dumps(s)                                                        # it goes over the wire


def test_connor_holding_nothing_is_zero_not_none_when_the_counters_work():
    m, _ = make_meter(pdh=FakePdh(pdh_rows(mem={(99, LUID_A): 5 * MB}, util={(99, LUID_A, "3D"): 1.0})))
    s = m.measure()
    assert s["vram_mb"] == 0 and s["gpu_pct"] == 0.0


def test_closing_the_meter_lets_nvml_and_the_counters_go():
    m, lib = make_meter(pdh=FakePdh(None))
    m.measure()
    m.close()
    assert lib.calls[-1] == "shutdown"


# --------------------------------------------------------------------------- the service
class FakeWs:
    closed = False

    def __init__(self):
        self.sent = []

    async def send_str(self, s):
        self.sent.append(json.loads(s))


class FakeMeter:
    made = 0

    def __init__(self, vram_by_pid=None, vram_mb=None):
        FakeMeter.made += 1
        self.n, self.closed = 0, 0
        self.vram_by_pid, self.vram_mb = vram_by_pid or {}, vram_mb
        self.used = [5000]

    def measure(self):
        self.n += 1
        return {"cpu_pct": 1.5, "ram_mb": 1234, "processes": 9, "vram_mb": self.vram_mb, "vram_source": None,
                "vram_by_pid": dict(self.vram_by_pid), "gpu_pct": None, "gpu_source": None, "gpu_name": "Fake RTX",
                "gpu_vram_total_mb": 16000, "gpu_vram_used_mb": self.used[0], "gpu_total_pct": 3}

    def close(self):
        self.closed += 1


class FakeCore:
    def __init__(self, hub):
        self.hub, self.services = hub, {}


class Holders:
    """A service that offers models, as voice and translate do."""
    name = "fake"

    def __init__(self):
        self.state = {}                    # id -> {"loaded", "busy", "where", "pid"}
        self.unloaded = []
        self.fail = set()
        self.list = []

    def add(self, id, where="gpu", loaded=True, busy=False, pid=None, name=None):
        st = self.state[id] = {"loaded": loaded, "busy": busy, "where": where, "pid": pid}

        async def unload():
            if id in self.fail:
                raise RuntimeError("boom")
            self.unloaded.append(id)
            st["loaded"] = False

        self.list.append(Holder(id, name or id.title(), lambda: st["where"], lambda: st["loaded"], unload,
                                busy=lambda: st["busy"], pid=lambda: st["pid"], busy_text="It is working. Try again."))

    def model_holders(self):
        return list(self.list)


def add_client(hub):
    c = Client(ws=FakeWs())
    hub.clients.add(c)
    return c


@pytest.fixture
async def rig():
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events = []
    hub.on_event(lambda t, d: events.append((t, d)))
    core = FakeCore(hub)
    holders = Holders()
    core.services["fake"] = holders
    FakeMeter.made = 0
    meters = []

    def make():
        m = FakeMeter(vram_by_pid={555: 1500, 556: 200}, vram_mb=1700)
        meters.append(m)
        return m

    svc = ResourcesService(core, meter=make, every_s=0.01, lease_s=0.08)
    await svc.start()
    yield types.SimpleNamespace(hub=hub, svc=svc, events=events, holders=holders, meters=meters, core=core)
    await svc.stop()


async def settle(cond, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("never happened")
        await asyncio.sleep(0.005)


def updates(rig):
    return [d for t, d in rig.events if t == "resources.update"]


async def ask(rig, client, type_, data=None):
    await rig.hub.dispatch(client, {"type": type_, "id": "r1", "data": data or {}})
    return client.ws.sent[-1]


async def test_nothing_is_measured_while_nobody_asks(rig):
    await asyncio.sleep(0.1)
    assert FakeMeter.made == 0 and updates(rig) == [] and rig.svc._task is None


async def test_subscribing_starts_the_sampler_and_every_update_has_the_contract_fields(rig):
    c = add_client(rig.hub)
    reply = await ask(rig, c, "resources.subscribe")
    assert reply["id"] == "r1" and reply["data"]["cpu_pct"] == 1.5
    await settle(lambda: len(updates(rig)) >= 3)
    u = updates(rig)[-1]
    for k in ("cpu_pct", "ram_mb", "vram_mb", "gpu_pct", "gpu_name", "gpu_vram_total_mb", "gpu_vram_used_mb", "loaded"):
        assert k in u
    assert "vram_by_pid" not in u                                   # an internal figure, not part of the contract


async def test_sampling_stops_when_the_last_listener_goes_and_gives_the_meter_back(rig):
    c = add_client(rig.hub)
    await ask(rig, c, "resources.subscribe")
    await settle(lambda: len(updates(rig)) >= 2)
    rig.hub.clients.discard(c)                                      # the socket closed
    await settle(lambda: rig.svc._task.done())
    n = len(updates(rig))
    await asyncio.sleep(0.1)
    assert len(updates(rig)) == n and rig.meters[0].closed == 1


async def test_unsubscribing_stops_it_too_but_not_while_another_client_listens(rig):
    a, b = add_client(rig.hub), add_client(rig.hub)
    await ask(rig, a, "resources.subscribe")
    await ask(rig, b, "resources.subscribe")
    await ask(rig, a, "resources.unsubscribe")
    n = len(updates(rig))
    await settle(lambda: len(updates(rig)) >= n + 3)                # b still listens
    await ask(rig, b, "resources.unsubscribe")
    await settle(lambda: rig.svc._task.done())
    n = len(updates(rig))
    await asyncio.sleep(0.05)
    assert len(updates(rig)) == n


async def test_a_status_poll_keeps_the_sampler_going_for_a_while_and_then_it_stops(rig):
    c = add_client(rig.hub)
    reply = await ask(rig, c, "resources.status")
    assert reply["data"]["ram_mb"] == 1234
    await settle(lambda: len(updates(rig)) >= 2)
    await settle(lambda: rig.svc._task.done(), timeout=2.0)         # lease_s = 0.08 and nobody polled again
    n = len(updates(rig))
    await asyncio.sleep(0.05)
    assert len(updates(rig)) == n


async def test_a_fresh_sample_is_reused_by_a_status_poll_instead_of_measuring_again(rig):
    c = add_client(rig.hub)
    rig.svc.every_s = 60.0
    await ask(rig, c, "resources.subscribe")
    await ask(rig, c, "resources.status")
    await ask(rig, c, "resources.status")
    assert rig.meters[0].n == 1                                     # one measurement served the subscribe, the loop and both polls


async def test_loaded_lists_what_is_up_with_its_own_vram_only_where_it_has_a_process(rig):
    rig.holders.add("stt_whisper", where="gpu", pid=None)           # lives inside the core: can't be split out
    rig.holders.add("tts_gptsovits", where="gpu", pid=555)
    rig.holders.add("tts_kokoro", where="cpu", pid=None)
    rig.holders.add("tts_pocket", where="cpu", loaded=False, pid=556)
    s = await rig.svc.sample()
    by = {m["id"]: m for m in s["loaded"]}
    assert set(by) == {"stt_whisper", "tts_gptsovits", "tts_kokoro"}               # an unloaded one isn't listed
    assert by["tts_gptsovits"] == {"id": "tts_gptsovits", "name": "Tts_Gptsovits", "where": "gpu", "vram_mb": 1500,
                                   "busy": False}
    assert by["stt_whisper"]["vram_mb"] is None and by["tts_kokoro"]["where"] == "cpu"


async def test_loaded_vram_is_none_when_this_pc_cannot_say_whose_it_is(rig, monkeypatch):
    rig.holders.add("tts_gptsovits", pid=555)
    rig.svc._make_meter = lambda: FakeMeter(vram_by_pid={}, vram_mb=None)           # WDDM and no counters
    s = await rig.svc.sample()
    assert s["loaded"][0]["vram_mb"] is None and s["vram_mb"] is None


async def test_a_service_that_cannot_list_its_models_does_not_break_the_sample(rig):
    class Bad:
        name = "bad"

        def model_holders(self):
            raise RuntimeError("not started")

    rig.core.services["bad"] = Bad()
    rig.holders.add("a")
    assert [m["id"] for m in (await rig.svc.sample())["loaded"]] == ["a"]


# --------------------------------------------------------------------------- unloading
async def test_unload_without_ids_lets_go_of_every_gpu_model_and_leaves_cpu_ones(rig):
    rig.holders.add("stt_whisper", where="gpu")
    rig.holders.add("tts_gptsovits", where="gpu", pid=555)
    rig.holders.add("tts_kokoro", where="cpu")
    rig.holders.add("stt_parakeet_gpu", where="gpu", loaded=False)
    r = await rig.svc.unload()
    assert rig.holders.unloaded == ["stt_whisper", "tts_gptsovits"]
    assert [f["id"] for f in r["freed"]] == ["stt_whisper", "tts_gptsovits"] and r["skipped"] == [] and r["ok"] is True
    assert r["freed"][1]["vram_mb"] == 1500 and r["freed"][0]["vram_mb"] is None
    assert [m["id"] for m in r["sample"]["loaded"]] == ["tts_kokoro"]
    assert r["message"] == "Unloaded Stt_Whisper and Tts_Gptsovits. Each loads again the next time it’s needed."


async def test_unload_named_models_can_include_a_cpu_one(rig):
    rig.holders.add("tts_kokoro", where="cpu")
    rig.holders.add("stt_whisper", where="gpu")
    r = await rig.svc.unload(["tts_kokoro"])
    assert rig.holders.unloaded == ["tts_kokoro"] and [f["id"] for f in r["freed"]] == ["tts_kokoro"]


async def test_a_model_that_is_answering_right_now_is_refused_in_plain_words_and_left_alone(rig):
    rig.holders.add("tts_gptsovits", busy=True)
    rig.holders.add("stt_whisper")
    r = await rig.svc.unload()
    assert rig.holders.unloaded == ["stt_whisper"]
    assert r["skipped"] == [{"id": "tts_gptsovits", "name": "Tts_Gptsovits", "reason": "busy",
                             "message": "It is working. Try again."}]
    assert r["ok"] is True and "Tts_Gptsovits: It is working. Try again." in r["message"]
    assert rig.holders.state["tts_gptsovits"]["loaded"] is True                       # still loaded: nothing was queued
    await asyncio.sleep(0.05)
    assert rig.holders.unloaded == ["stt_whisper"]                                    # and it isn't unloaded later


async def test_unknown_and_unloaded_ids_are_named_and_not_an_error_to_unload_the_rest(rig):
    rig.holders.add("a", loaded=False)
    rig.holders.add("b")
    r = await rig.svc.unload(["nope", "a", "b"])
    reasons = {s["id"]: s["reason"] for s in r["skipped"]}
    assert reasons == {"nope": "unknown", "a": "not_loaded"} and rig.holders.unloaded == ["b"]
    assert r["ok"] is False                                                           # an id nobody knows is the caller's mistake


async def test_a_holder_that_fails_is_reported_and_the_others_still_go(rig):
    rig.holders.add("a")
    rig.holders.add("b")
    rig.holders.fail.add("a")
    r = await rig.svc.unload()
    assert rig.holders.unloaded == ["b"]
    assert [(s["id"], s["reason"]) for s in r["skipped"]] == [("a", "failed")] and r["ok"] is False
    assert "couldn’t be unloaded" in r["message"]


async def test_nothing_loaded_says_so(rig):
    rig.holders.add("a", loaded=False)
    r = await rig.svc.unload()
    assert r["freed"] == [] and r["message"] == "Nothing is loaded on the GPU." and r["ok"] is True


async def test_unload_reports_how_much_of_the_whole_card_came_back_and_pushes_an_update(rig):
    rig.holders.add("a", pid=555)
    meter = FakeMeter(vram_by_pid={555: 1500}, vram_mb=1500)
    rig.svc._make_meter = lambda: meter

    async def unload():
        meter.used[0] = 3500                                        # the card's memory in use drops

    rig.holders.list[0].unload = unload
    r = await rig.svc.unload()
    assert r["gpu_vram_freed_mb"] == 1500                           # a whole-card figure under its own name
    assert updates(rig)[-1]["gpu_vram_used_mb"] == 3500


async def test_an_unload_nobody_is_watching_does_not_keep_the_meter_open(rig):
    rig.holders.add("a")
    await rig.svc.unload()
    assert rig.meters[0].closed == 1 and rig.svc._meter is None


async def test_the_unload_command_goes_through_the_hub_with_and_without_ids(rig):
    rig.holders.add("a")
    rig.holders.add("b", where="cpu")
    c = add_client(rig.hub)
    r = await ask(rig, c, "resources.unload", {"ids": ["b"]})
    assert [f["id"] for f in r["data"]["freed"]] == ["b"]
    r = await ask(rig, c, "resources.unload", {})
    assert [f["id"] for f in r["data"]["freed"]] == ["a"]
    assert rig.holders.unloaded == ["b", "a"]


async def test_two_unloads_at_once_do_not_overlap(rig):
    rig.holders.add("a")
    order = []

    async def slow():
        order.append("start")
        await asyncio.sleep(0.05)
        order.append("end")
        rig.holders.state["a"]["loaded"] = False

    rig.holders.list[0].unload = slow
    await asyncio.gather(rig.svc.unload(), rig.svc.unload())
    assert order == ["start", "end"]                                # the second found it already gone


async def test_stopping_the_service_removes_its_commands_and_gives_the_meter_back(rig):
    c = add_client(rig.hub)
    await ask(rig, c, "resources.subscribe")
    await rig.svc.stop()
    assert not [k for k in rig.hub.handlers if k.startswith("resources.")]
    assert rig.meters[0].closed >= 1


# --------------------------------------------------------------------------- the voice service's models, with the real owners
class FakeVoiceCore:
    def __init__(self, hub, st):
        self.hub, self.settings, self.http = hub, st, None
        self.services, self.service_errors = {}, {}


class Srv:
    """A server process as GsvServer / NemoServer / LlamaServer look from outside."""

    def __init__(self, pid):
        self.proc, self.alive, self.stopped = types.SimpleNamespace(pid=pid), True, 0

    def stop(self):
        self.alive = False
        self.stopped += 1


class PocketWorker:
    def __init__(self, pid):
        self.pid, self.alive, self.open_n, self.killed, self.waited = pid, True, None, 0, 0
        self.proc = types.SimpleNamespace(poll=lambda: None)

    def kill(self):
        self.alive = False
        self.killed += 1

    def wait_exit(self, timeout=5.0):
        self.waited += 1
        return True


@pytest.fixture
async def voice(tmp_path):
    from connor.voice import service as vs
    from connor.voice.stt_parakeet import ParakeetEngine
    from connor.voice.stt_parakeet_gpu import ParakeetGpuEngine
    from connor.voice.stt_whisper import WhisperEngine
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    events = []
    hub.on_event(lambda t, d: events.append(t))
    svc = vs.create(FakeVoiceCore(hub, SettingsStore(tmp_path / "settings.json")))
    svc.gsv._on_change = None                                       # its change callback would look for the real card
    svc._update_ready = lambda: asyncio.sleep(0)

    w = WhisperEngine("large-v3-turbo", "cuda")
    w.model, w.device = object(), "cuda/int8_float16"
    svc.whisper = w
    p = ParakeetEngine(2)
    p.recognizer = object()
    svc.parakeet = p
    g = ParakeetGpuEngine(make_server=lambda *a: None)
    g._srv = Srv(4001)
    svc.pgpu.engine = g
    svc.kokoro._k = object()
    svc.pocket._w = PocketWorker(4002)
    svc.gsv._srv = Srv(4003)
    svc.gsv._voice = "v"
    core = FakeCore(hub)
    core.services["voice"] = svc
    res = ResourcesService(core, meter=lambda: FakeMeter(vram_by_pid={4001: 900, 4003: 1900}, vram_mb=2800), every_s=0.01)
    await res.start()
    yield types.SimpleNamespace(svc=svc, res=res, whisper=w, parakeet=p, pgpu=g, events=events)
    await res.stop()
    await svc.gsv.close()


async def test_the_voice_service_lists_every_model_it_holds_with_where_it_lives(voice):
    s = await voice.res.sample()
    got = {m["id"]: (m["where"], m["vram_mb"]) for m in s["loaded"]}
    assert got == {"stt_whisper": ("gpu", None), "stt_parakeet": ("cpu", None), "stt_parakeet_gpu": ("gpu", 900),
                   "tts_kokoro": ("cpu", None), "tts_pocket": ("cpu", None), "tts_gptsovits": ("gpu", 1900)}


async def test_whisper_on_the_cpu_is_listed_as_cpu_and_so_not_unloaded_by_unload_all(voice):
    voice.whisper.device = "cpu/int8"
    r = await voice.res.unload()
    assert voice.svc.whisper is voice.whisper and voice.whisper.ready                 # the CPU model stays
    assert {f["id"] for f in r["freed"]} == {"stt_parakeet_gpu", "tts_gptsovits"}


async def test_unload_all_uses_each_owners_own_unload_and_nothing_else(voice):
    svc = voice.svc
    r = await voice.res.unload()
    assert {f["id"] for f in r["freed"]} == {"stt_whisper", "stt_parakeet_gpu", "tts_gptsovits"}
    assert svc.whisper is None and voice.whisper.model is None                         # WhisperEngine.unload, svc.whisper cleared
    assert voice.pgpu._srv is None and svc.pgpu.engine is voice.pgpu and svc.pgpu.asleep is True    # the idle sleep
    assert svc.gsv._srv is None                                                         # stop_server
    assert svc.parakeet.ready and svc.kokoro.loaded and svc.pocket.loaded               # CPU models untouched
    assert "parakeet_gpu.status" in voice.events                                        # the Voice tab hears about it


async def test_the_cpu_models_unload_when_named(voice):
    svc = voice.svc
    worker = svc.pocket._w
    r = await voice.res.unload(["stt_parakeet", "tts_kokoro", "tts_pocket"])
    assert {f["id"] for f in r["freed"]} == {"stt_parakeet", "tts_kokoro", "tts_pocket"}
    assert svc.parakeet is None and svc.kokoro.loaded is False
    assert svc.pocket.loaded is False and worker.killed == 1 and worker.waited == 1     # stop_worker: waits for the process
    assert {"kokoro.status", "pocket.status"} <= set(voice.events)


async def test_a_voice_that_is_speaking_is_refused_not_stopped(voice):
    svc = voice.svc
    svc.gsv._busy = 1                                                                   # a sentence under way
    svc.pocket._w.open_n = 3
    svc.kokoro._making = 1
    r = await voice.res.unload(["tts_gptsovits", "tts_pocket", "tts_kokoro"])
    assert [s["reason"] for s in r["skipped"]] == ["busy"] * 3 and r["freed"] == []
    assert svc.gsv._srv.stopped == 0 and svc.pocket._w.killed == 0 and svc.kokoro.loaded
    assert "speaking" in r["skipped"][0]["message"] and "Try again" in r["skipped"][0]["message"]
    svc.gsv._busy = 0
    r = await voice.res.unload(["tts_gptsovits"])                                       # asked again when it has finished
    assert [f["id"] for f in r["freed"]] == ["tts_gptsovits"]


async def test_speech_recognition_that_is_decoding_is_refused(voice):
    voice.whisper._lock.acquire()
    voice.parakeet._lock.acquire()
    voice.pgpu._lock.acquire()
    try:
        r = await voice.res.unload(["stt_whisper", "stt_parakeet", "stt_parakeet_gpu"])
    finally:
        voice.whisper._lock.release()
        voice.parakeet._lock.release()
        voice.pgpu._lock.release()
    assert [s["reason"] for s in r["skipped"]] == ["busy"] * 3
    assert voice.whisper.ready and voice.parakeet.ready and voice.pgpu.ready
    assert "hearing you" in r["skipped"][0]["message"]


async def test_a_voice_between_two_sentences_of_a_reply_is_refused_not_stopped(voice):
    svc = voice.svc
    assert svc.gsv._busy == 0 and svc.pocket._w.open_n is None and svc.kokoro._making == 0    # no sentence is being made...
    svc.speech._busy = True                                                             # ...but the reply is still being spoken
    assert svc.speech.speaking
    r = await voice.res.unload(["tts_gptsovits", "tts_pocket", "tts_kokoro"])
    assert [s["reason"] for s in r["skipped"]] == ["busy"] * 3 and r["freed"] == []
    assert svc.gsv._srv.stopped == 0 and svc.pocket._w.killed == 0 and svc.kokoro.loaded and svc.gsv.loaded and svc.pocket.loaded
    svc.speech._busy = False
    r = await voice.res.unload(["tts_gptsovits", "tts_pocket", "tts_kokoro"])               # the reply is over
    assert {f["id"] for f in r["freed"]} == {"tts_gptsovits", "tts_pocket", "tts_kokoro"}


async def test_a_voice_whose_reply_is_still_playing_or_queued_is_refused_too(voice):
    svc = voice.svc
    svc.speech._queue.put_nowait(object())                                              # a sentence waiting its turn
    r = await voice.res.unload(["tts_gptsovits"])
    assert r["skipped"][0]["reason"] == "busy" and svc.gsv._srv.stopped == 0
    svc.speech._queue.get_nowait()
    svc.speech.player._queued = 1                                                       # audio still coming out of the speakers
    assert svc.speech.player.busy
    r = await voice.res.unload(["tts_pocket"])
    assert r["skipped"][0]["reason"] == "busy" and svc.pocket._w.killed == 0


async def test_speech_recognition_is_refused_while_the_talk_key_is_held_for_that_engine(voice):
    from connor.voice.service import _PttSession
    svc = voice.svc
    for engine, held in (("whisper", "stt_whisper"), ("parakeet", "stt_parakeet"), ("parakeet_gpu", "stt_parakeet_gpu")):
        svc._ptt = _PttSession(engine)                                                  # held: the audio is for this engine
        r = await voice.res.unload([held])
        assert [(s["id"], s["reason"]) for s in r["skipped"]] == [(held, "busy")] and r["freed"] == []
    assert voice.whisper.ready and voice.parakeet.ready and voice.pgpu.ready
    svc._ptt = _PttSession("whisper")
    r = await voice.res.unload(["stt_parakeet"])                                        # another engine isn't the one in use
    assert [f["id"] for f in r["freed"]] == ["stt_parakeet"] and r["skipped"] == []
    svc._ptt = None                                                                     # the key is let go
    r = await voice.res.unload(["stt_whisper", "stt_parakeet_gpu"])
    assert {f["id"] for f in r["freed"]} == {"stt_whisper", "stt_parakeet_gpu"}


async def test_kokoro_says_it_is_busy_for_as_long_as_a_sentence_is_being_made(monkeypatch):
    import threading

    from connor.voice.tts_base import TTSOptions
    from connor.voice.tts_kokoro import KokoroTTS
    k = KokoroTTS()
    monkeypatch.setattr(k, "available", lambda: True)
    gate = threading.Event()
    monkeypatch.setattr(k, "_create", lambda text, voice, speed: (gate.wait(5), None)[1])

    async def speak():
        async for _ in k.synthesize_stream("Hello there.", "af_heart", TTSOptions()):
            pass

    assert k.busy is False
    task = asyncio.create_task(speak())
    await settle(lambda: k.busy)
    gate.set()
    await task
    assert k.busy is False
    await k.close()


async def test_whisper_loads_again_with_its_next_use(voice, monkeypatch):
    svc = voice.svc
    await voice.res.unload(["stt_whisper"])
    loads = []
    monkeypatch.setattr(svc, "_spawn", lambda coro: (loads.append("load"), coro.close())[0])
    svc._start_whisper_load()                                                           # what every user of it calls
    assert loads == ["load"] and svc.whisper is not None and svc.whisper.ready is False


# --------------------------------------------------------------------------- the translators
async def test_a_running_local_translator_is_listed_and_unloads_as_the_idle_sweep_does(tmp_path):
    from connor.translate.base import Checked
    from connor.translate.gemma import GemmaTranslator
    from connor.translate.service import TranslateService
    hub = Hub()
    hub.bind_loop(asyncio.get_running_loop())
    core = FakeCore(hub)
    tsv = TranslateService(core)
    inner = GemmaTranslator(slot=tsv._slot, make_server=lambda *a, **k: None)
    srv = Srv(4100)
    inner._srv = srv
    tsv._backends["gemma"] = Checked(inner)
    core.services["translate"] = tsv
    res = ResourcesService(core, meter=lambda: FakeMeter(vram_by_pid={4100: 2500}, vram_mb=2500), every_s=0.01)

    s = await res.sample()
    assert [(m["id"], m["where"], m["vram_mb"]) for m in s["loaded"]] == [("translate_gemma", "gpu", 2500)]

    inner._busy = 1                                                                     # a line under way
    r = await res.unload()
    assert r["skipped"][0]["reason"] == "busy" and srv.stopped == 0
    inner._busy = 0
    r = await res.unload()
    assert [f["id"] for f in r["freed"]] == ["translate_gemma"] and srv.stopped == 1 and inner._srv is None
    assert tsv.model_holders() == []                                                    # not running: nothing to list
    res._close_meter()
