"""
pagesplit.py
------------
Cut every page of a PDF in half, turning one sheet into two — e.g. an A4 spread
into two A5 pages.

Unlike split_engine.py (which detects booklet *reader spreads* — single covers
plus facing-page spreads — and needs that structure), this makes no assumptions:
it just halves each page. That's what you want when you only have a spread (or
any oversized page) and simply need it guillotined down the middle.

Direction:
  * "auto"        — cut the longer side, so A4 -> 2×A5 whichever way it's oriented
                    (landscape cuts left/right, portrait cuts top/bottom);
  * "vertical"    — always cut left | right;
  * "horizontal"  — always cut top | bottom.

The cut is made on the **TrimBox** (the real artwork size), not the MediaBox —
so a 314×210 mm trim with existing bleed/marks around it splits into two clean
157×210 mm halves, discarding the old outer bleed and marks (the caller then
adds fresh bleed + marks around each half). If a page has no TrimBox we fall back
to its MediaBox.

No rasterization: each half is the source page placed as a Form XObject and
clipped, so CMYK and vector data are preserved exactly. The two halves come out
in reading order (left-then-right, or top-then-bottom).
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import List

import pikepdf
from pikepdf import Array, Dictionary, Name, Pdf

MM = 72.0 / 25.4  # PDF points per millimetre


@dataclass
class Options:
    direction: str = "auto"    # "auto" | "vertical" | "horizontal"
    split_on: str = "media"    # which box to cut at:
                               #   "media" -> cut the whole sheet in half and keep
                               #             every half exactly as-is (bleed and marks
                               #             already baked into the artwork are kept);
                               #   "trim"  -> cut the TrimBox in half (the caller then
                               #             adds fresh bleed/marks to each half).
    pull_bleed: bool = False   # trim-split only: pull the source's real bleed all around
    bleed_mm: float = 5.0      # bleed width to pull in pull_bleed mode
    set_boxes: bool = True     # media-split only: detect the artwork's own crop marks
                               # and set each half's TrimBox/BleedBox from them, so a
                               # PDF reader reports the real page (trim) size.


@dataclass
class PageInfo:
    index: int          # 0-based source page index
    w_mm: float
    h_mm: float
    half_w_mm: float
    half_h_mm: float
    direction: str      # resolved direction for this page ("vertical"/"horizontal")


@dataclass
class Report:
    pages: List[PageInfo] = field(default_factory=list)
    output_page_count: int = 0
    warnings: List[str] = field(default_factory=list)


def _box(page: pikepdf.Page, attr: str) -> List[float]:
    return [float(v) for v in getattr(page, attr)]


def _trim_or_media(page: pikepdf.Page) -> List[float]:
    """TrimBox if present, otherwise MediaBox (points)."""
    try:
        return _box(page, "trimbox")
    except Exception:
        return _box(page, "mediabox")


def _split_box(page: pikepdf.Page, opts: Options) -> List[float]:
    """The box the cut is measured on (MediaBox for a whole-sheet cut)."""
    if opts.split_on == "media":
        return _box(page, "mediabox")
    return _trim_or_media(page)


def _resolved_dir(w: float, h: float, opts: Options) -> str:
    """Which way to cut this page."""
    if opts.direction == "vertical":
        return "vertical"
    if opts.direction == "horizontal":
        return "horizontal"
    return "vertical" if w >= h else "horizontal"  # auto: cut the longer side


# --------------------------------------------------------------------------- #
# Inspection
# --------------------------------------------------------------------------- #

def inspect(pdf: Pdf, opts: Options = Options()) -> Report:
    """Report each page's size, the cut direction, and the resulting half size."""
    rep = Report()
    for i, page in enumerate(pdf.pages):
        t = _split_box(page, opts)
        w, h = t[2] - t[0], t[3] - t[1]
        d = _resolved_dir(w, h, opts)
        hw, hh = (w / 2, h) if d == "vertical" else (w, h / 2)
        if int(page.obj.get("/Rotate", 0)) % 360 != 0:
            rep.warnings.append(
                f"Page {i + 1} has a /Rotate value; it is cut by its MediaBox, "
                "which may not match the rotated view.")
        rep.pages.append(
            PageInfo(
                index=i,
                w_mm=round(w / MM, 2),
                h_mm=round(h / MM, 2),
                half_w_mm=round(hw / MM, 2),
                half_h_mm=round(hh / MM, 2),
                direction=d,
            )
        )
    rep.output_page_count = 2 * len(rep.pages)
    return rep


# --------------------------------------------------------------------------- #
# Crop-mark detection (to recover the real trim/bleed of a marks-baked sheet)
# --------------------------------------------------------------------------- #

def _cluster(vals: List[float], tol: float = 3.0) -> List[float]:
    """Group nearby values (within tol pts) and return each group's mean, sorted."""
    return [c for c, _n in _cluster_counted(vals, tol)]


def _cluster_counted(vals: List[float], tol: float = 3.0):
    """Like _cluster but return (mean, count) per group."""
    groups: List[List[float]] = []
    for v in sorted(vals):
        if groups and v - groups[-1][-1] <= tol:
            groups[-1].append(v)
        else:
            groups.append([v])
    return [(sum(g) / len(g), len(g)) for g in groups]


def _keep_marks(vals: List[float], tol: float = 3.0) -> List[float]:
    """Cluster mark positions and keep the reliable ones.

    A real trim edge is marked at both its ends, so its position shows up at least
    twice; a stray one-off (a design bar that merely looks mark-shaped) shows up
    once. When at least two positions repeat we trust those and drop the singles;
    otherwise we keep everything (better to try than to give up)."""
    counted = _cluster_counted(vals, tol)
    strong = [c for c, n in counted if n >= 2]
    if len(strong) >= 2:
        return strong
    return [c for c, _n in counted]


def _detect_marks(fpage, mx0: float, my1: float):
    """Detect crop marks on a page; return (vx, hy) sorted in PDF points.

    Marks may be drawn as short *stroked lines* or as thin *filled rectangles*
    (bars); both are handled. vx = x-positions of vertical marks (left/right/gutter
    edges), hy = y-positions of horizontal marks (top/bottom edges). fitz uses a
    top-left origin, so we map (fx, fy) -> PDF (mx0+fx, my1-fy)."""
    vx: List[float] = []
    hy: List[float] = []
    for dr in fpage.get_drawings():
        for it in dr.get("items", []):
            kind = it[0]
            if kind == "l":
                a, b = it[1], it[2]
                x0, y0, x1, y1 = a.x, a.y, b.x, b.y
                length = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
                if length > 60 or length < 2:
                    continue
                if abs(x1 - x0) < 0.6 and abs(y1 - y0) > 2:
                    vx.append(mx0 + (x0 + x1) / 2)
                elif abs(y1 - y0) < 0.6 and abs(x1 - x0) > 2:
                    hy.append(my1 - (y0 + y1) / 2)
            elif kind == "re":
                r = it[1]
                w, h = abs(r.x1 - r.x0), abs(r.y1 - r.y0)
                lo, hi = min(w, h), max(w, h)
                if lo > 2.5 or hi < 3 or hi > 60:  # a thin short bar = a mark stroke
                    continue
                cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
                if w <= h:                          # tall thin bar -> vertical mark
                    vx.append(mx0 + cx)
                else:                               # wide thin bar -> horizontal mark
                    hy.append(my1 - cy)
    return _keep_marks(vx), _keep_marks(hy)


def _mark_edges(fpage, mb: List[float], direction: str):
    """From detected marks, recover (trim, bleed, gutter) for a marks-baked sheet.

    Returns dict with trim/bleed rectangles [x0,y0,x1,y1] (the full spread trim)
    and the gutter coordinate on the cut axis, or None if the marks don't look
    like a sane crop-mark set."""
    mx0, my0, mx1, my1 = mb
    vx, hy = _detect_marks(fpage, mx0, my1)
    if len(vx) < 4 or len(hy) < 4:
        return None
    # trim edges are the marks just inside the outermost (bleed) marks.
    tx0, tx1 = vx[1], vx[-2]
    ty0, ty1 = hy[1], hy[-2]
    bx0, bx1 = vx[0], vx[-1]
    by0, by1 = hy[0], hy[-1]
    if not (mx0 <= bx0 < tx0 < tx1 < bx1 <= mx1 + 1):
        return None
    if not (my0 <= by0 < ty0 < ty1 < by1 <= my1 + 1):
        return None
    # gutter = the mark nearest the sheet centre on the cut axis.
    if direction == "vertical":
        cx = (mx0 + mx1) / 2
        gut = min(vx, key=lambda v: abs(v - cx))
        if abs(gut - cx) > (mx1 - mx0) * 0.15:
            gut = cx  # no centre mark found; cut geometrically
        if not (tx0 < gut < tx1):
            return None
    else:
        cy = (my0 + my1) / 2
        gut = min(hy, key=lambda v: abs(v - cy))
        if abs(gut - cy) > (my1 - my0) * 0.15:
            gut = cy
        if not (ty0 < gut < ty1):
            return None
    # sanity: the trim should be a big chunk of the sheet, not a stray rectangle.
    if (tx1 - tx0) < (mx1 - mx0) * 0.4 or (ty1 - ty0) < (my1 - my0) * 0.4:
        return None
    return {"trim": [tx0, ty0, tx1, ty1], "bleed": [bx0, by0, bx1, by1], "gutter": gut}


# --------------------------------------------------------------------------- #
# Splitting
# --------------------------------------------------------------------------- #

def _build_half(out: Pdf, src: pikepdf.Page, clip: List[float],
                trim, bleed, warnings: List[str], page_no: int) -> pikepdf.Page:
    """Place the source clipped to `clip` (source coords) as one output page.

    The output MediaBox = clip (normalised to a 0,0 origin). trim/bleed, if given
    (source coords), become the TrimBox/BleedBox. Nothing is added or mirrored."""
    mb = _box(src, "mediabox")
    fref = out.copy_foreign(src.as_form_xobject())
    matrix = [float(v) for v in fref.get("/Matrix", [1, 0, 0, 1, 0, 0])]
    if matrix == [1, 0, 0, 1, 0, 0]:
        fref.BBox = Array(mb)
    else:
        warnings.append(
            f"Page {page_no} is rotated/transformed; the split may be misaligned.")

    x0, y0, x1, y1 = clip
    w, h = x1 - x0, y1 - y0
    content = (f"q 0 0 {w:.3f} {h:.3f} re W n "
               f"1 0 0 1 {-x0:.3f} {-y0:.3f} cm /Fm0 Do Q\n")

    def norm(b):
        return Array([b[0] - x0, b[1] - y0, b[2] - x0, b[3] - y0])

    page_dict = Dictionary(
        Type=Name.Page,
        MediaBox=Array([0, 0, w, h]),
        CropBox=Array([0, 0, w, h]),
        Resources=Dictionary(XObject=Dictionary(Fm0=fref)),
        Contents=out.make_stream(content.encode("latin-1")),
    )
    if trim is not None:
        page_dict[Name("/TrimBox")] = norm(trim)
    if bleed is not None:
        page_dict[Name("/BleedBox")] = norm(bleed)
    return pikepdf.Page(out.make_indirect(page_dict))


def _media_halves(out: Pdf, src: pikepdf.Page, direction: str, fpage,
                  warnings: List[str], page_no: int) -> List[pikepdf.Page]:
    """Cut the whole sheet in half, keeping each half as-is. When crop marks are
    detected, set each half's TrimBox/BleedBox from them; otherwise the halves are
    plain half-sheets."""
    mb = _box(src, "mediabox")
    mx0, my0, mx1, my1 = mb
    edges = _mark_edges(fpage, mb, direction) if fpage is not None else None
    if edges is None:
        if fpage is not None:
            warnings.append(
                f"Page {page_no}: couldn't read crop marks; split without setting "
                "a TrimBox (the halves are plain half-sheets).")

    if direction == "vertical":
        gut = edges["gutter"] if edges else (mx0 + mx1) / 2
        specs = [
            ([mx0, my0, gut, my1], "L"),   # left half
            ([gut, my0, mx1, my1], "R"),   # right half
        ]
    else:
        gut = edges["gutter"] if edges else (my0 + my1) / 2
        specs = [
            ([mx0, gut, mx1, my1], "T"),   # top half (reading order first)
            ([mx0, my0, mx1, gut], "B"),   # bottom half
        ]

    pages = []
    for clip, part in specs:
        trim = bleed = None
        if edges:
            t = edges["trim"]
            b = edges["bleed"]
            if direction == "vertical":
                if part == "L":
                    trim = [t[0], t[1], gut, t[3]]
                    bleed = [b[0], b[1], gut, b[3]]
                else:
                    trim = [gut, t[1], t[2], t[3]]
                    bleed = [gut, b[1], b[2], b[3]]
            else:
                if part == "T":
                    trim = [t[0], gut, t[2], t[3]]
                    bleed = [b[0], gut, b[2], b[3]]
                else:
                    trim = [t[0], t[1], t[2], gut]
                    bleed = [b[0], b[1], b[2], gut]
        pages.append(_build_half(out, src, clip, trim, bleed, warnings, page_no))
    return pages

def _make_half(out: Pdf, src: pikepdf.Page, direction: str, part: str,
               opts: Options, warnings: List[str], page_no: int) -> pikepdf.Page:
    """Build one output half. part is L/R (vertical) or T/B (horizontal).

    - split_on "media": cut the whole sheet in half and keep each half exactly
      as-is (any bleed and crop marks baked into the artwork are preserved; the
      output box matches the half-sheet). Nothing is added or removed.
    - split_on "trim", pull_bleed: cut the TrimBox and grow the clip by bleed_mm
      so the source's real bleed is carried into a BleedBox (outer bleed on the
      outer edges, the neighbour's artwork across the cut on the inner edge).
    - split_on "trim", no pull_bleed: clip to the half-trim exactly (old bleed/
      marks outside the trim are dropped; the caller adds fresh bleed/marks).
    """
    mb = _box(src, "mediabox")
    ref = _split_box(src, opts)
    rx0, ry0, rx1, ry1 = ref
    w, h = rx1 - rx0, ry1 - ry0

    fref = out.copy_foreign(src.as_form_xobject())
    # as_form_xobject() bakes a Matrix and clips the BBox to the TrimBox; widen it
    # to the MediaBox on unrotated pages so all content (marks, bleed) is available.
    # Shift math assumes that identity matrix.
    matrix = [float(v) for v in fref.get("/Matrix", [1, 0, 0, 1, 0, 0])]
    if matrix == [1, 0, 0, 1, 0, 0]:
        fref.BBox = Array(mb)
    else:
        warnings.append(
            f"Page {page_no} is rotated/transformed; the split may be misaligned.")

    # (src_x0, src_y0) = the source-space corner of this half's rectangle.
    if direction == "vertical":
        hw, hh = w / 2, h
        src_x0 = rx0 if part == "L" else rx0 + hw
        src_y0 = ry0
    else:  # horizontal
        hw, hh = w, h / 2
        src_x0 = rx0
        src_y0 = ry0 if part == "B" else ry0 + hh

    if opts.split_on == "trim" and opts.pull_bleed:
        b = opts.bleed_mm * MM
        # Trim is inset by b; the b-wide margin all around is real source content.
        sx, sy = b - src_x0, b - src_y0
        mw, mh = hw + 2 * b, hh + 2 * b
        content = (f"q 0 0 {mw:.3f} {mh:.3f} re W n "
                   f"1 0 0 1 {sx:.3f} {sy:.3f} cm /Fm0 Do Q\n")
        page_dict = Dictionary(
            Type=Name.Page,
            MediaBox=Array([0, 0, mw, mh]),
            CropBox=Array([0, 0, mw, mh]),
            TrimBox=Array([b, b, b + hw, b + hh]),
            BleedBox=Array([0, 0, mw, mh]),
            Resources=Dictionary(XObject=Dictionary(Fm0=fref)),
            Contents=out.make_stream(content.encode("latin-1")),
        )
    else:
        # Clip to the half-rectangle. For "media" this keeps the whole half-sheet
        # (baked bleed/marks preserved); for "trim" it's the bare half-trim.
        sx, sy = -src_x0, -src_y0
        content = (f"q 0 0 {hw:.3f} {hh:.3f} re W n "
                   f"1 0 0 1 {sx:.3f} {sy:.3f} cm /Fm0 Do Q\n")
        page_dict = Dictionary(
            Type=Name.Page,
            MediaBox=Array([0, 0, hw, hh]),
            CropBox=Array([0, 0, hw, hh]),
            Resources=Dictionary(XObject=Dictionary(Fm0=fref)),
            Contents=out.make_stream(content.encode("latin-1")),
        )
    return pikepdf.Page(out.make_indirect(page_dict))


def split_in_half(in_bytes: bytes, opts: Options = Options()) -> tuple[bytes, Report]:
    """Cut every page in half. Returns (pdf_bytes, report)."""
    src = Pdf.open(io.BytesIO(in_bytes))
    rep = inspect(src, opts)

    # For a whole-sheet ("keep original") split we can read the artwork's own crop
    # marks with PyMuPDF to recover the real trim/bleed for each half.
    fdoc = None
    if opts.split_on == "media" and opts.set_boxes:
        try:
            import fitz  # PyMuPDF
            fdoc = fitz.open(stream=in_bytes, filetype="pdf")
        except Exception:
            fdoc = None

    out = Pdf.new()
    for p in rep.pages:
        spage = src.pages[p.index]
        if opts.split_on == "media":
            fpage = fdoc[p.index] if fdoc is not None else None
            out.pages.extend(
                _media_halves(out, spage, p.direction, fpage, rep.warnings, p.index + 1))
        else:
            parts = ("L", "R") if p.direction == "vertical" else ("T", "B")
            for part in parts:
                out.pages.append(_make_half(out, spage, p.direction, part,
                                            opts, rep.warnings, p.index + 1))

    if fdoc is not None:
        fdoc.close()
    buf = io.BytesIO()
    out.save(buf)
    src.close()
    return buf.getvalue(), rep
