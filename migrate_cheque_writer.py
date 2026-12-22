"""Idempotent migration: the Cheque Writer (/cheque-writer).

  bpv_line_items.purpose  what a cheque was for: supplier | salary | loan | cash
                          (null on older lines; typed on the BPV form too)
  cheque_books            one per bank cheque book (Mashreq, RAK): where each
                          field sits on the leaf, in mm from its top-left corner,
                          plus a printer nudge, and the next leaf's number
  cheque_prints           every cheque printed from the app; a reprint rebuilds
                          the PDF from this row, nothing is stored as bytes
  cheque_payees           saved payees: name + what it's for, site and crossing,
                          filled in when the name is picked again

Seeds the Mashreq and RAK books once (ON CONFLICT DO NOTHING), so a re-run
never resets a layout the office has calibrated.

  python migrate_cheque_writer.py

See directives/cheque_writer.md.
"""
import json

import db

# Starting positions (mm from the leaf's top-left corner; y is the text's
# baseline). They are a starting point only: the office lines them up with a
# test print on plain paper held over a real leaf, on the Layouts tab.
DEFAULT_LAYOUT = {
    "width": 203, "height": 99,
    "date":    {"x": 152, "y": 13, "size": 11, "style": "boxes", "pitch": 5.6, "groupGap": 0},
    "payee":   {"x": 24,  "y": 29, "size": 11, "width": 150},
    "words1":  {"x": 34,  "y": 39, "size": 10, "width": 120},
    "words2":  {"x": 10,  "y": 48, "size": 10, "width": 140},
    "amount":  {"x": 158, "y": 45, "size": 12},
    "acPayee": {"x": 2.3, "y": 27.5, "size": 8, "angle": 34.7},
    "wordsPrefix": "",
    "stars": True,
    "page": "a4-center",
}

db.execute("alter table bpv_line_items add column if not exists purpose text")
print("OK: bpv_line_items.purpose")

db.execute("""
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
)""")
print("OK: cheque_books")

db.execute("""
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
  ac_payee    boolean not null default true,
  status      text not null default 'printed' check (status in ('printed','void')),
  printed_at  timestamptz not null default now(),
  printed_by  text not null default '',
  voided_at   timestamptz,
  unique (book_id, cheque_no)
)""")
db.execute("create index if not exists idx_cheque_prints_bpv_no on cheque_prints (bpv_no)")
print("OK: cheque_prints")

# Saved payees (2026-12-22): picking one fills in what it's for, the site and the
# crossing. Saved by every print, or by "Save supplier" without printing.
db.execute("""
create table if not exists cheque_payees (
  id           bigint generated always as identity primary key,
  name         text not null,
  purpose      text not null default 'supplier',
  project_code text,
  ac_payee     boolean not null default true,
  times_used   integer not null default 0,
  last_used    timestamptz,
  created_at   timestamptz not null default now()
)""")
db.execute("create unique index if not exists uq_cheque_payees_name on cheque_payees (lower(name))")
# The payee's usual BPV description, filled in with the rest when it's picked.
db.execute("alter table cheque_payees add column if not exists description text not null default ''")
print("OK: cheque_payees")

# Only the API (table owner) reads these; RLS with no policy shuts Supabase's public API out.
db.execute("alter table cheque_books  enable row level security")
db.execute("alter table cheque_prints enable row level security")
db.execute("alter table cheque_payees enable row level security")
print("OK: row level security")

for bank, label in (("Mashreq", "Mashreq Bank"), ("RAK", "RAKBANK")):
    db.execute("""INSERT INTO cheque_books (bank, label, layout) VALUES (%s, %s, %s::jsonb)
                  ON CONFLICT (bank) DO NOTHING""", (bank, label, json.dumps(DEFAULT_LAYOUT)))
print("books:", [(r['bank'], r['next_cheque_no']) for r in
                 db.q("SELECT bank, next_cheque_no FROM cheque_books ORDER BY id")])
