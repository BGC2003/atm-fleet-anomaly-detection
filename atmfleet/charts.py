"""Matplotlib charts used by the notebooks and the README (docs/img/).

One visual system: white surface, recessive grid, 2px lines, categorical hues in a fixed order
(validated for colour-vision deficiency), grey for "expected", and the status red only for
alerts and failures, always with a text label.
"""
from __future__ import annotations

from pathlib import Path

import duckdb
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd

from . import config as C

SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"]
EXPECTED = "#9c9c9c"
ALERT = "#d03b3b"          # status: critical
INCIDENT_BAND = "#fde6e6"
TEXT, TEXT_2, GRID = "#191919", "#666666", "#e6e6e6"
IMG = C.ROOT / "docs" / "img"

plt.rcParams.update({
    "figure.facecolor": "white", "axes.facecolor": "white", "savefig.facecolor": "white",
    "font.family": "DejaVu Sans", "font.size": 9, "text.color": TEXT,
    "axes.edgecolor": GRID, "axes.labelcolor": TEXT_2, "axes.titlesize": 10.5, "axes.titleweight": "bold",
    "axes.titlelocation": "left", "axes.titlepad": 10, "axes.grid": True, "axes.grid.axis": "y",
    "grid.color": GRID, "grid.linewidth": 0.8, "xtick.color": TEXT_2, "ytick.color": TEXT_2,
    "xtick.major.size": 0, "ytick.major.size": 0, "axes.spines.top": False, "axes.spines.right": False,
    "axes.spines.left": False, "axes.axisbelow": True, "legend.frameon": False, "lines.linewidth": 1.8, "lines.solid_capstyle": "round",
})


def connect() -> duckdb.DuckDBPyConnection:
    return duckdb.connect(str(C.DB_PATH), read_only=True)


def save(fig, name: str) -> Path:
    IMG.mkdir(parents=True, exist_ok=True)
    path = IMG / f"{name}.png"
    fig.savefig(path, dpi=150, bbox_inches="tight")
    return path


def _note(ax, text: str) -> None:
    ax.text(0, 1.0, text, transform=ax.transAxes, color=TEXT_2, fontsize=8.5, va="bottom")


def _band(ax, start, end, label="planted incident") -> None:
    ax.axvspan(pd.Timestamp(start), pd.Timestamp(end), color=INCIDENT_BAND, zorder=0, lw=0)
    ax.text(pd.Timestamp(start), 1.0, f" {label}", transform=ax.get_xaxis_transform(), color=ALERT,
            fontsize=8, va="top")


def _alert(ax, ts, label: str, y=0.92) -> None:
    ts = pd.Timestamp(ts)
    ax.axvline(ts, color=ALERT, lw=1.2, ls=(0, (3, 2)))
    ax.text(ts, y, f" ▲ {label}", transform=ax.get_xaxis_transform(), color=ALERT, fontsize=8, va="top")


def _noon(dates: pd.Series) -> pd.Series:
    """Daily values are plotted at midday, so a day's mark sits inside that day."""
    return pd.to_datetime(dates) + pd.Timedelta(hours=12)


def _dates(ax, fmt="%d %b") -> None:
    ax.xaxis.set_major_formatter(mdates.DateFormatter(fmt))


def incident(con, incident_id: str) -> pd.Series:
    return con.sql(f"select * from gold.known_anomalies where incident_id = '{incident_id}'").df().iloc[0]


def first_alert(con, incident_id: str, detector: str | None = None):
    q = f"select min(raised_utc) from gold.alerts where planted_incident_id = '{incident_id}'"
    if detector:
        q += f" and detector = '{detector}'"
    return con.execute(q).fetchall()[0][0]


# ---- fleet overview ------------------------------------------------------------------------------

def fleet_year(con, ax=None):
    df = con.sql("""select date, sum(withdrawals) as w from gold.fact_machine_daily group by 1 order by 1""").df()
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.2))
    ax.plot(df.date, df.w / 1000, color=SERIES[0])
    ax.set_title("Withdrawals per day, whole fleet (thousands)")
    _note(ax, "Christmas peak and dip, summer bump, paydays and weekends: the seasonality a detector has to see past")
    ax.xaxis.set_major_locator(mdates.MonthLocator())
    _dates(ax, "%b")
    ax.set_ylim(0, None)
    return fig


def hour_profiles(con, ax=None):
    df = con.sql("""
        select s.site_type, hour(t.hour_utc + case when t.hour_utc >= timestamp '2026-03-29 01:00'
                                     and t.hour_utc < timestamp '2026-10-25 01:00' then interval 1 hour
                                     else interval 0 hour end) as local_hour,
               avg(t.withdrawals) as w
        from silver.transactions_hourly t join silver.machines m using (machine_id) join silver.sites s using (site_id)
        where t.is_reported group by all order by 1, 2""").df()
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.4))
    labels = {"bank_branch": "Bank branch", "supermarket": "Supermarket", "convenience": "Convenience",
              "transport_hub": "Rail station", "nightlife": "Late bar"}
    for i, st in enumerate(C.SITE_TYPES):
        d = df[df.site_type == st]
        ax.plot(d.local_hour, d.w, color=SERIES[i], label=labels[st])
    ax.set_title("Average withdrawals per machine by hour of day (UK time)")
    ax.set_xticks(range(0, 24, 3))
    ax.set_xlim(0, 23)
    ax.legend(ncol=5, loc="upper left", bbox_to_anchor=(0, -0.12), fontsize=8.5)
    return fig


# ---- one chart per incident ----------------------------------------------------------------------

def inc1_cash_out(con, ax=None):
    inc = incident(con, "INC-1")
    m = inc.scope_id
    df = con.sql(f"""select hour_utc, (c1_notes_20 + c2_notes_20) as notes from silver.cash_levels_hourly
                     where machine_id = '{m}' and hour_utc between '2026-05-15' and '2026-05-28'""").df()
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.2))
    _band(ax, inc.start_utc, inc.end_utc)
    ax.plot(df.hour_utc, df.notes, color=SERIES[0])
    _alert(ax, first_alert(con, "INC-1", "cash_out_forecast"), "cash-out forecast")
    empty = con.execute(f"select min(event_utc) from gold.fact_device_events where machine_id = '{m}' "
                        "and code = 'E-CSH-00'").fetchall()[0][0]
    ax.annotate("empty", (pd.Timestamp(empty), 0), xytext=(4, 12), textcoords="offset points", color=ALERT, fontsize=8)
    ax.set_title(f"INC-1 · {m}: £20 notes left")
    _note(ax, "A weekend surge drains the machine; the forecast fires the evening before it runs dry")
    ax.set_ylim(0, 5300)
    _dates(ax)
    return fig


def inc2_model_drift(con, ax=None):
    inc = incident(con, "INC-2")
    df = con.sql("select model, date, card_error_rate from gold.model_card_errors "
                 "where date between '2026-06-15' and '2026-11-30' order by 1, 2").df()
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.2))
    _band(ax, inc.start_utc, inc.end_utc)
    for i, (model, d) in enumerate(df.groupby("model")):
        ax.plot(d.date, d.card_error_rate * 100, color=SERIES[i], label=model)
    _alert(ax, first_alert(con, "INC-2"), "model alert", y=0.75)
    ax.set_title("INC-2 · Card-read errors per 100 card insertions, 7-day rolling, by model")
    _note(ax, "Kestrel D4 drifts after firmware 4.2.0 (11 Aug) and recovers after the rollback (6 Oct)")
    ax.legend(loc="upper left", bbox_to_anchor=(0, -0.1), ncol=3, fontsize=8.5)
    ax.set_ylim(0, None)
    _dates(ax)
    return fig


def inc3_declines(con, ax=None):
    inc = incident(con, "INC-3")
    m = inc.scope_id
    df = con.sql(f"""select date, decline_rate from gold.fact_machine_daily where machine_id = '{m}'
                     and date between '2026-06-20' and '2026-08-10' order by 1""").df()
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.2))
    _band(ax, inc.start_utc, inc.end_utc)
    ax.plot(_noon(df.date), df.decline_rate * 100, color=SERIES[0], marker="o", ms=3)
    _alert(ax, first_alert(con, "INC-3"), "decline spike")
    ax.set_title(f"INC-3 · {m}: declined transactions, % of attempts per day")
    _note(ax, "Volume stays normal while declines jump about 7x for two nights")
    ax.set_ylim(0, None)
    _dates(ax)
    return fig


def inc4_site_outage(con, ax=None):
    inc = incident(con, "INC-4")
    df = con.sql(f"""select i.machine_id, i.start_utc, i.end_utc, i.reason_code from silver.status_intervals i
                     join silver.machines m using (machine_id)
                     where m.site_id = '{inc.scope_id}' and not i.is_planned
                       and i.start_utc between '2026-03-10 03:00' and '2026-03-10 14:00' order by 1""").df()
    machines = sorted(df.machine_id.unique())
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.2))
    for i, mid in enumerate(machines):
        for r in df[df.machine_id == mid].itertuples():
            ax.barh(i, (r.end_utc - r.start_utc).total_seconds() / 86400, left=mdates.date2num(r.start_utc),
                    height=0.55, color=SERIES[0])
    ax.set_yticks(range(len(machines)), machines)
    ax.invert_yaxis()
    ax.set_axisbelow(True)
    ax.grid(axis="x")
    ax.grid(axis="y", visible=False)
    ax.set_xlim(mdates.date2num(pd.Timestamp("2026-03-10 04:00")), mdates.date2num(pd.Timestamp("2026-03-10 13:00")))
    _alert(ax, first_alert(con, "INC-4"), "one site incident", y=1.0)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    ax.set_title(f"INC-4 · Leeds Rail Station ({inc.scope_id}): out of service, 10 Mar (UTC)")
    _note(ax, "Four machines drop within minutes of each other: one shared cause, raised once")
    return fig


def inc5_silent(con, ax=None):
    inc = incident(con, "INC-5")
    m = inc.scope_id
    df = con.sql(f"""select date, withdrawals, expected_withdrawals from gold.fact_machine_daily
                     where machine_id = '{m}' and date between '2026-08-25' and '2026-10-05' order by 1""").df()
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.2))
    _band(ax, inc.start_utc, inc.end_utc)
    ax.plot(_noon(df.date), df.expected_withdrawals, color=EXPECTED, ls=(0, (4, 2)), label="expected (seasonal baseline)")
    ax.plot(_noon(df.date), df.withdrawals, color=SERIES[0], label="actual")
    _alert(ax, first_alert(con, "INC-5"), "volume drop", y=0.3)
    ax.set_title(f"INC-5 · {m}: withdrawals per day, actual vs expected")
    _note(ax, "No fault codes at all: the machine says it's in service, but nobody can use it")
    ax.legend(loc="upper left", bbox_to_anchor=(0, -0.1), ncol=2, fontsize=8.5)
    ax.set_ylim(0, None)
    _dates(ax)
    return fig


def inc6_jams(con, ax=None):
    inc = incident(con, "INC-6")
    m = inc.scope_id
    df = con.sql(f"""select date, note_jams from gold.fact_machine_daily where machine_id = '{m}'
                     and date between '2026-09-25' and '2026-11-15' order by 1""").df()
    visits = con.sql(f"""select arrived_utc from gold.fact_replenishments where machine_id = '{m}'
                         and arrived_utc between '2026-09-25' and '2026-11-15'""").df()
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.2))
    _band(ax, inc.start_utc, inc.end_utc)
    ax.bar(_noon(df.date), df.note_jams, width=0.8, color=SERIES[0])
    for v in visits.arrived_utc:
        ax.plot([v], [-0.25], marker="^", color=TEXT_2, ms=5, clip_on=False)
    ax.text(0.995, 0.02, "▲ CIT visits", transform=ax.transAxes, ha="right", fontsize=8, color=TEXT_2)
    _alert(ax, first_alert(con, "INC-6"), "jam cluster", y=0.75)
    ax.set_title(f"INC-6 · {m}: note jams per day")
    _note(ax, "Jams start right after one CIT visit and stop when the cassette is reloaded")
    ax.set_ylim(-0.4, None)
    _dates(ax)
    return fig


INCIDENT_CHARTS = [inc1_cash_out, inc2_model_drift, inc3_declines, inc4_site_outage, inc5_silent, inc6_jams]


def incidents_grid(con):
    fig, axes = plt.subplots(3, 2, figsize=(14, 11))
    for fn, ax in zip(INCIDENT_CHARTS, axes.flat):
        fn(con, ax)
    fig.tight_layout(h_pad=3.2, w_pad=3)
    return fig


# ---- detection internals -------------------------------------------------------------------------

def z_distribution(con, ax=None):
    """Volume z-scores over every machine-day, with the alert thresholds."""
    from . import detect
    df = con.sql("select volume_z from gold.fact_machine_daily where volume_z is not null").df()
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.2))
    ax.hist(df.volume_z.clip(-12, 20), bins=128, color=SERIES[0], log=True)
    for x, label in [(-detect.Z_DROP, "drop threshold"), (detect.Z_SPIKE, "spike threshold")]:
        ax.axvline(x, color=ALERT, lw=1.2, ls=(0, (3, 2)))
        ax.text(x, 0.95, f" {label}", transform=ax.get_xaxis_transform(), color=ALERT, fontsize=8, va="top")
    ax.set_title("Volume z-score, every machine-day (log scale)")
    _note(ax, "Almost everything sits within ±4; the tails past the thresholds are the alerts")
    ax.set_xlabel("robust z-score (clipped to -12…20)")
    return fig


def normal_machine(con, machine_id: str, start: str, end: str, ax=None):
    df = con.sql(f"""select date, withdrawals, expected_withdrawals from gold.fact_machine_daily
                     where machine_id = '{machine_id}' and date between '{start}' and '{end}' order by 1""").df()
    fig, ax = (ax.figure, ax) if ax else plt.subplots(figsize=(9, 3.2))
    ax.plot(_noon(df.date), df.expected_withdrawals, color=EXPECTED, ls=(0, (4, 2)), label="expected (seasonal baseline)")
    ax.plot(_noon(df.date), df.withdrawals, color=SERIES[0], label="actual")
    ax.set_title(f"{machine_id}: withdrawals per day, actual vs expected")
    _note(ax, "The baseline (same hour, previous six weeks) follows the weekly rhythm and the Christmas run-up")
    ax.legend(loc="upper left", bbox_to_anchor=(0, -0.1), ncol=2, fontsize=8.5)
    ax.set_ylim(0, None)
    _dates(ax)
    return fig
