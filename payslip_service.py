"""
Payslips the office publishes to the staff page.

A month's payroll is saved many times while it is being prepared, so nothing
shows on a person's page until the office presses Publish (the user's decision,
2026-12-21). Publishing copies the figures into payslips.data: a later payroll
edit does not change what the person already saw. The office sees "changed since
published" and can publish again.

Everything on the staff page comes from published payslips, the salary and the
increases too, so nobody learns of a raise before it is published.

The lines always add up to the saved net: basic = net - overtime - bonus +
deductions, with the paid days shown beside it. Payroll's net is what the office
decided to pay and does not always equal days x rate (Eng. Nasr, August 2026:
14 paid days, the full 15,000).

month is 1-12 in this file; the API stays 0-indexed like the rest of payroll.
See directives/logins_and_staff_page.md.
"""
import calendar
import json

import db


class PayslipError(ValueError):
    pass


def _f(v):
    return round(float(v or 0), 2)


def monthly(rate_per_hour):
    """Hourly rate -> monthly salary (8 h x 30 days), to the nearest ten: the stored
    rate is rounded to 2 decimals. Same rule as execution/generate_increment_letters.py."""
    return round(float(rate_per_hour or 0) * 240 / 10) * 10


def period_name(year, month):
    return f'{calendar.month_name[month]} {year}'


_SQL = """
SELECT DISTINCT ON (p.employee_id) p.*,
       (SELECT w.emp_name FROM wps_roster w WHERE w.employee_id = p.employee_id LIMIT 1) AS wps_name,
       prev.rate_per_hour AS prev_rate
FROM payroll p
JOIN employees e ON e.id = p.employee_id
LEFT JOIN LATERAL (
  SELECT x.rate_per_hour FROM payroll x
  WHERE x.employee_id = p.employee_id AND (x.year, x.month) < (p.year, p.month) AND x.rate_per_hour > 0
  ORDER BY x.year DESC, x.month DESC LIMIT 1) prev ON true
WHERE p.year = %s AND p.month = %s AND p.employee_id = ANY(%s)
ORDER BY p.employee_id, (p.emp_type = lower(e.type)) DESC"""


def _figures(r):
    """One saved payroll row -> the payslip as it will be frozen."""
    net, ot, bonus, ded = _f(r['net_salary']), _f(r['ot_pay']), _f(r['bonus']), _f(r['deduction_amount'])
    salary, before = monthly(r['rate_per_hour']), monthly(r['prev_rate'])
    return {
        'name': ' '.join((r['wps_name'] or r['name'] or '').split()).title(),
        'designation': (r['designation'] or '').strip().title(),
        'salary': salary,
        'increaseFrom': before if 0 < before < salary else None,
        'paidDays': _f(r['paid_days']),
        'basic': round(net - ot - bonus + ded, 2),
        'otHours': _f(r['ot_hours']), 'otPay': ot,
        'bonus': bonus, 'bonusReason': (r['bonus_reason'] or '').strip(),
        'deduction': ded, 'deductionReason': (r['deduction_reason'] or '').strip(),
        'deductionNote': (r['deduction_note'] or '').strip(),
        'net': net, 'paymentMethod': r['payment_method'] or 'Bank Transfer',
    }


def current(year, month, employee_ids):
    ids = [str(i) for i in employee_ids]
    return {r['employee_id']: _figures(r) for r in db.q(_SQL, (year, month, ids))} if ids else {}


def month_view(year, month):
    """The office's Publish panel: everyone with a staff login, and where their payslip stands."""
    people = db.q("""SELECT u.employee_id, u.name, p.data, p.published_at
                     FROM app_users u
                     LEFT JOIN payslips p ON p.employee_id = u.employee_id AND p.year = %s AND p.month = %s
                     WHERE u.role = 'staff' AND u.active ORDER BY lower(u.name)""", (year, month))
    now = current(year, month, [p['employee_id'] for p in people])
    out = []
    for p in people:
        fig, old = now.get(p['employee_id']), p['data']
        if old is None:
            status = 'new' if fig else 'no-payroll'
        else:
            status = 'published' if fig == old else 'changed'
        out.append({'employeeId': p['employee_id'], 'name': p['name'], 'status': status,
                    'net': fig['net'] if fig else None, 'publishedNet': old['net'] if old else None,
                    'publishedAt': p['published_at'].isoformat() if p['published_at'] else None})
    return out


def publish(year, month, employee_ids, by=''):
    allowed = {r['employee_id'] for r in db.q("SELECT employee_id FROM app_users WHERE role = 'staff' AND active")}
    ids = [str(i) for i in employee_ids or []]
    if not ids:
        raise PayslipError('Tick at least one person.')
    if not set(ids) <= allowed:
        raise PayslipError('One of these people has no staff page.')
    fig = current(year, month, ids)
    if set(ids) - set(fig):
        raise PayslipError(f'Save the {period_name(year, month)} payroll first.')

    def write(conn):
        with conn.cursor() as cur:
            for eid in ids:
                cur.execute("""INSERT INTO payslips (employee_id, year, month, data, published_by)
                               VALUES (%s, %s, %s, %s::jsonb, %s)
                               ON CONFLICT (employee_id, year, month) DO UPDATE
                                 SET data = EXCLUDED.data, published_by = EXCLUDED.published_by, published_at = now()""",
                            (eid, year, month, json.dumps(fig[eid]), by))
    db.transaction(write)
    return len(ids)


def unpublish(year, month, employee_id):
    return db.execute("DELETE FROM payslips WHERE employee_id = %s AND year = %s AND month = %s",
                      (str(employee_id), year, month)) > 0


def get(employee_id, year, month):
    """One published payslip, as frozen, or None."""
    row = db.q_one("SELECT data FROM payslips WHERE employee_id = %s AND year = %s AND month = %s",
                   (str(employee_id), year, month))
    return row['data'] if row else None


def own_view(employee_id):
    """Salary, increases and payslips for the person's own page."""
    rows = db.q("SELECT year, month, data FROM payslips WHERE employee_id = %s ORDER BY year DESC, month DESC",
                (str(employee_id),))
    slips = [{'year': r['year'], 'month': r['month'], 'net': r['data']['net']} for r in rows]
    paid = [r for r in rows if r['data'].get('salary')]
    return {
        'salary': paid[0]['data']['salary'] if paid else None,
        'increases': [{'year': r['year'], 'month': r['month'], 'from': r['data']['increaseFrom'],
                       'to': r['data']['salary']} for r in rows if r['data'].get('increaseFrom')],
        'payslips': slips,
    }
