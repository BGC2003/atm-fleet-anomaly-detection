# ATM fleet telemetry: anomaly detection and root cause

[![Build and test](../../actions/workflows/build.yml/badge.svg)](../../actions/workflows/build.yml)

One year of hourly telemetry from a fleet of **137 ATMs at 57 sites**, run by a fictional operator,
**Banky McBankface**, across Scotland and the North of England. It's built as a small lakehouse
(bronze → silver → gold), with layered anomaly detectors and a Power BI fleet-health report. **Six incidents
are planted in the data and listed openly as the answer key**, and CI fails the build if the detectors miss
any of them.

```
seeded generator ──► bronze ──────────► silver ─────────────► detection ──────────► gold (Parquet) ──► Power BI
  137 ATMs, 1 year     raw feeds, with    DuckDB SQL: dedupe,    4 layers, scored       daily facts,        Fleet Health +
  6 planted incidents  real-world faults  fix clocks, derive     against the answer     alerts, incidents   Machine detail
                                          uptime + 20 tests      key (CI gate)                              (drill-through)
```

![The six planted incidents and the alerts that caught them](docs/img/incidents.png)

**What it shows:**
- **Operational monitoring on telemetry:** availability derived from status events, and cash levels.
- **Anomaly detection that copes with strong seasonality**, and is honest about false positives.
- **Root-cause analysis** that goes from an alert to a machine, site, device model, firmware version or
  cash-in-transit (CIT) visit.
- **Data-quality engineering:** duplicate messages, a device clock on the wrong timezone, telemetry gaps,
  undocumented codes.
- **Automated tests and CI** around all of it.

| | |
|---|---|
| Fleet | 137 machines, 57 sites, 5 site types, 3 device models |
| Period | 1 Dec 2025 to 30 Nov 2026, hourly (1.2M machine-hours) |
| Raw data | hourly counters, cash per cassette, 36k device event messages, 7.8k CIT visits |
| Result | **6/6 incidents detected, precision 0.86** (1 false-positive episode in a year) |
| Build | about 30 seconds from nothing (generate, build, detect, test, score) |

All the data is synthetic and seeded, so every run gives identical output. "Banky McBankface", its sites and the
"Kestrel" device models are invented.

## The six planted incidents

Each incident is a different *kind* of unusual, chosen so that no single method catches them all. They're defined in
[`data/answer_key/known_anomalies.csv`](data/answer_key/known_anomalies.csv).

| | Incident | Why it's hard | Caught by | Time to detect |
|---|---|---|---|---|
| INC-1 | **Cash-out**: a convenience store by a stadium sees about 4× normal demand over a bank-holiday weekend and runs dry before its weekly CIT visit | Busy weekends are normal; this is busy *for this machine* | Volume spike, then the cash-out forecast (the evening before it ran dry) | 10 h |
| INC-2 | **Card-reader drift**: card-read errors on every Kestrel D4 creep from 0.4% to 3.6% of insertions over six weeks | Too gradual for any one machine's baseline to notice | Fleet rule: one model against its own usual rate while the rest of the fleet holds steady | 7 days |
| INC-3 | **Suspicious declines**: one machine in a late bar declines about 20% of transactions for two nights, with normal volume | Volume looks fine; the other machine at the same site is unaffected | Decline-rate robust z-score | 6 h |
| INC-4 | **Site network outage**: all four machines at Leeds Rail Station drop within three minutes, for five hours | Looks like four separate faults, and the events arrive five hours late | Site rule: every machine down, onsets within 15 min, raised **once** | 1 h |
| INC-5 | **Silent failure**: a machine reports "in service" with no faults, but takes no transactions for two days | No fault code at all, so it's only visible through missing volume | Volume drop against the seasonal baseline | 15 h |
| INC-6 | **Jam cluster**: note jams on cassette 2, starting right after one CIT visit and stopping when it's reloaded | Background jams happen about once a month everywhere | Jam-count robust z-score with a Poisson floor | 15 h |

The full results, including the false positive and the Isolation Forest comparison, are in
[`docs/scorecard.md`](docs/scorecard.md), which is regenerated and checked on every CI run.

## How the detection works

[`atmfleet/detect.py`](atmfleet/detect.py) has four layers. Notebook
[02](notebooks/02_detect_anomalies.ipynb) walks through them with charts.

1. **Seasonal baseline + robust z-score (per machine, per day).**
   - Expected withdrawals = the median of the same hour in each of the previous six weeks, scaled to the minutes
     the machine was in service.
   - The day's actual/expected ratio is divided by the median ratio for its site type that day. That makes
     calendar effects cancel out: Christmas Day is quiet everywhere, and that isn't an anomaly.
   - The result is then scored as `(r − median) / max(1.4826·MAD, noise floor)` against the machine's last 28
     days. The **median and MAD** aren't dragged around by a few bad days. The **noise floor** (Poisson or
     binomial) stops quiet machines, and counts that are usually zero, from alerting on ordinary counting noise.
   - Thresholds are asymmetric: a drop can't go below zero, so its z-score is capped at about 1/spread.
2. **Fleet rules.**
   - *Model drift:* each model's 7-day card-error rate is compared with its own usual rate, and flagged only when
     it rises while the rest of the fleet doesn't. Comparing raw rates between models fails, because a drifting
     model distorts the fleet average for the others. An earlier version of this rule raised exactly that false
     alarm on the D2.
   - *Site outage:* every machine at a site out of service at once, with onsets within 15 minutes, for at least
     an hour. It's one shared cause, raised once rather than as N device alerts.
3. **Cash forecast.** Hours of £20 notes left at the last 24 hours' dispense rate, against the hours to the next
   planned CIT visit (Sundays and bank holidays are brought forward, as the CIT plan does).
4. **Isolation Forest, as a comparison.** It finds 3 of 6 incidents, with about 70 false-positive episodes. It's
   good at *unusual* but has no idea what *matters*: its top machine-days are mostly long hardware faults that the
   machine had already reported itself. It can't see a model-wide drift at all, and its alerts don't explain
   anything. The layered rules each encode a failure the operations team cares about, which is why they're the
   CI gate.

**Scoring** ([`atmfleet/score.py`](atmfleet/score.py)):
- An incident counts as detected when an alert overlaps its window on an entity in its scope.
- Time to detect runs to when the alert *could* have been raised; a daily detector waits for the end of the day.
- Alerts that match nothing are grouped into episodes, and each episode is one false positive.
- CI fails unless **6/6 are found and precision ≥ 0.6**.

## Root cause

An alert says *something is wrong*. Notebook [03](notebooks/03_root_cause.ipynb) takes each incident from the
alert to its cause:

- **INC-2 → firmware.** The drift starts on the day firmware 4.2.0 reached every D4 and ends with the rollback. No
  other model moves. Replacing card readers machine by machine would have fixed nothing.
- **INC-4 → the site's network.** Four `W-NET-01` events within three minutes go to the network team, rather than
  four engineer call-outs.
- **INC-6 → one CIT load.** Every jam is on cassette 2 and starts after visit `V06915`. The same crew's other
  visits that day had no jams. The visit ID goes back to the CIT provider.
- **INC-3 → one machine.** The second machine at the same bar, serving the same customers, is normal.
- **INC-5 → a dead card reader that didn't report itself.** Fault-code monitoring alone would have shown a healthy
  machine for two days.

## Power BI report

`FleetHealth.pbip` is generated by [`scripts/build_pbip.py`](scripts/build_pbip.py) as TMDL + PBIR, so every
measure and visual is reviewable in git. It has 11 tables loaded from the gold Parquet files, 13 DAX measures and
two pages:

- **Fleet Health:** availability, outage hours, cash dispensed, alerts and cash-outs; a site map; weekly
  availability; the alert list with what to check; card-read errors by model.
- **Machine detail:** a drill-through page. Right-click any machine, choose *Drill through*, and you get its
  withdrawals against the seasonal baseline, its cash level, its faults and warnings, and its alerts.

![Fleet Health page](screenshots/01_fleet_health.png)

| Machine detail (drill-through, INC-1 machine) |
|---|
| ![Machine detail](screenshots/02_machine_detail.png) |

To open it: open `FleetHealth.pbix` (single file, data embedded), or open `FleetHealth.pbip`. For the `.pbip`,
first point the `DataFolder` parameter (*Transform data > Edit parameters*) at your clone's `data/gold\` folder,
or regenerate it with `python scripts/build_pbip.py --data-folder <path>`.

## Quick start

```powershell
cd atm-fleet-anomaly-detection
uv venv .venv; .venv\Scripts\Activate.ps1      # or: python -m venv .venv
uv pip install -r requirements.txt             # or: pip install -r requirements.txt

python build.py --generate        # generate bronze, build silver/gold, detect, run 20 data tests, score
python -m pytest                  # 16 tests: detector and scoring rules, plus an end-to-end rebuild
python scripts/run_notebooks.py   # re-execute the three notebooks
```

Example output:

```
[build] 20/20 data tests passed
[build] recall 6/6, precision 0.86 (1 false-positive episodes) -> scorecard.md
[build] isolation forest (comparison): recall 3/6, precision 0.04
incident_id       incident_type  detected    first_detector  hours_to_detect
      INC-1            cash_out      True      volume_spike             10.0
      INC-2   card_reader_drift      True model_card_errors            167.0
      INC-3 suspicious_declines      True     decline_spike              6.0
      INC-4 site_network_outage      True       site_outage              1.0
      INC-5      silent_failure      True       volume_drop             15.0
      INC-6         jam_cluster      True       jam_cluster             15.3
```

## The data, and what silver fixes

Bronze is what the source systems deliver, problems included. Each fix in
[`sql/10_silver.sql`](sql/10_silver.sql) has a data test in [`sql/30_tests.sql`](sql/30_tests.sql) that keeps it
fixed.

| Bronze problem | Silver fix | Test |
|---|---|---|
| About 1% of event messages retransmitted | Keep the first copy of each `msg_id` | `msg_id` unique |
| Kestrel D2 firmware stamps events in UK local time, not UTC (an hour late in BST) | Take the hour off for D2 during BST | Every supervisor-mode event lines up with a CIT visit within 5 min |
| Events arrive out of order; an outage's backlog arrives hours late | Order by device time; keep `delivery_delay_s` | Late backlog present but ordered |
| About 0.25% of machine-hours never reach the host | Full machine × hour grid with `is_reported`; **NULL, not 0** | Gaps < 1% and never filled with zeros |
| Undocumented event codes | Kept and mapped to `UNKNOWN` | Under 0.5% of events |
| Uptime isn't reported | Derived from `S-OOS`/`S-INS` pairs; CIT supervisor mode is planned downtime | Intervals well formed |

There are also reconciliation tests. For example, on every dispenser, each hour's fall in the cassettes equals the
value dispensed.

Bronze files: `sites.csv`, `machines.csv`, `event_codes.csv`, `transactions_hourly.csv.gz`,
`cash_levels_hourly.csv.gz`, `device_events.jsonl.gz`, `replenishments.csv`. They're regenerated from the seed,
not committed. The gold layer (`data/gold/*.parquet`, 1.5 MB) is committed so the Power BI report works on a
fresh clone.

## How this would run in Microsoft Fabric

The layout follows the Fabric medallion pattern, so each piece has a direct equivalent:

| Here | In Fabric |
|---|---|
| Machine messages → `device_events.jsonl.gz` | **Eventstream** ingesting the device messages (Real-Time Intelligence), landed in an **Eventhouse/KQL database** for live queries and in the Lakehouse for history |
| `data/bronze/` files | **Lakehouse** Files (bronze), loaded by a **Data Factory** pipeline from the switch host and the CIT system |
| `sql/10_silver.sql`, `sql/20_gold.sql` (DuckDB) | Lakehouse **notebooks** (Spark SQL / Python) or a **Warehouse**, writing silver and gold Delta tables. The SQL is close to portable |
| `atmfleet/detect.py` | A scheduled **notebook** writing the `alerts` table; the site-outage and cash rules could also run as KQL queries on the live stream |
| Alerts with "what to check" messages | **Activator** (Data Activator) rules sending a Teams message or a ticket when an alert lands |
| `data/gold/*.parquet` + Power Query import | A **Direct Lake** semantic model on the gold Delta tables, with no import copy |
| `FleetHealth.pbip` in git | Fabric **Git integration** syncs the same PBIP/TMDL format with a workspace |
| GitHub Actions build + score gate | The same checks in a deployment pipeline before promoting dev → test → prod |

## Project layout

```
atm-fleet-anomaly-detection/
├── build.py                        # bronze → silver → detect → gold → tests → score → Parquet
├── atmfleet/
│   ├── config.py                   # fleet size, dates, BST, bank holidays, device models
│   ├── generate.py                 # seeded generator + the six planted incidents + answer key
│   ├── detect.py                   # the four detection layers and the alert messages
│   ├── score.py                    # scoring against the answer key
│   └── charts.py                   # matplotlib charts for the notebooks and this README
├── sql/
│   ├── 10_silver.sql               # dedupe, clock fix, uptime, hourly grid
│   ├── 20_gold.sql                 # daily facts, alerts, incidents, dimensions
│   └── 30_tests.sql                # 20 data tests
├── notebooks/                      # 01 explore · 02 detect · 03 root cause (committed with outputs)
├── data/
│   ├── answer_key/known_anomalies.csv
│   └── gold/*.parquet              # what Power BI reads
├── docs/scorecard.md               # regenerated by every build
├── FleetHealth.pbip / .pbix        # Power BI project and single-file report
├── FleetHealth.SemanticModel/      # TMDL: tables, Power Query, relationships, DAX
├── FleetHealth.Report/             # PBIR: pages and visuals
├── scripts/                        # build_pbip, validate_report, build/run_notebooks
└── tests/                          # pytest: rules, scoring, end-to-end rebuild
```

## Notes and limits

- **The thresholds were tuned once on this data and then left alone.** With six known incidents that's
  unavoidable, and it's why the answer key is published rather than hidden. Two thresholds were adjusted after
  looking at the score distributions:
  - The decline threshold sits midway between the planted incident (z 7.1) and the noisiest normal day (z 5.8).
  - The drop threshold was lowered once it was clear a drop's z-score is capped by the spread.
- **The one false positive is a near miss on 19 Dec.** A machine at its pre-Christmas peak forecast to run out a
  few hours before its visit; demand eased, so it didn't. An operator would probably still want that alert.
- **Real fleets are messier.** Demand moves between machines at the same site when one is down, weather matters,
  and CIT schedules change. The generator leaves those out to keep the planted signals clear.

## Related projects

[Data pipeline](https://github.com/BGC2003/PythonDataPipelineExample) (cleaning and validation) ·
[star-schema model](https://github.com/BGC2003/retail-star-schema-model) (DuckDB, SCD2, SQL tests) ·
[Power BI dashboard](https://github.com/BGC2003/retail-powerbi-dashboard) (PBIP, DAX, stakeholder brief)

Licence: MIT.
