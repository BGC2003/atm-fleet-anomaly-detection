"""Generate one year of synthetic telemetry for the Banky McBankface ATM fleet.

Everything is seeded, so the output is identical on every run. The generator writes the bronze
layer (data/bronze/) as the source systems would deliver it, faults and all:

  sites.csv, machines.csv, event_codes.csv     reference data from the asset register
  transactions_hourly.csv.gz                   hourly counters per machine (switch host, UTC)
  cash_levels_hourly.csv.gz                    notes left per cassette at the end of each hour
  device_events.jsonl.gz                       event messages sent by the machines
  replenishments.csv                           visits logged by the cash-in-transit (CIT) system

and the answer key (data/answer_key/known_anomalies.csv): the six incidents planted in the data.

What makes bronze "raw" (silver fixes all of it):
  * retransmitted event messages (same msg_id twice)
  * events that arrive out of order, including a backlog sent after a network outage
  * the Kestrel D2 firmware stamps events in UK local time instead of UTC, so its events are an
    hour late during British Summer Time
  * gaps in the hourly counters when a machine's telemetry link drops
  * a handful of event codes that aren't in the code list

Usage:  python -m atmfleet.generate
"""
from __future__ import annotations

import gzip
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from . import config as C

rng = np.random.default_rng(C.SEED)

H = C.HOURS
TS = pd.date_range(C.START, periods=H, freq="h")
DAYS = H // 24


def hour_index(ts: datetime) -> float:
    """Fractional hours since START."""
    return (ts - C.START).total_seconds() / 3600


def at(ts: str) -> float:
    return hour_index(datetime.fromisoformat(ts))


# =============================================================================================
# Sites and machines
# =============================================================================================

TOWNS = {  # town: (lat, lon, region)
    "Dundee": (56.462, -2.970, "Scotland"), "Edinburgh": (55.953, -3.188, "Scotland"),
    "Glasgow": (55.864, -4.252, "Scotland"), "Aberdeen": (57.149, -2.094, "Scotland"),
    "Perth": (56.395, -3.431, "Scotland"), "Inverness": (57.477, -4.224, "Scotland"),
    "Stirling": (56.117, -3.937, "Scotland"), "Newcastle": (54.978, -1.618, "North East"),
    "Sunderland": (54.906, -1.381, "North East"), "Durham": (54.776, -1.575, "North East"),
    "Leeds": (53.800, -1.549, "Yorkshire"), "York": (53.960, -1.087, "Yorkshire"),
    "Manchester": (53.480, -2.242, "North West"), "Carlisle": (54.892, -2.934, "North West"),
}
BIG_CITIES = ["Edinburgh", "Glasgow", "Aberdeen", "Newcastle", "Leeds", "Manchester"]
NIGHTLIFE_TOWNS = ["Dundee", "Edinburgh", "Glasgow", "Aberdeen", "Newcastle", "Leeds", "Manchester", "York"]
SMALL_SUPERMARKETS = {"Inverness", "Carlisle", "Durham", "Stirling"}   # 2 machines instead of 3

MACHINES_PER_SITE = {"bank_branch": 3, "supermarket": 3, "convenience": 1, "transport_hub": 4, "nightlife": 2}
OPEN_HOURS = {  # local opening hours (open, close); the ATM can only be used while the site is open
    "bank_branch": (0, 24), "supermarket": (7, 22), "convenience": (6, 23),
    "transport_hub": (0, 24), "nightlife": (18, 3),
}
BASE_DAILY = {"bank_branch": 105, "supermarket": 120, "convenience": 70, "transport_hub": 150, "nightlife": 85}

# Share of a day's withdrawals in each local hour (before masking to opening hours).
HOD = {
    "bank_branch": [1, .5, .3, .3, .3, .5, 1, 2, 4, 6, 7, 8, 9, 8.5, 7, 7, 7, 6.5, 5.5, 4, 3, 2.5, 2, 1.5],
    "supermarket": [0, 0, 0, 0, 0, 0, 0, 2, 4, 6, 8, 9, 10, 9, 8, 8, 9, 10, 10, 8, 6, 4, 2, 0],
    "convenience": [0, 0, 0, 0, 0, 0, 1.5, 3, 4, 4, 4, 5, 6, 5, 4.5, 5, 6, 8, 9, 9, 8, 6, 4, 0],
    "transport_hub": [1.5, .8, .4, .3, .4, 1.5, 4, 8, 9, 6, 5, 5, 5.5, 5.5, 5, 5.5, 7, 9, 8, 6, 4.5, 3.5, 3, 2],
    "nightlife": [9, 7, 4, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 3, 5, 7, 9, 11, 12],
}
DOW = {  # Mon..Sun, by "trading day" (local time minus 4 hours, so a Friday night stays Friday)
    "bank_branch": [1.05, 1.0, 1.0, 1.05, 1.2, 0.9, 0.6],
    "supermarket": [0.9, 0.9, 0.95, 1.0, 1.15, 1.25, 0.95],
    "convenience": [0.95, 0.95, 1.0, 1.0, 1.1, 1.1, 0.95],
    "transport_hub": [1.05, 1.05, 1.05, 1.05, 1.1, 0.85, 0.75],
    "nightlife": [0.45, 0.45, 0.6, 0.85, 1.6, 1.9, 0.6],
}


def build_sites() -> pd.DataFrame:
    rows = []
    plan = [(t, "bank_branch") for t in TOWNS] + [(t, "supermarket") for t in TOWNS] + [("Dundee", "supermarket")] \
        + [(t, "convenience") for t in TOWNS] + [(t, "transport_hub") for t in BIG_CITIES] \
        + [(t, "nightlife") for t in NIGHTLIFE_TOWNS]
    seen: dict[tuple[str, str], int] = {}
    for town, stype in plan:
        n = seen[(town, stype)] = seen.get((town, stype), 0) + 1
        lat, lon, region = TOWNS[town]
        name = f"{town} {C.SITE_TYPE_LABEL[stype]}" + ("" if n == 1 else f" {n}")
        o, c = OPEN_HOURS[stype]
        rows.append({"town": town, "site_name": name, "site_type": stype, "region": region,
                     "latitude": round(lat + rng.normal(0, 0.012), 5),
                     "longitude": round(lon + rng.normal(0, 0.02), 5),
                     "open_hour_local": o, "close_hour_local": c})
    sites = pd.DataFrame(rows).sort_values(["region", "town", "site_type", "site_name"], kind="stable")
    sites.insert(0, "site_id", [f"S{i:03d}" for i in range(1, len(sites) + 1)])
    return sites.reset_index(drop=True)


def build_machines(sites: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for s in sites.itertuples():
        n = MACHINES_PER_SITE[s.site_type]
        if s.site_type == "supermarket" and s.town in SMALL_SUPERMARKETS:
            n = 2
        for k in range(1, n + 1):
            rows.append({"site_id": s.site_id, "position": k, "site_type": s.site_type})
    m = pd.DataFrame(rows)
    m.insert(0, "machine_id", [f"ATM-{i:04d}" for i in range(1, len(m) + 1)])
    models = [name for name, spec in C.MODELS.items() for _ in range(spec["count"])]
    assert len(models) == len(m) == 137, len(m)
    m["model"] = rng.permutation(models)
    launched = m["model"].map({k: v["launched"] for k, v in C.MODELS.items()})
    m["install_date"] = [date(int(y) + int(rng.integers(0, 3)), int(rng.integers(1, 13)), int(rng.integers(1, 28)))
                         for y in launched]
    m["base_daily"] = (m["site_type"].map(BASE_DAILY) * rng.lognormal(0, 0.22, len(m))).round(1)
    return m


# =============================================================================================
# Calendar effects
# =============================================================================================

BST = (TS >= C.BST_START) & (TS < C.BST_END)
LOCAL = TS + pd.to_timedelta(BST.astype(int), unit="h")
LOCAL_HOUR = LOCAL.hour.to_numpy()
TRADING = (LOCAL - pd.Timedelta(hours=4)).normalize()
TRADING_DOW = TRADING.day_of_week.to_numpy()
DAY_IDX = np.clip(((TRADING - pd.Timestamp(C.START)).days).to_numpy(), 0, DAYS - 1)


def seasonal_factor() -> np.ndarray:
    """Year shape by trading day: a run-up to Christmas, a January dip, a summer bump, and cash
    use drifting down about 6% a year."""
    anchors = {date(2025, 12, 1): 1.10, date(2025, 12, 23): 1.40, date(2025, 12, 28): 0.95, date(2026, 1, 15): 0.85,
               date(2026, 2, 15): 0.90, date(2026, 3, 15): 0.95, date(2026, 4, 15): 1.00, date(2026, 5, 15): 1.00,
               date(2026, 6, 15): 1.05, date(2026, 7, 15): 1.10, date(2026, 8, 15): 1.10, date(2026, 9, 15): 0.97,
               date(2026, 10, 15): 1.00, date(2026, 11, 30): 1.05}
    x = np.array([(d - C.START.date()).days for d in anchors])
    by_day = np.interp(np.arange(DAYS), x, list(anchors.values()))
    by_day *= 1 - 0.06 * np.arange(DAYS) / DAYS
    return by_day[DAY_IDX]


HOLIDAY_EFFECT = {  # trading day: factor per site type (bank, supermarket, convenience, transport, nightlife)
    date(2025, 12, 24): (1.0, 1.2, 1.2, 0.9, 1.3),
    date(2025, 12, 25): (0.35, 0.0, 0.45, 0.3, 0.4),
    date(2025, 12, 26): (0.6, 0.8, 0.9, 0.6, 1.1),
    date(2025, 12, 31): (1.05, 1.05, 1.1, 1.0, 2.2),
    date(2026, 1, 1): (0.5, 0.6, 0.8, 0.5, 0.9),
    date(2026, 1, 2): (0.85, 0.95, 0.95, 0.85, 1.0),
}
for d in C.BANK_HOLIDAYS:
    HOLIDAY_EFFECT.setdefault(d, (0.7, 1.0, 1.05, 0.75, 1.0))
    HOLIDAY_EFFECT.setdefault(d - timedelta(days=1), (1.0, 1.05, 1.05, 1.0, 1.2))


def holiday_factor(stype: str) -> np.ndarray:
    k = C.SITE_TYPES.index(stype)
    f = np.ones(H)
    tdates = TRADING.date
    for d, eff in HOLIDAY_EFFECT.items():
        f[tdates == d] = eff[k]
    return f


def payday_factor() -> np.ndarray:
    """Busier on the last working day of each month and the day after."""
    f = np.ones(H)
    days = pd.date_range(C.START, periods=DAYS, freq="D")
    for (_, _), grp in pd.Series(days).groupby([days.year, days.month]):
        working = grp[grp.dt.day_of_week < 5]
        last = working.iloc[-1]
        f[TRADING == last] = 1.25
        f[TRADING == last + pd.Timedelta(days=1)] = 1.12
    return f


def open_mask(stype: str) -> np.ndarray:
    o, c = OPEN_HOURS[stype]
    h = LOCAL_HOUR
    return (h >= o) & (h < c) if o < c else (h >= o) | (h < c)


# =============================================================================================
# Events and outages
# =============================================================================================

EVENT_CODES = [  # code, description, severity, component, takes the machine out of service
    ("S-OOS", "Machine out of service", "status", "system", True),
    ("S-INS", "Machine back in service", "status", "system", False),
    ("I-SUP-01", "Supervisor mode entered (replenishment)", "info", "system", True),
    ("I-SUP-02", "Supervisor mode exited", "info", "system", False),
    ("I-ENG-01", "Engineer on site", "info", "maintenance", False),
    ("I-FW-01", "Firmware updated", "info", "system", False),
    ("W-CSH-01", "Cash low: £20 cassettes below 15%", "warning", "cash", False),
    ("E-CSH-00", "Cash out: £20 cassettes empty", "critical", "cash", True),
    ("W-DSP-03", "Note jam, cleared automatically", "warning", "dispenser", False),
    ("E-DSP-04", "Note jam, needs clearing on site", "critical", "dispenser", True),
    ("E-DSP-10", "Dispenser hardware fault", "critical", "dispenser", True),
    ("E-CRD-05", "Card reader hardware fault", "critical", "card_reader", True),
    ("E-EPP-01", "PIN pad fault", "critical", "pin_pad", True),
    ("E-SAF-02", "Safe door sensor fault", "critical", "safe", True),
    ("W-RCP-01", "Receipt printer out of paper", "warning", "receipt_printer", False),
    ("I-RCP-02", "Receipt paper replenished", "info", "receipt_printer", False),
    ("W-NET-01", "Network timeout: host unreachable", "warning", "network", True),
    ("I-NET-02", "Network connection restored", "info", "network", False),
]
UNKNOWN_CODES = ["X-DBG-77", "W-TMP-09"]   # sent by some firmware, missing from the code list


@dataclass
class Machine:
    machine_id: str
    model: str
    site_id: str
    site_type: str
    events: list = field(default_factory=list)       # (hour float, code, detail dict)
    outages: list = field(default_factory=list)      # (start, end, reason)
    late_until: list = field(default_factory=list)   # (start, end): events in here are held back

    def event(self, t: float, code: str, **detail) -> None:
        self.events.append((t, code, detail))

    def outage(self, t0: float, t1: float, reason: str, *, network: bool = False) -> None:
        self.outages.append((t0, t1, reason))
        self.event(t0 + 1 / 3600, "S-OOS", reason=reason)
        self.event(t1, "S-INS")
        if network:
            self.late_until.append((t0, t1))


def random_times(n: int) -> np.ndarray:
    return np.sort(rng.uniform(0, H - 12, n))


def background_noise(mc: Machine) -> None:
    """Everyday faults that are NOT incidents: the detectors should stay quiet about these."""
    spec = C.MODELS[mc.model]
    # hard faults: out of service until an engineer fixes it (median ~3 hours)
    for t in random_times(rng.poisson(spec["hard_faults_per_year"])):
        code = rng.choice(["E-DSP-10", "E-CRD-05", "E-EPP-01", "E-SAF-02"], p=[0.45, 0.3, 0.15, 0.1])
        dur = float(np.clip(rng.lognormal(np.log(3), 0.5), 0.75, 12))
        mc.event(t, code)
        mc.event(t + dur - 0.2, "I-ENG-01")
        mc.outage(t, t + dur, code)
    # short network blips (10-50 minutes)
    for t in random_times(rng.poisson(10)):
        dur = rng.uniform(10, 50) / 60
        mc.event(t, "W-NET-01")
        mc.outage(t, t + dur, "W-NET-01", network=True)
        mc.event(t + dur, "I-NET-02")
    # note jams: most clear themselves, about 1 in 5 needs someone on site
    for t in random_times(rng.poisson(9)):
        if rng.random() < 0.2:
            mc.event(t, "E-DSP-04", cassette=int(rng.integers(1, 4)))
            mc.outage(t, t + rng.uniform(0.5, 1.5), "E-DSP-04")
        else:
            mc.event(t, "W-DSP-03", cassette=int(rng.integers(1, 4)))
    # receipt paper runs out every few weeks (machine stays in service)
    for t in random_times(rng.poisson(16)):
        mc.event(t, "W-RCP-01")
    # stray firmware debug messages with codes nobody documented
    for t in random_times(rng.poisson(0.25)):
        mc.event(t, str(rng.choice(UNKNOWN_CODES)))


# =============================================================================================
# The six planted incidents (the answer key)
# =============================================================================================

@dataclass
class Incident:
    incident_id: str
    incident_type: str
    scope_type: str          # machine | site | model
    scope_id: str
    start: float
    end: float
    description: str
    root_cause: str


def pick(machines: pd.DataFrame, sites: pd.DataFrame, site_name: str, position: int = 1) -> str:
    sid = sites.loc[sites.site_name == site_name, "site_id"].item()
    return machines.loc[(machines.site_id == sid) & (machines.position == position), "machine_id"].item()


def plant_incidents(machines: pd.DataFrame, sites: pd.DataFrame) -> dict:
    """Choose the machines and windows for the six incidents. Returns everything the simulation
    needs to apply them."""
    p = {}
    p["cashout_machine"] = pick(machines, sites, "Glasgow Convenience Store")
    p["cashout_surge"] = (at("2026-05-22 14:00"), at("2026-05-25 23:00"), 4.0)
    p["cashout_emergency_visit"] = at("2026-05-26 10:00")
    p["drift_model"] = "Kestrel D4"
    p["drift_window"] = (at("2026-08-11 01:00"), at("2026-09-22 00:00"), at("2026-10-06 02:00"))
    p["skim_machine"] = pick(machines, sites, "Edinburgh Late Bar")
    p["skim_window"] = (at("2026-07-17 18:00"), at("2026-07-19 15:00"))
    p["outage_site"] = sites.loc[sites.site_name == "Leeds Rail Station", "site_id"].item()
    p["outage_window"] = (at("2026-03-10 06:12"), at("2026-03-10 11:24"))
    p["silent_machine"] = pick(machines, sites, "Newcastle Supermarket", 2)
    p["silent_window"] = (at("2026-09-14 09:00"), at("2026-09-16 11:30"))
    p["jam_machine"] = pick(machines, sites, "Dundee Branch")
    p["jam_visit"] = at("2026-10-20 08:40")
    p["jam_fix_visit"] = at("2026-10-23 09:15")
    return p


# =============================================================================================
# Cash-in-transit schedule
# =============================================================================================

HOLIDAY_DATES = set(C.BANK_HOLIDAYS)


def cit_schedule(cycle: int, anchor: date) -> list[float]:
    """Planned visits every `cycle` days from `anchor`. A visit due on a Sunday or bank holiday is
    brought forward to the working day before. Crews arrive between 07:00 and 11:00 UTC."""
    out = []
    d = anchor
    while d > C.START.date():
        d -= timedelta(days=cycle)
    while d < C.END.date():
        v = d
        while v.weekday() == 6 or v in HOLIDAY_DATES:
            v -= timedelta(days=1)
        if C.START.date() <= v < C.END.date():
            out.append(hour_index(datetime.combine(v, datetime.min.time())) + rng.uniform(7, 11))
        d += timedelta(days=cycle)
    return sorted(set(out))


def cycle_days(base_daily: float) -> int:
    notes_per_day = base_daily * 3.15
    return int(np.clip(np.floor(0.6 * 2 * C.CASSETTE_20_NOTES / notes_per_day), 2, 7))


# =============================================================================================
# Simulation
# =============================================================================================

def offline_fraction(outages: list) -> np.ndarray:
    f = np.zeros(H)
    for t0, t1, _ in outages:
        t1 = min(t1, H)
        h = int(t0)
        while h < t1:
            f[h] += min(t1, h + 1) - max(t0, h)
            h += 1
    return np.clip(f, 0, 1)


def simulate():
    sites = build_sites()
    machines = build_machines(sites)
    inc = plant_incidents(machines, sites)
    # the cash-out machine is the busiest convenience store in the fleet (it sits by a stadium)
    machines.loc[machines.machine_id == inc["cashout_machine"], "base_daily"] = 150.0
    season, payday = seasonal_factor(), payday_factor()
    site_noise = {s: rng.lognormal(0, 0.05, DAYS) for s in sites.site_id}
    hol = {t: holiday_factor(t) for t in C.SITE_TYPES}
    hod = {}
    for t in C.SITE_TYPES:
        w = np.array(HOD[t], float)
        hod[t] = w / w.sum()
    open_ = {t: open_mask(t) for t in C.SITE_TYPES}

    outage_site_machines = set(machines.loc[machines.site_id == inc["outage_site"], "machine_id"])
    crews = {"Scotland": ["CIT-S1", "CIT-S2", "CIT-S3"], "North East": ["CIT-N1", "CIT-N2"],
             "Yorkshire": ["CIT-Y1"], "North West": ["CIT-W1"]}
    site_region = dict(zip(sites.site_id, sites.region))

    tx_frames, cash_frames, visits_rows, all_events = [], [], [], []
    cycles = []
    for m in machines.itertuples():
        mc = Machine(m.machine_id, m.model, m.site_id, m.site_type)
        stype = m.site_type
        is_recycler = m.model == "Kestrel R5"

        # ---- demand --------------------------------------------------------------------
        day_noise = rng.lognormal(0, 0.07, DAYS)
        lam = (m.base_daily * hod[stype][LOCAL_HOUR] * np.array(DOW[stype])[TRADING_DOW] * season * payday
               * hol[stype] * day_noise[DAY_IDX] * site_noise[m.site_id][DAY_IDX] * open_[stype])
        if m.machine_id == inc["cashout_machine"]:
            s0, s1, mult = inc["cashout_surge"]
            hrs = np.arange(H)
            lam = np.where((hrs >= s0) & (hrs < s1), lam * mult, lam)

        # ---- outages, faults, incidents --------------------------------------------------
        background_noise(mc)
        if m.machine_id in outage_site_machines:          # incident: site network outage
            a, b = inc["outage_window"]
            a += rng.uniform(0, 3) / 60
            b += rng.uniform(-2, 4) / 60
            mc.event(a, "W-NET-01")
            mc.outage(a, b, "W-NET-01", network=True)
            mc.event(b, "I-NET-02")
        if m.machine_id == inc["skim_machine"]:           # incident: ends with an engineer inspection
            a, b = inc["skim_window"]
            mc.event(b - 1.5, "I-ENG-01")
            mc.outage(b - 1.5, b, "I-ENG-01")
        if m.machine_id == inc["silent_machine"]:         # incident: ends when an engineer reboots it
            a, b = inc["silent_window"]
            mc.events = [e for e in mc.events if not (a - 2 <= e[0] <= b + 1)]
            mc.outages = [o for o in mc.outages if not (o[1] >= a - 2 and o[0] <= b + 1)]
            mc.event(b - 0.6, "I-ENG-01")
            mc.outage(b - 0.5, b, "I-ENG-01")
        if m.model == inc["drift_model"]:                 # incident: firmware 4.2.0 and the rollback
            a, _, c = inc["drift_window"]
            mc.event(a + rng.uniform(0, 3), "I-FW-01", version="4.2.0")
            mc.event(c + rng.uniform(0, 3), "I-FW-01", version="4.1.3")

        # CIT visits: supervisor mode for 15-30 minutes
        cyc = cycle_days(m.base_daily)
        if m.machine_id == inc["cashout_machine"]:
            cyc, anchor = 7, date(2026, 5, 22)
        elif m.machine_id == inc["jam_machine"]:
            cyc, anchor = 7, date(2026, 10, 20)
        else:
            anchor = C.START.date() + timedelta(days=int(rng.integers(0, cyc)))
        cycles.append(cyc)
        visits = [(t, False) for t in cit_schedule(cyc, anchor)]
        if m.machine_id == inc["cashout_machine"]:
            visits.append((inc["cashout_emergency_visit"], True))
        if m.machine_id == inc["jam_machine"]:
            visits = [(inc["jam_visit"] if abs(t - inc["jam_visit"]) < 12 else t, e) for t, e in visits]
            visits.append((inc["jam_fix_visit"], True))
        visits.sort()

        if m.machine_id == inc["jam_machine"]:            # incident: jams on cassette 2 after one visit
            t = inc["jam_visit"] + 1
            while t < inc["jam_fix_visit"] - 0.5:
                t += rng.exponential(24 / 6)
                if t >= inc["jam_fix_visit"] - 0.5:
                    break
                if rng.random() < 0.35:
                    mc.event(t, "E-DSP-04", cassette=2)
                    mc.outage(t, t + rng.uniform(0.4, 1.0), "E-DSP-04")
                else:
                    mc.event(t, "W-DSP-03", cassette=2)

        for t, _ in visits:
            dur = rng.uniform(15, 30) / 60
            mc.event(t, "I-SUP-01")
            mc.outages.append((t, t + dur, "I-SUP-01"))
            mc.event(t + dur, "I-SUP-02")

        # ---- counters ----------------------------------------------------------------------
        mc.outages.sort()
        lam_eff = lam * (1 - offline_fraction(mc.outages))
        if m.machine_id == inc["silent_machine"]:
            a, b = inc["silent_window"]
            hrs = np.arange(H)
            lam_eff[(hrs >= int(a)) & (hrs < int(b))] = 0.0
        w = rng.poisson(lam_eff)
        enq = rng.poisson(0.22 * lam_eff)
        decline_rate = np.full(H, 0.03)
        if m.machine_id == inc["skim_machine"]:
            a, b = inc["skim_window"]
            decline_rate[int(a):int(b) - 1] = 0.28
        dec = rng.poisson(lam_eff * decline_rate)
        dep = rng.poisson(0.08 * lam_eff) if is_recycler else np.zeros(H, int)
        dep_n20 = rng.poisson(7 * dep)
        n20 = np.where(w > 0, np.maximum(w, np.rint(rng.normal(3.0 * w, 2.0 * np.sqrt(np.maximum(w, 1))))), 0).astype(int)
        n10 = rng.binomial(w, 0.3)

        # ---- cash: follow the cassettes from visit to visit; an empty £20 pair = cash out ---
        load20 = int(2 * C.CASSETTE_20_NOTES * (0.8 if is_recycler else 1.0))
        c20 = np.zeros(H, int)
        c10 = np.zeros(H, int)
        visit_hours = [int(np.ceil(t)) for t, _ in visits]
        bounds = [0] + visit_hours + [H]
        cash20, cash10 = load20, C.CASSETTE_10_NOTES                     # full at the start of the data
        vi = 0
        low_warned = False
        for seg in range(len(bounds) - 1):
            h0, h1 = bounds[seg], bounds[seg + 1]
            if seg > 0:
                t_visit, emergency = visits[vi]
                before20, before10 = cash20, cash10
                cash20, cash10 = load20, C.CASSETTE_10_NOTES
                low_warned = False
                visits_rows.append({
                    "machine_id": m.machine_id, "crew_id": rng.choice(crews[site_region[m.site_id]]),
                    "arrived_utc": C.START + timedelta(hours=t_visit), "emergency": emergency,
                    "notes_found_c1": (before20 + 1) // 2, "notes_found_c2": before20 // 2,
                    "notes_found_c3": before10, "notes_loaded_c1": (load20 + 1) // 2,
                    "notes_loaded_c2": load20 // 2, "notes_loaded_c3": C.CASSETTE_10_NOTES})
                vi += 1
            for h in range(h0, h1):
                if cash20 <= 0:
                    w[h] = enq[h] = dec[h] = dep[h] = dep_n20[h] = n20[h] = n10[h] = 0
                else:
                    if n20[h] > cash20:                      # runs dry part-way through the hour
                        frac = cash20 / n20[h]
                        w[h] = int(w[h] * frac)
                        n10[h] = int(n10[h] * frac)
                        n20[h] = cash20
                    if n10[h] > cash10:
                        n10[h] = cash10
                    cash20 = cash20 - n20[h] + dep_n20[h]
                    cash10 -= n10[h]
                    if cash20 <= 0:
                        cash20 = 0
                        t = h + 0.99
                        mc.event(t, "E-CSH-00")
                        nxt = visits[vi][0] if vi < len(visits) else H
                        mc.outages.append((t, nxt, "E-CSH-00"))
                        mc.event(t + 1 / 3600, "S-OOS", reason="E-CSH-00")
                        mc.event(nxt + 0.45, "S-INS")
                    elif cash20 < 0.15 * load20 and not low_warned:
                        mc.event(h + 0.5, "W-CSH-01")
                        low_warned = True
                c20[h], c10[h] = cash20, cash10
        # receipt paper is topped up on every visit
        for t, _ in visits:
            mc.event(t + 0.1, "I-RCP-02")

        # card read errors: model rate, plus the firmware drift on the D4
        card_rate = np.full(H, C.MODELS[m.model]["card_error_rate"])
        if m.model == inc["drift_model"]:
            a, b, c = inc["drift_window"]
            hrs = np.arange(H)
            ramp = np.clip((hrs - a) / (b - a), 0, 1)
            card_rate = np.where((hrs >= a) & (hrs < c), card_rate + ramp * 0.032, card_rate)
        insertions = w + enq + dec + dep
        card_err = rng.poisson(insertions * card_rate)

        tx_frames.append(pd.DataFrame({
            "machine_id": m.machine_id, "hour_utc": TS, "withdrawals": w,
            "withdrawal_value_gbp": 20 * n20 + 10 * n10, "balance_enquiries": enq, "declined": dec,
            "deposits": dep, "deposit_value_gbp": 20 * dep_n20, "card_read_errors": card_err}))
        cash_frames.append(pd.DataFrame({
            "machine_id": m.machine_id, "hour_utc": TS, "c1_notes_20": (c20 + 1) // 2, "c2_notes_20": c20 // 2,
            "c3_notes_10": c10}))
        all_events.append(mc)

    machines["cit_cycle_days"] = cycles
    return sites, machines, tx_frames, cash_frames, pd.DataFrame(visits_rows), all_events, inc


# =============================================================================================
# Writing bronze
# =============================================================================================

def comms_gaps(tx: pd.DataFrame, protect: list[tuple[str, float, float]]) -> np.ndarray:
    """Rows to drop: hours when a machine's counters never reached the host."""
    drop = np.zeros(len(tx), bool)
    machine_ids = tx["machine_id"].unique()
    pos = {mid: i * H for i, mid in enumerate(machine_ids)}
    for mid in machine_ids:
        for _ in range(rng.poisson(6)):
            start = int(rng.integers(0, H - 8))
            length = int(rng.integers(1, 7))
            if any(mid == pm and start - 8 <= b and start + length + 8 >= a for pm, a, b in protect):
                continue
            drop[pos[mid] + start: pos[mid] + start + length] = True
    return drop


def event_rows(mcs: list[Machine], machines: pd.DataFrame) -> pd.DataFrame:
    rows = []
    msg = 0
    for mc in mcs:
        evs = sorted(mc.events, key=lambda e: e[0])
        for seq, (t, code, detail) in enumerate(evs, start=1):
            if t >= H or t < 0:
                continue
            device = C.START + timedelta(hours=t)
            latency = rng.uniform(1, 20)
            for a, b in mc.late_until:                       # stored on the device, sent on reconnect
                if a <= t <= b:
                    latency = (b - t) * 3600 + rng.uniform(5, 90)
            msg += 1
            rows.append({"msg_id": f"M{msg:07d}", "machine_id": mc.machine_id, "seq": seq, "device_utc": device,
                         "received": device + timedelta(seconds=latency), "code": code, "detail": detail})
    ev = pd.DataFrame(rows)
    # the Kestrel D2 stamps events in UK local time (an hour ahead of UTC during BST)
    model = ev["machine_id"].map(dict(zip(machines.machine_id, machines.model)))
    in_bst = (ev["device_utc"] >= C.BST_START) & (ev["device_utc"] < C.BST_END)
    ev["device_ts"] = ev["device_utc"] + pd.to_timedelta(((model == "Kestrel D2") & in_bst).astype(int), unit="h")
    # about 1% of messages are retransmitted
    dup = ev.sample(frac=0.01, random_state=C.SEED).copy()
    dup["received"] = dup["received"] + pd.to_timedelta(rng.uniform(30, 300, len(dup)), unit="s")
    ev = pd.concat([ev, dup]).sort_values("received", kind="stable")
    return ev


def write_bronze() -> None:
    sites, machines, tx_frames, cash_frames, visits, mcs, inc = simulate()
    C.BRONZE.mkdir(parents=True, exist_ok=True)
    C.ANSWER_KEY.parent.mkdir(parents=True, exist_ok=True)

    sites.to_csv(C.BRONZE / "sites.csv", index=False)
    machines.drop(columns=["base_daily", "site_type"]).assign(
        firmware=lambda d: d["model"].map({k: v["firmware"] for k, v in C.MODELS.items()}),
        kind=lambda d: d["model"].map({k: v["kind"] for k, v in C.MODELS.items()}),
    ).to_csv(C.BRONZE / "machines.csv", index=False)
    pd.DataFrame(EVENT_CODES, columns=["code", "description", "severity", "component", "takes_out_of_service"]) \
        .to_csv(C.BRONZE / "event_codes.csv", index=False)

    visits = visits.sort_values("arrived_utc").reset_index(drop=True)
    visits.insert(0, "visit_id", [f"V{i:05d}" for i in range(1, len(visits) + 1)])
    visits["arrived_utc"] = visits["arrived_utc"].dt.strftime("%Y-%m-%d %H:%M:%S")
    visits.to_csv(C.BRONZE / "replenishments.csv", index=False)

    tx = pd.concat(tx_frames, ignore_index=True)
    cash = pd.concat(cash_frames, ignore_index=True)
    protect = [(inc["silent_machine"], *inc["silent_window"]), (inc["skim_machine"], *inc["skim_window"]),
               (inc["cashout_machine"], inc["cashout_surge"][0] - 48, inc["cashout_emergency_visit"]),
               (inc["jam_machine"], inc["jam_visit"], inc["jam_fix_visit"])]
    keep = ~comms_gaps(tx, protect)
    for df, name in [(tx, "transactions_hourly"), (cash, "cash_levels_hourly")]:
        out = df[keep].copy()
        out["hour_utc"] = out["hour_utc"].dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        out.to_csv(C.BRONZE / f"{name}.csv.gz", index=False, compression={"method": "gzip", "mtime": 0})

    ev = event_rows(mcs, machines)
    with gzip.GzipFile(C.BRONZE / "device_events.jsonl.gz", "wb", mtime=0) as fh:
        for r in ev.itertuples():
            fh.write((json.dumps({
                "msg_id": r.msg_id, "machine_id": r.machine_id, "seq": r.seq,
                "device_ts": r.device_ts.strftime("%Y-%m-%d %H:%M:%S"),
                "received_utc": r.received.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
                "code": r.code, "detail": r.detail}) + "\n").encode())

    write_answer_key(inc, machines, sites, visits)
    print(f"[generate] {len(sites)} sites, {len(machines)} machines, {keep.sum():,} hourly counter rows "
          f"({(~keep).sum():,} lost to comms gaps), {len(ev):,} event messages, {len(visits):,} CIT visits")


def write_answer_key(inc: dict, machines: pd.DataFrame, sites: pd.DataFrame, visits: pd.DataFrame) -> None:
    def ts(h: float) -> str:
        return (C.START + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M")

    site_of = dict(zip(machines.machine_id, machines.site_id))
    name_of = dict(zip(sites.site_id, sites.site_name))
    jam_visit = visits[(visits.machine_id == inc["jam_machine"]) & (~visits.emergency)
                       & (visits.arrived_utc.str.startswith("2026-10-20"))].visit_id.item()
    a1, _, m1 = inc["cashout_surge"]
    rows = [
        ("INC-1", "cash_out", "machine", inc["cashout_machine"], a1, inc["cashout_emergency_visit"],
         f"Demand at {name_of[site_of[inc['cashout_machine']]]} jumps to about {m1:.0f}x normal over the late-May "
         "bank holiday weekend (a cup final nearby). The machine runs out of £20 notes before the weekend is over; "
         "its next planned CIT visit is the following Friday, so an emergency visit refills it on the Tuesday.",
         "Local demand surge: the weekly CIT cycle did not allow for the event"),
        ("INC-2", "card_reader_drift", "model", inc["drift_model"], inc["drift_window"][0], inc["drift_window"][2],
         "Card-read errors on every Kestrel D4 creep up from about 0.4% of card insertions to about 3.6% over six "
         "weeks, then drop back.",
         "Kestrel D4 firmware 4.2.0 (pushed 11 Aug), fixed by the rollback to 4.1.3 on 6 Oct"),
        ("INC-3", "suspicious_declines", "machine", inc["skim_machine"], *inc["skim_window"],
         f"Declined transactions at {name_of[site_of[inc['skim_machine']]]} jump from about 3% to about 28% for two "
         "nights while withdrawal volume stays normal.",
         "Suspected card-reader tampering at one machine: an engineer inspection ends it"),
        ("INC-4", "site_network_outage", "site", inc["outage_site"], *inc["outage_window"],
         f"All four machines at {name_of[inc['outage_site']]} go offline within minutes of each other for about "
         "five hours.",
         "Site network/router failure: a shared cause, not four device faults"),
        ("INC-5", "silent_failure", "machine", inc["silent_machine"], *inc["silent_window"],
         f"A machine at {name_of[site_of[inc['silent_machine']]]} reports itself in service with no faults, but "
         "records no transactions for two days.",
         "Card reader stopped accepting cards without raising a fault: visible only through missing volume"),
        ("INC-6", "jam_cluster", "machine", inc["jam_machine"], inc["jam_visit"], inc["jam_fix_visit"],
         f"Repeated note jams on cassette 2 at {name_of[site_of[inc['jam_machine']]]}, starting right after CIT "
         f"visit {jam_visit} and stopping when the cassette is reloaded three days later.",
         f"Badly loaded cassette 2 on CIT visit {jam_visit}"),
    ]
    key = pd.DataFrame(rows, columns=["incident_id", "incident_type", "scope_type", "scope_id", "start_utc",
                                      "end_utc", "description", "root_cause"])
    key["start_utc"] = key["start_utc"].map(ts)
    key["end_utc"] = key["end_utc"].map(ts)
    key.to_csv(C.ANSWER_KEY, index=False)


if __name__ == "__main__":
    write_bronze()
