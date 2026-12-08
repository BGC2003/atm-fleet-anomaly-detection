"""Unit tests for the detection rules and the scoring, on small hand-made inputs."""
from datetime import datetime

import numpy as np
import pandas as pd

from atmfleet import detect, score


def test_cit_visit_due_on_a_bank_holiday_is_brought_forward():
    # Mon 25 May 2026 is a bank holiday and Sun 24 May is a Sunday: the visit moves to Sat 23 May
    nxt = detect.next_planned_visit(datetime(2026, 5, 18, 9), 7)
    assert nxt.date() == datetime(2026, 5, 23).date()


def test_mad_ignores_one_wild_value():
    x = np.array([[1.0, 1.1, 0.9, 1.0, 50.0]])
    assert detect.mad(x, axis=1)[0] < 0.2


def _intervals(rows):
    return pd.DataFrame(rows, columns=["machine_id", "site_id", "start_utc", "end_utc", "reason_code", "is_planned"])


def _machines(site_counts):
    rows = [(f"{s}-{i}", s) for s, n in site_counts.items() for i in range(n)]
    return pd.DataFrame(rows, columns=["machine_id", "site_id"])


def test_site_outage_needs_every_machine_down_with_close_onsets():
    t0 = pd.Timestamp("2026-03-10 06:00")
    m = lambda mins: t0 + pd.Timedelta(minutes=mins)   # noqa: E731
    together = _intervals([("A-0", "A", m(0), m(300), "W-NET-01", False),
                           ("A-1", "A", m(3), m(298), "W-NET-01", False)])
    staggered = _intervals([("B-0", "B", m(0), m(300), "E-DSP-10", False),
                            ("B-1", "B", m(120), m(240), "W-NET-01", False)])   # second one fails 2 h later
    partial = _intervals([("C-0", "C", m(0), m(300), "W-NET-01", False)])     # 1 of 2 machines down
    t = {"intervals": pd.concat([together, staggered, partial]), "machines": _machines({"A": 2, "B": 2, "C": 2})}
    out = detect.site_outages(t)
    assert list(out.site_id) == ["A"]
    assert out.iloc[0].minutes_all_down >= 290


def test_short_coincidence_is_not_a_site_outage():
    t0 = pd.Timestamp("2026-02-03 05:43")
    m = lambda mins: t0 + pd.Timedelta(minutes=mins)   # noqa: E731
    t = {"intervals": _intervals([("A-0", "A", m(0), m(44), "E-CRD-05", False),
                                  ("A-1", "A", m(5), m(50), "W-NET-01", False)]),
         "machines": _machines({"A": 2})}
    assert detect.site_outages(t).empty


def _alerts(rows):
    cols = ["alert_id", "detector", "scope_type", "scope_id", "machine_id", "site_id", "start_utc", "end_utc",
            "raised_utc"]
    df = pd.DataFrame(rows, columns=cols)
    for c in ["start_utc", "end_utc", "raised_utc"]:
        df[c] = pd.to_datetime(df[c], format="ISO8601")
    return df


KEY = pd.DataFrame([
    ("INC-A", "drift", "model", "Kestrel D4", "2026-08-11 00:00", "2026-10-06 00:00", "", ""),
    ("INC-B", "silent", "machine", "ATM-0014", "2026-09-14 09:00", "2026-09-16 11:30", "", ""),
], columns=["incident_id", "incident_type", "scope_type", "scope_id", "start_utc", "end_utc", "description",
            "root_cause"]).assign(start_utc=lambda d: pd.to_datetime(d.start_utc), end_utc=lambda d: pd.to_datetime(d.end_utc))
MACHINES = pd.DataFrame({"machine_id": ["ATM-0014", "ATM-0020"], "model": ["Kestrel D4", "Kestrel D4"],
                         "site_id": ["S001", "S002"]})


def test_alert_goes_to_the_most_specific_incident():
    # ATM-0014 is a Kestrel D4 inside the drift window, but the volume drop is the silent failure
    a = _alerts([("AL-1", "volume_drop", "machine", "ATM-0014", "ATM-0014", "S001", "2026-09-14", "2026-09-16",
                  "2026-09-15")])
    assert score.match(a, KEY, MACHINES).incident_id.tolist() == ["INC-B"]


def test_a_single_machine_alert_does_not_count_for_a_model_wide_incident():
    a = _alerts([("AL-1", "volume_spike", "machine", "ATM-0020", "ATM-0020", "S002", "2026-09-01", "2026-09-02",
                  "2026-09-02")])
    s = score.score(a, KEY, MACHINES)
    assert s["detected"] == 0 and s["fp_episodes"] == 1


def test_false_positive_episodes_group_alerts_less_than_a_day_apart():
    a = _alerts([
        ("AL-1", "volume_spike", "machine", "ATM-0020", "ATM-0020", "S002", "2026-01-01", "2026-01-02", "2026-01-02"),
        ("AL-2", "jam_cluster", "machine", "ATM-0020", "ATM-0020", "S002", "2026-01-02", "2026-01-03", "2026-01-03"),
        ("AL-3", "jam_cluster", "machine", "ATM-0020", "ATM-0020", "S002", "2026-03-01", "2026-03-02", "2026-03-02"),
    ])
    s = score.score(a, KEY, MACHINES)
    assert s["fp_episodes"] == 2
    assert s["precision"] == 0.0


def test_hours_to_detect_counts_from_the_incident_start():
    a = _alerts([("AL-1", "model_card_errors", "model", "Kestrel D4", None, None, "2026-08-11", "2026-08-30",
                  "2026-08-18")])
    s = score.score(a, KEY, MACHINES)
    row = s["per_incident"].set_index("incident_id").loc["INC-A"]
    assert row.detected and row.hours_to_detect == 7 * 24
