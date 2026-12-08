-- =============================================================================================
-- SILVER: typed, de-duplicated, clock-corrected telemetry. One table per business entity.
-- {{BRONZE}} is replaced with the bronze folder by build.py.
-- =============================================================================================
create schema if not exists silver;

-- ---- reference data ---------------------------------------------------------------------------
create or replace table silver.sites as
select site_id, site_name, town, region, site_type,
       latitude::double as latitude, longitude::double as longitude,
       open_hour_local::int as open_hour_local, close_hour_local::int as close_hour_local
from read_csv('{{BRONZE}}/sites.csv', header = true);

create or replace table silver.machines as
select machine_id, site_id, position::int as position, model, kind, firmware as firmware_at_start,
       install_date::date as install_date, cit_cycle_days::int as cit_cycle_days
from read_csv('{{BRONZE}}/machines.csv', header = true);

-- The code list, plus one catch-all row so codes the firmware sends without documenting them
-- keep their events (flagged) instead of being dropped by an inner join.
create or replace table silver.event_codes as
select code, description, severity, component, takes_out_of_service::boolean as takes_out_of_service,
       true as is_documented
from read_csv('{{BRONZE}}/event_codes.csv', header = true)
union all
select 'UNKNOWN', 'Code not in the code list', 'unknown', 'unknown', false, false;

-- British Summer Time, as UTC instants and as UK wall-clock times.
create or replace table silver.bst_periods as
select timestamp '2026-03-29 01:00' as start_utc, timestamp '2026-10-25 01:00' as end_utc,
       timestamp '2026-03-29 02:00' as start_local, timestamp '2026-10-25 02:00' as end_local;

-- ---- device events ----------------------------------------------------------------------------
-- 1. Retransmitted messages share a msg_id: keep the first one received.
-- 2. The Kestrel D2 firmware stamps events in UK local time, not UTC: during BST its clock
--    reads an hour ahead, so take the hour off.
-- 3. Order by device time (the file is in arrival order, and a network outage delivers a
--    backlog hours late).
create or replace table silver.device_events as
with raw as (
    select msg_id, machine_id, seq::int as seq, device_ts::timestamp as device_ts,
           received_utc::timestamp as received_utc, code, detail::json as detail
    from read_json('{{BRONZE}}/device_events.jsonl.gz', format = 'newline_delimited',
                   columns = {msg_id: 'varchar', machine_id: 'varchar', seq: 'int', device_ts: 'varchar',
                              received_utc: 'varchar', code: 'varchar', detail: 'json'})
),
dedup as (
    select * from raw
    qualify row_number() over (partition by msg_id order by received_utc) = 1
),
fixed as (
    select d.*, m.model,
           case when m.model = 'Kestrel D2' and d.device_ts >= b.start_local and d.device_ts < b.end_local
                then d.device_ts - interval 1 hour else d.device_ts end as event_utc
    from dedup d
    join silver.machines m using (machine_id)
    cross join silver.bst_periods b
)
select f.msg_id, f.machine_id, f.model, f.seq, f.event_utc, f.received_utc,
       datediff('second', f.event_utc, f.received_utc) as delivery_delay_s,
       f.code as code_raw,
       coalesce(c.code, 'UNKNOWN') as code,
       coalesce(c.severity, 'unknown') as severity,
       coalesce(c.component, 'unknown') as component,
       coalesce(c.is_documented, false) as is_documented,
       json_extract_string(f.detail, '$.reason') as reason,
       try_cast(json_extract_string(f.detail, '$.cassette') as int) as cassette,
       json_extract_string(f.detail, '$.version') as firmware_version
from fixed f
left join silver.event_codes c on c.code = f.code
order by f.machine_id, f.event_utc, f.seq;

-- ---- availability -----------------------------------------------------------------------------
-- Uptime is derived from the status events: each out-of-service event opens an interval that the
-- next back-in-service event closes. Supervisor mode (a CIT visit) is planned downtime.
create or replace table silver.status_intervals as
with s as (
    select machine_id, event_utc, seq, code, reason,
           case when code in ('S-OOS', 'S-INS') then 'fault' else 'planned' end as kind
    from silver.device_events
    where code in ('S-OOS', 'S-INS', 'I-SUP-01', 'I-SUP-02')
),
paired as (
    select *, lead(event_utc) over w as next_utc, lead(code) over w as next_code
    from s
    window w as (partition by machine_id, kind order by event_utc, seq)
)
select machine_id,
       event_utc as start_utc,
       least(coalesce(next_utc, timestamp '2026-12-01'), timestamp '2026-12-01') as end_utc,
       case when code = 'I-SUP-01' then 'I-SUP-01' else coalesce(reason, 'UNKNOWN') end as reason_code,
       code = 'I-SUP-01' as is_planned
from paired
where (code = 'S-OOS' and coalesce(next_code, 'S-INS') = 'S-INS')
   or (code = 'I-SUP-01' and coalesce(next_code, 'I-SUP-02') = 'I-SUP-02');

-- Minutes out of service per machine and hour (an interval can span several hours).
create or replace table silver.offline_hourly as
with hours as (
    select i.machine_id, i.reason_code, i.is_planned, i.start_utc, i.end_utc,
           unnest(generate_series(date_trunc('hour', i.start_utc), i.end_utc, interval 1 hour)) as hour_utc
    from silver.status_intervals i
)
select machine_id, hour_utc,
       least(60, sum(datediff('second', greatest(start_utc, hour_utc), least(end_utc, hour_utc + interval 1 hour))) / 60.0)
           as offline_minutes,
       least(60, sum(case when is_planned then 0 else datediff('second', greatest(start_utc, hour_utc),
                least(end_utc, hour_utc + interval 1 hour)) end) / 60.0) as unplanned_offline_minutes
from hours
where hour_utc < end_utc and hour_utc < timestamp '2026-12-01'
group by all;

-- ---- hourly counters --------------------------------------------------------------------------
-- A full machine x hour grid, so an hour the host never received stays NULL (unknown) and is
-- never mistaken for an hour with no customers.
create or replace table silver.hour_grid as
select m.machine_id, h.hour_utc
from silver.machines m
cross join (select unnest(generate_series(timestamp '2025-12-01', timestamp '2026-11-30 23:00',
                                          interval 1 hour)) as hour_utc) h;

create or replace table silver.transactions_hourly as
with t as (
    select machine_id, replace(replace(hour_utc, 'T', ' '), 'Z', '')::timestamp as hour_utc, withdrawals::int as withdrawals,
           withdrawal_value_gbp::int as withdrawal_value_gbp, balance_enquiries::int as balance_enquiries,
           declined::int as declined, deposits::int as deposits, deposit_value_gbp::int as deposit_value_gbp,
           card_read_errors::int as card_read_errors
    from read_csv('{{BRONZE}}/transactions_hourly.csv.gz', header = true,
                  types = {'hour_utc': 'VARCHAR'})
)
select g.machine_id, g.hour_utc, t.withdrawals is not null as is_reported,
       t.withdrawals, t.withdrawal_value_gbp, t.balance_enquiries, t.declined, t.deposits, t.deposit_value_gbp,
       t.card_read_errors,
       coalesce(o.offline_minutes, 0) as offline_minutes,
       coalesce(o.unplanned_offline_minutes, 0) as unplanned_offline_minutes
from silver.hour_grid g
left join t using (machine_id, hour_utc)
left join silver.offline_hourly o using (machine_id, hour_utc)
order by g.machine_id, g.hour_utc;

create or replace table silver.cash_levels_hourly as
select machine_id, replace(replace(hour_utc, 'T', ' '), 'Z', '')::timestamp as hour_utc,
       c1_notes_20::int as c1_notes_20, c2_notes_20::int as c2_notes_20, c3_notes_10::int as c3_notes_10,
       20 * (c1_notes_20 + c2_notes_20) + 10 * c3_notes_10 as cash_gbp
from read_csv('{{BRONZE}}/cash_levels_hourly.csv.gz', header = true, types = {'hour_utc': 'VARCHAR'})
order by machine_id, hour_utc;

-- ---- cash-in-transit visits ------------------------------------------------------------------
create or replace table silver.replenishments as
select visit_id, machine_id, crew_id, arrived_utc::timestamp as arrived_utc, emergency::boolean as emergency,
       notes_found_c1::int as notes_found_c1, notes_found_c2::int as notes_found_c2,
       notes_found_c3::int as notes_found_c3, notes_loaded_c1::int as notes_loaded_c1,
       notes_loaded_c2::int as notes_loaded_c2, notes_loaded_c3::int as notes_loaded_c3,
       20 * (notes_loaded_c1 + notes_loaded_c2) + 10 * notes_loaded_c3 as loaded_gbp
from read_csv('{{BRONZE}}/replenishments.csv', header = true)
order by arrived_utc;
