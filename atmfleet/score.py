"""Score detector alerts against the answer key (the six planted incidents).

* An incident is DETECTED when an alert overlaps its time window on an entity inside its scope:
  the machine itself; the site or any machine at it; the model (a model-wide incident needs a
  model-level alert: a single machine of that model having a bad day doesn't count). An alert
  that could match two incidents goes to the more specific one (machine, then site, then model).
* Time to detect = when the first matching alert could have been raised (a daily alert needs
  the whole day's data, so it is raised at the end of that day) minus the incident start.
* Alerts that match no incident are grouped into episodes (same entity, less than 24 hours
  apart) and each episode counts as one false positive.
* Precision = detected incidents / (detected incidents + false-positive episodes).
"""
from __future__ import annotations

import pandas as pd

from . import config as C


def load_key() -> pd.DataFrame:
    key = pd.read_csv(C.ANSWER_KEY)
    key["start_utc"] = pd.to_datetime(key.start_utc)
    key["end_utc"] = pd.to_datetime(key.end_utc)
    return key


def in_scope(alert, inc, model_of: dict) -> bool:
    if inc.scope_type == "machine":
        return alert.machine_id == inc.scope_id
    if inc.scope_type == "site":
        return alert.site_id == inc.scope_id
    if inc.scope_type == "model":
        return alert.scope_type == "model" and alert.scope_id == inc.scope_id
    raise ValueError(inc.scope_type)


def match(alerts: pd.DataFrame, key: pd.DataFrame, machines: pd.DataFrame) -> pd.DataFrame:
    """Adds incident_id to each alert (None when it matches no planted incident)."""
    model_of = dict(zip(machines.machine_id, machines.model))
    order = {"machine": 0, "site": 1, "model": 2}
    key = key.sort_values("scope_type", key=lambda s: s.map(order), kind="stable")
    ids = []
    for a in alerts.itertuples():
        hit = None
        for inc in key.itertuples():
            if a.start_utc < inc.end_utc and a.end_utc > inc.start_utc and in_scope(a, inc, model_of):
                hit = inc.incident_id
                break
        ids.append(hit)
    return alerts.assign(incident_id=ids)


def false_positive_episodes(matched: pd.DataFrame) -> pd.DataFrame:
    fp = matched[matched.incident_id.isna()].copy()
    if fp.empty:
        return fp.assign(episode=pd.Series(dtype=int))
    fp["entity"] = fp.machine_id.fillna(fp.scope_id)
    fp = fp.sort_values(["entity", "start_utc"])
    prev_end = fp.groupby("entity").end_utc.shift()
    new = prev_end.isna() | ((fp.start_utc - prev_end) >= pd.Timedelta(hours=24))
    fp["episode"] = new.cumsum()
    return fp


def score(alerts: pd.DataFrame, key: pd.DataFrame, machines: pd.DataFrame) -> dict:
    matched = match(alerts, key, machines)
    rows = []
    for inc in key.itertuples():
        hits = matched[matched.incident_id == inc.incident_id]
        if hits.empty:
            rows.append({"incident_id": inc.incident_id, "incident_type": inc.incident_type, "detected": False,
                         "first_detector": None, "detectors": "", "hours_to_detect": None, "alerts": 0})
            continue
        first = hits.sort_values("raised_utc").iloc[0]
        rows.append({"incident_id": inc.incident_id, "incident_type": inc.incident_type, "detected": True,
                     "first_detector": first.detector,
                     "detectors": ", ".join(sorted(hits.detector.unique())),
                     "hours_to_detect": round(max((first.raised_utc - inc.start_utc).total_seconds() / 3600, 0), 1),
                     "alerts": len(hits)})
    per_incident = pd.DataFrame(rows)
    fp = false_positive_episodes(matched)
    n_fp = fp.episode.nunique() if len(fp) else 0
    detected = int(per_incident.detected.sum())
    precision = detected / (detected + n_fp) if detected + n_fp else 0.0
    return {"matched": matched, "per_incident": per_incident, "false_positives": fp, "detected": detected,
            "incidents": len(key), "fp_episodes": int(n_fp), "precision": precision,
            "recall": detected / len(key)}
