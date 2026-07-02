"""
scale_engine.py
---------------
Scale a PDF's pages to a new size — either by a **percentage** or to a **target
trim size** — while keeping the vector/CMYK content intact and rescaling every
page box (Media/Trim/Bleed/Crop/Art) consistently.

Two modes:

  * "percent"  — multiply every page by a single factor (e.g. 95 %).
  * "target"   — resize each page so its trim box hits a target width/height
                 (mm). Keep proportions (uniform "fit") or stretch to the exact
                 target (non-uniform). Leaving one dimension blank scales by the
                 dimension you give.

No rasterization: each page is placed as a Form XObject under a scale matrix
`[sx 0 0 sy 0 0]`, so patterns, text and CMYK data all scale together. Every
page box is scaled by the same factors so the boxes stay consistent with the
artwork. Companion to bleed_engine.py / split_engine.py, whose conventions this
mirrors.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from typing import List, Optional

import pikepdf
from pikepdf import Array, Dictionary, Name, Pdf

MM = 72.0 / 25.4  # PDF points per millimetre

# Treat a computed scale factor this close to 1.0 as "no change".
_IDENTITY_EPS = 1e-4
# Aspect-ratio mismatch (as a fraction) beyond which we warn on a "fit" scale.
_ASPECT_WARN = 0.01


@dataclass
class Options:
    """Tunable parameters (lengths in millimetres unless noted)."""

    mode: str = "percent"                 # "percent" | "target"
    percent: float = 100.0                # percent mode: uniform scale (100 = no change)
    target_w_mm: Optional[float] = None   # target mode: desired trim width  (blank = derive)
    target_h_mm: Optional[float] = None   # target mode: desired trim height (blank = derive)
    keep_aspect: bool = True              # target mode: uniform "fit" vs non-uniform stretch


@dataclass
class PageInfo:
    index: int            # 0-based source page index
    trim_w_mm: float
    trim_h_mm: float
    out_w_mm: float
    out_h_mm: float
    scale_pct: str        # human string, e.g. "95%" or "90 × 110%"
    sx: float = 1.0       # horizontal scale factor (internal)
    sy: float = 1.0       # vertical scale factor (internal)


@dataclass
class Report:
    pages: List[PageInfo] = field(default_factory=list)
    output_page_count: int = 0
    warnings: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Geometry helpers (same conventions as bleed_engine.py / split_engine.py)
# --------------------------------------------------------------------------- #

def _box(page: pikepdf.Page, attr: str) -> List[float]:
    """Return a page box as [x0, y0, x1, y1] floats (points)."""
    return [float(v) for v in getattr(page, attr)]


def _opt_box(page: pikepdf.Page, attr: str) -> Optional[List[float]]:
    """Return a page box if present, else None (no default substitution)."""
    try:
        return _box(page, attr)
    except Exception:
        return None


def _trim_or_media(page: pikepdf.Page) -> List[float]:
    """TrimBox if present, otherwise MediaBox (in points)."""
    try:
        return _box(page, "trimbox")
    except Exception:
        return _box(page, "mediabox")


def _scale_box(b: List[float], sx: float, sy: float) -> Array:
    """Scale a box about the origin (0,0) by (sx, sy)."""
    return Array([b[0] * sx, b[1] * sy, b[2] * sx, b[3] * sy])


def _fmt_pct(sx: float, sy: float) -> str:
    """Human label for a scale factor pair."""
    if abs(sx - sy) < _IDENTITY_EPS:
        return f"{sx * 100:.1f}%".replace(".0%", "%")
    a = f"{sx * 100:.1f}".rstrip("0").rstrip(".")
    b = f"{sy * 100:.1f}".rstrip("0").rstrip(".")
    return f"{a} × {b}%"


# --------------------------------------------------------------------------- #
# Scale-factor computation
# --------------------------------------------------------------------------- #

def _factors_for(tw: float, th: float, opts: Options, warnings: List[str],
                 page_no: int) -> tuple[float, float]:
    """Compute (sx, sy) for one page from its trim size (points)."""
    if opts.mode == "percent":
        f = opts.percent / 100.0
        return f, f

    # target mode
    TW = opts.target_w_mm * MM if opts.target_w_mm else None
    TH = opts.target_h_mm * MM if opts.target_h_mm else None
    if TW is None and TH is None:
        return 1.0, 1.0  # nothing to do (validated earlier, but be safe)

    if opts.keep_aspect:
        ratios = []
        if TW is not None:
            ratios.append(TW / tw)
        if TH is not None:
            ratios.append(TH / th)
        s = min(ratios)  # "fit within" the given dimension(s)
        if TW is not None and TH is not None:
            # If the target aspect differs from the page's, a uniform scale can't
            # hit both; we fit and let one dimension come up short.
            if abs((TW / TH) - (tw / th)) / (tw / th) > _ASPECT_WARN:
                warnings.append(
                    f"Page {page_no}: target aspect ratio differs from the page; "
                    "scaled to fit (one dimension is smaller than the target).")
        return s, s

    # stretch: hit each given dimension exactly, leave a blank dimension unchanged
    sx = (TW / tw) if TW is not None else 1.0
    sy = (TH / th) if TH is not None else 1.0
    return sx, sy


# --------------------------------------------------------------------------- #
# Inspection
# --------------------------------------------------------------------------- #

def inspect(pdf: Pdf, opts: Options = Options()) -> Report:
    """Report the new trim size and scale factor for every page."""
    rep = Report()
    for i, page in enumerate(pdf.pages):
        t = _trim_or_media(page)
        tw, th = t[2] - t[0], t[3] - t[1]
        sx, sy = _factors_for(tw, th, opts, rep.warnings, i + 1)
        rep.pages.append(
            PageInfo(
                index=i,
                trim_w_mm=round(tw / MM, 2),
                trim_h_mm=round(th / MM, 2),
                out_w_mm=round(tw * sx / MM, 2),
                out_h_mm=round(th * sy / MM, 2),
                scale_pct=_fmt_pct(sx, sy),
                sx=sx,
                sy=sy,
            )
        )
    rep.output_page_count = len(rep.pages)
    return rep


# --------------------------------------------------------------------------- #
# Scaling
# --------------------------------------------------------------------------- #

def _make_page(out: Pdf, src: pikepdf.Page, sx: float, sy: float,
               warnings: List[str], page_no: int) -> pikepdf.Page:
    """Build a new page = source artwork scaled by (sx, sy), boxes rescaled."""
    media = _box(src, "mediabox")

    fref = out.copy_foreign(src.as_form_xobject())
    # as_form_xobject() bakes a Matrix and sets the form BBox to the TrimBox,
    # which would clip away any bleed/marks outside trim. When that baked matrix
    # is the identity (unrotated pages), the page's own coordinates are the form
    # coordinates, so we can widen the BBox to the full MediaBox. On rotated /
    # transformed pages we leave the BBox as-is and warn.
    matrix = [float(v) for v in fref.get("/Matrix", [1, 0, 0, 1, 0, 0])]
    if matrix == [1, 0, 0, 1, 0, 0]:
        fref.BBox = Array(media)
    elif abs(sx - sy) > _IDENTITY_EPS:
        warnings.append(
            f"Page {page_no}: page is rotated/transformed; a non-uniform stretch "
            "may distort it. Consider 'keep proportions'.")

    content = f"q {sx:.6f} 0 0 {sy:.6f} 0 0 cm /Fm0 Do Q\n"
    cs = out.make_stream(content.encode("latin-1"))

    page_dict = Dictionary(
        Type=Name.Page,
        MediaBox=_scale_box(media, sx, sy),
        Resources=Dictionary(XObject=Dictionary(Fm0=fref)),
        Contents=cs,
    )
    # Carry over (scaled) any of the finer boxes that the source actually had.
    for attr, key in (("trimbox", "TrimBox"), ("bleedbox", "BleedBox"),
                      ("cropbox", "CropBox"), ("artbox", "ArtBox")):
        b = _opt_box(src, attr)
        if b is not None:
            page_dict[Name("/" + key)] = _scale_box(b, sx, sy)

    return pikepdf.Page(out.make_indirect(page_dict))


def scale_pdf(in_bytes: bytes, opts: Options = Options()) -> tuple[bytes, Report]:
    """Scale every page of the PDF. Returns (pdf_bytes, report)."""
    src = Pdf.open(io.BytesIO(in_bytes))
    rep = inspect(src, opts)

    out = Pdf.new()
    for p in rep.pages:
        spage = src.pages[p.index]
        if abs(p.sx - 1.0) < _IDENTITY_EPS and abs(p.sy - 1.0) < _IDENTITY_EPS:
            out.pages.append(spage)  # no-op page -> passthrough (auto foreign-copy)
        else:
            out.pages.append(_make_page(out, spage, p.sx, p.sy, rep.warnings, p.index + 1))

    buf = io.BytesIO()
    out.save(buf)
    src.close()
    return buf.getvalue(), rep
