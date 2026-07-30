"""
artsize.py
----------
Report an artwork's real size.

  * If the page has crop / trim marks drawn in the artwork, the size is the trim
    rectangle those marks define. When the marks are doubled (an outer *bleed*
    set plus an inner *trim* set) the **inner (trim)** marks are used.
  * If no marks are found, the size is the page (MediaBox) size.

Read-only. Reuses the crop-mark detector from pagesplit.py.
"""

from __future__ import annotations

import io
from typing import List

import fitz  # PyMuPDF
import numpy as np
import pikepdf

from pagesplit import _detect_marks

MM = 72.0 / 25.4


def _detect_content_bleed(fpage, trim: List[float], mb: List[float]) -> float:
    """Estimate the bleed (mm) by how far artwork colour extends past the trim.

    Used when a file has only trim marks (no separate bleed marks). We rasterise
    to grey and, at several interior points on each trim edge, scan outward until
    the colour turns to paper white. Bleed is designed uniform, but light-coloured
    edges under-read, so we take the largest edge result. 0 if none is found."""
    mx0, my0, mx1, my1 = mb
    tx0, ty0, tx1, ty1 = trim
    zoom = 3.0
    try:
        pm = fpage.get_pixmap(matrix=fitz.Matrix(zoom, zoom),
                              colorspace=fitz.csGRAY, alpha=False)
        a = np.frombuffer(pm.samples, np.uint8).reshape(pm.height, pm.width)
    except Exception:
        return 0.0
    H, W = a.shape
    thr = 250  # >= thr counts as paper white
    cap = (min(tx0 - mx0, mx1 - tx1, ty0 - my0, my1 - ty1)) * zoom
    if cap <= 1:
        return 0.0
    cap = int(cap)

    def col(x):
        return int(round((x - mx0) * zoom))

    def row(y):
        return int(round((my1 - y) * zoom))

    def scan(points, dx, dy):
        best = 0
        for (x, y) in points:
            c, r = col(x), row(y)
            if not (0 <= c < W and 0 <= r < H) or a[r, c] >= thr:
                continue  # no ink sitting on the trim edge here -> can't measure
            d, cc, rr = 0, c, r
            while 0 <= cc < W and 0 <= rr < H and d < cap and a[rr, cc] < thr:
                cc += dx
                rr += dy
                d += 1
            best = max(best, d)
        return best / zoom

    fr = (0.25, 0.4, 0.5, 0.6, 0.75)
    ys = [ty0 + (ty1 - ty0) * f for f in fr]
    xs = [tx0 + (tx1 - tx0) * f for f in fr]
    edges = [
        scan([(tx0, y) for y in ys], -1, 0),   # left
        scan([(tx1, y) for y in ys], +1, 0),   # right
        scan([(x, ty0) for x in xs], 0, +1),   # bottom
        scan([(x, ty1) for x in xs], 0, -1),   # top
    ]
    return max(edges) / MM  # mm


def _inner_pair(vals: List[float]) -> tuple[float, float]:
    """The trim edges among a sorted list of mark positions.

    2 marks  -> those two are the trim edges.
    >=4 marks -> an outer (bleed) pair plus an inner (trim) pair: take the inner
                 pair (second and second-to-last), which also skips any centre /
                 gutter mark on an imposed sheet.
    """
    if len(vals) >= 4:
        return vals[1], vals[-2]
    return vals[0], vals[-1]


def _measure_page(page: pikepdf.Page, fpage) -> dict:
    mb = [float(v) for v in page.mediabox]
    pw, ph = mb[2] - mb[0], mb[3] - mb[1]
    entry = {
        "page_w_mm": round(pw / MM, 2),
        "page_h_mm": round(ph / MM, 2),
        "has_marks": False,
        "double_marks": False,
        "source": "page size (no crop marks found)",
        "art_w_mm": round(pw / MM, 2),
        "art_h_mm": round(ph / MM, 2),
    }

    # A TrimBox smaller than the MediaBox is worth reporting even without marks.
    try:
        tb = [float(v) for v in page.trimbox]
        if (tb[2] - tb[0]) < pw - 1 or (tb[3] - tb[1]) < ph - 1:
            entry["pdf_trim_w_mm"] = round((tb[2] - tb[0]) / MM, 2)
            entry["pdf_trim_h_mm"] = round((tb[3] - tb[1]) / MM, 2)
    except Exception:
        pass

    vx, hy = _detect_marks(fpage, mb[0], mb[3])
    if len(vx) >= 2 and len(hy) >= 2:
        tx0, tx1 = _inner_pair(vx)
        ty0, ty1 = _inner_pair(hy)
        tw, th = tx1 - tx0, ty1 - ty0
        # Sanity: a real trim is a decent chunk of the sheet and never larger.
        if (tw > 3 and th > 3 and tw <= pw + 1 and th <= ph + 1
                and tw >= pw * 0.25 and th >= ph * 0.25):
            entry["has_marks"] = True
            entry["double_marks"] = (len(vx) >= 4 or len(hy) >= 4)
            entry["art_w_mm"] = round(tw / MM, 2)
            entry["art_h_mm"] = round(th / MM, 2)
            entry["source"] = ("inner trim marks (double marks)"
                               if entry["double_marks"] else "trim marks")
            if entry["double_marks"]:
                # Bleed marks give the bleed rectangle directly (outer marks).
                bw, bh = vx[-1] - vx[0], hy[-1] - hy[0]
                entry["bleed_w_mm"] = round(bw / MM, 2)
                entry["bleed_h_mm"] = round(bh / MM, 2)
                entry["bleed_mm"] = round(((bw - tw) / 2) / MM, 2)
                entry["bleed_source"] = "bleed marks"
            else:
                # Only trim marks: estimate the bleed from how far colour extends.
                b = _detect_content_bleed(fpage, [tx0, ty0, tx1, ty1], mb)
                if b >= 1.0:
                    entry["bleed_mm"] = round(b, 1)
                    entry["bleed_w_mm"] = round((tw / MM) + 2 * b, 2)
                    entry["bleed_h_mm"] = round((th / MM) + 2 * b, 2)
                    entry["bleed_source"] = "artwork content (approx)"
    return entry


def measure(pdf_bytes: bytes) -> dict:
    """Return {"pages": [ {..per page..} ]}."""
    pages = []
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf:
        fdoc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            for i, page in enumerate(pdf.pages):
                entry = _measure_page(page, fdoc[i])
                entry["page"] = i + 1
                pages.append(entry)
        finally:
            fdoc.close()
    return {"pages": pages}
