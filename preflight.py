"""Read-only preflight: scan a PDF and report likely print problems.

Produces a list of checks, each pass / warn / fail / info, covering the things a
prepress operator eyeballs before sending to plate:

  * Colour mode  — any RGB colours or images (should be CMYK for print)
  * Spot plates  — named Separation/DeviceN colorants that print as extra plates
  * Image resolution — effective PPI at placed size (warn < 300, fail < 150)
  * Fonts        — any not embedded (will substitute on the RIP)
  * Bleed        — pages whose MediaBox/BleedBox doesn't exceed the TrimBox
  * Page size    — inconsistent trim sizes across the document

Nothing is modified. Uses pikepdf for structure and PyMuPDF for fonts/images,
and reuses helpers from process_color / skill_bridge / bleed_engine.
"""
import io

import fitz  # PyMuPDF
import pikepdf

import process_color as pc
import skill_bridge
from bleed_engine import MM, _has_bleed

RES_WARN = 300  # effective PPI below this -> warn
RES_FAIL = 150  # effective PPI below this -> fail


def _trim_size_mm(page):
    try:
        box = [float(v) for v in page.trimbox]
    except Exception:
        box = [float(v) for v in page.mediabox]
    return round((box[2] - box[0]) / MM, 1), round((box[3] - box[1]) / MM, 1)


def _is_image(o):
    try:
        return o.get("/Subtype") == pikepdf.Name("/Image")
    except Exception:
        return False


def _has_rgb_vector(pdf):
    """True if any page uses RGB vector colour (rg/RG or an RGB colorspace)."""
    for page in pdf.pages:
        try:
            for ins in pikepdf.parse_content_stream(page):
                if str(ins.operator) in ("rg", "RG"):
                    return True
        except Exception:
            pass
        try:
            res = page.get("/Resources")
            csd = res.get("/ColorSpace") if res is not None else None
            if csd is not None:
                for v in csd.values():
                    if pc._cs_type(v) == "rgb":
                        return True
        except Exception:
            pass
    return False


def _check(status, label, detail):
    return {"status": status, "label": label, "detail": detail}


def run_preflight(pdf_bytes):
    """Analyse a PDF and return {pages, checks:[...], summary:{...}}."""
    checks = []
    with pikepdf.open(io.BytesIO(pdf_bytes)) as pdf, \
            fitz.open(stream=pdf_bytes, filetype="pdf") as doc:
        npages = len(pdf.pages)

        # --- Colour mode: RGB present? ---
        rgb_img = any(pc._image_cs(o.get("/ColorSpace"))[0] == "rgb"
                      for o in pdf.objects if _is_image(o))
        rgb_vec = _has_rgb_vector(pdf)
        if rgb_img or rgb_vec:
            where = " and ".join(w for w, ok in
                                 [("images", rgb_img), ("vector colours", rgb_vec)] if ok)
            checks.append(_check("warn", "Colour mode",
                                 f"RGB {where} found — convert to CMYK before printing "
                                 f"(use the RGB → CMYK tab)."))
        else:
            checks.append(_check("pass", "Colour mode",
                                 "No RGB found — all colours are CMYK / spot / gray."))

        # --- Spot plates ---
        try:
            plates = [p for p in skill_bridge.available_plates(pdf)
                      if p.strip().lower() not in ("all", "none")]
        except Exception:
            plates = []
        if plates:
            checks.append(_check("info", "Spot plates",
                                 "Prints as extra plate(s): " + ", ".join(plates) + "."))
        else:
            checks.append(_check("pass", "Spot plates", "No spot (Separation) plates."))

        # --- Image resolution ---
        low = []   # (page, ppi)
        for i in range(npages):
            page = doc[i]
            for img in doc.get_page_images(i, full=True):
                xref, w, h = img[0], img[2], img[3]
                try:
                    rects = page.get_image_rects(xref)
                except Exception:
                    rects = []
                for r in rects:
                    wi, hi = r.width / 72.0, r.height / 72.0
                    if wi > 0 and hi > 0:
                        ppi = min(w / wi, h / hi)
                        if ppi < RES_WARN:
                            low.append((i + 1, round(ppi)))
        if low:
            worst = sorted(low, key=lambda t: t[1])[:6]
            detail = "Low-res images: " + ", ".join(f"p{p} {ppi} ppi" for p, ppi in worst)
            if len(low) > len(worst):
                detail += f", +{len(low) - len(worst)} more"
            status = "fail" if any(ppi < RES_FAIL for _, ppi in low) else "warn"
            checks.append(_check(status, "Image resolution",
                                 detail + f" (want ≥ {RES_WARN} ppi)."))
        else:
            checks.append(_check("pass", "Image resolution",
                                 f"All placed images ≥ {RES_WARN} ppi."))

        # --- Fonts embedded? ---
        not_embedded = set()
        for i in range(npages):
            for f in doc.get_page_fonts(i):
                xref, name = f[0], (f[3] or f[4] or "unknown")
                try:
                    info = doc.extract_font(xref)  # (name, ext, type, buffer)
                    if not info[3]:  # empty buffer -> not embedded
                        not_embedded.add(name)
                except Exception:
                    pass
        if not_embedded:
            checks.append(_check("fail", "Fonts",
                                 "Not embedded (will substitute): "
                                 + ", ".join(sorted(not_embedded)) + "."))
        else:
            checks.append(_check("pass", "Fonts", "All fonts embedded."))

        # --- Bleed ---
        tol = 0.3 * MM
        no_bleed = [i + 1 for i, p in enumerate(pdf.pages) if not _has_bleed(p, tol)]
        if no_bleed:
            shown = ", ".join(str(n) for n in no_bleed[:12])
            more = f", +{len(no_bleed) - 12} more" if len(no_bleed) > 12 else ""
            checks.append(_check("warn", "Bleed",
                                 f"No bleed on page(s) {shown}{more} — add it with the "
                                 f"Add Bleed tab if these trim to the edge."))
        else:
            checks.append(_check("pass", "Bleed", "Every page has bleed."))

        # --- Page size consistency ---
        sizes = [_trim_size_mm(p) for p in pdf.pages]
        distinct = sorted(set(sizes))
        if len(distinct) > 1:
            checks.append(_check("warn", "Page size",
                                 f"{len(distinct)} different trim sizes: "
                                 + "; ".join(f"{w}×{h} mm" for w, h in distinct) + "."))
        elif distinct:
            w, h = distinct[0]
            checks.append(_check("pass", "Page size",
                                 f"Consistent trim size {w}×{h} mm."))

    summary = {s: sum(1 for c in checks if c["status"] == s)
               for s in ("pass", "warn", "fail", "info")}
    return {"pages": npages, "checks": checks, "summary": summary}
