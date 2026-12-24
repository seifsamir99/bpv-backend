-- Supabase Postgres schema for the BPV app (replaces Google Sheets).
-- Applied idempotently by migrate_sheets_to_supabase.py.
--
-- Conventions:
--  * Date-like fields are TEXT: the sheets stored display strings (e.g.
--    "15/07/2026") and the frontend echoes them verbatim; converting to DATE
--    would change the API JSON.
--  * Tables are deliberately flat/human-readable — the user hand-edits them
--    in the Supabase Table Editor.

-- BPV vouchers: one row per line item (mirrors the old BPV tab).
-- Grouping into vouchers by bpv_no happens in Python.
create table if not exists bpv_line_items (
  id          bigint generated always as identity primary key,
  bpv_no      text not null,
  date        text not null default '',
  type        text not null default 'PDC',   -- PDC | CDC
  sr_no       text not null default '',
  description text not null default '',
  company     text not null default '',
  cheque_no   text not null default '',
  cheque_date text not null default '',
  debit       numeric not null default 0,
  credit      numeric not null default 0,
  project_code text,                         -- /projects site tag (e.g. 'S108'); tagged lines count without review
  purpose     text                           -- supplier | salary | loan | cash (Cheque Writer + BPV form); null on older lines
);
create index if not exists idx_bpv_line_items_bpv_no on bpv_line_items (bpv_no);

create table if not exists pdc_status (
  cheque_no  text primary key,
  status     text not null,
  updated_at timestamptz not null default now()
);

create table if not exists cdc_status (
  cheque_no  text primary key,
  status     text not null,
  updated_at timestamptz not null default now()
);

create table if not exists manual_pdc (
  id          bigint generated always as identity primary key,
  company     text not null default '',
  cheque_no   text not null default '',
  cheque_date text not null default '',
  amount      numeric not null default 0,
  description text not null default '',
  status      text not null default 'Not Released',
  created_at  timestamptz not null default now()
);

-- Cheque Release tracker (/cheque-release, manager link /cheques/<token>):
-- "this cheque has left the bank", flipped only by the manager. Separate from
-- pdc_status / cdc_status on purpose. Keyed by bpv_no + cheque_no (BPV edits
-- re-insert line items, so their ids don't survive); manual PDCs use
-- bpv_no = 'manual:<manual_pdc.id>'. Added by migrate_cheque_release.py.
create table if not exists cheque_release (
  kind        text not null check (kind in ('PDC','CDC')),
  bpv_no      text not null,
  cheque_no   text not null,
  released    boolean not null default false,
  released_at timestamptz,
  updated_at  timestamptz not null default now(),
  primary key (kind, bpv_no, cheque_no)
);

-- Cheque signatures (/cheque-signatures + Dashboard): a row with signed=true
-- means the manager has signed that cheque. Same key as cheque_release. A
-- cheque with no row counts as NOT signed unless it is Released / Cleared /
-- released on the manager's link. Cheques dated before 2026-12-19 were seeded
-- signed. Added by migrate_cheque_signature.py; see directives/cheque_signatures.md.
create table if not exists cheque_signature (
  kind       text not null check (kind in ('PDC','CDC')),
  bpv_no     text not null,
  cheque_no  text not null,
  signed     boolean not null default true,
  signed_at  timestamptz,
  updated_at timestamptz not null default now(),
  primary key (kind, bpv_no, cheque_no)
);
alter table cheque_signature enable row level security;

-- Tokens for links handed outside the office, one per purpose
-- ('cheque_release' = the manager's cheque link). Resetting rotates the token.
create table if not exists public_links (
  purpose    text primary key,
  token      text not null unique,
  created_at timestamptz not null default now()
);

-- Employees: labour + staff unified (was two tabs with different layouts).
-- rate_per_hour / ot_hours are labour-only; deductions is staff-only.
create table if not exists employees (
  id            text primary key,             -- numeric-string employee IDs
  name          text not null,
  designation   text not null default '',
  rate_per_day  numeric not null default 0,
  rate_per_hour numeric not null default 0,
  ot_hours      numeric not null default 0,
  deductions    numeric not null default 0,
  net_salary    numeric not null default 0,
  type          text not null default 'Labour',  -- Labour | Staff
  -- Month-End manual adjustments (current-month values, like ot_hours). These
  -- feed payroll: net = base + ot + bonus - month_end_deduction.
  bonus               numeric not null default 0,
  bonus_reason        text    not null default '',
  month_end_deduction numeric not null default 0,
  deduction_reason    text    not null default '',   -- category (dropdown)
  deduction_note      text    not null default '',    -- free-text why
  -- Unguessable token for the employee's personal check-in link (/checkin/<token>).
  -- Generated once per employee (see time_entries_service.generate_token).
  checkin_token       text    unique,
  -- Whether this employee is one of the site engineers using Time Log
  -- check-in/check-out. Everyone gets a checkin_token, but only flagged
  -- employees show up in the Time Log roster/dropdown.
  time_log_enabled    boolean not null default false,
  -- First day this person's OT is worked out from their check-in / check-out
  -- times (null = never). month_end is filled only for months that start on or
  -- after it. Ahmed Farouk only. Added by migrate_time_log_ot.py.
  time_log_ot_from    date
);

-- Attendance: grid layout, one row per employee per month — mirrors the
-- monthly sheet tabs the user hand-edits. month is 1-12.
-- Day cells hold statuses like Present/Absent/Leave/Off/Sick/Joined/Holiday
-- (or '' = unmarked).
create table if not exists attendance (
  employee_id text not null,
  year        int  not null,
  month       int  not null check (month between 1 and 12),
  type        text not null default 'labour',   -- labour | staff
  name        text not null default '',
  designation text not null default '',
  day1  text not null default '',
  day2  text not null default '',
  day3  text not null default '',
  day4  text not null default '',
  day5  text not null default '',
  day6  text not null default '',
  day7  text not null default '',
  day8  text not null default '',
  day9  text not null default '',
  day10 text not null default '',
  day11 text not null default '',
  day12 text not null default '',
  day13 text not null default '',
  day14 text not null default '',
  day15 text not null default '',
  day16 text not null default '',
  day17 text not null default '',
  day18 text not null default '',
  day19 text not null default '',
  day20 text not null default '',
  day21 text not null default '',
  day22 text not null default '',
  day23 text not null default '',
  day24 text not null default '',
  day25 text not null default '',
  day26 text not null default '',
  day27 text not null default '',
  day28 text not null default '',
  day29 text not null default '',
  day30 text not null default '',
  day31 text not null default '',
  primary key (employee_id, year, month)
);

-- Time Log: site check-in/check-out. One row per employee per calendar day,
-- populated by the employee tapping Check In / Check Out on their personal
-- link (/checkin/<employees.checkin_token>) from their own phone. Times are
-- always the server clock; lat/lng are best-effort (null if location denied).
create table if not exists time_entries (
  id            bigserial primary key,
  employee_id   text not null references employees(id) on delete cascade,
  entry_date    date not null,
  check_in_at   timestamptz,
  check_in_lat  double precision,
  check_in_lng  double precision,
  check_out_at  timestamptz,
  check_out_lat double precision,
  check_out_lng double precision,
  -- Self-reported by the engineer (or set by the office) when they won't be
  -- checking in at all: 'absent' | 'sick' | null (normal). Independent of
  -- check_in_at/check_out_at, which stay null when a status is set.
  status        text,
  -- Free-text reason attached to status, or to an early leave at checkout.
  note          text,
  -- Set at checkout when the engineer flags they're leaving before end of shift.
  early_leave   boolean not null default false,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  unique (employee_id, entry_date)
);
create index if not exists time_entries_date_idx on time_entries (entry_date);

-- Month-End manual entries per employee per month (OT hours + bonus/deduction
-- adjustments with reasons). Feeds the payroll calc for that month.
-- month is 1-12. Replaces the old single-value employees.ot_hours/bonus/... flow
-- (those columns are legacy since 2026-07-23).
create table if not exists month_end (
  employee_id      text not null,
  year             int  not null,
  month            int  not null check (month between 1 and 12),
  ot_hours         numeric not null default 0,   -- weekday OT, paid x1.25
  sunday_ot_hours  numeric not null default 0,   -- Sunday OT, paid x1
  bonus            numeric not null default 0,
  bonus_reason     text    not null default '',
  deduction_amount numeric not null default 0,
  deduction_reason text    not null default '',
  deduction_note   text    not null default '',
  -- Where ot_hours came from: 'log' = auto-summed from labour_day_log (the site
  -- engineers' daily entries), 'manual' = the office typed it on the Month-End
  -- page, 'time_log' = from his own check-in times (employees.time_log_ot_from).
  -- Once manual, the log stops overwriting it — office edits win.
  ot_source        text    not null default 'manual',
  primary key (employee_id, year, month)
);

-- Payroll extra charges (pension, transfer fee...): the lines under the salary
-- total on the Payroll page, one row per payroll month, items = jsonb list of
-- {id, label, amount, payBy: 'Cash'|'Bank'}. Saved as they are edited.
-- (migrate_payroll_extras.py)
create table if not exists payroll_extras (
  year        int   not null,
  month       int   not null check (month between 1 and 12),
  items       jsonb not null default '[]'::jsonb,
  updated_at  timestamptz not null default now(),
  primary key (year, month)
);

-- Labour daily site log: the digital version of the paper TIME SHEET ATTENDANCE
-- (one row per labour per day — site(s) worked, OT hours, Present/Absent).
-- Filled by the site engineers on their phones at /crew/<checkin_token>, which
-- is the same token as the Time Log check-in link.
--
-- unique (employee_id, entry_date) is deliberate: engineers pick from the full
-- labour list, so two of them can mark the same man on the same day. The second
-- save overwrites the first and sets conflict = true so the office can review it.
create table if not exists labour_day_log (
  id           bigserial primary key,
  employee_id  text not null references employees(id) on delete cascade,  -- the labour
  entry_date   date not null,
  status       text    not null default 'Present',   -- Present | Absent
  ot_hours     numeric not null default 0,
  sites        text    not null default '',          -- comma-joined lpo_sites names, e.g. 'G+13, G+4'
  note         text    not null default '',
  marked_by    text    references employees(id) on delete set null,  -- the engineer who saved it; null once he is deleted
  conflict     boolean not null default false,
  created_at   timestamptz not null default now(),
  updated_at   timestamptz not null default now(),
  unique (employee_id, entry_date)
);
create index if not exists labour_day_log_date_idx on labour_day_log (entry_date);

-- Project sites the labour works on (G+13, G+7, ...) — the chips on the
-- engineer's phone. Deliberately SEPARATE from lpo_sites: those are material
-- DELIVERY addresses for the LPO generator, which are not the same list as the
-- projects labour is assigned to. Managed by the office on the /site-log page.
create table if not exists labour_sites (
  id   bigint generated always as identity primary key,
  name text not null unique
);

-- Payroll: saved snapshots per (year, month, type) — replaces the monthly
-- payroll tabs that were cleared + rewritten on each save. month is 1-12.
-- salary_before_ot / ot_hours / ot_pay apply to labour only (null for staff).
-- The old "Cash <Mon>" tabs are derived data: payment_method = 'Cash'.
create table if not exists payroll (
  year             int  not null,
  month            int  not null check (month between 1 and 12),
  emp_type         text not null,              -- labour | staff
  employee_id      text not null,
  name             text not null default '',
  designation      text not null default '',
  deduction_amount numeric not null default 0,
  paid_days        numeric not null default 0,
  rate_per_hour    numeric not null default 0,
  salary_before_ot numeric,
  ot_hours         numeric,
  ot_pay           numeric,
  net_salary       numeric not null default 0,
  payment_method   text not null default 'Bank Transfer',
  bonus            numeric not null default 0,
  bonus_reason     text    not null default '',
  deduction_reason text    not null default '',
  deduction_note   text    not null default '',
  primary key (year, month, emp_type, employee_id)
);

-- Tax invoices received: a simple per-month log of supplier tax invoices for
-- VAT record-keeping. Independent of BPV/payroll. month is 1-12, derived from
-- invoice_date on save (for the month tabs). amount_with_vat is stored (not
-- computed) so odd invoices where VAT != 5% round-trip exactly as entered.
create table if not exists tax_invoices (
  id              bigint generated always as identity primary key,
  invoice_date    text not null default '',      -- MM/DD/YYYY, same convention as PDC
  year            int  not null,
  month           int  not null check (month between 1 and 12),
  company         text not null default '',
  amount_no_vat   numeric not null default 0,
  vat             numeric not null default 0,
  amount_with_vat numeric not null default 0,
  invoice_number  text not null default '',
  created_at      timestamptz not null default now()
);

-- LPO generator state (was the LPO_Store key/value tab).
create table if not exists lpo_counter (
  id    int primary key check (id = 1),        -- single row
  value int not null
);

create table if not exists lpo_sites (
  id   bigint generated always as identity primary key,
  name text not null unique
);

-- Job Order generator state (subcontractor work orders, separate from LPO's
-- material-supplier lpo_sites/lpo_counter).
create table if not exists job_order_counter (
  id    int primary key check (id = 1),
  value int not null
);

create table if not exists job_order_subcontractors (
  id   bigint generated always as identity primary key,
  name text not null unique
);

-- Sub-contractor payment certificates (the /payment-cert page). Newell issues
-- these DOWNWARD to its own subcontractors, the same instrument main contractors
-- issue to Newell. Unlike lpo_*/job_order_* -- stateless generators that persist
-- only a counter -- a payment certificate is CUMULATIVE: this month's figures are
-- only meaningful against what was already certified and paid, so both the
-- contract and every issued certificate are stored.
create table if not exists payment_cert_counter (
  id    int primary key check (id = 1),
  value int not null
);

-- One row per subcontract. Entered once; each month only produces a certificate.
-- contract_value is NET OF VAT -- a job order's headline "grand total with VAT"
-- must be divided down before it lands here, or the job over-certifies by the VAT.
create table if not exists payment_cert_contracts (
  id                bigint generated always as identity primary key,
  subcontractor     text not null,
  project           text not null default '',
  project_code      text not null default '',   -- 'S 108', feeds the ref number
  scope             text not null default '',   -- 'GAS SYSTEM'
  job_order_ref     text not null default '',   -- the JO this subcontract came from
  contract_value    numeric(14,2) not null,     -- NET of VAT
  retention_percent numeric(5,2)  not null default 10,
  vat_percent       numeric(5,2)  not null default 5,
  contact           text not null default '',
  phone             text not null default '',
  address           text not null default '',
  scope_items       jsonb not null default '[]',
  archived          boolean not null default false,
  created_at        timestamptz not null default now(),
  unique (subcontractor, project)
);

-- One row per monthly certificate. EVERY derived figure is stored rather than
-- recomputed on read: reprinting certificate 3 must show the numbers it was
-- issued with, even if the contract's retention % is edited afterwards.
-- cert_no is the per-contract sequence printed as "Bill No." on the face.
create table if not exists payment_certificates (
  id                   bigint generated always as identity primary key,
  contract_id          bigint not null references payment_cert_contracts(id) on delete cascade,
  cert_no              int not null,             -- Bill No., sequential per contract
  ref_number           text not null default '', -- PC/NEMW/{code} / {year}/{NNNNN}
  bill_month           text not null default '', -- 'May-26'
  invoice_date         date not null,
  bill_type            text not null default 'interim',  -- interim | final
  amount_entered       numeric(14,2) not null,   -- what the user typed = the cash paid
  amount_ex_vat        numeric(14,2) not null,   -- DERIVED backwards from the cash
  vat_portion          numeric(14,2) not null,   -- VAT on the full certified value
  retention_amount     numeric(14,2) not null,   -- retention% of amount_ex_vat
  other_deduction      numeric(14,2) not null default 0,
  other_deduction_note text not null default '',
  total_amount         numeric(14,2) not null,   -- ex_vat - retention - other
  vat_charged          numeric(14,2) not null,   -- vat% of total_amount (NOT vat_portion:
                                                 -- VAT on retained money is charged when
                                                 -- the retention is released)
  net_payable          numeric(14,2) not null,   -- == amount_entered, the typed figure
  scope_amounts        jsonb not null default '{}',
  created_at           timestamptz not null default now(),
  unique (contract_id, cert_no)
);

create index if not exists payment_certificates_contract_idx
  on payment_certificates (contract_id, cert_no);

-- Credit application form templates (the /credit-form page). Once a supplier's
-- blank form has been mapped, both the mapping and the blank PDF itself are
-- stored, so the next application for that supplier is pick -> review ->
-- generate with no re-upload and no AI call. The PDF lives here rather than on
-- disk so local and Railway share the same templates.
-- NOT loaded by migrate_sheets_to_supabase.py — it must never truncate this.
create table if not exists credit_form_templates (
  id            bigint generated always as identity primary key,
  supplier_name text not null unique,
  placements    jsonb not null,
  pdf_bytes     bytea not null,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);

-- LPO history: one row per generated LPO, so past LPOs can be searched,
-- re-downloaded, edited, or deleted. No PDF bytes are stored — line_items
-- (and extra_terms) hold everything pdf_generator.generate_lpo() needs to
-- rebuild the exact PDF again on demand.
create table if not exists lpo_records (
  id               bigint generated always as identity primary key,
  lpo_number       text not null unique,
  lpo_date         date,
  quote_ref        text,
  project          text,
  supplier_name    text not null,
  supplier_contact text,
  supplier_email   text,
  supplier_phone   text,
  supplier_address text,
  supplier_trn     text,
  delivery_site    text,
  delivery_contact text,
  delivery_phone   text,
  payment_terms    text,
  discount         numeric not null default 0,
  vat_percent      numeric not null default 5,
  -- Lump-sum overrides typed on the /lpo page; NULL = derive from line items.
  -- subtotal_override is ex-VAT, total_override is VAT-inclusive and is worked
  -- backwards (see generate_lpo). Only one is ever set at a time.
  subtotal_override numeric,
  total_override    numeric,
  subtotal         numeric not null default 0,
  total_amount     numeric not null default 0,
  line_items       jsonb not null default '[]',
  extra_terms      jsonb not null default '[]',
  notes            text,
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now()
);
create index if not exists idx_lpo_records_date on lpo_records (lpo_date desc);

-- Materials Library (/materials): every material ever put on an LPO, one row per
-- item, matched by item_key (the LPO description normalised; never changes, so a
-- rename keeps matching). name/unit/category/active are the office's; the last_*
-- figures and times_ordered are re-derived from lpo_records by
-- materials_service.rebuild_from_lpos() on every LPO save. active = false is
-- "Removed" (kept so a rebuild doesn't re-add it). migrate_materials.py.
create table if not exists materials (
  id              bigint generated always as identity primary key,
  item_key        text not null unique,
  name            text not null,
  unit            text not null default '',
  category        text not null default 'Other',
  active          boolean not null default true,
  manual          boolean not null default false,
  last_price      numeric,
  last_supplier   text,
  last_lpo_number text,
  last_lpo_date   date,
  times_ordered   int not null default 0,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now()
);
create index if not exists idx_materials_category on materials (category, lower(name));

-- Old LPOs from the "LPOs" Google Sheet (LPO 1014-1721, Aug 2025 - Aug 2026, before
-- the /lpo page kept history). Material lines only; read by the materials rebuild
-- alongside lpo_records. Kept apart so LPO History / Projects never see them.
-- Filled (and refilled, replacing all rows) by execution/import_lpo_sheet.py.
create table if not exists lpo_archive_lines (
  id            bigint generated always as identity primary key,
  lpo_number    text not null,          -- 'LPO-1507', same style as lpo_records
  lpo_date      date,
  supplier_name text,
  site          text,                   -- the sheet tab it was typed on
  description   text not null,
  unit          text not null default '',
  qty           text,
  unit_price    numeric,
  sheet_row     int,
  imported_at   timestamptz not null default now()
);
create index if not exists idx_lpo_archive_lines_lpo on lpo_archive_lines (lpo_number);

-- Material Requests: site engineers order from the Materials Library on
-- bpv-checkin /materials/<token> (no prices); the office sends a plain material
-- list PDF to suppliers for a quote (execution/migrate_material_requests.py,
-- directives/material_requests.md). employees.material_request_enabled is the
-- office's per-person switch for the link.
alter table employees add column if not exists material_request_enabled boolean not null default false;

create table if not exists material_request_counter (
  id    int primary key default 1 check (id = 1),
  value int not null default 0
);
insert into material_request_counter (id, value) values (1, 0) on conflict (id) do nothing;

create table if not exists material_requests (
  id            bigint generated always as identity primary key,
  request_no    text not null unique,            -- 'MR-0001'
  employee_id   text,
  engineer_name text not null default '',        -- copied at send
  site          text not null default '',
  note          text not null default '',        -- the engineer's note
  status        text not null default 'new'
                check (status in ('new', 'sent', 'done', 'rejected')),
  office_note   text not null default '',        -- never shown to the engineer
  lpo_number    text not null default '',
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);
create index if not exists idx_material_requests_status on material_requests (status, created_at desc);
create index if not exists idx_material_requests_employee on material_requests (employee_id, created_at desc);

create table if not exists material_request_lines (
  id          bigint generated always as identity primary key,
  request_id  bigint not null references material_requests (id) on delete cascade,
  seq         int not null default 0,
  material_id bigint,                            -- null = typed in and not linked to the library
  description text not null,                     -- copied at send, so renames don't change it
  unit        text not null default '',
  qty         numeric not null,
  added_by_engineer boolean not null default false, -- typed in by the engineer and added to the library at send
  brand       text not null default ''              -- optional brand the engineer asked for
);
create index if not exists idx_material_request_lines_req on material_request_lines (request_id, seq);

-- Cash Purchases: the cash buyer (Ahmed) photographs each supplier invoice on
-- bpv-checkin /cash/<token> (short /b/) and picks the money it came from
-- (execution/migrate_cash_purchases.py, directives/cash_purchases.md).
-- employees.cash_purchase_enabled is the office's per-person switch for the link.
-- Balances are DERIVED: left = source amount - its invoices; never stored.
alter table employees add column if not exists cash_purchase_enabled boolean not null default false;

create table if not exists cash_sources (
  id          bigint generated always as identity primary key,
  employee_id text not null,
  kind        text not null check (kind in ('cheque', 'cash')),
  bpv_no      text not null default '',             -- cheque: the BPV it is on (keyed with cheque_no;
  cheque_no   text not null default '',             --   BPV edits re-insert line ids)
  amount      numeric not null check (amount > 0),  -- cheque: copied from BPV, editable (part of a cheque)
  source_date date,
  given_by    text not null default '',             -- cash: who handed it over ('Manager')
  note        text not null default '',
  added_by    text not null default 'office' check (added_by in ('office', 'employee')),
  created_at  timestamptz not null default now()
);
create index if not exists idx_cash_sources_employee on cash_sources (employee_id, source_date, id);
create unique index if not exists uq_cash_sources_cheque
  on cash_sources (employee_id, bpv_no, cheque_no) where kind = 'cheque';

create table if not exists cash_invoices (
  id            bigint generated always as identity primary key,
  employee_id   text not null,
  source_id     bigint references cash_sources (id) on delete set null,  -- null = office to choose
  site          text not null default '',
  note          text not null default '',          -- the buyer's note
  typed_total   numeric not null default 0,        -- what he typed on the phone (kept as sent)
  amount        numeric not null default 0,        -- what counts against his money (office may correct)
  supplier      text not null default '',          -- these and inv_* are read from the photo by Claude,
  supplier_trn  text not null default '',          --   only filling empty fields, so office edits survive
  invoice_no    text not null default '',
  invoice_date  date,
  inv_ex_vat    numeric,
  inv_vat       numeric,
  inv_total     numeric,
  ai_status     text not null default 'pending' check (ai_status in ('pending', 'done', 'failed', 'skipped')),
  ai_error      text not null default '',
  ai_data       jsonb,                              -- the raw read (billedTo, isTaxInvoice, notes); never public
  checked       boolean not null default false,     -- office ticked it; the buyer can no longer remove it
  office_note   text not null default '',           -- never shown to the buyer
  kind          text not null default 'invoice'     -- 'petty' = cash he handed someone at site, no invoice
                constraint ck_cash_invoices_kind check (kind in ('invoice', 'petty', 'supplier')),
               -- 'supplier' = the supplier handed him the invoice; he paid nothing, amount stays 0
  paid_to       text not null default '',           -- petty: who got the cash
  purpose       text not null default '',           -- petty: what it was for
  doc_type      text constraint ck_cash_invoices_doc_type
                check (doc_type is null or doc_type in ('tax_invoice', 'invoice', 'receipt')),
  category      text constraint ck_cash_invoices_category
                check (category is null or category in ('materials', 'fuel', 'food', 'tools', 'transport', 'other')),
  added_by      text not null default 'employee' check (added_by in ('office', 'employee')),
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);
create index if not exists idx_cash_invoices_employee on cash_invoices (employee_id, created_at desc);
create index if not exists idx_cash_invoices_source on cash_invoices (source_id);

create table if not exists cash_invoice_photos (
  id         bigint generated always as identity primary key,
  invoice_id bigint not null references cash_invoices (id) on delete cascade,
  seq        int not null default 0,
  mime       text not null default 'image/jpeg',
  data       bytea not null,                         -- upright JPEG, at most 1800 px
  thumb      bytea,                                  -- 240 px
  created_at timestamptz not null default now()
);
create index if not exists idx_cash_invoice_photos_inv on cash_invoice_photos (invoice_id, seq);

-- Delivery Orders: suppliers' signed delivery notes (/delivery-orders; engineers send
-- them from bpv-checkin /do/<token>). Only checked ones count as delivered; ordered /
-- delivered / to come are DERIVED against lpo_records, never stored
-- (execution/migrate_delivery_orders.py, directives/delivery_orders.md).
-- employees.delivery_order_enabled is the office's per-person switch for the link.
alter table employees add column if not exists delivery_order_enabled boolean not null default false;

create table if not exists delivery_orders (
  id            bigint generated always as identity primary key,
  supplier      text not null default '',
  supplier_trn  text not null default '',
  do_no         text not null default '',           -- as printed; '' when the paper has none
  reference     text not null default '',           -- job no. etc. ("Job 8345, partial 1st")
  do_date       date,
  received_date date,                               -- from the RECEIVED stamp / signature date
  lpo_number    text not null default '',           -- lpo_records.lpo_number, or as printed if unknown
  site          text not null default '',           -- a labour_sites name
  note          text not null default '',           -- the engineer's note
  office_note   text not null default '',           -- never shown to the engineer
  added_by      text not null default 'office' check (added_by in ('office', 'employee')),
  employee_id   text,
  upload_id     text not null default '',           -- one office scan = one upload, one row per page until merged
  upload_seq    int not null default 0,
  edited        boolean not null default false,     -- office changed it: the page merge leaves it alone
  checked       boolean not null default false,
  ai_status     text not null default 'pending' check (ai_status in ('pending', 'done', 'failed', 'skipped')),
  ai_error      text not null default '',
  ai_data       jsonb,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);
create index if not exists idx_delivery_orders_created on delivery_orders (created_at desc);
create index if not exists idx_delivery_orders_lpo on delivery_orders (lpo_number);
create index if not exists idx_delivery_orders_upload on delivery_orders (upload_id, upload_seq);
create index if not exists idx_delivery_orders_employee on delivery_orders (employee_id, created_at desc);

create table if not exists delivery_order_lines (
  id           bigint generated always as identity primary key,
  order_id     bigint not null references delivery_orders (id) on delete cascade,
  seq          int not null default 0,
  item_code    text not null default '',
  description  text not null default '',
  unit         text not null default '',
  qty          numeric not null default 0,
  lpo_item_key text                                  -- materials_service.item_key of the LPO line; null = not matched
);
create index if not exists idx_delivery_order_lines_order on delivery_order_lines (order_id, seq);

create table if not exists delivery_order_pages (
  id         bigint generated always as identity primary key,
  order_id   bigint not null references delivery_orders (id) on delete cascade,
  seq        int not null default 0,
  mime       text not null default 'image/jpeg',
  data       bytea not null,                         -- upright JPEG, at most 1800 px
  thumb      bytea,                                  -- 240 px
  created_at timestamptz not null default now()
);
create index if not exists idx_delivery_order_pages_order on delivery_order_pages (order_id, seq);

create table if not exists delivery_lpo_closed (     -- "nothing more to come" on this LPO
  lpo_number text primary key,
  closed_at  timestamptz not null default now()
);

-- Job Order history: same pattern as lpo_records, for generate_job_order().
create table if not exists job_order_records (
  id                     bigint generated always as identity primary key,
  ref_number             text not null unique,
  project_code           text,
  jo_date                date,
  project                text,
  sub_scope              text,
  quote_date             date,
  subcontractor_name     text not null,
  subcontractor_contact  text,
  subcontractor_phone    text,
  subcontractor_address  text,
  has_unit_pricing       boolean not null default false,
  discount               numeric not null default 0,
  vat_enabled            boolean not null default true,
  vat_percent            numeric not null default 5,
  -- false for a schedule-of-rates job order: the PDF omits the whole
  -- subtotal/discount/VAT/total block (no agreed quantities, so no total).
  show_totals            boolean not null default true,
  subtotal               numeric not null default 0,
  total_amount           numeric not null default 0,
  line_items             jsonb not null default '[]',
  terms_text             text,
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now()
);
create index if not exists idx_job_order_records_date on job_order_records (jo_date desc);

-- Zoho Books contact mapping: local party name -> Zoho contact_id, so each
-- vendor/customer is looked up or created in Zoho only once. This is
-- independent integration state — NOT loaded by migrate_sheets_to_supabase.py
-- (it must never truncate this table). norm_name = lower(trim()) for matching.
create table if not exists zoho_contacts (
  id              bigint generated always as identity primary key,
  local_name      text not null,
  norm_name       text not null,
  contact_type    text not null,             -- vendor | customer
  zoho_contact_id text not null,
  created_at      timestamptz not null default now(),
  unique (norm_name, contact_type)
);

-- BPV -> Zoho push log: one row per pushed BPV line item, so a line is never
-- double-posted and can be un-synced (delete the Zoho expense + this row).
-- Also independent integration state — NOT touched by migrate_sheets_to_supabase.py.
-- Keyed by line_id (bpv_line_items.id): a voucher can repeat sr_no, so keying on
-- (bpv_no, sr_no) silently dropped lines — line_id is the guaranteed-unique key.
create table if not exists zoho_bpv_sync (
  id           bigint generated always as identity primary key,
  line_id      bigint unique,
  bpv_no       text not null,
  sr_no        text not null default '',
  cheque_no    text not null default '',
  category     text not null default '',
  account_name text not null default '',
  zoho_expense_id text not null,
  amount       numeric not null default 0,
  created_at   timestamptz not null default now()
);

-- BPV -> Zoho manual-journal push log (non-expense book-worthy lines that need a
-- two-sided journal instead of an expense — e.g. Eng. Hesham loan-ins:
-- Debit Petty Cash / Credit "Loan from Eng. Hesham"). Keyed on line_id, with a
-- `kind` discriminator ('loan', later 'advance', etc.). Un-sync = delete the Zoho
-- journal + this row. Independent integration state — NOT touched by the migrate script.
create table if not exists zoho_journal_sync (
  id              bigint generated always as identity primary key,
  line_id         bigint unique,
  bpv_no          text not null default '',
  cheque_no       text not null default '',
  kind            text not null default '',
  zoho_journal_id text not null,
  amount          numeric not null default 0,
  created_at      timestamptz not null default now()
);

-- Customer sales tax-invoices -> Zoho invoices (output VAT) push log. Source is
-- the "Tax invoices" Google Sheet (monthly tabs); each row -> one Zoho invoice at
-- 5% standard VAT. Keyed on row_key = sha1(tab|sl|customer|inv_no|net) so a re-run
-- never double-posts; un-sync = void+delete the Zoho invoice + drop this row. The
-- sheet's own invoice number is stored (inv_no) but Zoho assigns its own number.
-- Independent integration state — NOT touched by migrate_sheets_to_supabase.py.
create table if not exists zoho_invoice_sync (
  id                  bigint generated always as identity primary key,
  row_key             text unique,
  tab                 text not null default '',
  sl_no               text not null default '',
  customer            text not null default '',
  inv_no              text not null default '',
  invoice_date        text not null default '',
  net                 numeric not null default 0,
  vat                 numeric not null default 0,
  zoho_invoice_id     text not null,
  zoho_invoice_number text not null default '',
  created_at          timestamptz not null default now()
);

-- Supplier PURCHASE invoices -> Zoho vendor BILLS (input VAT) push log. Source is
-- the "Tax invoices" Google Sheet (which is actually purchases, not sales — the
-- sales invoices booked from it were reversed). Each row -> one Zoho bill at 5%
-- input VAT; the paired BPV 'materials' expense is reversed to avoid double-count.
-- Keyed on row_key (same sha1 as zoho_invoice_sync). Independent integration
-- state — NOT touched by migrate_sheets_to_supabase.py.
create table if not exists zoho_bill_sync (
  id               bigint generated always as identity primary key,
  row_key          text unique,
  tab              text not null default '',
  sl_no            text not null default '',
  supplier         text not null default '',
  inv_no           text not null default '',
  vendor_id        text not null default '',
  matched_name     text not null default '',
  net              numeric not null default 0,
  vat              numeric not null default 0,
  zoho_bill_id     text not null,
  zoho_bill_number text not null default '',
  created_at       timestamptz not null default now()
);

-- BPV 'materials' cheques -> Zoho vendor payments (from Petty Cash) applied to the
-- supplier bills above, so Accounts Payable shows each supplier's true unpaid
-- balance. Keyed on bpv_line_items.id (line_id). Independent integration state —
-- NOT touched by migrate_sheets_to_supabase.py.
create table if not exists zoho_vendorpayment_sync (
  id               bigint generated always as identity primary key,
  line_id          bigint unique,
  bpv_no           text not null default '',
  cheque_no        text not null default '',
  vendor_id        text not null default '',
  amount           numeric not null default 0,
  zoho_payment_id  text not null,
  created_at       timestamptz not null default now()
);

-- ---------------------------------------------------------------------------
-- Column additions to tables that already exist in the live database.
-- Every `create table` above is `if not exists`, so it will NOT add a column to
-- a table that is already there. New columns on existing tables go here so the
-- whole file stays re-runnable against a live database.
-- ---------------------------------------------------------------------------

-- 2026-08-12: labour daily site log (see labour_day_log above).
alter table month_end add column if not exists ot_source text not null default 'manual';

-- 2026-08-12: who may fill the labour sheet at /crew/<token>. Separate from
-- time_log_enabled on purpose: that flag means "site engineer doing GPS
-- check-in", while this one means "allowed to mark the labour's attendance".
-- The two overlap but are not the same people (an electric foreman fills the
-- sheet without being on the engineers' check-in roster).
alter table employees add column if not exists crew_sheet_enabled boolean not null default false;

-- 2026-11-06: Sunday OT is paid at the plain hourly rate (x1), weekday OT at
-- x1.25. ot_hours now holds weekday OT only; Sunday OT lives here. The site
-- log splits the two by entry_date (Sunday = DOW 0); on the Month-End page
-- the office types them into two boxes.
alter table month_end add column if not exists sunday_ot_hours numeric not null default 0;
alter table payroll   add column if not exists sunday_ot_hours numeric not null default 0;

-- 2026-11-12: WPS roster (see wps_service.py). One row per line of a
-- company's bank WPS file, uploaded once instead of every month. Text columns
-- keep the leading zeros of MOL codes and account numbers.
create table if not exists wps_roster (
  mol_code     text primary key,          -- EMPMOLCODE
  comp_mol     text not null,             -- COMPMOLCODE (Newell / Najmat Al Waad)
  emp_name     text not null default '',  -- legal name as the bank has it
  bank_code    text not null default '',
  acc_no       text not null default '',
  employee_id  text not null default '',  -- payroll employees.id; '' = not paired yet, '-' = not in payroll
  sort_order   integer not null default 0 -- row order of the bank file
);

-- Client projects (/projects page): a site's balance sheet. Newell is the MEP
-- subcontractor; the client certifies work and Newell invoices UPWARD.
-- Created by migrate_projects.py (which also seeds S108 Warsan / Sumer).
create table if not exists projects (
  id                   bigint generated always as identity primary key,
  code                 text not null unique,            -- 'S108'
  name                 text not null,
  client               text not null,
  client_trn           text not null default '',
  invoice_title        text not null default '',        -- project line printed on invoices
  contract_value       numeric(14,2) not null,          -- NET of VAT
  advance_recovery_pct numeric(5,2) not null default 10,
  retention_pct        numeric(5,2) not null default 10,
  vat_pct              numeric(5,2) not null default 5,
  match_terms          text[] not null default '{}',    -- words that suggest a cost belongs here
  archived             boolean not null default false,
  created_at           timestamptz not null default now(),
  track_costs          boolean not null default true    -- false: invoices only, shown on /client-invoices alone
);

-- Every derived figure stored at issue (like payment_certificates): a reprint
-- shows what went out. Only the latest invoice may be deleted.
create table if not exists project_invoices (
  id                 bigint generated always as identity primary key,
  project_id         bigint not null references projects(id) on delete cascade,
  invoice_no         text not null,
  ref_number         text not null default '',
  invoice_date       date not null,
  kind               text not null default 'interim',   -- advance | interim | final, plus recorded (typed as issued) | unused (number never issued)
  client_pc          text not null default '',
  cumulative_work    numeric(14,2) not null default 0,  -- the one figure typed: client's cumulative certified work
  prev_work          numeric(14,2) not null default 0,
  current_work       numeric(14,2) not null default 0,
  prev_pct           numeric(7,2)  not null default 0,
  current_pct        numeric(7,2)  not null default 0,
  cumulative_pct     numeric(7,2)  not null default 0,
  advance_recovery   numeric(14,2) not null default 0,
  retention          numeric(14,2) not null default 0,
  prev_certified     numeric(14,2) not null default 0,
  total_ex_vat       numeric(14,2) not null,
  vat                numeric(14,2) not null,
  payable            numeric(14,2) not null,
  note               text not null default '',
  created_at         timestamptz not null default now(),
  unique (project_id, invoice_no)
);
create index if not exists project_invoices_project_idx on project_invoices (project_id, invoice_date);

create table if not exists project_receipts (
  id           bigint generated always as identity primary key,
  project_id   bigint not null references projects(id) on delete cascade,
  invoice_id   bigint references project_invoices(id) on delete set null,
  receipt_date date not null,
  cheque_no    text not null default '',
  bank         text not null default '',
  amount       numeric(14,2) not null,
  note         text not null default '',
  created_at   timestamptz not null default now(),
  payment_group text not null default ''                -- same value = one cheque split over several invoices
);
create index if not exists project_receipts_project_idx on project_receipts (project_id, receipt_date);

-- The actual invoice PDFs and cheque copies (/client-invoices page). A cheque
-- that paid several invoices has its copy stored once. Created by
-- migrate_client_invoices.py.
create table if not exists project_files (
  id          bigint generated always as identity primary key,
  token       text not null unique,              -- unguessable; the only way to fetch the file
  project_id  bigint not null references projects(id) on delete cascade,
  invoice_id  bigint references project_invoices(id) on delete cascade,
  receipt_id  bigint references project_receipts(id) on delete cascade,
  kind        text not null check (kind in ('invoice', 'replaced', 'cheque', 'other')),
  filename    text not null,
  mime        text not null,
  size_bytes  int  not null,
  data        bytea not null,
  created_at  timestamptz not null default now()
);
create index if not exists project_files_project_idx on project_files (project_id);

-- The user's decision on each suggested cost. BPV keys are 'bpv_no|cheque_no|debit'
-- because BPV edits delete and re-insert lines (ids are not stable); a changed
-- line simply returns to review.
create table if not exists project_cost_links (
  id          bigint generated always as identity primary key,
  project_id  bigint not null references projects(id) on delete cascade,
  source      text not null,          -- bpv | lpo | job_order
  source_key  text not null,
  status      text not null,          -- included | excluded | security
  decided_at  timestamptz not null default now(),
  unique (project_id, source, source_key)
);

-- ============================================================================
-- Newell Assistant knowledge base (/assistant-knowledge page; read by
-- accounting_assistant.py on every chat question). One row per section.
-- Created/seeded by execution/migrate_assistant_knowledge.py.
-- ============================================================================
create table if not exists assistant_knowledge (
  id            serial primary key,
  topic         text not null,
  title         text not null,
  body          text not null default '',      -- markdown
  sources       text not null default '',
  last_verified date,
  sort_order    int  not null default 0,
  active        boolean not null default true,  -- inactive rows are hidden from the assistant
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  unique (topic, title)
);

-- ============================================================================
-- Newell Assistant chat page (/assistant). Saved conversations, every message
-- (with the answer's sources and self-check result) and uploaded files.
-- Created by execution/migrate_assistant_chat.py. The office app has no login,
-- so these are shared like all other app data.
-- ============================================================================
create table if not exists assistant_conversations (
  id          serial primary key,
  title       text not null default 'New chat',
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now()
);

create table if not exists assistant_files (
  id               serial primary key,
  conversation_id  int not null references assistant_conversations(id) on delete cascade,
  filename         text not null,
  mime             text not null,
  size_bytes       int  not null,
  data             bytea not null,       -- the original upload (images may be downscaled)
  text_content     text,                 -- CSV / Excel (converted in the browser) / Word text
  created_at       timestamptz not null default now()
);

create table if not exists assistant_messages (
  id               serial primary key,
  conversation_id  int not null references assistant_conversations(id) on delete cascade,
  role             text not null check (role in ('user', 'assistant')),
  content          text not null default '',          -- markdown as shown
  sources          jsonb not null default '[]'::jsonb, -- [{title, url}]
  check_result     jsonb,                              -- {status, confirmed, changes[]}
  file_ids         jsonb not null default '[]'::jsonb, -- assistant_files ids attached to a user message
  error            boolean not null default false,     -- a failed answer; skipped when re-sending history
  created_at       timestamptz not null default now()
);

create index if not exists assistant_messages_conv_idx on assistant_messages (conversation_id, id);
create index if not exists assistant_files_conv_idx on assistant_files (conversation_id);
create index if not exists assistant_conversations_updated_idx on assistant_conversations (updated_at desc);

-- ============================================================================
-- Newell Assistant library: the official UAE tax and labour documents
-- (laws, executive regulations, Cabinet/Ministerial/FTA decisions, FTA guides,
-- public clarifications, EmaraTax manuals), split by article / section and
-- full-text indexed. Created by execution/migrate_assistant_library.py, filled
-- by execution/build_library.py, searched by library_service.py.
-- ============================================================================
create table if not exists library_documents (
  id            serial primary key,
  source        text not null,                  -- site, e.g. tax.gov.ae
  listing       text not null,                  -- listing page it came from, or 'manual'
  url           text not null unique,           -- the official PDF (may end in #page=N)
  title         text not null,
  category      text not null default '',       -- VAT | Corporate Tax | Tax Procedures | Labour
  doc_type      text not null default '',       -- law | regulation | cabinet_decision | ministerial_decision | fta_decision | directive | guide | public_clarification | emaratax_manual | other
  issue_date    date,
  publish_date  date,
  pages         int,
  chars         int,
  content_hash  text not null,                  -- sha256 of the PDF; unchanged files are skipped
  active        boolean not null default true,  -- false = hidden from search
  fetched_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now()
);

create table if not exists library_chunks (
  id           serial primary key,
  document_id  int not null references library_documents(id) on delete cascade,
  seq          int not null,
  title        text not null default '',        -- copy of the document title (weighted in search)
  heading      text not null default '',        -- e.g. "Article (26) Date of Supply in Special Cases"
  page_from    int,
  page_to      int,
  text         text not null,
  tsv          tsvector generated always as (
                 setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
                 setweight(to_tsvector('english', coalesce(heading, '')), 'A') ||
                 setweight(to_tsvector('english', text), 'C')
               ) stored,
  unique (document_id, seq)
);

create index if not exists library_chunks_tsv_idx on library_chunks using gin (tsv);
create index if not exists library_chunks_doc_idx on library_chunks (document_id);

-- ============================================================================
-- Newell Assistant self-update (assistant_updater.py; every 14 days or "Check
-- now" on /assistant-knowledge). Created by execution/migrate_assistant_updates.py.
-- ============================================================================
alter table library_documents add column if not exists file_size bigint;      -- from HEAD: spot a changed PDF without downloading
alter table library_documents add column if not exists etag text;
alter table library_documents add column if not exists last_modified text;
alter table library_documents add column if not exists reviewed_at timestamptz; -- NULL = in the review queue (new/changed, not yet read against the knowledge base)
alter table assistant_knowledge add column if not exists updated_by text not null default 'office';  -- office | assistant

create table if not exists assistant_update_runs (
  id           serial primary key,
  trigger      text not null default 'schedule',   -- schedule | manual
  status       text not null default 'running',    -- running | done | failed
  started_at   timestamptz not null default now(),
  finished_at  timestamptz,
  summary      jsonb not null default '{}'::jsonb, -- new / changed / removed documents, counts, notes
  error        text
);

create table if not exists assistant_knowledge_changes (
  id            serial primary key,
  run_id        int references assistant_update_runs(id) on delete set null,
  entry_id      int,                                -- assistant_knowledge.id
  action        text not null,                      -- create | update | verify
  before        jsonb,                              -- {topic, title, body, sources, lastVerified}
  after         jsonb,
  reason        text not null default '',
  source_title  text not null default '',
  source_url    text not null default '',
  quote         text not null default '',           -- verbatim text from the source (checked in code)
  created_at    timestamptz not null default now(),
  undone_at     timestamptz                         -- set by Undo on /assistant-knowledge
);

create index if not exists assistant_knowledge_changes_created_idx on assistant_knowledge_changes (created_at desc);
create index if not exists assistant_update_runs_started_idx on assistant_update_runs (started_at desc);

-- ============================================================================
-- Dashboard: alerts the office dismissed on the "Needs attention" panel
-- (execution/migrate_dashboard_dismissals.py). Shared so every device hides
-- the same ones. members = what the alert was about when dismissed; the alert
-- stays hidden while all its current members are in here.
-- ============================================================================
create table if not exists dashboard_dismissed_alerts (
  alert_id      text primary key,                   -- e.g. 'pdc-1298', 'pdc-old', 'checkout-412'
  members       jsonb not null default '[]'::jsonb, -- array of strings; grows by union on re-dismiss
  dismissed_at  timestamptz not null default now()
);

-- ============================================================================
-- Logins (execution/migrate_logins.py, directives/logins_and_staff_page.md).
-- Only hashes are kept: password, session cookie, one-time set-up link.
-- app_settings 'login_required' = the master switch that closes BPV Manager.
-- payslips.data = the month's figures as they were when the office pressed
-- Publish; a later payroll edit does not change them.
-- ============================================================================
create table if not exists app_users (
  id             bigint generated always as identity primary key,
  username       text not null unique check (username = lower(username)),
  name           text not null,
  role           text not null check (role in ('owner', 'office', 'staff')),
  employee_id    text,                              -- staff only: whose page it opens
  language       text not null default 'en' check (language in ('en', 'ar')),
  password_hash  text,                              -- null until they choose one
  active         boolean not null default true,
  setup_hash     text unique,
  setup_expires  timestamptz,
  failed_count   int not null default 0,
  locked_until   timestamptz,
  last_login_at  timestamptz,
  created_at     timestamptz not null default now(),
  constraint ck_app_users_staff check ((role = 'staff') = (employee_id is not null))
);
create unique index if not exists idx_app_users_employee on app_users (employee_id) where employee_id is not null;

create table if not exists app_sessions (
  token_hash  text primary key,
  user_id     bigint not null references app_users (id) on delete cascade,
  created_at  timestamptz not null default now(),
  expires_at  timestamptz not null
);
create index if not exists idx_app_sessions_user on app_sessions (user_id);

create table if not exists app_settings (
  key         text primary key,
  value       jsonb not null,
  updated_at  timestamptz not null default now()
);
insert into app_settings (key, value) values ('login_required', 'false') on conflict (key) do nothing;

create table if not exists payslips (
  employee_id   text not null,
  year          int not null,
  month         int not null check (month between 1 and 12),
  data          jsonb not null,
  published_at  timestamptz not null default now(),
  published_by  text not null default '',
  primary key (employee_id, year, month)
);

alter table app_users    enable row level security;
alter table app_sessions enable row level security;
alter table app_settings enable row level security;
alter table payslips     enable row level security;

-- ---------------------------------------------------------------------------
-- Cheque Writer (/cheque-writer, 2026-12-22): print a cheque on the Mashreq / RAK
-- leaf and save it as its own new BPV. Applied by migrate_cheque_writer.py.
-- See directives/cheque_writer.md.
-- ---------------------------------------------------------------------------
-- One per bank cheque book. layout = where each field sits on the leaf, mm from
-- its top-left corner (y = baseline), plus leaf size and page mode; offset_x/y =
-- printer nudge in mm.
create table if not exists cheque_books (
  id             bigint generated always as identity primary key,
  bank           text not null unique,
  label          text not null default '',
  next_cheque_no text not null default '',
  layout         jsonb not null,
  offset_x       numeric not null default 0,
  offset_y       numeric not null default 0,
  active         boolean not null default true,
  updated_at     timestamptz not null default now()
);

-- Every printed cheque, void or not; a reprint rebuilds the PDF from this row.
create table if not exists cheque_prints (
  id          bigint generated always as identity primary key,
  book_id     bigint not null references cheque_books(id),
  cheque_no   text not null,
  bpv_no      text not null,
  kind        text not null check (kind in ('PDC','CDC')),
  payee       text not null,
  amount      numeric not null,
  cheque_date date not null,
  purpose     text not null,
  description text not null default '',
  project_code text,
  ac_payee    boolean not null default true,   -- NOT NEGOTIABLE / A/C PAYEE ONLY crossing printed
  status      text not null default 'printed' check (status in ('printed','void')),
  printed_at  timestamptz not null default now(),
  printed_by  text not null default '',
  voided_at   timestamptz,
  unique (book_id, cheque_no)
);
create index if not exists idx_cheque_prints_bpv_no on cheque_prints (bpv_no);

-- Saved payees: picking one on the form fills in what it's for, the site and the
-- crossing. Every print saves (and counts) its payee; "Save payee" saves without
-- printing. Name is unique, case ignored.
create table if not exists cheque_payees (
  id           bigint generated always as identity primary key,
  name         text not null,
  purpose      text not null default 'supplier',
  project_code text,
  ac_payee     boolean not null default true,
  times_used   integer not null default 0,
  last_used    timestamptz,
  created_at   timestamptz not null default now(),
  description  text not null default ''         -- usual BPV description, filled in when picked
);
create unique index if not exists uq_cheque_payees_name on cheque_payees (lower(name));

alter table cheque_books  enable row level security;
alter table cheque_prints enable row level security;
alter table cheque_payees enable row level security;

-- ---------------------------------------------------------------------------
-- Row level security on every table (2026-12-22, migrate_rls_all.py). The API
-- connects as postgres (owner, BYPASSRLS), so the app is unaffected; with no
-- policy, Supabase's public REST API can read and write nothing. Run this last
-- (it covers tables made by migrate_*.py too); a new table also gets its own
-- ALTER in its migrate_*.py.
-- ---------------------------------------------------------------------------
do $$
declare t text;
begin
  for t in select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
           where n.nspname = 'public' and c.relkind = 'r' and not c.relrowsecurity
  loop
    execute format('alter table public.%I enable row level security', t);
  end loop;
end $$;
