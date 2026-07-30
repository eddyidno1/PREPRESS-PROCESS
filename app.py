"""PREPRESS PROCESS — one local web app combining two prepress tools.

A single page with two tabs:

  * Remove Colors  — upload a PDF, see its spot/Separation plates and CMYK
                     channels, pick the ones to remove, preview the page
                     before/after, and download the cleaned PDF.
  * Split Booklet  — split a reader-spread booklet PDF (facing pages) into an
                     all-single-page, print-ready PDF.
  * Add Bleed      — add 5 mm mirrored bleed + crop marks to artwork that has none.
  * Preflight      — read-only scan for RGB, low-res images, fonts, bleed, page sizes.
  * RGB -> CMYK    — convert RGB colours and images to CMYK.
  * Scale to Size  — resize pages by percent or to a target trim size (mm).
  * Separations    — preview/export each plate (C, M, Y, K, spots) on its own.

PDF logic lives in dedicated engine modules:
  - process_color.py  : CMYK process-channel removal
  - skill_bridge.py   : spot (Separation) plate removal via the remove-spot-color skill
  - split_engine.py   : reader-spread splitting
  - bleed_engine.py   : add mirrored / content-aware bleed + crop marks
  - preflight.py      : read-only preflight checks
  - to_cmyk.py        : RGB -> CMYK conversion
  - scale_engine.py   : scale pages by percent or to a target trim size
  - separations.py    : per-plate (C/M/Y/K + spot) render for the separations preview

Run:  python3 app.py   then open http://127.0.0.1:5050
State is in-memory and per-upload temp dirs; restarting the server clears it.
"""
import io
import os
import secrets
import shutil
import tempfile
import threading
import traceback
from pathlib import Path

import fitz  # PyMuPDF
import pikepdf
from flask import (
    Flask, abort, jsonify, render_template, request, send_file, url_for,
)

import process_color
import skill_bridge
import preflight
import to_cmyk
import separations
import artsize
from split_engine import Options, inspect, split_pdf
from bleed_engine import Options as BleedOptions, inspect as bleed_inspect, add_bleed
from scale_engine import Options as ScaleOptions, inspect as scale_inspect, scale_pdf
import pagesplit

# Order matters for the picker / download tag.
CMYK_CHANNELS = [("C", "Cyan"), ("M", "Magenta"), ("Y", "Yellow"), ("K", "Black")]
_LABEL_TO_LETTER = {"Cyan": "C", "Magenta": "M", "Yellow": "Y", "Black": "K"}

HERE = Path(__file__).resolve().parent
PREVIEW_DIR = HERE / "static" / "previews"
PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

flask_app = Flask(__name__)
flask_app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024  # 200 MB cap

# token -> {"dir": Path, "input": Path, "name": str, "plates": [str],
#           "cleaned": Path|None, "matched": [str], "channels": [str]}
SESSIONS = {}

# Separations tool sessions.
# token -> {"dir": Path, "input": Path, "name": str, "spots": [str],
#           "page_count": int, "spots_only": Path|None, "isolated": {spot: Path},
#           "lock": threading.Lock}
SEP_SESSIONS = {}
SEP_ZOOM = 2.0  # render scale for plate PNGs

PREVIEW_ZOOM = 2.0  # render scale for preview PNGs

# "All" and "None" are reserved Separation colorants (paint on every plate /
# no plate). They aren't real production guides and the skill can't rewrite the
# page-level streams they usually live on, so we don't offer them for removal.
RESERVED_COLORANTS = {"all", "none"}


# --------------------------------------------------------------------------- #
# Shared helpers (spot tool)
# --------------------------------------------------------------------------- #

def _selectable_plates(plates):
    return [p for p in plates if p.strip().lower() not in RESERVED_COLORANTS]


def _session(token):
    s = SESSIONS.get(token)
    if s is None:
        abort(404, "Unknown or expired upload. Please upload the PDF again.")
    return s


def _render_page(pdf_path, out_png, page_index):
    """Render one page of a PDF to a PNG. Returns (ok, page_count)."""
    doc = fitz.open(pdf_path)
    try:
        count = doc.page_count
        if page_index < 0 or page_index >= count:
            return False, count
        pix = doc[page_index].get_pixmap(matrix=fitz.Matrix(PREVIEW_ZOOM, PREVIEW_ZOOM))
        pix.save(out_png)
        return True, count
    finally:
        doc.close()


def _page_count(pdf_path):
    doc = fitz.open(pdf_path)
    try:
        return doc.page_count
    finally:
        doc.close()


def _preview_url(token, stage, page_index):
    """Render <stage> (before|after) page and return its static URL, or None."""
    s = _session(token)
    src = s["input"] if stage == "before" else s.get("cleaned")
    if not src:
        return None
    pdir = PREVIEW_DIR / token
    pdir.mkdir(parents=True, exist_ok=True)
    png = pdir / f"{stage}_p{page_index}.png"
    ok, _ = _render_page(src, png, page_index)
    if not ok:
        return None
    # cache-bust with a random token so re-renders refresh in the browser
    return url_for("static", filename=f"previews/{token}/{png.name}") + f"?v={secrets.token_hex(4)}"


def _preview_static_url(token, stage, page_index):
    """URL for an already-rendered preview PNG, or None if it isn't there.

    Unlike _preview_url this does not render (so it's safe to call from a request
    handler for a page a background worker rendered), just builds the static URL."""
    name = f"{stage}_p{page_index}.png"
    if not (PREVIEW_DIR / token / name).is_file():
        return None
    return url_for("static", filename=f"previews/{token}/{name}") + f"?v={secrets.token_hex(4)}"


def _combined_name(orig_name, matched_plates, removed_channels):
    """Build the download filename, e.g. '<name> - no PERF LINE+C+M.pdf'."""
    stem = Path(orig_name).stem
    tags = [p.replace("/", "_") for p in matched_plates]
    tags += [_LABEL_TO_LETTER.get(c, c) for c in removed_channels]
    tag = "+".join(tags) if tags else "edited"
    return f"{stem} - no {tag}.pdf"


# --------------------------------------------------------------------------- #
# Shared helpers (split tool)
# --------------------------------------------------------------------------- #

def _opts_from_form(form) -> Options:
    """Build an Options object from posted form fields (all optional)."""
    o = Options()

    def fnum(key, default):
        try:
            return float(form.get(key, default))
        except (TypeError, ValueError):
            return default

    o.mark_length_mm = fnum("mark_length_mm", o.mark_length_mm)
    gap = form.get("mark_gap_mm", "").strip()
    o.mark_gap_mm = float(gap) if gap else None
    o.mark_line_width_pt = fnum("mark_line_width_pt", o.mark_line_width_pt)
    o.registration_marks = form.get("mark_color", "registration") != "black"
    return o


def _bleed_opts_from_form(form) -> BleedOptions:
    """Build a bleed-engine Options object from posted form fields (all optional)."""
    o = BleedOptions()

    def fnum(key, default):
        try:
            return float(form.get(key, default))
        except (TypeError, ValueError):
            return default

    o.bleed_mm = fnum("bleed_mm", o.bleed_mm)
    o.mark_length_mm = fnum("mark_length_mm", o.mark_length_mm)
    o.mark_gap_mm = fnum("mark_gap_mm", o.mark_gap_mm)
    o.mark_line_width_pt = fnum("mark_line_width_pt", o.mark_line_width_pt)
    o.registration_marks = form.get("mark_color", "registration") != "black"
    o.fill_mode = "smart" if form.get("fill_mode", "mirror") == "smart" else "mirror"
    return o


def _scale_opts_from_form(form) -> ScaleOptions:
    """Build a scale-engine Options object from posted form fields."""
    o = ScaleOptions()

    def fnum(key):
        v = form.get(key, "").strip()
        try:
            return float(v) if v else None
        except (TypeError, ValueError):
            return None

    o.mode = "target" if form.get("mode", "percent") == "target" else "percent"
    o.percent = fnum("percent") or 100.0
    o.target_w_mm = fnum("target_w_mm")
    o.target_h_mm = fnum("target_h_mm")
    o.keep_aspect = form.get("keep_aspect", "1") != "0"
    return o


# --------------------------------------------------------------------------- #
# Page
# --------------------------------------------------------------------------- #

@flask_app.route("/")
def index():
    return render_template("index.html", cmyk=CMYK_CHANNELS)


# --------------------------------------------------------------------------- #
# Spot tool (Remove Colors) — JSON API
# --------------------------------------------------------------------------- #

@flask_app.route("/spot/upload", methods=["POST"])
def spot_upload():
    f = request.files.get("pdf")
    if not f or not f.filename:
        return jsonify(error="No file uploaded."), 400
    if not f.filename.lower().endswith(".pdf"):
        return jsonify(error="Please upload a .pdf file."), 400

    token = secrets.token_urlsafe(12)
    work = Path(tempfile.mkdtemp(prefix="spotapp_"))
    in_path = work / "input.pdf"
    f.save(in_path)

    try:
        with pikepdf.open(in_path) as pdf:
            plates = _selectable_plates(skill_bridge.available_plates(pdf))
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(work, ignore_errors=True)
        return jsonify(error=f"Could not read that PDF: {e}"), 400

    SESSIONS[token] = {
        "dir": work, "input": in_path, "name": f.filename,
        "plates": plates, "cleaned": None, "matched": [], "channels": [],
    }

    before = _preview_url(token, "before", 0)
    page_count = _page_count(in_path)
    return jsonify(
        token=token, name=f.filename, plates=plates,
        page_count=page_count, before_url=before,
    )


@flask_app.route("/spot/preview")
def spot_preview():
    token = request.args.get("token", "")
    stage = request.args.get("stage", "before")
    page = request.args.get("page", "1")
    _session(token)
    try:
        page_index = max(0, int(page) - 1)
    except ValueError:
        page_index = 0
    if stage not in ("before", "after"):
        stage = "before"
    url = _preview_url(token, stage, page_index)
    if not url:
        return jsonify({"ok": False, "error": "Page not available."}), 404
    return jsonify({"ok": True, "url": url})


def _run_spot_job(token, names, channels, page_index):
    """Do the actual removal in a background thread, updating s['job'] as it goes.

    Removal can be slow for big files (mostly the per-image CMYK pass), so the
    request handler starts this and the browser polls /spot/progress. Progress is
    split into two phases: spot-plate removal, then the CMYK pass (which reports a
    real fraction via process_color's progress callback)."""
    s = SESSIONS.get(token)
    if s is None:
        return
    job = s["job"]
    have_spot, have_cmyk = bool(names), bool(channels)
    # Give the spot phase a small slice of the bar; the CMYK pass (the slow part)
    # drives the rest with a real per-image fraction.
    spot_share = 1.0 if (have_spot and not have_cmyk) else (0.15 if have_spot else 0.0)
    out_path = s["dir"] / "cleaned.pdf"
    cur = str(s["input"])
    matched, available, removed_channels, ops = [], [], [], 0
    try:
        if have_spot:
            job["stage"] = "Removing spot plates…"
            job["pct"] = 2.0
            spot_out = str(s["dir"] / "step_spot.pdf")
            matched, available, o1 = skill_bridge.remove_plates(cur, spot_out, names)
            cur, ops = spot_out, ops + o1
            job["pct"] = spot_share * 100.0

        if have_cmyk:
            job["stage"] = "Removing process colours…"

            def prog(done, total):
                frac = (done / total) if total else 1.0
                job["pct"] = (spot_share + (1.0 - spot_share) * frac) * 100.0

            removed_channels, o2 = process_color.remove_process(
                cur, str(out_path), channels, progress=prog)
            ops += o2
        elif cur != str(out_path):
            shutil.copy(cur, out_path)

        job["stage"] = "Rendering preview…"
        job["pct"] = 99.0
        s["cleaned"] = out_path
        s["matched"] = matched
        s["channels"] = removed_channels
        s["download_name"] = _combined_name(s["name"], matched, removed_channels)

        pdir = PREVIEW_DIR / token
        pdir.mkdir(parents=True, exist_ok=True)
        _render_page(s["input"], pdir / f"before_p{page_index}.png", page_index)
        _render_page(out_path, pdir / f"after_p{page_index}.png", page_index)

        job["result"] = {
            "matched": matched,
            "channels": removed_channels,
            "others": [p for p in available if p not in matched],
            "ops": ops,
            "page": page_index + 1,
            "page_count": _page_count(out_path),
            "download_name": s["download_name"],
        }
        job["pct"] = 100.0
        job["stage"] = "Done"
        job["done"] = True
    except skill_bridge.NoMatchError as e:
        job["error"] = (f"None of {e.requested} matched a spot plate. "
                        f"Available plates: {e.available or 'none'}.")
        job["done"] = True
    except Exception as e:  # noqa: BLE001
        job["error"] = f"Couldn't process that selection: {e}. Try a different choice."
        job["done"] = True


@flask_app.route("/spot/process", methods=["POST"])
def spot_process():
    token = request.form.get("token", "")
    s = _session(token)
    names = request.form.getlist("plates")
    channels = [c for c in request.form.getlist("channels") if c in ("C", "M", "Y", "K")]
    page = request.form.get("page", "1")
    try:
        page_index = max(0, int(page) - 1)
    except ValueError:
        page_index = 0

    if not names and not channels:
        return jsonify(error="Select at least one spot plate or CMYK colour to remove."), 400

    # Start the removal in the background; the browser polls /spot/progress.
    s["job"] = {"pct": 0.0, "stage": "Starting…", "done": False, "error": None, "result": None}
    threading.Thread(
        target=_run_spot_job, args=(token, names, channels, page_index), daemon=True
    ).start()
    return jsonify(ok=True)


@flask_app.route("/spot/progress")
def spot_progress():
    token = request.args.get("token", "")
    s = _session(token)
    job = s.get("job")
    if job is None:
        return jsonify(error="No processing job is running for this upload."), 404
    resp = {"pct": round(job["pct"], 1), "stage": job["stage"],
            "done": job["done"], "error": job["error"]}
    if job["done"] and not job["error"] and job["result"]:
        r = dict(job["result"])
        page_index = r["page"] - 1
        r["before_url"] = _preview_static_url(token, "before", page_index)
        r["after_url"] = _preview_static_url(token, "after", page_index)
        r["download_url"] = url_for("spot_download", token=token)
        resp["result"] = r
    return jsonify(resp)


@flask_app.route("/spot/download/<token>")
def spot_download(token):
    s = _session(token)
    if not s.get("cleaned") or not Path(s["cleaned"]).is_file():
        abort(404, "Nothing to download yet.")
    name = s.get("download_name") or _combined_name(s["name"], s.get("matched", []), s.get("channels", []))
    return send_file(s["cleaned"], as_attachment=True, download_name=name,
                     mimetype="application/pdf")


# --------------------------------------------------------------------------- #
# Split tool (Split Booklet) — JSON inspect + blob download
# --------------------------------------------------------------------------- #

@flask_app.route("/split/inspect", methods=["POST"])
def split_inspect():
    """Return a JSON summary of the uploaded file (page classification)."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    try:
        data = f.read()
        with pikepdf.open(io.BytesIO(data)) as pdf:
            rep = inspect(pdf)
        return jsonify(
            single_trim_w_mm=rep.single_trim_w_mm,
            output_page_count=rep.output_page_count,
            warnings=rep.warnings,
            pages=[
                {
                    "page": p.index + 1,
                    "kind": p.kind,
                    "trim_w_mm": p.trim_w_mm,
                    "trim_h_mm": p.trim_h_mm,
                }
                for p in rep.pages
            ],
        )
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Could not read PDF: {exc}"), 400


@flask_app.route("/split/process", methods=["POST"])
def split_process():
    """Split the uploaded file and return the result as a download."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    try:
        data = f.read()
        opts = _opts_from_form(request.form)
        out_bytes, _rep = split_pdf(data, opts)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Processing failed: {exc}"), 400

    base = os.path.splitext(os.path.basename(f.filename or "output.pdf"))[0]
    download_name = f"{base}_singles.pdf"
    return send_file(
        io.BytesIO(out_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=download_name,
    )


# --------------------------------------------------------------------------- #
# Split-in-half tool (A4 -> 2×A5) — JSON inspect + blob download
# --------------------------------------------------------------------------- #

def _half_opts_from_form(form) -> "pagesplit.Options":
    """Build the split Options from the form's cut direction and bleed mode.

    bleed_mode:
      "none"   -> cut the whole sheet in half, keep each half exactly as-is
                  (for artwork that already has its bleed and marks baked in);
      "keep"   -> cut on trim, carry the source's real bleed, add crop marks;
      "mirror" -> cut on trim, add mirrored bleed + marks;
      "smart"  -> cut on trim, add content-aware bleed + marks.
    """
    d = form.get("direction", "auto")
    if d not in ("auto", "vertical", "horizontal"):
        d = "auto"
    mode = form.get("bleed_mode", "none")
    if mode not in ("none", "keep", "mirror", "smart"):
        mode = "none"
    try:
        bmm = float(form.get("bleed_mm", "5") or 5)
    except (TypeError, ValueError):
        bmm = 5.0
    return pagesplit.Options(
        direction=d,
        split_on="media" if mode == "none" else "trim",
        pull_bleed=(mode == "keep"),
        bleed_mm=bmm,
    )


@flask_app.route("/half/inspect", methods=["POST"])
def half_inspect_route():
    """Return a JSON summary: each page's size, cut direction and half size."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    try:
        data = f.read()
        opts = _half_opts_from_form(request.form)
        with pikepdf.open(io.BytesIO(data)) as pdf:
            rep = pagesplit.inspect(pdf, opts)
        return jsonify(
            output_page_count=rep.output_page_count,
            warnings=rep.warnings,
            pages=[
                {
                    "page": p.index + 1,
                    "w_mm": p.w_mm,
                    "h_mm": p.h_mm,
                    "half_w_mm": p.half_w_mm,
                    "half_h_mm": p.half_h_mm,
                    "direction": p.direction,
                }
                for p in rep.pages
            ],
        )
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Could not read PDF: {exc}"), 400


@flask_app.route("/half/process", methods=["POST"])
def half_process_route():
    """Cut every page in half, then (by default) add 5 mm bleed + crop marks to
    each half, and return the result as a download."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    try:
        data = f.read()
        opts = _half_opts_from_form(request.form)
        mode = request.form.get("bleed_mode", "none")
        out_bytes, _rep = pagesplit.split_in_half(data, opts)
        # mode "none" keeps each half exactly as-is (nothing added). Otherwise the
        # bleed engine stamps crop marks; "keep" halves already carry real bleed so
        # it only adds marks, while "mirror"/"smart" halves also get generated bleed.
        if mode in ("keep", "mirror", "smart"):
            bopts = _bleed_opts_from_form(request.form)
            bopts.fill_mode = "smart" if mode == "smart" else "mirror"
            out_bytes, _brep = add_bleed(out_bytes, bopts)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Processing failed: {exc}"), 400

    base = os.path.splitext(os.path.basename(f.filename or "output.pdf"))[0]
    return send_file(
        io.BytesIO(out_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"{base}_halves.pdf",
    )


# --------------------------------------------------------------------------- #
# Bleed tool (Add Bleed) — JSON inspect + blob download
# --------------------------------------------------------------------------- #

@flask_app.route("/bleed/inspect", methods=["POST"])
def bleed_inspect_route():
    """Return a JSON summary: which pages need bleed added vs already have it."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    try:
        data = f.read()
        opts = _bleed_opts_from_form(request.form)
        with pikepdf.open(io.BytesIO(data)) as pdf:
            rep = bleed_inspect(pdf, opts)
        return jsonify(
            output_page_count=rep.output_page_count,
            added=rep.added,
            warnings=rep.warnings,
            pages=[
                {
                    "page": p.index + 1,
                    "kind": p.kind,
                    "trim_w_mm": p.trim_w_mm,
                    "trim_h_mm": p.trim_h_mm,
                    "out_w_mm": p.out_w_mm,
                    "out_h_mm": p.out_h_mm,
                }
                for p in rep.pages
            ],
        )
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Could not read PDF: {exc}"), 400


@flask_app.route("/bleed/process", methods=["POST"])
def bleed_process_route():
    """Add bleed + crop marks and return the result as a download."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    try:
        data = f.read()
        opts = _bleed_opts_from_form(request.form)
        out_bytes, _rep = add_bleed(data, opts)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Processing failed: {exc}"), 400

    base = os.path.splitext(os.path.basename(f.filename or "output.pdf"))[0]
    download_name = f"{base}_bleed.pdf"
    return send_file(
        io.BytesIO(out_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=download_name,
    )


# --------------------------------------------------------------------------- #
# Scale tool (Scale to Size) — JSON inspect + blob download
# --------------------------------------------------------------------------- #

def _scale_validate(opts: ScaleOptions):
    """Return an error string if the options can't produce a real scale, else None."""
    if opts.mode == "target":
        if not opts.target_w_mm and not opts.target_h_mm:
            return "Enter a target width and/or height (mm)."
        for label, v in (("width", opts.target_w_mm), ("height", opts.target_h_mm)):
            if v is not None and v <= 0:
                return f"Target {label} must be greater than 0."
    else:
        if opts.percent <= 0:
            return "Scale percent must be greater than 0."
    return None


@flask_app.route("/scale/inspect", methods=["POST"])
def scale_inspect_route():
    """Return a JSON summary: current vs new trim size per page."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    opts = _scale_opts_from_form(request.form)
    err = _scale_validate(opts)
    if err:
        return jsonify(error=err), 400
    try:
        data = f.read()
        with pikepdf.open(io.BytesIO(data)) as pdf:
            rep = scale_inspect(pdf, opts)
        return jsonify(
            output_page_count=rep.output_page_count,
            warnings=rep.warnings,
            pages=[
                {
                    "page": p.index + 1,
                    "trim_w_mm": p.trim_w_mm,
                    "trim_h_mm": p.trim_h_mm,
                    "out_w_mm": p.out_w_mm,
                    "out_h_mm": p.out_h_mm,
                    "scale_pct": p.scale_pct,
                }
                for p in rep.pages
            ],
        )
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Could not read PDF: {exc}"), 400


@flask_app.route("/scale/process", methods=["POST"])
def scale_process_route():
    """Scale the uploaded file and return the result as a download."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    opts = _scale_opts_from_form(request.form)
    err = _scale_validate(opts)
    if err:
        return jsonify(error=err), 400
    try:
        data = f.read()
        out_bytes, _rep = scale_pdf(data, opts)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Processing failed: {exc}"), 400

    base = os.path.splitext(os.path.basename(f.filename or "output.pdf"))[0]
    download_name = f"{base}_scaled.pdf"
    return send_file(
        io.BytesIO(out_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=download_name,
    )


# --------------------------------------------------------------------------- #
# Separations tool — raster preview thumbnails + real vector plate PDFs
# --------------------------------------------------------------------------- #

def _sep_session(token):
    s = SEP_SESSIONS.get(token)
    if s is None:
        abort(404, "Unknown or expired upload. Please upload the PDF again.")
    return s


def _safe_tag(s):
    """Filesystem-safe tag from a plate name."""
    return "".join(c if c.isalnum() else "_" for c in s) or "plate"


def _sep_isolated_path(s, spot):
    """Return (building if needed) the path to a PDF isolating one spot plate."""
    with s["lock"]:
        if s["spots_only"] is None:
            so = s["dir"] / "spots_only.pdf"
            separations.build_spots_only(str(s["input"]), str(so))
            s["spots_only"] = so
        path = s["isolated"].get(spot)
        if path is None:
            others = [x for x in s["spots"] if x != spot]
            if not others:
                path = s["spots_only"]  # this spot is the only one -> already isolated
            else:
                outp = s["dir"] / f"iso_{_safe_tag(spot)}.pdf"
                separations.build_isolated_spot(str(s["spots_only"]), str(outp), others)
                path = outp
            s["isolated"][spot] = path
    return path


def _sep_plate_pdf(s, plate):
    """Return (building if needed) the whole-document vector PDF for one plate.

    Process plates keep only that channel's ink (the other three removed, spots
    dropped) — identical to Remove Colors on the complementary channels. Spot
    plates reuse the isolated spot PDF. Both keep the artwork vector."""
    if plate not in separations.PROCESS_PLATES:
        return _sep_isolated_path(s, plate)
    with s["lock"]:
        path = s["vec"].get(plate)
        if path is None:
            outp = s["dir"] / f"vec_{plate}.pdf"
            separations.build_vector_process_plate(
                str(s["input"]), str(outp), plate, s["spots"])
            path = outp
            s["vec"][plate] = path
    return path


def _sep_render(s, token, page_index, plate):
    """Render one plate preview thumbnail PNG (cached on disk); return its path."""
    name = f"sep_p{page_index}_{_safe_tag(plate)}.png"
    pdir = PREVIEW_DIR / token
    pdir.mkdir(parents=True, exist_ok=True)
    png = pdir / name
    if not png.is_file():
        if plate in separations.PROCESS_PLATES:
            img = separations.render_process_plate(
                str(s["input"]), page_index, plate, SEP_ZOOM)
        else:
            iso = _sep_isolated_path(s, plate)
            img = separations.render_isolated_plate(str(iso), page_index, SEP_ZOOM)
        img.save(png)
    return png


@flask_app.route("/sep/upload", methods=["POST"])
def sep_upload():
    f = request.files.get("pdf")
    if not f or not f.filename:
        return jsonify(error="No file uploaded."), 400
    if not f.filename.lower().endswith(".pdf"):
        return jsonify(error="Please upload a .pdf file."), 400

    token = secrets.token_urlsafe(12)
    work = Path(tempfile.mkdtemp(prefix="sepapp_"))
    in_path = work / "input.pdf"
    f.save(in_path)

    try:
        spots = separations.list_spot_plates(str(in_path))
        pages = _page_count(in_path)
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(work, ignore_errors=True)
        return jsonify(error=f"Could not read that PDF: {e}"), 400

    SEP_SESSIONS[token] = {
        "dir": work, "input": in_path, "name": f.filename, "spots": spots,
        "page_count": pages, "spots_only": None, "isolated": {}, "vec": {},
        "lock": threading.Lock(),
    }

    plates = [{"id": p, "label": separations.PLATE_LABELS[p], "kind": "process"}
              for p in separations.PROCESS_PLATES]
    plates += [{"id": sp, "label": sp, "kind": "spot"} for sp in spots]
    return jsonify(token=token, name=f.filename, page_count=pages, plates=plates)


@flask_app.route("/sep/plate")
def sep_plate():
    token = request.args.get("token", "")
    s = _sep_session(token)
    plate = request.args.get("plate", "")
    want_pdf = request.args.get("fmt", "png") == "pdf"
    try:
        page_index = max(0, int(request.args.get("page", "1")) - 1)
    except ValueError:
        page_index = 0
    if page_index >= s["page_count"]:
        abort(404, "Page out of range.")
    valid = set(separations.PROCESS_PLATES) | set(s["spots"])
    if plate not in valid:
        abort(404, "Unknown plate.")

    stem = Path(s["name"]).stem
    if want_pdf:
        # Real vector plate: the whole document with only this ink (like Remove
        # Colors on the complementary channels).
        try:
            plate_pdf = _sep_plate_pdf(s, plate)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            return jsonify(error=f"Could not build the plate PDF: {exc}"), 400
        label = separations.PLATE_LABELS.get(plate, plate)
        return send_file(plate_pdf, mimetype="application/pdf", as_attachment=True,
                         download_name=f"{stem} - {label} plate.pdf")

    # Otherwise a raster PNG thumbnail for the on-screen preview grid.
    try:
        png = _sep_render(s, token, page_index, plate)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Could not render that plate: {exc}"), 400
    return send_file(png, mimetype="image/png",
                     download_name=f"{stem}_{_safe_tag(plate)}.png",
                     max_age=0, last_modified=None)


@flask_app.route("/sep/all/<token>")
def sep_all(token):
    """Download every plate as one vector PDF — the whole document separated,
    grouped by plate (each plate the same as Remove Colors on the other inks)."""
    s = _sep_session(token)
    plates = list(separations.PROCESS_PLATES) + list(s["spots"])
    stem = Path(s["name"]).stem
    try:
        plate_pdfs = [str(_sep_plate_pdf(s, plate)) for plate in plates]
        pdf_bytes = separations.concat_plates(plate_pdfs)
        return send_file(io.BytesIO(pdf_bytes), mimetype="application/pdf",
                         as_attachment=True,
                         download_name=f"{stem}_separations.pdf")
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Could not build the download: {exc}"), 400


# --------------------------------------------------------------------------- #
# Artwork Size — report trim size (from crop marks) or page size
# --------------------------------------------------------------------------- #

@flask_app.route("/artsize/run", methods=["POST"])
def artsize_run():
    """Report each page's artwork size: the trim size from its crop marks (inner
    marks when doubled), or the page size when there are no marks."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    try:
        data = f.read()
        report = artsize.measure(data)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Could not read PDF: {exc}"), 400
    return jsonify(report)


# --------------------------------------------------------------------------- #
# Preflight (Preflight report) — JSON checks
# --------------------------------------------------------------------------- #

@flask_app.route("/preflight/run", methods=["POST"])
def preflight_run():
    """Scan the uploaded PDF and return a JSON preflight report."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    try:
        data = f.read()
        report = preflight.run_preflight(data)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        return jsonify(error=f"Could not read PDF: {exc}"), 400
    return jsonify(report)


# --------------------------------------------------------------------------- #
# RGB -> CMYK convert — blob download
# --------------------------------------------------------------------------- #

@flask_app.route("/cmyk/convert", methods=["POST"])
def cmyk_convert():
    """Convert RGB colours/images to CMYK and return the result as a download."""
    f = request.files.get("file")
    if not f:
        return jsonify(error="No file uploaded."), 400
    work = Path(tempfile.mkdtemp(prefix="cmyk_"))
    in_path, out_path = work / "in.pdf", work / "out.pdf"
    try:
        f.save(in_path)
        vec, imgs = to_cmyk.convert_to_cmyk(str(in_path), str(out_path))
    except Exception as exc:  # noqa: BLE001
        shutil.rmtree(work, ignore_errors=True)
        traceback.print_exc()
        return jsonify(error=f"Conversion failed: {exc}"), 400

    base = os.path.splitext(os.path.basename(f.filename or "output.pdf"))[0]
    resp = send_file(out_path, mimetype="application/pdf", as_attachment=True,
                     download_name=f"{base}_CMYK.pdf")
    # Same-origin fetch can read this to show what changed.
    resp.headers["X-Convert-Summary"] = (
        f"{vec} vector colour op(s) and {imgs} image(s) converted to CMYK")
    return resp


if __name__ == "__main__":
    # Default to 5050 (override with PORT=...). Avoids clashing with a stale
    # server on 5000 and with macOS AirPlay Receiver, which also uses 5000.
    port = int(os.environ.get("PORT", "5050"))
    # Auto-restart when app.py, the templates, or the underlying skill change.
    # The skill is imported by file path (not as a normal module), so the
    # reloader won't track it unless we list it in extra_files.
    # Set USE_RELOADER=0 for a stable single-process server (no auto-restart).
    use_reloader = os.environ.get("USE_RELOADER", "1") != "0"
    flask_app.run(
        host="127.0.0.1", port=port,
        debug=use_reloader, use_reloader=use_reloader,
        # threaded so /spot/progress polls are served while a removal job runs.
        threaded=True,
        extra_files=[str(skill_bridge.SKILL_PATH)] if use_reloader else None,
    )
