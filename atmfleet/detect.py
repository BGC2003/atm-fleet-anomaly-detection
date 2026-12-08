"""Anomaly detection on the silver layer. Four layers, each suited to a different kind of signal:

1. Seasonal baseline + robust z-score, per machine and day
   * volume: withdrawals against the machine's own baseline (the median of the same hour over
     the previous six weeks), divided by the same ratio for its site type that day so calendar
     effects that hit the whole fleet (Christmas, paydays, bank holidays) cancel out
   * decline rate and note jams, against the machine's own trailing 28 days
   A robust z-score uses the median and the MAD (median absolute deviation), which a few bad
   days can't drag around. For counts that are usually zero the MAD is zero too, so the scale
   has a floor set by counting noise (binomial or Poisson).
2. Fleet rules
   * card-read error rate per device model against the rest of the fleet, over 7 days: a slow
     drift shared by one model is invisible machine by machine but obvious side by side
   * site outage: every machine at a site out of service at once, starting within 15 minutes
     of each other, is one site incident (shared cause), not N device faults
3. Cash forecast: hours of cash left at the recent dispense rate against the hours to the next
   planned CIT visit
4. Isolation Forest on daily per-machine features, as a comparison (not used for the CI gate)

Usage:  python -m atmfleet.detect   (after the silver layer is built)
"""
from __future__ import annotations

import warnings
from datetime import datetime, timedelta

import duckdb
import numpy as np
import pandas as pd

from . import config as C

H = C.HOURS
D = H // 24
DAYS = pd.date_range(C.START, periods=D, freq="D")
TS = pd.date_range(C.START, periods=H, freq="h")

# Thresholds (tuned once on this data set and then left alone; see docs/scorecard.md)
Z_SPIKE = 7.0           # z for withdrawals above the machine's baseline ...
SPIKE_RATIO = 1.6        # ... and at least 1.6x expected
Z_DROP = 4.5             # a drop can't go below zero, so its z is capped at about 1/spread: lower bar ...
DROP_RATIO = 0.4         # ... but the day must be below 40% of expected
Z_DECLINE = 6.0
MIN_DECLINES = 12
DECLINE_MULTIPLE = 3.0   # ... and at least 3x the machine's usual decline rate
Z_JAM = 5.0
MIN_JAMS = 3
MODEL_RISE = 1.6         # model's card-error rate vs its own usual rate ...
MODEL_VS_REST = 1.5      # ... rising this much faster than the rest of the fleet's rate
SITE_MIN_MINUTES = 60
SITE_ONSET_MINUTES = 15
CASH_FILL_LIMIT = 0.5    # only forecast once the £20 cassettes are below half
CASH_HOURS_IN_A_ROW = 3
IF_CONTAMINATION = 0.0015


# =============================================================================================
# Loading
# =============================================================================================

def load(con: duckdb.DuckDBPyConnection) -> dict:
    machines = con.sql("""select m.*, s.site_type, s.site_name, s.region from silver.machines m
                          join silver.sites s using (site_id) order by machine_id""").df()
    hourly = con.sql("""select machine_id, hour_utc, is_reported, withdrawals, declined, balance_enquiries,
                               deposits, card_read_errors, offline_minutes, unplanned_offline_minutes
                        from silver.transactions_hourly order by machine_id, hour_utc""").df()
    cash = con.sql("""select g.machine_id, g.hour_utc, c.c1_notes_20 + c.c2_notes_20 as notes_20
                      from silver.hour_grid g left join silver.cash_levels_hourly c using (machine_id, hour_utc)
                      order by g.machine_id, g.hour_utc""").df()
    events = con.sql("""select machine_id, event_utc, code, cassette from silver.device_events""").df()
    intervals = con.sql("""select i.*, m.site_id from silver.status_intervals i join silver.machines m
                           using (machine_id) where not is_planned""").df()
    visits = con.sql("select machine_id, arrived_utc, emergency from silver.replenishments").df()
    M = len(machines)

    def grid(col: str, frame=hourly) -> np.ndarray:
        return frame[col].to_numpy(dtype=float).reshape(M, H)

    return {"machines": machines, "M": M, "events": events, "intervals": intervals, "visits": visits,
            "reported": hourly["is_reported"].to_numpy().reshape(M, H),
            "w": grid("withdrawals"), "dec": grid("declined"), "enq": grid("balance_enquiries"),
            "dep": grid("deposits"), "cerr": grid("card_read_errors"), "off": grid("offline_minutes"),
            "uoff": grid("unplanned_offline_minutes"), "notes20": grid("notes_20", cash)}


def daily_sum(x: np.ndarray) -> np.ndarray:
    return np.nansum(x.reshape(x.shape[0], D, 24), axis=2)


def trailing(x: np.ndarray, window: int, min_count: int, fn) -> np.ndarray:
    """fn over the previous `window` days (today excluded), per machine. x is (M, D)."""
    out = np.full(x.shape, np.nan)
    for d in range(D):
        lo = max(0, d - window)
        win = x[:, lo:d]
        ok = np.sum(~np.isnan(win), axis=1) >= min_count
        if ok.any():
            with np.errstate(all="ignore"):
                out[ok, d] = fn(win[ok], axis=1)
    return out


def mad(x: np.ndarray, axis: int) -> np.ndarray:
    med = np.nanmedian(x, axis=axis, keepdims=True)
    return np.nanmedian(np.abs(x - med), axis=axis)


# =============================================================================================
# Layer 1: seasonal baseline + robust z-score
# =============================================================================================

def expected_withdrawals(t: dict) -> tuple[np.ndarray, np.ndarray]:
    """Expected withdrawals per machine-hour: the median of the same hour in each of the previous
    six weeks, scaled to the minutes the machine was actually in service."""
    avail = 1 - t["off"] / 60
    usable = t["reported"] & (avail >= 0.5)
    rate = np.where(usable, t["w"] / np.maximum(avail, 1e-9), np.nan)     # per fully-available hour
    lags = np.full((6,) + rate.shape, np.nan)
    for k in range(1, 7):
        lags[k - 1, :, 168 * k:] = rate[:, :-168 * k]
    with np.errstate(all="ignore"):
        base = np.nanmedian(lags, axis=0)
    base[np.sum(~np.isnan(lags), axis=0) < 3] = np.nan
    expected = np.where(t["reported"], base * avail, np.nan)
    return base, expected


def volume_scores(t: dict, expected: np.ndarray) -> pd.DataFrame:
    rep = t["reported"]
    actual_d = daily_sum(np.where(rep & ~np.isnan(expected), t["w"], np.nan))
    expected_d = daily_sum(expected)
    with np.errstate(all="ignore"):
        ratio = np.where(expected_d >= 25, actual_d / expected_d, np.nan)
    # divide by the median ratio for the same site type that day: the calendar cancels out
    st = t["machines"]["site_type"].to_numpy()
    adj = np.full_like(ratio, np.nan)
    for s in np.unique(st):
        idx = st == s
        with np.errstate(all="ignore"):
            fleet = np.nanmedian(ratio[idx], axis=0)
        with np.errstate(all="ignore"):
            adj[idx] = ratio[idx] / fleet
    med = trailing(adj, 28, 14, np.nanmedian)
    spread = 1.4826 * trailing(adj, 28, 14, mad)
    noise = 1 / np.sqrt(np.maximum(expected_d, 1))                  # Poisson noise on the ratio
    z = (adj - med) / np.maximum(spread, noise)
    return frame(t, {"withdrawals": actual_d, "expected_withdrawals": expected_d, "volume_ratio": adj,
                     "volume_z": z})


def decline_scores(t: dict) -> pd.DataFrame:
    dec = daily_sum(np.where(t["reported"], t["dec"], np.nan))
    att = dec + daily_sum(np.where(t["reported"], t["w"], np.nan))
    with np.errstate(all="ignore"):
        rate = np.where(att >= 20, dec / att, np.nan)
    p0 = trailing(rate, 28, 14, np.nanmedian)
    spread = 1.4826 * trailing(rate, 28, 14, mad)
    floor = np.sqrt(np.maximum(p0 * (1 - p0), 1e-4) / np.maximum(att, 1))   # binomial noise
    z = (rate - p0) / np.maximum(spread, floor)
    return frame(t, {"declined": dec, "decline_rate": rate, "decline_rate_baseline": p0, "decline_z": z})


def jam_scores(t: dict) -> pd.DataFrame:
    ev = t["events"]
    jams = ev[ev.code.isin(["W-DSP-03", "E-DSP-04"])]
    ids = {m: i for i, m in enumerate(t["machines"].machine_id)}
    k = np.zeros((t["M"], D))
    day = ((jams.event_utc - pd.Timestamp(C.START)).dt.days).to_numpy()
    ok = (day >= 0) & (day < D)
    np.add.at(k, (jams.machine_id.map(ids).to_numpy()[ok], day[ok]), 1)
    med = trailing(k, 28, 14, np.nanmedian)
    mean = trailing(k, 28, 14, np.nanmean)
    spread = 1.4826 * trailing(k, 28, 14, mad)
    z = (k - med) / np.maximum(spread, np.sqrt(np.maximum(mean, 0.2)))     # Poisson floor
    return frame(t, {"jams": k, "jam_z": z})


def frame(t: dict, cols: dict) -> pd.DataFrame:
    M = t["M"]
    out = pd.DataFrame({"machine_id": np.repeat(t["machines"].machine_id.to_numpy(), D),
                        "day": np.tile(DAYS, M)})
    for k, v in cols.items():
        out[k] = v.reshape(-1)
    return out


# =============================================================================================
# Layer 2: fleet rules
# =============================================================================================

def model_drift(t: dict) -> pd.DataFrame:
    """Card-read errors per card insertion, per model, over 7 days. Each rate is compared with its
    own usual level (the median over the 8 weeks before), and a model is flagged when its rate has
    risen well beyond its usual level while the rest of the fleet's has not: a change shared by one
    model. (Comparing raw rates between models would not work: the old D2 always reads cards a
    little worse, and a drifting model would distort the fleet average for the others.)"""
    ins = t["w"] + t["enq"] + t["dec"] + t["dep"]
    err_d = daily_sum(np.where(t["reported"], t["cerr"], 0))
    ins_d = daily_sum(np.where(t["reported"], ins, 0))
    models = t["machines"]["model"].to_numpy()
    roll = lambda x: pd.Series(x).rolling(7, min_periods=7).sum().to_numpy()                      # noqa: E731
    usual = lambda x: pd.Series(x).shift(7).rolling(56, min_periods=28).median().to_numpy()       # noqa: E731
    rows = []
    for model in np.unique(models):
        a = models == model
        e_m, n_m, e_r, n_r = roll(err_d[a].sum(0)), roll(ins_d[a].sum(0)), roll(err_d[~a].sum(0)), roll(ins_d[~a].sum(0))
        rate_m, rate_r = e_m / n_m, e_r / n_r
        usual_m, usual_r = usual(rate_m), usual(rate_r)
        rise_m, rise_r = rate_m / usual_m, rate_r / usual_r
        z = (e_m - n_m * usual_m) / np.sqrt(n_m * usual_m * (1 - usual_m))     # binomial, vs its own usual rate
        for d in range(D):
            rows.append({"model": model, "day": DAYS[d], "card_error_rate": rate_m[d], "usual_rate": usual_m[d],
                         "fleet_rate": rate_r[d], "rise": rise_m[d], "fleet_rise": rise_r[d],
                         "vs_fleet": rise_m[d] / rise_r[d], "z": z[d]})
    return pd.DataFrame(rows)


def site_outages(t: dict) -> pd.DataFrame:
    """Periods when every machine at a site (2+ machines) is out of service at once."""
    iv = t["intervals"]
    n_at_site = t["machines"].groupby("site_id").size()
    out = []
    for site, g in iv.groupby("site_id"):
        n = n_at_site[site]
        if n < 2:
            continue
        pts = sorted([(r.start_utc, 1, r.machine_id, r.reason_code) for r in g.itertuples()]
                     + [(r.end_utc, -1, r.machine_id, r.reason_code) for r in g.itertuples()], key=lambda x: (x[0], x[1]))
        active: dict[str, list] = {}
        all_down_since = None
        for ts, kind, mid, reason in pts:
            if kind == 1:
                active.setdefault(mid, []).append((ts, reason))
            else:
                if active.get(mid):
                    active[mid].pop(0)
                    if not active[mid]:
                        del active[mid]
            if len(active) == n and all_down_since is None:
                all_down_since = ts
                onsets = [v[0][0] for v in active.values()]
                reasons = [v[0][1] for v in active.values()]
            elif len(active) < n and all_down_since is not None:
                mins = (ts - all_down_since).total_seconds() / 60
                spread = (max(onsets) - min(onsets)).total_seconds() / 60
                if mins >= SITE_MIN_MINUTES and spread <= SITE_ONSET_MINUTES:
                    out.append({"site_id": site, "start_utc": min(onsets), "all_down_utc": all_down_since,
                                "end_utc": ts, "machines": n, "minutes_all_down": round(mins, 1),
                                "onset_spread_minutes": round(spread, 1),
                                "reason_codes": ",".join(sorted(set(reasons)))})
                all_down_since = None
    return pd.DataFrame(out, columns=["site_id", "start_utc", "all_down_utc", "end_utc", "machines",
                                      "minutes_all_down", "onset_spread_minutes", "reason_codes"])


# =============================================================================================
# Layer 3: cash forecast
# =============================================================================================

def next_planned_visit(last: datetime, cycle: int) -> datetime:
    d = (last + timedelta(days=cycle)).date()
    while d.weekday() == 6 or d in set(C.BANK_HOLIDAYS):      # brought forward, as the CIT plan does
        d -= timedelta(days=1)
    return datetime.combine(d, datetime.min.time()) + timedelta(hours=9)


def cash_forecast(t: dict) -> pd.DataFrame:
    rows = []
    visits = t["visits"]
    machines = t["machines"]
    for i, m in enumerate(machines.itertuples()):
        notes = t["notes20"][i]
        used = np.clip(-np.diff(notes, prepend=np.nan), 0, None)          # refills show as negative: dropped
        rate = pd.Series(used).rolling(24, min_periods=18).sum().to_numpy() / 24
        load = 2 * C.CASSETTE_20_NOTES * (0.8 if m.model == "Kestrel R5" else 1.0)
        planned = visits[(visits.machine_id == m.machine_id) & (~visits.emergency)].arrived_utc.sort_values()
        last_idx = np.searchsorted(planned.to_numpy(), TS.to_numpy(), side="right") - 1
        for h in np.flatnonzero((notes < CASH_FILL_LIMIT * load) & (rate > 0)):
            if last_idx[h] < 0:
                continue
            nxt = next_planned_visit(planned.iloc[last_idx[h]].to_pydatetime(), m.cit_cycle_days)
            hours_to_visit = (nxt - TS[h].to_pydatetime()).total_seconds() / 3600
            hours_left = notes[h] / rate[h]
            if hours_left < hours_to_visit:
                rows.append({"machine_id": m.machine_id, "hour_utc": TS[h], "notes_20": notes[h],
                             "notes_per_hour": rate[h], "hours_of_cash_left": hours_left,
                             "next_planned_visit": nxt, "hours_to_visit": hours_to_visit})
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    # only when the shortfall persists for a few hours in a row
    df = df.sort_values(["machine_id", "hour_utc"])
    run = (df.groupby("machine_id").hour_utc.diff() != pd.Timedelta(hours=1)).cumsum()
    df["run_len"] = df.groupby(run).hour_utc.transform("size")
    df["run_pos"] = df.groupby(run).cumcount() + 1
    return df[df.run_len >= CASH_HOURS_IN_A_ROW]


# =============================================================================================
# Layer 4: Isolation Forest
# =============================================================================================

def isolation_forest(features: pd.DataFrame) -> pd.DataFrame:
    """The usual off-the-shelf approach: daily features per machine, each standardised against
    that machine's own year (median and spread), into one Isolation Forest for the whole fleet.
    It has no idea which kinds of unusual matter, which is the point of the comparison."""
    from sklearn.ensemble import IsolationForest
    cols = ["volume_ratio", "decline_rate", "card_error_rate", "jams", "dead_hours", "unplanned_offline_hours"]
    X = features[["machine_id"] + cols].copy()
    for c in cols:
        g = X.groupby("machine_id")[c]
        med = g.transform("median")
        spread = (g.transform(lambda s: s.quantile(0.75)) - g.transform(lambda s: s.quantile(0.25))).replace(0, np.nan)
        X[c] = ((X[c] - med) / spread.fillna(X[c].std())).fillna(0).clip(-50, 50)
    model = IsolationForest(n_estimators=300, contamination=IF_CONTAMINATION, random_state=C.SEED)
    model.fit(X[cols])
    out = features[["machine_id", "day"]].copy()
    out["if_score"] = -model.score_samples(X[cols])
    out["if_flag"] = model.predict(X[cols]) == -1
    return out


# =============================================================================================
# Alerts
# =============================================================================================

def merge_days(df: pd.DataFrame, key: str) -> pd.DataFrame:
    """Merge consecutive alert days for the same entity into one alert."""
    df = df.sort_values([key, "day"])
    grp = (df.groupby(key).day.diff() != pd.Timedelta(days=1)).cumsum()
    return df.assign(_g=grp)


def build_alerts(t: dict, vol, dec, jam, drift, sites_out, cash) -> pd.DataFrame:
    m = t["machines"].set_index("machine_id")
    alerts = []

    def add(detector, layer, scope_type, scope_id, machine_id, start, end, raised, metric, observed,
            expected, score, severity, message):
        alerts.append(dict(detector=detector, layer=layer, scope_type=scope_type, scope_id=scope_id,
                           machine_id=machine_id,
                           site_id=m.loc[machine_id, "site_id"] if machine_id else (scope_id if scope_type == "site" else None),
                           start_utc=start, end_utc=end, raised_utc=raised, metric=metric, observed=observed,
                           expected=expected, score=score, severity=severity, message=message))

    def daily(df, mask, detector, metric, obs, exp, zcol, sev, msg):
        hits = merge_days(df[mask], "machine_id")
        for (_mid, _g), g in hits.groupby(["machine_id", "_g"]):
            worst = g.loc[g[zcol].abs().idxmax()]
            add(detector, "1 seasonal baseline + robust z", "machine", worst.machine_id, worst.machine_id,
                g.day.min(), g.day.max() + pd.Timedelta(days=1), g.day.min() + pd.Timedelta(days=1), metric,
                float(worst[obs]), float(worst[exp]), float(worst[zcol]), sev, msg(worst, len(g)))

    v = vol
    daily(v, (v.volume_z <= -Z_DROP) & (v.volume_ratio <= DROP_RATIO), "volume_drop", "withdrawals",
          "withdrawals", "expected_withdrawals", "volume_z", "high",
          lambda r, n: f"{r.withdrawals:.0f} withdrawals vs about {r.expected_withdrawals:.0f} expected "
                       f"while in service ({n} day(s)): check the machine is really taking cards")
    daily(v, (v.volume_z >= Z_SPIKE) & (v.volume_ratio >= SPIKE_RATIO), "volume_spike", "withdrawals",
          "withdrawals", "expected_withdrawals", "volume_z", "medium",
          lambda r, n: f"{r.withdrawals:.0f} withdrawals vs about {r.expected_withdrawals:.0f} expected "
                       f"({n} day(s)): demand surge, check cash will last")
    d = dec
    daily(d, (d.decline_z >= Z_DECLINE) & (d.declined >= MIN_DECLINES) & (d.decline_rate >= DECLINE_MULTIPLE * d.decline_rate_baseline),
          "decline_spike", "decline_rate", "decline_rate", "decline_rate_baseline", "decline_z", "high",
          lambda r, n: f"{r.decline_rate:.0%} of transactions declined vs {r.decline_rate_baseline:.0%} usual "
                       f"({n} day(s)): possible card-reader tampering, inspect")
    j = jam
    daily(j, (j.jam_z >= Z_JAM) & (j.jams >= MIN_JAMS), "jam_cluster", "note_jams", "jams", "jam_z", "jam_z", "medium",
          lambda r, n: f"{r.jams:.0f} note jams in a day ({n} day(s)): check the cassettes and the last CIT load")

    hits = drift[(drift.rise >= MODEL_RISE) & (drift.vs_fleet >= MODEL_VS_REST) & (drift.z >= 8)]
    hits = merge_days(hits, "model")
    for (model, _g), g in hits.groupby(["model", "_g"]):
        first, worst = g.iloc[0], g.loc[g.rise.idxmax()]
        add("model_card_errors", "2 fleet rule", "model", model, None, g.day.min() - pd.Timedelta(days=6),
            g.day.max() + pd.Timedelta(days=1), g.day.min() + pd.Timedelta(days=1), "card_error_rate",
            float(worst.card_error_rate), float(worst.usual_rate), float(worst.z), "high",
            f"{model}: card-read errors up to {worst.card_error_rate:.2%} of insertions from a usual "
            f"{first.usual_rate:.2%} while the rest of the fleet held at {worst.fleet_rate:.2%} ({len(g)} day(s)): "
            "a model-wide cause, check recent firmware or parts")

    for r in sites_out.itertuples():
        add("site_outage", "2 fleet rule", "site", r.site_id, None, r.start_utc, r.end_utc,
            r.all_down_utc + pd.Timedelta(minutes=SITE_MIN_MINUTES), "machines_offline", float(r.machines),
            0.0, float(r.minutes_all_down), "critical",
            f"All {r.machines} machines offline together for {r.minutes_all_down:.0f} min (onsets within "
            f"{r.onset_spread_minutes:.0f} min, codes {r.reason_codes}): shared site cause, check the site network")

    if len(cash):
        c = cash.copy()
        c["_g"] = (c.groupby("machine_id").hour_utc.diff() != pd.Timedelta(hours=1)).cumsum()
        for (mid, _g), g in c.groupby(["machine_id", "_g"]):
            first = g.iloc[0]
            add("cash_out_forecast", "3 cash forecast", "machine", mid, mid, g.hour_utc.min(),
                g.hour_utc.max() + pd.Timedelta(hours=1),
                g.hour_utc.iloc[CASH_HOURS_IN_A_ROW - 1] + pd.Timedelta(hours=1), "hours_of_cash_left",
                float(first.hours_of_cash_left), float(first.hours_to_visit),
                float(first.hours_to_visit - first.hours_of_cash_left), "high",
                f"About {first.hours_of_cash_left:.0f} h of £20 notes left at the current rate, next planned CIT visit "
                f"in {first.hours_to_visit:.0f} h ({first.next_planned_visit:%a %d %b}): book an extra visit")

    a = pd.DataFrame(alerts).sort_values(["raised_utc", "detector"]).reset_index(drop=True)
    a.insert(0, "alert_id", [f"AL-{i:04d}" for i in range(1, len(a) + 1)])
    return a


def run(con: duckdb.DuckDBPyConnection) -> dict:
    # nan-aware statistics over all-NaN windows (before a baseline exists) are expected: keep quiet
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        return _run(con)


def _run(con: duckdb.DuckDBPyConnection) -> dict:
    t = load(con)
    _base, expected = expected_withdrawals(t)
    vol = volume_scores(t, expected)
    dec = decline_scores(t)
    jam = jam_scores(t)
    drift = model_drift(t)
    sites_out = site_outages(t)
    cash = cash_forecast(t)
    alerts = build_alerts(t, vol, dec, jam, drift, sites_out, cash)

    # daily feature table (also the input to the Isolation Forest)
    feat = vol.merge(dec, on=["machine_id", "day"]).merge(jam, on=["machine_id", "day"])
    model_of = dict(zip(t["machines"].machine_id, t["machines"].model))
    cerr_d = daily_sum(np.where(t["reported"], t["cerr"], 0)).reshape(-1)
    ins_d = daily_sum(np.where(t["reported"], t["w"] + t["enq"] + t["dec"] + t["dep"], 0)).reshape(-1)
    feat["card_read_errors"] = cerr_d
    feat["card_error_rate"] = np.where(ins_d > 0, cerr_d / np.maximum(ins_d, 1), np.nan)
    fleet_rate = feat.groupby("day").card_error_rate.transform("median")
    feat["card_error_excess"] = feat.card_error_rate / fleet_rate
    feat["decline_excess"] = feat.decline_rate - feat.decline_rate_baseline
    feat["unplanned_offline_hours"] = daily_sum(t["uoff"]).reshape(-1) / 60
    exp_h = np.where(t["reported"], expected, np.nan)
    dead = (t["w"] == 0) & (exp_h >= 3) & (t["off"] == 0)
    feat["dead_hours"] = daily_sum(dead.astype(float)).reshape(-1)
    feat["model"] = feat.machine_id.map(model_of)
    iso = isolation_forest(feat)
    feat = feat.merge(iso, on=["machine_id", "day"])
    return {"alerts": alerts, "features": feat, "model_drift": drift, "site_incidents": sites_out,
            "cash_forecast": cash}


def iforest_alerts(features: pd.DataFrame, machines: pd.DataFrame) -> pd.DataFrame:
    site_of = dict(zip(machines.machine_id, machines.site_id))
    f = merge_days(features[features.if_flag], "machine_id")
    rows = []
    for (mid, _g), g in f.groupby(["machine_id", "_g"]):
        rows.append({"detector": "isolation_forest", "scope_type": "machine", "scope_id": mid, "machine_id": mid,
                     "site_id": site_of[mid], "start_utc": g.day.min(), "end_utc": g.day.max() + pd.Timedelta(days=1),
                     "raised_utc": g.day.min() + pd.Timedelta(days=1), "score": float(g.if_score.max())})
    return pd.DataFrame(rows)
