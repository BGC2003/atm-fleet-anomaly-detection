"""Generate the Power BI Project (PBIP) for the Fleet Health report.

Writes two folders that Power BI Desktop opens through FleetHealth.pbip:

  FleetHealth.SemanticModel/   the model in TMDL: the gold Parquet files loaded with Power Query,
                               relationships, the date table and the DAX measures
  FleetHealth.Report/          the report in PBIR: a Fleet Health page and a Machine detail
                               drill-through page

Defining the project in code keeps every measure and visual reviewable in git. Open the .pbip in
Power BI Desktop, refresh, and File > Save As > .pbix gives the single-file version.

Usage:  python scripts/build_pbip.py [--data-folder PATH]
"""
from __future__ import annotations

import argparse
import json
import shutil
import uuid
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
NAME = "FleetHealth"
SM = ROOT / f"{NAME}.SemanticModel"
RP = ROOT / f"{NAME}.Report"
SCHEMA = "https://developer.microsoft.com/json-schemas/fabric"
NS = uuid.UUID("3b8f5d0e-2a61-4c1f-9e57-8a0c6d2f7b41")


def guid(*parts: str) -> str:
    """Stable GUIDs so regenerating the project doesn't churn every lineage tag."""
    return str(uuid.uuid5(NS, "/".join(parts)))


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def write_json(path: Path, obj) -> None:
    write(path, json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


# =====================================================================================
# Semantic model
# =====================================================================================

TABLES = ["dim_date", "dim_site", "dim_machine", "dim_event_code", "fact_machine_daily", "fact_device_events",
          "fact_replenishments", "alerts", "site_incidents", "model_card_errors", "known_anomalies"]

TYPE_MAP = {  # DuckDB type -> (TMDL dataType, Power Query type)
    "BIGINT": ("int64", "Int64.Type"), "INTEGER": ("int64", "Int64.Type"), "DOUBLE": ("double", "type number"),
    "VARCHAR": ("string", "type text"), "DATE": ("dateTime", "type date"), "BOOLEAN": ("boolean", "type logical"),
    "TIMESTAMP": ("dateTime", "type datetime"),
}
PERCENT = {"availability", "decline_rate", "card_error_rate", "usual_rate", "fleet_rate"}
MONEY = {"withdrawal_value_gbp", "deposit_value_gbp", "min_cash_gbp", "end_of_day_cash_gbp", "cash_found_gbp",
         "loaded_gbp"}
SUMMABLE = {"withdrawals", "withdrawal_value_gbp", "balance_enquiries", "declined", "deposits", "deposit_value_gbp",
            "card_read_errors", "note_jams", "critical_faults", "cash_outs", "offline_minutes",
            "unplanned_offline_minutes", "expected_withdrawals"}
SORT_BY = {("dim_date", "month_label"): "year_month_number", ("dim_date", "day_name"): "day_of_week_number"}
HIDDEN = {"year_month_number", "day_of_week_number"}

GBP = r"\£#,0"
# (table, measure, DAX, format, display folder, description)
MEASURES = [
    ("fact_machine_daily", "Withdrawals", "SUM ( fact_machine_daily[withdrawals] )", "#,0", "Usage", ""),
    ("fact_machine_daily", "Expected Withdrawals", "SUM ( fact_machine_daily[expected_withdrawals] )", "#,0", "Usage",
     "Seasonal baseline: the same hour in each of the previous six weeks (median), scaled to time in service."),
    ("fact_machine_daily", "Cash Dispensed", "SUM ( fact_machine_daily[withdrawal_value_gbp] )", GBP, "Usage", ""),
    ("fact_machine_daily", "Decline Rate %",
     "DIVIDE (\n    SUM ( fact_machine_daily[declined] ),\n"
     "    SUM ( fact_machine_daily[declined] ) + SUM ( fact_machine_daily[withdrawals] )\n)", "0.0%", "Usage",
     "Declined transactions as a share of withdrawal attempts."),
    ("fact_machine_daily", "Card Errors per 100",
     "100 * DIVIDE (\n    SUM ( fact_machine_daily[card_read_errors] ),\n"
     "    SUM ( fact_machine_daily[withdrawals] ) + SUM ( fact_machine_daily[balance_enquiries] )\n"
     "        + SUM ( fact_machine_daily[declined] ) + SUM ( fact_machine_daily[deposits] )\n)", "0.00", "Health",
     "Card-read errors per 100 card insertions."),
    ("fact_machine_daily", "Availability %",
     "1 - DIVIDE (\n    SUM ( fact_machine_daily[unplanned_offline_minutes] ),\n"
     "    COUNTROWS ( fact_machine_daily ) * 1440\n)", "0.00%", "Health",
     "Share of machine-time not in an unplanned outage (CIT visits are planned and excluded)."),
    ("fact_machine_daily", "Unplanned Outage Hours", "SUM ( fact_machine_daily[unplanned_offline_minutes] ) / 60",
     "#,0", "Health", ""),
    ("fact_machine_daily", "Critical Faults", "SUM ( fact_machine_daily[critical_faults] )", "#,0", "Health", ""),
    ("fact_machine_daily", "Note Jams", "SUM ( fact_machine_daily[note_jams] )", "#,0", "Health", ""),
    ("fact_machine_daily", "Cash-outs", "SUM ( fact_machine_daily[cash_outs] )", "#,0", "Health",
     "Times a machine ran out of £20 notes."),
    ("fact_machine_daily", "End-of-day Cash", "SUM ( fact_machine_daily[end_of_day_cash_gbp] )", GBP, "Cash", ""),
    ("alerts", "Alerts", "COUNTROWS ( alerts )", "#,0", "Alerts", "Alerts raised by the layered detectors."),
    ("alerts", "Alerts on Planted Incidents",
     "CALCULATE ( [Alerts], NOT ISBLANK ( alerts[planted_incident_id] ) )", "#,0", "Alerts",
     "Alerts that match one of the six incidents in the answer key."),
]

RELATIONSHIPS = [  # (from table, from column, to table, to column)
    ("dim_machine", "site_id", "dim_site", "site_id"),
    ("fact_machine_daily", "machine_id", "dim_machine", "machine_id"),
    ("fact_machine_daily", "date", "dim_date", "date"),
    ("fact_device_events", "machine_id", "dim_machine", "machine_id"),
    ("fact_device_events", "date", "dim_date", "date"),
    ("fact_device_events", "code", "dim_event_code", "code"),
    ("fact_replenishments", "machine_id", "dim_machine", "machine_id"),
    ("fact_replenishments", "date", "dim_date", "date"),
    ("alerts", "machine_id", "dim_machine", "machine_id"),
    ("alerts", "raised_date", "dim_date", "date"),
    ("model_card_errors", "date", "dim_date", "date"),
]


def tmdl_name(name: str) -> str:
    return f"'{name}'" if any(c in name for c in " %().-/&") else name


def indent_block(text: str, tabs: int) -> str:
    return "\n".join("\t" * tabs + line if line else "" for line in text.splitlines())


def column_types(table: str) -> list[tuple[str, str]]:
    con = duckdb.connect()
    path = (ROOT / "data" / "gold" / f"{table}.parquet").as_posix()
    return [(n, t) for n, t, *_ in con.execute(f"describe select * from '{path}'").fetchall()]


def table_tmdl(table: str) -> str:
    cols = column_types(table)
    lines = [f"table {table}", f"\tlineageTag: {guid(table)}"]
    if table == "dim_date":
        lines.append("\tdataCategory: Time")
    lines.append("")
    for t, m, dax, fmt, folder, desc in MEASURES:
        if t != table:
            continue
        if desc:
            lines.append(f"\t/// {desc}")
        if "\n" in dax:
            lines += [f"\tmeasure {tmdl_name(m)} =", indent_block(dax, 3)]
        else:
            lines.append(f"\tmeasure {tmdl_name(m)} = {dax}")
        lines += [f"\t\tformatString: {fmt}", f"\t\tdisplayFolder: {folder}",
                  f"\t\tlineageTag: {guid(table, 'measure', m)}", ""]
    for name, dtype in cols:
        tm_type = TYPE_MAP[dtype][0]
        lines += [f"\tcolumn {name}", f"\t\tdataType: {tm_type}"]
        if table == "dim_date" and name == "date":
            lines.append("\t\tisKey")
        if name in PERCENT:
            lines.append("\t\tformatString: 0.00%")
        elif name in MONEY:
            lines.append(f"\t\tformatString: {GBP}")
        elif dtype == "DATE":
            lines.append("\t\tformatString: dd mmm yyyy")
        elif dtype == "TIMESTAMP":
            lines.append("\t\tformatString: dd mmm yyyy hh:nn")
        elif tm_type == "int64":
            lines.append("\t\tformatString: 0")
        if name in HIDDEN:
            lines.append("\t\tisHidden")
        lines += [f"\t\tlineageTag: {guid(table, name)}",
                  f"\t\tsummarizeBy: {'sum' if name in SUMMABLE else 'none'}", f"\t\tsourceColumn: {name}"]
        if (table, name) in SORT_BY:
            lines.append(f"\t\tsortByColumn: {SORT_BY[(table, name)]}")
        if dtype == "DATE":
            lines += ["", "\t\tannotation UnderlyingDateTimeDataType = Date"]
        lines += ["", "\t\tannotation SummarizationSetBy = User", ""]
    m_types = ", ".join(f'{{"{n}", {TYPE_MAP[d][1]}}}' for n, d in cols)
    m = ("let\n"
         f'    Source = Parquet.Document(File.Contents(DataFolder & "{table}.parquet")),\n'
         f"    Typed = Table.TransformColumnTypes(Source, {{{m_types}}})\n"
         "in\n    Typed")
    lines += [f"\tpartition {table} = m", "\t\tmode: import", "\t\tsource =", indent_block(m, 4), "",
              "\tannotation PBI_ResultType = Table", ""]
    return "\n".join(lines)


def build_semantic_model(data_folder: str) -> None:
    if SM.exists():
        shutil.rmtree(SM)
    write_json(SM / "definition.pbism", {
        "$schema": f"{SCHEMA}/item/semanticModel/definitionProperties/1.0.0/schema.json",
        "version": "4.0", "settings": {}})
    write_json(SM / ".platform", {
        "$schema": f"{SCHEMA}/gitIntegration/platformProperties/2.0.0/schema.json",
        "metadata": {"type": "SemanticModel", "displayName": NAME},
        "config": {"version": "2.0", "logicalId": guid("semanticmodel")}})
    d = SM / "definition"
    write(d / "database.tmdl", "database\n\tcompatibilityLevel: 1567\n")
    model = ["model Model", "\tculture: en-GB", "\tdefaultPowerBIDataSourceVersion: powerBI_V3",
             "\tsourceQueryCulture: en-GB", "\tdataAccessOptions", "\t\tlegacyRedirects", "\t\treturnErrorValuesAsNull",
             "", "annotation __PBI_TimeIntelligenceEnabled = 0", "",
             "annotation PBI_QueryOrder = " + json.dumps(["DataFolder"] + TABLES, separators=(",", ":")), ""] \
        + [f"ref table {t}" for t in TABLES]
    write(d / "model.tmdl", "\n".join(model) + "\n")
    folder = data_folder.replace('"', '""')
    write(d / "expressions.tmdl",
          "/// Folder holding the gold Parquet files (data/gold). Change it in Power BI Desktop under\n"
          "/// Transform data > Edit parameters, or run scripts/build_pbip.py --data-folder.\n"
          f'expression DataFolder = "{folder}" meta [IsParameterQuery = true, Type = "Text", '
          "IsParameterQueryRequired = true]\n"
          f"\tlineageTag: {guid('DataFolder')}\n\n\tannotation PBI_ResultType = Text\n")
    for t in TABLES:
        write(d / "tables" / f"{t}.tmdl", table_tmdl(t))
    rel = []
    for ft, fc, tt, tc in RELATIONSHIPS:
        rel += [f"relationship {guid('rel', ft, fc, tt, tc)}", f"\tfromColumn: {ft}.{fc}", f"\ttoColumn: {tt}.{tc}", ""]
    write(d / "relationships.tmdl", "\n".join(rel))


# =====================================================================================
# Report (PBIR)
# =====================================================================================

VC_SCHEMA = f"{SCHEMA}/item/report/definition/visualContainer/2.4.0/schema.json"
PAGE_SCHEMA = f"{SCHEMA}/item/report/definition/page/2.0.0/schema.json"
NAVY = "#1F3A5F"
SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac"]
EXPECTED = "#9c9c9c"
MEASURE_HOME = {m: t for t, m, *_ in MEASURES}


def lit(value) -> dict:
    if isinstance(value, bool):
        v = "true" if value else "false"
    elif isinstance(value, int):
        v = f"{value}L"
    elif isinstance(value, float):
        v = f"{value}D"
    else:
        v = "'" + str(value).replace("'", "''") + "'"
    return {"expr": {"Literal": {"Value": v}}}


def col(entity: str, prop: str) -> dict:
    return {"Column": {"Expression": {"SourceRef": {"Entity": entity}}, "Property": prop}}


def field(ref: str) -> dict:
    if ref.startswith("[") and ref.endswith("]"):
        name = ref[1:-1]
        return {"Measure": {"Expression": {"SourceRef": {"Entity": MEASURE_HOME[name]}}, "Property": name}}
    t, c = ref.split(".", 1)
    return col(t, c)


def projection(ref: str, display: str | None = None) -> dict:
    f = field(ref)
    key = next(iter(f))
    entity, prop = f[key]["Expression"]["SourceRef"]["Entity"], f[key]["Property"]
    p = {"field": f, "queryRef": f"{entity}.{prop}", "nativeQueryRef": prop}
    if display:
        p["displayName"] = display
    return p


def categorical_filter(name: str, entity: str, prop: str, values: list[str], how: str | None = None,
                       negate: bool = False) -> dict:
    cond = {"In": {"Expressions": [{"Column": {"Expression": {"SourceRef": {"Source": "t"}}, "Property": prop}}],
                   "Values": [[{"Literal": {"Value": "'" + v + "'"}}] for v in values]}}
    if negate:
        cond = {"Not": {"Expression": cond}}
    f = {"name": name, "field": col(entity, prop), "type": "Categorical",
         "filter": {"Version": 2, "From": [{"Name": "t", "Entity": entity, "Type": 0}], "Where": [{"Condition": cond}]}}
    if how:
        f["howCreated"] = how
    return f


class Page:
    def __init__(self, name: str, display: str):
        self.name, self.display, self.visuals = name, display, []
        self.extra: dict = {}

    def add(self, vid, visual_type, x, y, w, h, roles=None, title=None, sort=None, objects=None, container=None,
            colors=None, filters=None, subtitle=None):
        objects = dict(objects or {})
        if roles and visual_type not in ("card", "slicer", "tableEx"):
            if colors:
                objects["dataPoint"] = [{"properties": {"fill": {"solid": {"color": lit(c)}}},
                                         "selector": {"metadata": projection(ref)["queryRef"]}}
                                        for ref, c in colors.items()]
            objects.setdefault("legend", [{"properties": {"showTitle": lit(False)}}])
        visual: dict = {"visualType": visual_type}
        if roles:
            visual["query"] = {"queryState": {
                role: {"projections": [projection(*f) if isinstance(f, tuple) else projection(f) for f in fields]}
                for role, fields in roles.items()}}
            if sort:
                visual["query"]["sortDefinition"] = {"sort": [{"field": field(sort[0]), "direction": sort[1]}],
                                                     "isDefaultSort": False}
        if objects:
            visual["objects"] = objects
        vco = dict(container or {})
        if title is not None:
            vco["title"] = [{"properties": {"show": lit(True), "text": lit(title), "fontSize": lit(11),
                                            "fontColor": {"solid": {"color": lit(NAVY)}}}}]
        if subtitle is not None:
            vco["subTitle"] = [{"properties": {"show": lit(True), "text": lit(subtitle), "fontSize": lit(9),
                                               "fontColor": {"solid": {"color": lit("#5C6B7A")}}}}]
        if vco:
            visual["visualContainerObjects"] = vco
        visual["drillFilterOtherVisuals"] = True
        c = {"$schema": VC_SCHEMA, "name": vid,
             "position": {"x": x, "y": y, "z": len(self.visuals) * 1000, "height": h, "width": w,
                          "tabOrder": len(self.visuals) * 1000},
             "visual": visual}
        if filters:
            c["filterConfig"] = {"filters": filters}
        self.visuals.append(c)

    def header(self, title: str, subtitle: str):
        self.add(f"{self.name}_header", "textbox", 24, 12, 660, 64,
                 container={"background": [{"properties": {"show": lit(False)}}]},
                 objects={"general": [{"properties": {"paragraphs": [
                     {"textRuns": [{"value": title, "textStyle": {"fontWeight": "bold", "fontSize": "20pt",
                                                                  "color": NAVY}}]},
                     {"textRuns": [{"value": subtitle, "textStyle": {"fontSize": "10pt", "color": "#5C6B7A"}}]},
                 ]}}]})

    def cards(self, refs, y=92, h=96):
        n, gap, x0, total = len(refs), 12, 24, 1232
        w = (total - gap * (n - 1)) // n
        for i, (ref, label) in enumerate(refs):
            self.add(f"{self.name}_card{i}", "card", x0 + i * (w + gap), y, w, h, roles={"Values": [(ref, label)]},
                     title=label, objects={"labels": [{"properties": {"fontSize": lit(24), "labelDisplayUnits": lit(1.0),
                                                                     "color": {"solid": {"color": lit(NAVY)}}}}],
                                           "categoryLabels": [{"properties": {"show": lit(False)}}]})

    def slicer(self, vid, ref, label, x, w, mode="Dropdown"):
        self.add(vid, "slicer", x, 16, w, 56, roles={"Values": [ref]}, title=label,
                 objects={"data": [{"properties": {"mode": lit(mode)}}], "header": [{"properties": {"show": lit(False)}}]})


INTERESTING_EVENTS = ["info", "status"]   # excluded from the machine event list


def build_pages() -> list[Page]:
    pages = []

    # ---- 1. Fleet Health ------------------------------------------------------------------
    p = Page("fleet", "Fleet Health")
    p.header("Fleet health", "Banky McBankface · 137 ATMs at 57 sites · Dec 2025 to Nov 2026 (synthetic data)")
    p.slicer("fleet_slicer_date", "dim_date.date", "Date", 700, 220, mode="Between")
    p.slicer("fleet_slicer_region", "dim_site.region", "Region", 932, 150)
    p.slicer("fleet_slicer_model", "dim_machine.model", "Model", 1094, 162)
    p.cards([("[Availability %]", "Fleet availability"), ("[Unplanned Outage Hours]", "Unplanned outage hours"),
             ("[Withdrawals]", "Withdrawals"), ("[Cash Dispensed]", "Cash dispensed"),
             ("[Alerts]", "Alerts raised"), ("[Cash-outs]", "Cash-outs")])
    p.add("fleet_map", "azureMap", 24, 204, 460, 250,
          roles={"Category": ["dim_site.site_name"], "Latitude": ["dim_site.latitude"],
                 "Longitude": ["dim_site.longitude"], "Size": [("[Unplanned Outage Hours]", "Outage hours")]},
          title="Sites: bubble size = unplanned outage hours")
    p.add("fleet_trend", "lineChart", 496, 204, 760, 250,
          roles={"Category": ["dim_date.week_start"], "Y": [("[Availability %]", "Availability")]},
          title="Fleet availability by week", sort=("dim_date.week_start", "Ascending"),
          colors={"[Availability %]": SERIES[0]})
    p.add("fleet_alerts", "tableEx", 24, 466, 820, 240,
          roles={"Values": [("alerts.raised_utc", "Raised"), ("alerts.detector", "Detector"),
                            ("alerts.scope_id", "Machine / site / model"), ("alerts.severity", "Severity"),
                            ("alerts.message", "What to check"), ("alerts.planted_incident_id", "Planted")]},
          title="Alerts", sort=("alerts.raised_utc", "Ascending"))
    p.add("fleet_by_model", "clusteredBarChart", 856, 466, 400, 240,
          roles={"Category": ["dim_machine.model"], "Y": [("[Card Errors per 100]", "Card errors per 100")]},
          title="Card-read errors per 100 insertions, by model", sort=("dim_machine.model", "Ascending"),
          colors={"[Card Errors per 100]": SERIES[0]})
    pages.append(p)

    # ---- 2. Machine detail (drill-through) ------------------------------------------------------
    p = Page("machine", "Machine detail")
    p.header("Machine detail", "Drill through from any machine: right-click it > Drill through > Machine detail")
    p.slicer("machine_slicer_date", "dim_date.date", "Date", 700, 220, mode="Between")
    p.add("machine_label", "card", 932, 16, 324, 56, roles={"Values": [("dim_machine.machine_label", "Machine")]},
          objects={"labels": [{"properties": {"fontSize": lit(12), "color": {"solid": {"color": lit(NAVY)}}}}],
                   "categoryLabels": [{"properties": {"show": lit(False)}}]})
    p.cards([("[Availability %]", "Availability"), ("[Withdrawals]", "Withdrawals"),
             ("[Decline Rate %]", "Decline rate"), ("[Note Jams]", "Note jams"),
             ("[Critical Faults]", "Critical faults"), ("[Alerts]", "Alerts")])
    p.add("machine_usage", "lineChart", 24, 204, 760, 250,
          roles={"Category": ["dim_date.date"], "Y": [("[Withdrawals]", "Actual"), ("[Expected Withdrawals]", "Expected")]},
          title="Withdrawals per day: actual vs expected (seasonal baseline)", sort=("dim_date.date", "Ascending"),
          colors={"[Withdrawals]": SERIES[0], "[Expected Withdrawals]": EXPECTED})
    p.add("machine_cash", "lineChart", 796, 204, 460, 250,
          roles={"Category": ["dim_date.date"], "Y": [("[End-of-day Cash]", "Cash at end of day")]},
          title="Cash in the machine at the end of each day", sort=("dim_date.date", "Ascending"),
          colors={"[End-of-day Cash]": SERIES[0]})
    p.add("machine_events", "tableEx", 24, 466, 640, 240,
          roles={"Values": [("fact_device_events.event_utc", "Time (UTC)"), ("fact_device_events.code", "Code"),
                            ("dim_event_code.description", "Event"), ("dim_event_code.severity", "Severity"),
                            ("fact_device_events.cassette", "Cassette")]},
          title="Faults and warnings", sort=("fact_device_events.event_utc", "Descending"),
          filters=[categorical_filter("machine_events_sev", "dim_event_code", "severity", INTERESTING_EVENTS,
                                      negate=True)])
    p.add("machine_alerts", "tableEx", 676, 466, 580, 240,
          roles={"Values": [("alerts.raised_utc", "Raised"), ("alerts.detector", "Detector"),
                            ("alerts.message", "What to check")]},
          title="Alerts on this machine", sort=("alerts.raised_utc", "Ascending"))
    # drill-through: the page opens filtered to the machine you drilled from (preset to the cash-out machine)
    p.extra = {
        "filterConfig": {"filters": [categorical_filter("drill_machine", "dim_machine", "machine_id", ["ATM-0087"],
                                                        how="Drillthrough")]},
        "pageBinding": {"name": "machine_drillthrough", "type": "Drillthrough",
                        "parameters": [{"name": "machine_param", "boundFilter": "drill_machine",
                                        "fieldExpr": col("dim_machine", "machine_id")}]},
    }
    pages.append(p)
    return pages


THEME = {
    "name": "Fleet Health",
    "dataColors": SERIES,
    "background": "#FFFFFF", "foreground": "#1F2933", "tableAccent": NAVY,
    "good": "#008a17", "neutral": "#f2a600", "bad": "#ec4647",
    "textClasses": {
        "title": {"fontFace": "Segoe UI Semibold", "fontSize": 11, "color": NAVY},
        "label": {"fontFace": "Segoe UI", "fontSize": 9, "color": "#3E4C59"},
        "callout": {"fontFace": "Segoe UI Semibold", "fontSize": 24, "color": NAVY},
    },
    "visualStyles": {"page": {"*": {"background": [{"color": {"solid": {"color": "#F5F7FA"}}, "transparency": 0}]}},
                     "*": {"*": {"background": [{"show": True, "color": {"solid": {"color": "#FFFFFF"}}}],
                                 "border": [{"show": True, "color": {"solid": {"color": "#E1E6EB"}}, "radius": 6}]}}},
}


def build_report() -> None:
    if RP.exists():
        shutil.rmtree(RP)
    write_json(RP / ".platform", {
        "$schema": f"{SCHEMA}/gitIntegration/platformProperties/2.0.0/schema.json",
        "metadata": {"type": "Report", "displayName": NAME},
        "config": {"version": "2.0", "logicalId": guid("report")}})
    write_json(RP / "definition.pbir", {
        "$schema": f"{SCHEMA}/item/report/definitionProperties/2.0.0/schema.json",
        "version": "4.0", "datasetReference": {"byPath": {"path": f"../{NAME}.SemanticModel"}}})
    theme_file = "FleetHealthTheme.json"
    write_json(RP / "StaticResources" / "RegisteredResources" / theme_file, THEME)
    d = RP / "definition"
    write_json(d / "version.json", {"$schema": f"{SCHEMA}/item/report/definition/versionMetadata/1.0.0/schema.json",
                                    "version": "2.0.0"})
    write_json(d / "report.json", {
        "$schema": f"{SCHEMA}/item/report/definition/report/1.0.0/schema.json",
        "themeCollection": {"customTheme": {"name": theme_file, "reportVersionAtImport": "5.61",
                                            "type": "RegisteredResources"}},
        "layoutOptimization": "None",
        "resourcePackages": [{"name": "RegisteredResources", "type": "RegisteredResources",
                              "items": [{"name": theme_file, "path": theme_file, "type": "CustomTheme"}]}],
        "settings": {"useStylableVisualContainerHeader": True, "exportDataMode": "AllowSummarized",
                     "defaultDrillFilterOtherVisuals": True, "allowChangeFilterTypes": True,
                     "useEnhancedTooltips": True},
    })
    pages = build_pages()
    write_json(d / "pages" / "pages.json", {
        "$schema": f"{SCHEMA}/item/report/definition/pagesMetadata/1.0.0/schema.json",
        "pageOrder": [p.name for p in pages], "activePageName": pages[0].name})
    for p in pages:
        write_json(d / "pages" / p.name / "page.json", {
            "$schema": PAGE_SCHEMA, "name": p.name, "displayName": p.display,
            "displayOption": "FitToPage", "height": 720, "width": 1280, **p.extra})
        for v in p.visuals:
            write_json(d / "pages" / p.name / "visuals" / v["name"] / "visual.json", v)


def build_pbip() -> None:
    write_json(ROOT / f"{NAME}.pbip", {
        "$schema": f"{SCHEMA}/pbip/pbipProperties/1.0.0/schema.json",
        "version": "1.0", "artifacts": [{"report": {"path": f"{NAME}.Report"}}],
        "settings": {"enableAutoRecovery": True}})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-folder", default=str(ROOT / "data" / "gold") + "\\",
                    help="absolute folder with the gold Parquet files, ending in a backslash")
    args = ap.parse_args()
    folder = args.data_folder if args.data_folder.endswith(("\\", "/")) else args.data_folder + "\\"
    build_semantic_model(folder)
    build_report()
    build_pbip()
    pages = build_pages()
    print(f"Wrote {NAME}.pbip: {len(TABLES)} tables, {len(MEASURES)} measures, {len(RELATIONSHIPS)} relationships, "
          f"{len(pages)} pages, {sum(len(p.visuals) for p in pages)} visuals. DataFolder = {folder}")


if __name__ == "__main__":
    main()
