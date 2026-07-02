"""
bleed_engine.py
---------------
Add a 5 mm bleed and crop/trim marks to artwork that was exported with **no
bleed** (each page trimmed to final size, MediaBox == TrimBox).

For every page that lacks bleed this engine builds a larger page:

  * the artwork is placed once in the (unchanged) trim rectangle,
  * the bleed margin is filled by **mirroring** the edge artwork outward — the
    four edges and four corners are drawn as reflected copies clipped to their
    bleed strip, so edge-to-edge designs extend with no white slivers,
  * fresh registration crop marks are drawn at the four corners.

Pages that already have bleed (MediaBox/BleedBox larger than TrimBox) keep their
artwork and bleed untouched and only get crop marks added.

No rasterization: the page is placed as a Form XObject, so CMYK and vector data
are preserved exactly. Companion to split_engine.py, whose geometry/mark-drawing
conventions this mirrors.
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
    """Tunable parameters (lengths in millimetres unless noted)."""

    bleed_mm: float = 5.0             # bleed added on every side
    mark_length_mm: float = 5.0       # length of each crop-mark segment
    mark_gap_mm: float = 2.5          # offset from the trim edge to the mark start
    mark_line_width_pt: float = 0.25  # hairline weight for the marks
    registration_marks: bool = True   # True: CMYK 1 1 1 1 (all plates); False: K only
    fill_mode: str = "mirror"         # "mirror" or "smart" (content-aware inpaint)
    smart_dpi: int = 150              # render resolution for content-aware fill
    bleed_tolerance_mm: float = 0.3   # treat as "already has bleed" if a margin exceeds this


@dataclass
class PageInfo:
    index: int             # 0-based source page index
    kind: str              # "no-bleed" (will add) | "has-bleed" (skip)
    trim_w_mm: float
    trim_h_mm: float
    out_w_mm: float
    out_h_mm: float


@dataclass
class Report:
    pages: List[PageInfo] = field(default_factory=list)
    output_page_count: int = 0
    added: int = 0
    warnings: List[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Geometry helpers (same conventions as split_engine.py)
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


def _has_bleed(page: pikepdf.Page, tol: float) -> bool:
    """True if the page already carries bleed (media/bleed extends beyond trim)."""
    trim = _trim_or_media(page)
    outer = _box(page, "mediabox")
    try:
        outer_bleed = _box(page, "bleedbox")
        # Use whichever of media/bleed reaches furthest out on each side.
        outer = [min(outer[0], outer_bleed[0]), min(outer[1], outer_bleed[1]),
                 max(outer[2], outer_bleed[2]), max(outer[3], outer_bleed[3])]
    except Exception:
        pass
    return (
        (trim[0] - outer[0]) > tol or (trim[1] - outer[1]) > tol
        or (outer[2] - trim[2]) > tol or (outer[3] - trim[3]) > tol
    )


# --------------------------------------------------------------------------- #
# Inspection
# --------------------------------------------------------------------------- #

def inspect(pdf: Pdf, opts: Options = Options()) -> Report:
    """Classify each page. no-bleed -> add bleed + marks; has-bleed -> add marks only."""
    rep = Report()
    tol = opts.bleed_tolerance_mm * MM
    # The sheet extends past the trim by the bleed, or far enough to hold the
    # offset crop marks, whichever is larger (see _make_page).
    outer = max(opts.bleed_mm, opts.mark_gap_mm + opts.mark_length_mm) * MM
    ext = (opts.mark_gap_mm + opts.mark_length_mm) * MM  # room needed for marks
    for i, page in enumerate(pdf.pages):
        mb = _box(page, "mediabox")
        t = _trim_or_media(page)
        tw, th = t[2] - t[0], t[3] - t[1]
        if _has_bleed(page, tol):
            kind = "has-bleed"  # keep bleed; just add marks, growing media to fit them
            nm = _marks_media(mb, t, ext)
            out_w, out_h = nm[2] - nm[0], nm[3] - nm[1]
        else:
            kind = "no-bleed"
            out_w, out_h = tw + 2 * outer, th + 2 * outer
            rep.added += 1
        rep.pages.append(
            PageInfo(
                index=i,
                kind=kind,
                trim_w_mm=round(tw / MM, 2),
                trim_h_mm=round(th / MM, 2),
                out_w_mm=round(out_w / MM, 2),
                out_h_mm=round(out_h / MM, 2),
            )
        )
    rep.output_page_count = len(rep.pages)
    return rep


# --------------------------------------------------------------------------- #
# Crop marks
# --------------------------------------------------------------------------- #

def _corner_marks(L: float, B: float, R: float, T: float, opts: Options) -> str:
    """Content-stream ops for 8 crop marks (2 at each trim corner).

    (L, B, R, T) is the trim rectangle in output-page coordinates. Each corner
    gets one mark along each trim edge, sitting in the margin from the trim line
    outward. Registration ink prints on every plate (CMYK 1 1 1 1); black-only is
    0 0 0 1. Marks are meant to be drawn last, on top of the artwork.
    """
    g = opts.mark_gap_mm * MM
    m = opts.mark_length_mm * MM
    segs = [
        # bottom-left: down + left
        (L, B - g, L, B - g - m), (L - g, B, L - g - m, B),
        # bottom-right: down + right
        (R, B - g, R, B - g - m), (R + g, B, R + g + m, B),
        # top-left: up + left
        (L, T + g, L, T + g + m), (L - g, T, L - g - m, T),
        # top-right: up + right
        (R, T + g, R, T + g + m), (R + g, T, R + g + m, T),
    ]
    color = "1 1 1 1 k 1 1 1 1 K" if opts.registration_marks else "0 0 0 1 k 0 0 0 1 K"
    lines = "\n".join(f"{x0:.3f} {y0:.3f} m {x1:.3f} {y1:.3f} l S" for x0, y0, x1, y1 in segs)
    return f"q {color} {opts.mark_line_width_pt:.3f} w\n{lines}\nQ\n"


def _marks_media(mb: List[float], trim: List[float], ext: float) -> List[float]:
    """MediaBox grown outward (never inward) so the offset crop marks fit.

    The marks extend `ext` (= gap + length) past the trim; where the existing
    media doesn't reach that far, the box is enlarged, otherwise left as-is."""
    return [
        min(mb[0], trim[0] - ext), min(mb[1], trim[1] - ext),
        max(mb[2], trim[2] + ext), max(mb[3], trim[3] + ext),
    ]


def _add_marks_inplace(out: Pdf, page: pikepdf.Page, opts: Options) -> None:
    """Add crop marks to a page that already has bleed, without touching its
    artwork or bleed. The MediaBox/CropBox are grown just enough for the marks
    to be visible; the marks are drawn (in the page's own coordinate space) at
    the TrimBox corners and appended after the existing content."""
    mb = _box(page, "mediabox")
    t = _trim_or_media(page)
    ext = (opts.mark_gap_mm + opts.mark_length_mm) * MM
    new_media = _marks_media(mb, t, ext)

    marks = "\n" + _corner_marks(t[0], t[1], t[2], t[3], opts)
    stream = out.make_stream(marks.encode("latin-1"))
    contents = page.obj.get("/Contents")
    if contents is None:
        page.obj.Contents = stream
    elif isinstance(contents, pikepdf.Array):
        contents.append(stream)
    else:
        page.obj.Contents = pikepdf.Array([contents, stream])

    page.obj.MediaBox = Array(new_media)
    page.obj.CropBox = Array(new_media)


# --------------------------------------------------------------------------- #
# Bleed
# --------------------------------------------------------------------------- #

def _place(a: float, d: float, e: float, f: float, clip, form_name: str = "Fm0") -> str:
    """One clipped, (optionally reflected) placement of the source form.

    Matrix is [a 0 0 d e f]; clip is (x0, y0, x1, y1) for the bleed strip."""
    cx0, cy0, cx1, cy1 = clip
    cw, ch = cx1 - cx0, cy1 - cy0
    return (f"q {cx0:.3f} {cy0:.3f} {cw:.3f} {ch:.3f} re W n "
            f"{a:.0f} 0 0 {d:.0f} {e:.3f} {f:.3f} cm /{form_name} Do Q\n")


# --------------------------------------------------------------------------- #
# Content-aware ("smart") bleed
# --------------------------------------------------------------------------- #

def _inpaint_border(rgb, bpx: int):
    """Extend an RGB image outward by `bpx` px, filling the new border with
    OpenCV content-aware inpainting (extends edge structures/colours). Returns
    the enlarged RGB array. Raises if OpenCV/NumPy aren't available."""
    import numpy as np
    import cv2  # opencv-python-headless

    h, w = rgb.shape[:2]
    H, W = h + 2 * bpx, w + 2 * bpx
    canvas = np.zeros((H, W, 3), dtype=np.uint8)
    canvas[bpx:bpx + h, bpx:bpx + w] = rgb
    mask = np.full((H, W), 255, dtype=np.uint8)   # 255 = fill
    mask[bpx:bpx + h, bpx:bpx + w] = 0            # 0 = known (the artwork)
    radius = max(3, min(bpx, 12))
    return cv2.inpaint(canvas, mask, radius, cv2.INPAINT_TELEA)


def _embed_cmyk_image(out: Pdf, rgb):
    """Embed an RGB numpy image as a Flate DeviceCMYK image XObject in `out`."""
    import zlib
    from PIL import Image

    im = Image.fromarray(rgb, "RGB").convert("CMYK")  # simple separation (bleed is cut off)
    w, h = im.size
    st = pikepdf.Stream(out, b"")
    st.write(zlib.compress(im.tobytes()), filter=Name("/FlateDecode"))
    st.Type = Name.XObject
    st.Subtype = Name.Image
    st.Width = w
    st.Height = h
    st.ColorSpace = Name.DeviceCMYK
    st.BitsPerComponent = 8
    return st


def _make_page_smart(out: Pdf, src: pikepdf.Page, opts: Options, rgb) -> "pikepdf.Page | None":
    """Build a no-bleed page whose bleed is a content-aware inpaint of the edge.

    `rgb` is the page rendered to an RGB numpy array. The inpainted bleed is
    embedded as a CMYK raster covering the bleed box, with the *original vector*
    artwork drawn on top of the trim (so the printed area stays vector/CMYK) and
    crop marks on top. Returns None (caller falls back to mirror) for rotated
    pages or if inpainting/embedding fails."""
    mb = _box(src, "mediabox")
    mx0, my0, mx1, my1 = mb
    tw, th = mx1 - mx0, my1 - my0
    b = opts.bleed_mm * MM
    outer = max(b, (opts.mark_gap_mm + opts.mark_length_mm) * MM)

    fref = out.copy_foreign(src.as_form_xobject())
    matrix = [float(v) for v in fref.get("/Matrix", [1, 0, 0, 1, 0, 0])]
    if matrix != [1, 0, 0, 1, 0, 0]:
        return None  # rotated/transformed -> let the mirror path handle it
    fref.BBox = Array(mb)

    try:
        h, w = rgb.shape[:2]
        bpx = max(1, int(round(b * (w / tw))))  # bleed in pixels at the render scale
        filled = _inpaint_border(rgb, bpx)
        imgobj = _embed_cmyk_image(out, filled)
    except Exception:
        return None  # OpenCV/NumPy/Pillow missing or failed -> fall back to mirror

    L, Bm, R, T = outer, outer, outer + tw, outer + th
    MW, MH = tw + 2 * outer, th + 2 * outer
    iw, ih = tw + 2 * b, th + 2 * b  # the inpainted image spans the bleed box

    parts = [
        # 1) content-aware raster covering the bleed box (bottom layer)
        f"q {iw:.3f} 0 0 {ih:.3f} {L - b:.3f} {Bm - b:.3f} cm /BleedImg Do Q\n",
        # 2) original vector artwork on top of the trim (keeps the printed area exact)
        f"q 1 0 0 1 {L - mx0:.3f} {Bm - my0:.3f} cm /Fm0 Do Q\n",
        # 3) crop marks on top
        _corner_marks(L, Bm, R, T, opts),
    ]
    cs = out.make_stream("".join(parts).encode("latin-1"))

    page_dict = Dictionary(
        Type=Name.Page,
        MediaBox=Array([0, 0, MW, MH]),
        TrimBox=Array([L, Bm, R, T]),
        BleedBox=Array([L - b, Bm - b, R + b, T + b]),
        CropBox=Array([0, 0, MW, MH]),
        ArtBox=Array([L, Bm, R, T]),
        Resources=Dictionary(XObject=Dictionary(Fm0=fref, BleedImg=imgobj)),
        Contents=cs,
    )
    return pikepdf.Page(out.make_indirect(page_dict))


def _make_page(out: Pdf, src: pikepdf.Page, opts: Options, warnings: List[str]) -> pikepdf.Page:
    """Build a new page = source artwork + 5 mm mirrored bleed + crop marks."""
    mb = _box(src, "mediabox")
    mx0, my0, mx1, my1 = mb
    tw, th = mx1 - mx0, my1 - my0
    b = opts.bleed_mm * MM
    # The mirrored artwork fills the bleed (b). The sheet (MediaBox) must reach
    # far enough past the trim to also hold the offset crop marks, whose outer
    # tip sits at (gap + length) from the trim. Use the larger of the two so the
    # bleed stays exactly b and the marks are never clipped.
    outer = max(b, (opts.mark_gap_mm + opts.mark_length_mm) * MM)

    fref = out.copy_foreign(src.as_form_xobject())
    # as_form_xobject() bakes a Matrix; our translate/reflect math assumes the
    # identity (true for unrotated pages). Otherwise fall back to white bleed.
    matrix = [float(v) for v in fref.get("/Matrix", [1, 0, 0, 1, 0, 0])]
    identity = matrix == [1, 0, 0, 1, 0, 0]
    if identity:
        fref.BBox = Array(mb)

    # trim rectangle in output coordinates (inset from the media by `outer`)
    L, Bm, R, T = outer, outer, outer + tw, outer + th
    MW, MH = tw + 2 * outer, th + 2 * outer

    # center placement (translate source so its media origin lands at (L, Bm))
    parts = [f"q 1 0 0 1 {L - mx0:.3f} {Bm - my0:.3f} cm /Fm0 Do Q\n"]

    if identity:
        # 4 edges + 4 corners, each a reflected copy clipped to its b-wide bleed
        # strip adjacent to the trim. Reflections are about the trim edges:
        #   left x=L -> e=L+mx0;  right x=R -> e=2R-L+mx0
        #   bottom y=Bm -> f=Bm+my0;  top y=T -> f=2T-Bm+my0
        eL, eR = L + mx0, 2 * R - L + mx0
        fB, fT = Bm + my0, 2 * T - Bm + my0
        eC, fC = L - mx0, Bm - my0  # non-reflected translate components
        parts += [
            _place(-1, 1, eL, fC, (L - b, Bm, L, T)),             # left
            _place(-1, 1, eR, fC, (R, Bm, R + b, T)),             # right
            _place(1, -1, eC, fB, (L, Bm - b, R, Bm)),            # bottom
            _place(1, -1, eC, fT, (L, T, R, T + b)),              # top
            _place(-1, -1, eL, fB, (L - b, Bm - b, L, Bm)),       # bottom-left
            _place(-1, -1, eR, fB, (R, Bm - b, R + b, Bm)),       # bottom-right
            _place(-1, -1, eL, fT, (L - b, T, L, T + b)),         # top-left
            _place(-1, -1, eR, fT, (R, T, R + b, T + b)),         # top-right
        ]
    else:
        warnings.append(
            "Page has a rotation/transform; added white bleed instead of mirrored bleed."
        )

    parts.append(_corner_marks(L, Bm, R, T, opts))
    content = "".join(parts)
    cs = out.make_stream(content.encode("latin-1"))

    page_dict = Dictionary(
        Type=Name.Page,
        MediaBox=Array([0, 0, MW, MH]),
        TrimBox=Array([L, Bm, R, T]),
        BleedBox=Array([L - b, Bm - b, R + b, T + b]),
        CropBox=Array([0, 0, MW, MH]),
        ArtBox=Array([L, Bm, R, T]),
        Resources=Dictionary(XObject=Dictionary(Fm0=fref)),
        Contents=cs,
    )
    return pikepdf.Page(out.make_indirect(page_dict))


def add_bleed(in_bytes: bytes, opts: Options = Options()) -> tuple[bytes, Report]:
    """Add crop marks to every page, plus mirrored bleed to pages that lack it.

    no-bleed pages get 5 mm mirrored bleed + marks; has-bleed pages keep their
    artwork/bleed and only get marks. Returns (pdf_bytes, report)."""
    src = Pdf.open(io.BytesIO(in_bytes))
    rep = inspect(src, opts)

    # For content-aware fill we render pages to rasters with PyMuPDF.
    fdoc = None
    if opts.fill_mode == "smart":
        try:
            import fitz  # PyMuPDF
            fdoc = fitz.open(stream=in_bytes, filetype="pdf")
        except Exception:
            rep.warnings.append("Content-aware fill unavailable; used mirrored bleed.")

    out = Pdf.new()
    for p in rep.pages:
        spage = src.pages[p.index]
        if p.kind == "no-bleed":
            page = None
            if fdoc is not None:
                try:
                    import numpy as np
                    z = opts.smart_dpi / 72.0
                    fpix = fdoc[p.index].get_pixmap(matrix=fitz.Matrix(z, z),
                                                    colorspace=fitz.csRGB)
                    rgb = np.frombuffer(fpix.samples, dtype=np.uint8).reshape(
                        fpix.height, fpix.width, 3)
                    page = _make_page_smart(out, spage, opts, rgb)
                    if page is None:
                        rep.warnings.append(
                            f"Page {p.index + 1}: content-aware fill unavailable "
                            "(rotated page or missing OpenCV); used mirrored bleed.")
                except Exception as exc:  # noqa: BLE001
                    rep.warnings.append(
                        f"Page {p.index + 1}: content-aware fill failed ({exc}); "
                        "used mirrored bleed.")
                    page = None
            if page is None:
                page = _make_page(out, spage, opts, rep.warnings)
            out.pages.append(page)
        else:
            # already has bleed -> copy in, then add trim marks only
            out.pages.append(spage)  # auto foreign-copy into `out`
            _add_marks_inplace(out, out.pages[-1], opts)

    buf = io.BytesIO()
    out.save(buf)
    if fdoc is not None:
        fdoc.close()
    src.close()
    return buf.getvalue(), rep
