-- =============================================================================================
-- GOLD: what the Power BI report and the notebooks read. Daily per machine, plus the alerts,
-- site incidents and answer key. Exported to data/gold/*.parquet by build.py.
-- Needs silver.* and the detect.* tables written by the detection step.
-- =============================================================================================
create schema if not exists gold;

create or replace table gold.dim_site as
select s.*, count(m.machine_id) as machines
from silver.sites s
left join silver.machines m using (site_id)
group by all
order by site_id;

create or replace table gold.dim_machine as
select m.machine_id, m.site_id, s.site_name, s.site_type, s.town, s.region, m.position, m.model, m.kind,
       m.firmware_at_start, m.install_date, m.cit_cycle_days,
       m.machine_id || ' · ' || s.site_name as machine_label
from silver.machines m
join silver.sites s using (site_id)
order by m.machine_id;

create or replace table gold.dim_event_code as
select * from silver.event_codes order by code;

create or replace table gold.dim_date as
select d::date as date,
       year(d) as year, month(d) as month_number, strftime(d, '%b %Y') as month_label,
       year(d) * 100 + month(d) as year_month_number,
       date_trunc('week', d)::date as week_start,
       strftime(d, '%a') as day_name, isodow(d) as day_of_week_number,
       d::date in (date '2025-12-25', date '2025-12-26', date '2026-01-01', date '2026-01-02', date '2026-04-03',
                   date '2026-04-06', date '2026-05-04', date '2026-05-25', date '2026-08-31') as is_bank_holiday
from generate_series(timestamp '2025-12-01', timestamp '2026-11-30', interval 1 day) t(d);

create or replace table gold.fact_machine_daily as
with tx as (
    select machine_id, hour_utc::date as date,
           count(*) filter (where is_reported) as reported_hours,
           sum(withdrawals)::bigint as withdrawals, sum(withdrawal_value_gbp)::bigint as withdrawal_value_gbp,
           sum(balance_enquiries)::bigint as balance_enquiries, sum(declined)::bigint as declined,
           sum(deposits)::bigint as deposits, sum(deposit_value_gbp)::bigint as deposit_value_gbp,
           sum(card_read_errors)::bigint as card_read_errors,
           sum(offline_minutes) as offline_minutes, sum(unplanned_offline_minutes) as unplanned_offline_minutes
    from silver.transactions_hourly
    group by all
),
cash as (
    select machine_id, hour_utc::date as date, min(cash_gbp) as min_cash_gbp,
           arg_max(cash_gbp, hour_utc) as end_of_day_cash_gbp
    from silver.cash_levels_hourly
    group by all
),
ev as (
    select machine_id, event_utc::date as date,
           count(*) filter (where code in ('W-DSP-03', 'E-DSP-04')) as note_jams,
           count(*) filter (where severity = 'critical') as critical_faults,
           count(*) filter (where code = 'E-CSH-00') as cash_outs
    from silver.device_events
    group by all
)
select tx.machine_id, tx.date, tx.reported_hours,
       tx.withdrawals, tx.withdrawal_value_gbp, tx.balance_enquiries, tx.declined, tx.deposits,
       tx.deposit_value_gbp, tx.card_read_errors,
       coalesce(ev.note_jams, 0) as note_jams, coalesce(ev.critical_faults, 0) as critical_faults,
       coalesce(ev.cash_outs, 0) as cash_outs,
       round(tx.offline_minutes, 1) as offline_minutes,
       round(tx.unplanned_offline_minutes, 1) as unplanned_offline_minutes,
       round(1 - tx.unplanned_offline_minutes / 1440.0, 5) as availability,
       cash.min_cash_gbp, cash.end_of_day_cash_gbp,
       round(s.expected_withdrawals, 1) as expected_withdrawals,
       round(s.volume_ratio, 4) as volume_ratio, round(s.volume_z, 2) as volume_z,
       round(s.decline_rate, 4) as decline_rate, round(s.decline_z, 2) as decline_z,
       round(s.jam_z, 2) as jam_z, round(s.if_score, 4) as isolation_forest_score
from tx
left join cash using (machine_id, date)
left join ev using (machine_id, date)
left join detect.daily_scores s on s.machine_id = tx.machine_id and s.day::date = tx.date
order by tx.machine_id, tx.date;

create or replace table gold.fact_device_events as
select e.msg_id as event_id, e.machine_id, e.event_utc, e.event_utc::date as date, e.code, e.code_raw,
       e.severity, e.component, e.reason, e.cassette, e.firmware_version, e.delivery_delay_s
from silver.device_events e
order by e.event_utc;

create or replace table gold.fact_replenishments as
select visit_id, machine_id, crew_id, arrived_utc, arrived_utc::date as date, emergency,
       20 * (notes_found_c1 + notes_found_c2) + 10 * notes_found_c3 as cash_found_gbp, loaded_gbp
from silver.replenishments
order by arrived_utc;

create or replace table gold.model_card_errors as
select model, day::date as date, card_error_rate, usual_rate, fleet_rate, rise, fleet_rise, z
from detect.model_drift
order by model, date;

create or replace table gold.site_incidents as
select row_number() over (order by start_utc) as site_incident_no, *
from detect.site_incidents;

create or replace table gold.alerts as
select alert_id, detector, layer, scope_type, scope_id, machine_id, site_id, start_utc, end_utc, raised_utc,
       raised_utc::date as raised_date, metric, observed, expected, round(score, 2) as score, severity, message,
       incident_id as planted_incident_id
from detect.alerts
order by raised_utc;

create or replace table gold.known_anomalies as
select * from detect.answer_key order by incident_id;
