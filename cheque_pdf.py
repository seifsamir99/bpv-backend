"""Draw a cheque onto its bank leaf (Cheque Writer, /cheque-writer).

Every position comes from the book's layout: mm from the leaf's top-left
corner, y being the text's baseline, plus the book's printer nudge
(offset_x right, offset_y down). Nothing about a bank is hard-coded here.

Page modes (layout['page']):
  a4-center  an A4 page with the leaf area centred at the top (the default:
             a leaf-size page got zoomed up to fill the A4 sheet by the
             print dialog, so everything printed too big)
  a4-left    an A4 page with the leaf area at the top-left corner
  cheque     the PDF page is exactly the leaf (printer set to a custom size)
  a4-upright-left   an A4 page with the leaf standing up, centred: the leaf is fed
             short end first, the cheque's LEFT end going in first (the print
             is turned a quarter turn clockwise)
  a4-upright-right  the same, the cheque's RIGHT end going in first (turned
             anticlockwise)
In the upright modes every position and the printer nudge still mean the
same thing on the cheque (x right along the cheque, y down it).

Style follows the cheques Chrysanth printed for Newell (Mashreq, 2026):
plain text, '**' around payee, words and figures (layout['stars']), and
"XXXXXXX" over "or the Bearer" (layout['bearer']['show']). The crossing "NOT NEGOTIABLE /
A/C PAYEE ONLY" is a per-cheque choice (data['acPayee']), drawn sloping across the
top-left corner (layout['acPayee']: x, y, size, angle).

test=True prints the leaf outline, a mm ruler and a mark at every field, on
plain paper, to hold over a real leaf while calibrating.

Signature and stamp are never drawn.
"""
import io
from datetime import datetime

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas as rl_canvas

MIN_WORDS_SIZE = 7
UPRIGHT = ('a4-upright-left', 'a4-upright-right')
PAGES = ('a4-center', 'a4-left', 'cheque') + UPRIGHT
BEARER_STRIKE = 'XXXXXXX'


class WordsDontFit(Exception):
    pass


def font_of(layout):
    return 'Helvetica-Bold' if layout.get('bold', True) else 'Helvetica'


def starred(layout, text):
    return '**%s**' % text if layout.get('stars', True) and text else text


def fit_words(layout, words):
    """Split the amount in words over the two lines, shrinking the text if needed.

    Returns (line1, line2, size). Raises WordsDontFit when even the smallest
    size leaves words over: a cut-off amount in words makes the cheque invalid.
    """
    font = font_of(layout)
    w1, w2 = layout['words1'], layout['words2']
    size = min(w1['size'], w2['size'])
    tokens = starred(layout, words).split()
    while size >= MIN_WORDS_SIZE:
        lines, i = [], 0
        for spec in (w1, w2):
            line = []
            while i < len(tokens):
                trial = ' '.join(line + [tokens[i]])
                if stringWidth(trial, font, size) > spec.get('width', 120) * mm and line:
                    break
                line.append(tokens[i])
                i += 1
            lines.append(' '.join(line))
        if i >= len(tokens) and stringWidth(lines[0], font, size) <= w1.get('width', 120) * mm:
            return lines[0], lines[1], size
        size -= 0.5
    raise WordsDontFit('The amount in words does not fit on the two lines of the leaf. '
                       'Widen the words lines on the Layouts tab.')


def _date_digits(iso):
    return datetime.strptime(iso, '%Y-%m-%d').strftime('%d%m%Y')


def generate_cheque(book, data, test=False):
    """book: cheque_writer_service.get_book(); data: payee, amount, chequeDate (ISO),
    acPayee, words. Returns PDF bytes."""
    lay = book['layout']
    font = font_of(lay)
    cw, ch = lay['width'] * mm, lay['height'] * mm
    page = lay.get('page', 'a4-center')
    upright = page in UPRIGHT
    if page == 'cheque':
        size, ox, top = (cw, ch), 0, ch
    elif upright:
        size, ox, top = A4, 0, ch      # drawn in the leaf's own frame, turned below
    else:
        size = A4
        ox = (A4[0] - cw) / 2 if page == 'a4-center' else 0
        top = A4[1]
    ox += book['offsetX'] * mm
    top -= book['offsetY'] * mm

    def at(spec):                      # layout mm (top-left) -> PDF points (bottom-left)
        return ox + spec['x'] * mm, top - spec['y'] * mm

    buf = io.BytesIO()
    c = rl_canvas.Canvas(buf, pagesize=size)
    c.setTitle('Cheque')

    if upright:
        if test:
            _feed_note(c, page)
        # The leaf stands up in the middle of the A4 sheet, its top edge at the top
        # of the page. Map the leaf frame (u along the cheque, v up it, origin at
        # its bottom-left) onto the page with a quarter turn.
        x0 = (A4[0] - ch) / 2
        if page == 'a4-upright-left':        # left end first: turned clockwise
            c.transform(0, -1, 1, 0, x0, A4[1])
        else:                                # right end first: turned anticlockwise
            c.transform(0, 1, -1, 0, x0 + ch, A4[1] - cw)

    if test:
        _draw_guides(c, lay, ox, top, cw, ch)

    # Date
    d = lay['date']
    c.setFont(font, d['size'])
    x, y = at(d)
    digits = _date_digits(data['chequeDate'])
    if d.get('style') == 'boxes':
        pitch, gap = d.get('pitch', 5.6) * mm, d.get('groupGap', 0) * mm
        for i, ch_ in enumerate(digits):
            extra = gap * (1 if i >= 2 else 0) + gap * (1 if i >= 4 else 0)
            c.drawCentredString(x + i * pitch + pitch / 2 + extra, y, ch_)
    else:
        c.drawString(x, y, '%s/%s/%s' % (digits[:2], digits[2:4], digits[4:]))

    # Payee (shrinks to fit its line)
    p = lay['payee']
    x, y = at(p)
    payee = starred(lay, data['payee'])
    psize = p['size']
    while stringWidth(payee, font, psize) > p.get('width', 150) * mm and psize > 7:
        psize -= 0.5
    c.setFont(font, psize)
    c.drawString(x, y, payee)

    # "or the Bearer" struck out
    b = lay.get('bearer') or {}
    if b.get('show'):
        c.setFont(font, b['size'])
        c.drawString(*at(b), BEARER_STRIKE)

    # Amount in words
    line1, line2, wsize = fit_words(lay, data['words'])
    c.setFont(font, wsize)
    c.drawString(*at(lay['words1']), line1)
    if line2:
        c.drawString(*at(lay['words2']), line2)

    # Amount in figures
    a = lay['amount']
    c.setFont(font, a['size'])
    c.drawString(*at(a), starred(lay, '{:,.2f}'.format(float(data['amount']))))

    # Crossing "NOT NEGOTIABLE / A/C PAYEE ONLY", ticked per cheque (never on a cash
    # cheque). Drawn the way Chrysanth printed it on Newell's RAK leaf: two lines
    # between two rules, sloping up across the top-left corner. (x, y) is the left end
    # of the lower rule; everything else scales with the text size.
    if data.get('acPayee'):
        _draw_crossing(c, lay['acPayee'], font, at)

    c.showPage()
    c.save()
    return buf.getvalue()


CROSSING = ('NOT NEGOTIABLE', 'A/C PAYEE ONLY')


def _draw_crossing(c, k, font, at):
    size = k['size']
    u = size / 8.0 * mm                # proportions measured at 8 pt on the RAK photo
    c.saveState()
    c.translate(*at(k))
    c.rotate(k.get('angle', 35))
    c.setLineWidth(0.9)
    c.line(0, 0, 38 * u, 0)                       # lower rule
    c.line(5.7 * u, 8.4 * u, 31 * u, 8.4 * u)     # upper rule
    c.setFont(font, size)
    c.drawString(5.5 * u, 5.3 * u, CROSSING[0])
    c.drawString(5.5 * u, 1.5 * u, CROSSING[1])
    c.restoreState()


def _feed_note(c, page):
    """On a test sheet, say which way round the leaf goes in."""
    end = 'bank-name' if page == 'a4-upright-left' else 'date'
    c.saveState()
    c.setFillGray(0.35)
    c.setFont('Helvetica', 7)
    c.drawCentredString(A4[0] / 2, 12 * mm, 'Test sheet. Feed the cheque leaf standing up, centred in the tray, '
                        'face up, the %s end going into the printer first (the top of this page).' % end)
    c.restoreState()


def _draw_guides(c, lay, ox, top, cw, ch):
    """Leaf outline, mm ruler along the top and left edges, and a labelled mark per field."""
    c.saveState()
    c.setStrokeGray(0.55)
    c.setFillGray(0.45)
    c.setLineWidth(0.3)
    c.rect(ox, top - ch, cw, ch)
    c.setFont('Helvetica', 5)
    for m in range(0, int(lay['width']) + 1, 5):
        tick = 3 if m % 10 == 0 else 1.5
        c.line(ox + m * mm, top, ox + m * mm, top - tick * mm)
        if m % 20 == 0 and m:
            c.drawCentredString(ox + m * mm, top - 5.5 * mm, str(m))
    for m in range(0, int(lay['height']) + 1, 5):
        tick = 3 if m % 10 == 0 else 1.5
        c.line(ox, top - m * mm, ox + tick * mm, top - m * mm)
        if m % 20 == 0 and m:
            c.drawString(ox + 4 * mm, top - m * mm - 1.5, str(m))
    names = {'date': 'Date', 'payee': 'Pay to', 'words1': 'Words 1', 'words2': 'Words 2',
             'amount': 'AED', 'acPayee': 'A/C Payee', 'bearer': 'Bearer'}
    for key, label in names.items():
        spec = lay.get(key) or {}
        if not spec or (key == 'bearer' and not spec.get('show')):
            continue
        x, y = ox + spec['x'] * mm, top - spec['y'] * mm
        c.line(x - 2 * mm, y, x + 2 * mm, y)
        c.line(x, y - 2 * mm, x, y + 2 * mm)
        c.drawString(x + 1 * mm, y - 3.5 * mm, label)
        if spec.get('width'):
            c.setDash(1, 2)
            c.line(x, y - 0.6 * mm, x + spec['width'] * mm, y - 0.6 * mm)
            c.setDash()
    c.restoreState()
