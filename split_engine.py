"""
split_engine.py
---------------
Split a booklet PDF exported as *reader spreads* (two-up facing pages) into an
all-single-page, print-ready PDF.

A reader-spread booklet typically has the first and last pages as single pages,
and every page in between as a two-up spread (two single pages side by side).
This engine:

  * keeps single pages untouched,
  * splits every spread into a left half and a right half (reading order),
  * preserves the original outer bleed and trim/registration marks,
  * supplies inner-gutter bleed by pulling the neighbouring half's artwork
    across the fold (it flows continuously in a spread),
  * generates fresh registration crop marks at the two inner corners,

so every output page is a complete single page, structurally identical to the
original single pages (same MediaBox / TrimBox / BleedBox / CropBox / ArtBox).

No rasterization: page content is placed as a Form XObject, so CMYK and vector
data are preserved exactly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

import pikepdf
from pikepdf import Array, Dictionary, Name, Pdf

MM = 72.0 / 25.4  # PDF points per millimetre


@dataclass
class Options:
    """Tunable processing parameters (all lengths in millimetres)."""

    match_original_marks: bool = True  # replicate the file's own corner marks on the gutter
    mark_length_mm: float = 5.0       # fallback: length of each generated crop-mark segment
    mark_gap_mm: Optional[float] = None  # fallback: gap from trim to mark start; None -> bleed
    mark_line_width_pt: float = 0.25  # fallback: hairline weight for generated marks
    registration_marks: bool = True   # fallback: CMYK 1 1 1 1 (all plates); False: K only
    spread_tolerance_mm: float = 2.0  # width tolerance when detecting a 2-up spread


@dataclass
class PageInfo:
    index: int            # 0-based source page index
    media_mm: List[float]
    trim_mm: List[float]
    trim_w_mm: float
    trim_h_mm: float
    kind: str             # "single" | "spread" | "other"


@dataclass
class Report:
    pages: List[PageInfo] = field(default_factory=list)
    single_trim_w_mm: float = 0.0
    output_page_count: int = 0
    warnings: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Geometry helpers
# --------------------------------------------------------------------------- #

def _box(page: pikepdf.Page, attr: str) -> List[float]:
    """Return a page box as [x0, y0, x1, y1] floats (points)."""
    return [float(v) for v in getattr(page, attr)]


def _trim_or_media(page: pikepdf.Page) -> List[float]:
    """TrimBox if present, otherwise MediaBox (in points)."""
    try:
        return _box(page, "trimbox")
    except Exception:
        return _box(page, "mediabox")


# --------------------------------------------------------------------------- #
# Inspection / classification
# --------------------------------------------------------------------------- #

def inspect(pdf: Pdf, opts: Options = Options()) -> Report:
    """Classify each page as single / spread / other and report geometry."""
    rep = Report()

    # Reference single trim width = the smallest trim width across the document.
    trim_widths = []
    for page in pdf.pages:
        tb = _trim_or_media(page)
        trim_widths.append(tb[2] - tb[0])
    single_w = min(trim_widths) if trim_widths else 0.0
    rep.single_trim_w_mm = round(single_w / MM, 2)

    tol = opts.spread_tolerance_mm * MM
    for i, page in enumerate(pdf.pages):
        mb = _box(page, "mediabox")
        tb = _trim_or_media(page)
        w = tb[2] - tb[0]
        h = tb[3] - tb[1]
        if abs(w - 2 * single_w) <= tol:
            kind = "spread"
        elif abs(w - single_w) <= tol:
            kind = "single"
        else:
            kind = "other"
        rep.pages.append(
            PageInfo(
                index=i,
                media_mm=[round(v / MM, 2) for v in mb],
                trim_mm=[round(v / MM, 2) for v in tb],
                trim_w_mm=round(w / MM, 2),
                trim_h_mm=round(h / MM, 2),
                kind=kind,
            )
        )

    n_out = 0
    for p in rep.pages:
        n_out += 2 if p.kind == "spread" else 1
        if p.kind == "other":
            rep.warnings.append(
                f"Page {p.index + 1}: trim width {p.trim_w_mm} mm is neither a "
                f"single ({rep.single_trim_w_mm} mm) nor a spread "
                f"({round(2 * rep.single_trim_w_mm, 2)} mm); passed through unchanged."
            )
    rep.output_page_count = n_out
    return rep


# --------------------------------------------------------------------------- #
# Splitting
# --------------------------------------------------------------------------- #

class _SinglePageTemplate:
    """The box geometry of a reference single page, used for every output page."""

    def __init__(self, page: pikepdf.Page):
        self.media = _box(page, "mediabox")
        self.trim = _trim_or_media(page)
        try:
            self.bleed = _box(page, "bleedbox")
        except Exception:
            self.bleed = list(self.trim)
        try:
            self.crop = _box(page, "cropbox")
        except Exception:
            self.crop = list(self.media)
        try:
            self.art = _box(page, "artbox")
        except Exception:
            self.art = list(self.trim)

        self.SW = self.media[2] - self.media[0]
        self.SH = self.media[3] - self.media[1]
        self.tlx, self.tly, self.trx, self.try_ = self.trim
        self.tw = self.trx - self.tlx
        # Uniform bleed amount (left side); fall back to 3 mm if no bleed box.
        self.bleed_amt = self.tlx - self.bleed[0] if self.bleed != self.trim else 3.0 * MM


def _norm(box: List[float], template_media: List[float]) -> Array:
    """Shift a template box so its MediaBox origin is (0,0) for the output page."""
    ox, oy = template_media[0], template_media[1]
    return Array([box[0] - ox, box[1] - oy, box[2] - ox, box[3] - oy])


# A detected mark segment: (x0, y0, x1, y1, line_width_pt, is_white_knockout),
# in coordinates normalised to a (0,0) MediaBox origin.
MarkSeg = tuple


def _detect_corner_marks(
    fpage, media: List[float], trim: List[float], bleed: List[float]
) -> tuple[List[MarkSeg], List[MarkSeg]]:
    """Find the page's existing corner marks, split into left-edge and right-edge sets.

    Uses PyMuPDF vector extraction. A segment counts as a mark when it is a short,
    axis-aligned stroke that reaches *beyond the BleedBox* (real artwork never does),
    which cleanly separates crop/bleed marks from page content. Returns segments in
    coordinates normalised to a (0,0) origin, ready to stamp onto an output half whose
    trim box matches this page's trim box.
    """
    ox, oy = media[0], media[1]
    tlx, _tly, trx, _try = trim
    blx, bly, brx, bry = bleed
    cx = (tlx + trx) / 2.0
    eps = 0.1
    left: List[MarkSeg] = []
    right: List[MarkSeg] = []
    for dr in fpage.get_drawings():
        width = dr.get("width") or 0.25
        color = dr.get("color")  # stroke colour as RGB tuple, or None
        is_white = color is not None and min(color) > 0.8
        for item in dr.get("items", []):
            if item[0] != "l":  # straight line segment only
                continue
            p1, p2 = item[1], item[2]
            x0, y0, x1, y1 = p1.x, p1.y, p2.x, p2.y
            axis_aligned = abs(x1 - x0) < 0.5 or abs(y1 - y0) < 0.5
            length = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
            beyond_bleed = (
                min(x0, x1) < blx - eps or max(x0, x1) > brx + eps
                or min(y0, y1) < bly - eps or max(y0, y1) > bry + eps
            )
            if not (axis_aligned and length < 30.0 and beyond_bleed):
                continue
            seg = (x0 - ox, y0 - oy, x1 - ox, y1 - oy, round(width, 3), is_white)
            if min(x0, x1) >= cx:
                right.append(seg)
            elif max(x0, x1) <= cx:
                left.append(seg)
    return left, right


def _emit_segments(segs: List[MarkSeg]) -> str:
    """Render detected mark segments as content-stream ops.

    Registration ink (the original marks use a Separation 'All' plate) is reproduced
    as DeviceCMYK 1 1 1 1 — identical on a CMYK device. White knockouts become
    DeviceCMYK 0 0 0 0. Knockouts are drawn first so the ink lines sit on top, and
    segments are grouped by (colour, width) to minimise graphics-state churn.
    """
    groups: dict = {}
    for x0, y0, x1, y1, w, is_white in segs:
        groups.setdefault((is_white, w), []).append((x0, y0, x1, y1))
    out = []
    # whites (knockouts) first, then registration ink on top
    for (is_white, w) in sorted(groups, key=lambda k: (not k[0], k[1])):
        color = "0 0 0 0 k 0 0 0 0 K" if is_white else "1 1 1 1 k 1 1 1 1 K"
        lines = "\n".join(
            f"{x0:.3f} {y0:.3f} m {x1:.3f} {y1:.3f} l S" for x0, y0, x1, y1 in groups[(is_white, w)]
        )
        out.append(f"q {color} {w:.3f} w\n{lines}\nQ\n")
    return "".join(out)


def _generated_marks(t: _SinglePageTemplate, side: str, opts: Options) -> str:
    """Fallback: synthesise simple corner marks when none could be detected."""
    gap = (opts.mark_gap_mm * MM) if opts.mark_gap_mm is not None else t.bleed_amt
    mlen = opts.mark_length_mm * MM
    inner_x = t.trx if side == "L" else t.tlx     # inner trim vertical line
    d = 1.0 if side == "L" else -1.0              # outward direction (toward margin)
    hx0 = inner_x + d * gap
    hx1 = inner_x + d * (gap + mlen)
    top, bot = t.try_, t.tly
    segs = [
        f"{inner_x:.3f} {top + gap:.3f} m {inner_x:.3f} {top + gap + mlen:.3f} l S",
        f"{inner_x:.3f} {bot - gap:.3f} m {inner_x:.3f} {bot - gap - mlen:.3f} l S",
        f"{hx0:.3f} {top:.3f} m {hx1:.3f} {top:.3f} l S",
        f"{hx0:.3f} {bot:.3f} m {hx1:.3f} {bot:.3f} l S",
    ]
    color = "1 1 1 1 k 1 1 1 1 K" if opts.registration_marks else "0 0 0 1 k 0 0 0 1 K"
    body = "\n".join(segs)
    return f"q {color} {opts.mark_line_width_pt} w\n{body}\nQ\n"


def _marks_content(
    t: _SinglePageTemplate,
    side: str,
    opts: Options,
    detected: tuple[List[MarkSeg], List[MarkSeg]],
) -> str:
    """Inner-edge marks for one half: replicate the file's own marks, else synthesise."""
    left_segs, right_segs = detected
    # Left half's inner edge is the RIGHT side; right half's inner edge is the LEFT side.
    segs = right_segs if side == "L" else left_segs
    if opts.match_original_marks and segs:
        return _emit_segments(segs)
    return _generated_marks(t, side, opts)


def _make_half(
    out: Pdf,
    spread: pikepdf.Page,
    side: str,
    t: _SinglePageTemplate,
    opts: Options,
    detected: tuple[List[MarkSeg], List[MarkSeg]],
) -> pikepdf.Page:
    """Build one output single page (left or right half) from a spread page."""
    s_tb = _trim_or_media(spread)
    fold_x = s_tb[0] + t.tw  # fold centre in spread coordinates

    fref = out.copy_foreign(spread.as_form_xobject())
    # as_form_xobject() sets the form BBox to the page's TrimBox, which would clip
    # away the original bleed and trim marks. Widen it to the full MediaBox so all
    # outer bleed/marks survive; our own content-stream clip controls what shows.
    # MediaBox is expressed in form coordinates only when the baked Matrix is the
    # identity (true for unrotated pages); otherwise leave the form's BBox as-is.
    matrix = [float(v) for v in fref.get("/Matrix", [1, 0, 0, 1, 0, 0])]
    if matrix == [1, 0, 0, 1, 0, 0]:
        fref.BBox = Array([float(v) for v in _box(spread, "mediabox")])

    if side == "L":
        shift = 0.0
        # show from media-left up to fold + inner bleed; blank margin beyond
        clip = (0.0, 0.0, fold_x + t.bleed_amt, t.SH)
    else:
        shift = -t.tw
        # after shift: show from (trim-left - inner bleed) to media-right
        clip = (t.tlx - t.bleed_amt, 0.0, t.SW, t.SH)

    cx0, cy0, cx1, cy1 = clip
    cw, ch = cx1 - cx0, cy1 - cy0

    content = (
        f"q {cx0:.3f} {cy0:.3f} {cw:.3f} {ch:.3f} re W n "
        f"1 0 0 1 {shift:.3f} 0 cm /Fm0 Do Q\n"
        f"{_marks_content(t, side, opts, detected)}"
    )
    cs = out.make_stream(content.encode("latin-1"))

    page_dict = Dictionary(
        Type=Name.Page,
        MediaBox=Array([0, 0, t.SW, t.SH]),
        TrimBox=_norm(t.trim, t.media),
        BleedBox=_norm(t.bleed, t.media),
        CropBox=_norm(t.crop, t.media),
        ArtBox=_norm(t.art, t.media),
        Resources=Dictionary(XObject=Dictionary(Fm0=fref)),
        Contents=cs,
    )
    return pikepdf.Page(out.make_indirect(page_dict))


def split_pdf(in_bytes: bytes, opts: Options = Options()) -> tuple[bytes, Report]:
    """Split a reader-spread PDF into single pages. Returns (pdf_bytes, report)."""
    src = Pdf.open_memory_view(in_bytes) if hasattr(Pdf, "open_memory_view") else None
    if src is None:
        import io

        src = Pdf.open(io.BytesIO(in_bytes))

    rep = inspect(src, opts)

    # Reference single page = first page classified as single (fallback: page 0).
    ref_idx = next((p.index for p in rep.pages if p.kind == "single"), 0)
    template = _SinglePageTemplate(src.pages[ref_idx])

    # Detect the reference page's own corner marks so the gutter marks we add are an
    # exact match. Its trim box equals every output half's trim box, so the detected
    # right-edge marks land precisely on a left half's inner edge (and vice versa).
    detected: tuple[List[MarkSeg], List[MarkSeg]] = ([], [])
    if opts.match_original_marks:
        try:
            import fitz  # PyMuPDF

            with fitz.open(stream=in_bytes, filetype="pdf") as fdoc:
                detected = _detect_corner_marks(
                    fdoc[ref_idx], template.media, template.trim, template.bleed
                )
        except Exception:  # noqa: BLE001 - detection is best-effort; fall back to synthesis
            detected = ([], [])

    out = Pdf.new()
    for p in rep.pages:
        spage = src.pages[p.index]
        if p.kind == "spread":
            out.pages.append(_make_half(out, spage, "L", template, opts, detected))
            out.pages.append(_make_half(out, spage, "R", template, opts, detected))
        else:
            out.pages.append(spage)  # single / other -> passthrough (auto foreign-copy)

    import io

    buf = io.BytesIO()
    out.save(buf)
    src.close()
    return buf.getvalue(), rep
