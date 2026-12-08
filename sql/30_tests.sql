-- =============================================================================================
-- DATA TESTS. Each query returns the rows that break a rule; build.py fails if any returns rows.
-- Format: a "-- test: <name>" line, then one query ending in a semicolon.
-- =============================================================================================

-- test: fleet size is 57 sites and 137 machines
select * from (select (select count(*) from silver.sites) as sites, (select count(*) from silver.machines) as machines)
where sites <> 57 or machines <> 137;

-- test: every site has at least one machine
select s.site_id from silver.sites s left join silver.machines m using (site_id) where m.machine_id is null;

-- test: retransmitted events removed (msg_id unique in silver)
select msg_id from silver.device_events group by msg_id having count(*) > 1;

-- test: every event belongs to a known machine
select e.msg_id from silver.device_events e left join silver.machines m using (machine_id) where m.machine_id is null;

-- test: undocumented event codes are kept but flagged, and stay under 0.5% of events
select * from (select count(*) filter (where not is_documented) as unknown, count(*) as total from silver.device_events)
where unknown * 1.0 / total > 0.005 or unknown = 0;

-- test: D2 clock fixed: every supervisor-mode event is within 5 minutes of a CIT visit
select e.machine_id, e.model, e.event_utc
from silver.device_events e
where e.code = 'I-SUP-01'
  and not exists (select 1 from silver.replenishments r
                  where r.machine_id = e.machine_id and abs(datediff('second', r.arrived_utc, e.event_utc)) <= 300);

-- test: hourly grid is complete (137 machines x 8,760 hours)
select count(*) from silver.transactions_hourly having count(*) <> 137 * 8760;

-- test: hours lost to comms gaps stay NULL, and are under 1% of the grid
select * from (select count(*) filter (where not is_reported) as missing, count(*) as total,
                      count(*) filter (where not is_reported and withdrawals is not null) as filled
               from silver.transactions_hourly)
where missing * 1.0 / total > 0.01 or filled > 0;

-- test: no negative counters
select machine_id, hour_utc from silver.transactions_hourly
where least(withdrawals, withdrawal_value_gbp, balance_enquiries, declined, deposits, card_read_errors) < 0;

-- test: status intervals end after they start
select * from silver.status_intervals where end_utc <= start_utc;

-- test: offline minutes per hour between 0 and 60
select * from silver.transactions_hourly where offline_minutes not between 0 and 60;

-- test: cassettes never negative or over capacity
select c.* from silver.cash_levels_hourly c join silver.machines m using (machine_id)
where least(c1_notes_20, c2_notes_20, c3_notes_10) < 0 or greatest(c1_notes_20, c2_notes_20) > 2500 or c3_notes_10 > 2000;

-- test: cash reconciles: on dispensers, the fall in the cassettes equals the value dispensed
with c as (
    select c.machine_id, c.hour_utc, c.c1_notes_20 + c.c2_notes_20 as n20, c.c3_notes_10 as n10,
           lag(c.c1_notes_20 + c.c2_notes_20) over w as prev20, lag(c.c3_notes_10) over w as prev10,
           lag(c.hour_utc) over w as prev_hour
    from silver.cash_levels_hourly c
    window w as (partition by c.machine_id order by c.hour_utc)
)
select c.machine_id, c.hour_utc, 20 * (prev20 - n20) + 10 * (prev10 - n10) as cash_out_gbp, t.withdrawal_value_gbp
from c
join silver.transactions_hourly t using (machine_id, hour_utc)
join silver.machines m using (machine_id)
where m.kind = 'cash dispenser'
  and c.prev_hour = c.hour_utc - interval 1 hour
  and not exists (select 1 from silver.replenishments r where r.machine_id = c.machine_id
                  and r.arrived_utc between c.hour_utc - interval 2 hour and c.hour_utc + interval 1 hour)
  and 20 * (prev20 - n20) + 10 * (prev10 - n10) <> t.withdrawal_value_gbp;

-- test: replenishments load no more than the cassettes hold
select * from silver.replenishments where notes_loaded_c1 > 2500 or notes_loaded_c2 > 2500 or notes_loaded_c3 > 2000;

-- test: gold has one row per machine per day
select count(*) from gold.fact_machine_daily having count(*) <> 137 * 365;

-- test: gold withdrawals reconcile to silver
select * from (select (select sum(withdrawals) from silver.transactions_hourly) as s,
                      (select sum(withdrawals) from gold.fact_machine_daily) as g)
where s <> g;

-- test: availability between 0 and 1
select machine_id, date from gold.fact_machine_daily where availability not between 0 and 1;

-- test: alerts are well formed (end after start, raised no earlier than start)
select alert_id from gold.alerts where end_utc <= start_utc or raised_utc < start_utc;

-- test: every alert points at a real machine, site or model
select a.alert_id from gold.alerts a
where (a.scope_type = 'machine' and a.scope_id not in (select machine_id from silver.machines))
   or (a.scope_type = 'site' and a.scope_id not in (select site_id from silver.sites))
   or (a.scope_type = 'model' and a.scope_id not in (select model from silver.machines));

-- test: answer key entities exist
select k.incident_id from gold.known_anomalies k
where (k.scope_type = 'machine' and k.scope_id not in (select machine_id from silver.machines))
   or (k.scope_type = 'site' and k.scope_id not in (select site_id from silver.sites))
   or (k.scope_type = 'model' and k.scope_id not in (select model from silver.machines));
