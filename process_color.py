"""Remove individual CMYK process channels from a PDF.

Companion to the remove-spot-color skill. Where that tool deletes whole spot
(Separation) plates, this one zeroes selected *process* channels (Cyan,
Magenta, Yellow, Black) in the artwork's fill/stroke colors:

  - Selecting "Cyan" sets the C component of every process color to 0, so a
    50/40/0/0 swatch becomes 0/40/0/0 (keeps magenta) and a pure-cyan shape
    drops out entirely.
  - Selecting all four removes every bit of process ink, leaving spot-color
    (Separation/DeviceN) marks untouched — they're painted through their own
    colorspaces, which this tool never rewrites.

It works in two passes:

  1. Vector: walks each page/form content stream, tracks the active fill/stroke
     colorspace through the q/Q stack, rewrites DeviceCMYK/RGB/Gray colors (and
     ICC-based process colors set via scn/sc). A fill/stroke that ends up with
     no ink is repainted white -- an opaque shape knocks out whatever is behind
     it on press, so a no-ink shape prints as bare paper, not a window onto the
     artwork beneath.
  2. Raster: zeroes the selected channel(s) in process images — rewriting the
     palette of Indexed DeviceCMYK images, and the pixel data of direct
     DeviceCMYK / ICC-CMYK images. RGB/Gray images are separated to CMYK first
     (mirroring the vector rg/RG and g/G handling) and rewritten as DeviceCMYK.
     Rewritten images are re-encoded losslessly with Flate.

Spot colorspaces are left exactly as-is, so removing all of CMYK leaves only
spot-color marks.

Requires: pikepdf, Pillow (for raster images).
"""
import os
import zlib
from pathlib import Path

import pikepdf
from pikepdf import Name, Operator, ContentStreamInstruction

try:
    from PIL import Image as _PILImage, ImageChops as _ImageChops, ImageCms as _ImageCms
    _HAVE_PIL = True
except Exception:
    _HAVE_PIL = False

# CMYK separation profile. Defaults to Adobe's "U.S. Web Coated (SWOP) v2"
# (the profile Acrobat's Output Preview simulates with), so our RGB->CMYK
# separation -- including black generation -- matches what Acrobat shows when
# you drop the C/M/K plates. Override with the CMYK_PROFILE env var. If the
# profile or ImageCms is unavailable we fall back to a naive math conversion.
CMYK_PROFILE = os.environ.get(
    "CMYK_PROFILE",
    "/Library/Application Support/Adobe/Color/Profiles/Recommended/USWebCoatedSWOP.icc",
)
# Rendering intent for the separation (0=perceptual, 1=relative colorimetric,
# 2=saturation, 3=absolute). Relative colorimetric + black point compensation
# matches Adobe's default working behaviour.
CMYK_INTENT = int(os.environ.get("CMYK_INTENT", "1"))

_rgb2cmyk_transform = None  # None=not built, False=unavailable, else a transform


def _cmyk_transform():
    """Build (once) and return the sRGB->CMYK ICC transform, or None."""
    global _rgb2cmyk_transform
    if _rgb2cmyk_transform is None:
        if not _HAVE_PIL or not os.path.exists(CMYK_PROFILE):
            _rgb2cmyk_transform = False
        else:
            try:
                srgb = _ImageCms.createProfile("sRGB")
                # Black point compensation (Pillow exposes the flag table as
                # FLAGS on newer versions, _FLAGS on older ones).
                flags_tbl = (getattr(_ImageCms, "FLAGS", None)
                             or getattr(_ImageCms, "_FLAGS", {}))
                flags = flags_tbl.get("BLACKPOINTCOMPENSATION", 0)
                _rgb2cmyk_transform = _ImageCms.buildTransform(
                    srgb, CMYK_PROFILE, "RGB", "CMYK",
                    renderingIntent=CMYK_INTENT, flags=flags)
            except Exception:
                _rgb2cmyk_transform = False
    return _rgb2cmyk_transform or None

# Channel letter -> CMYK operand index
CHANNELS = {"C": 0, "M": 1, "Y": 2, "K": 3}
CHANNEL_LABELS = {"C": "Cyan", "M": "Magenta", "Y": "Yellow", "K": "Black"}


def _num(x):
    """Build a PDF numeric operand object."""
    s = ("%.6f" % float(x)).rstrip("0").rstrip(".")
    if s in ("", "-0"):
        s = "0"
    return pikepdf.Object.parse(s.encode())


def _rgb_to_cmyk_naive(r, g, b):
    k = 1.0 - max(r, g, b)
    if k >= 1.0:
        return [0.0, 0.0, 0.0, 1.0]
    return [(1 - r - k) / (1 - k), (1 - g - k) / (1 - k), (1 - b - k) / (1 - k), k]


_rgb_color_cache = {}


def _rgb_to_cmyk(r, g, b):
    """RGB (0..1) -> CMYK (0..1) via the ICC profile, naive math as fallback.

    Using the same profile as the raster pass keeps vector and image colors
    separated consistently (and matching Acrobat)."""
    tf = _cmyk_transform()
    if tf is None:
        return _rgb_to_cmyk_naive(r, g, b)
    key = (round(r, 4), round(g, 4), round(b, 4))
    out = _rgb_color_cache.get(key)
    if out is None:
        px = _PILImage.new("RGB", (1, 1),
                           (int(r * 255 + 0.5), int(g * 255 + 0.5), int(b * 255 + 0.5)))
        c, m, y, k = _ImageCms.applyTransform(px, tf).getpixel((0, 0))
        out = [c / 255.0, m / 255.0, y / 255.0, k / 255.0]
        _rgb_color_cache[key] = out
    return list(out)


def _cs_type(obj):
    """Classify a colorspace resource object as cmyk/rgb/gray/spot/other."""
    try:
        if isinstance(obj, pikepdf.Name):
            return {"/DeviceCMYK": "cmyk", "/DeviceRGB": "rgb",
                    "/DeviceGray": "gray"}.get(str(obj), "other")
        if isinstance(obj, pikepdf.Array) and len(obj) >= 1:
            kind = str(obj[0])
            if kind in ("/Separation", "/DeviceN"):
                return "spot"
            if kind == "/ICCBased":
                n = int(obj[1].get("/N"))
                return {1: "gray", 3: "rgb", 4: "cmyk"}.get(n, "other")
            if kind in ("/CalRGB", "/Lab"):
                return "rgb"
            if kind == "/CalGray":
                return "gray"
    except Exception:
        pass
    return "other"


def _apply_cmyk(vals, channels):
    """Zero the selected channels of a 4-component CMYK color.

    Returns (new_vals, removed) where removed is True if no ink remains."""
    new = [0.0 if i in channels else float(v) for i, v in enumerate(vals)]
    return new, all(v == 0.0 for v in new)


def _process_owner(pdf, owner, channels):
    """Rewrite process colors in one content owner. Returns ops changed."""
    try:
        res = owner.get("/Resources")
    except Exception:
        return 0
    csdict = res.get("/ColorSpace") if res is not None else None

    def lookup_type(name_op):
        if csdict is None:
            return "other"
        try:
            return _cs_type(csdict.get(name_op))
        except Exception:
            return "other"

    try:
        instrs = pikepdf.parse_content_stream(owner)
    except Exception:
        return 0

    # graphics state: the active fill/stroke colorspace type, tracked through
    # the q/Q stack so sc/scn operands can be interpreted.
    fill_cs = stroke_cs = "other"
    stack = []
    changed = 0
    out = []

    def floats(ops):
        try:
            return [float(o) for o in ops]
        except Exception:
            return None

    # When a color loses all its ink we repaint the shape *white* rather than
    # dropping it. An opaque shape knocks out whatever sits beneath it, so on
    # press a no-ink shape prints as bare paper (white) -- not as a window onto
    # the artwork behind it. Painting white preserves that knockout.
    for ins in instrs:
        op = str(ins.operator)
        ops = ins.operands

        if op == "q":
            stack.append((fill_cs, stroke_cs))
        elif op == "Q":
            if stack:
                fill_cs, stroke_cs = stack.pop()
        elif op in ("k", "K"):
            vals = floats(ops)
            if vals and len(vals) == 4:
                new, _ = _apply_cmyk(vals, channels)  # zeros -> white knockout
                if op == "k":
                    fill_cs = "cmyk"
                else:
                    stroke_cs = "cmyk"
                if new != vals:
                    out.append(ContentStreamInstruction([_num(v) for v in new], Operator(op)))
                    changed += 1
                    continue
        elif op in ("g", "G"):
            # DeviceGray maps to the black channel only; removing K makes it
            # white (1.0).
            if op == "g":
                fill_cs = "gray"
            else:
                stroke_cs = "gray"
            if 3 in channels:
                out.append(ContentStreamInstruction([_num(1)], Operator(op)))
                changed += 1
                continue
        elif op in ("rg", "RG"):
            vals = floats(ops)
            if vals and len(vals) == 3:
                cmyk, _ = _apply_cmyk(_rgb_to_cmyk(*vals), set())  # separate
                new, _ = _apply_cmyk(cmyk, channels)
                tgt = "k" if op == "rg" else "K"
                if op == "rg":
                    fill_cs = "cmyk"
                else:
                    stroke_cs = "cmyk"
                out.append(ContentStreamInstruction([_num(v) for v in new], Operator(tgt)))
                changed += 1
                continue
        elif op in ("cs", "CS"):
            t = lookup_type(ops[0]) if ops else "other"
            if op == "cs":
                fill_cs = t
            else:
                stroke_cs = t
        elif op in ("sc", "scn", "SC", "SCN"):
            t = fill_cs if op in ("sc", "scn") else stroke_cs
            # Leave spot/pattern/other colorspaces untouched.
            nums = floats(ops)
            new = None
            if t in ("cmyk", "rgb", "gray") and nums is not None:
                if t == "cmyk" and len(nums) == 4:
                    new, _ = _apply_cmyk(nums, channels)
                elif t == "rgb" and len(nums) == 3:
                    _, gone = _apply_cmyk(_rgb_to_cmyk(*nums), channels)
                    # A reduced (not fully removed) color can't be expressed
                    # under an RGB colorspace, so only act when it goes white.
                    new = [1.0, 1.0, 1.0] if gone else None
                elif t == "gray" and len(nums) == 1:
                    new = [1.0] if 3 in channels else None
            if new is not None and new != nums:
                out.append(ContentStreamInstruction([_num(v) for v in new], Operator(op)))
                changed += 1
                continue

        out.append(ins)

    if changed:
        if isinstance(owner, pikepdf.Page):
            owner.obj.Contents = pdf.make_stream(pikepdf.unparse_content_stream(out))
        else:
            owner.write(pikepdf.unparse_content_stream(out))
    return changed


def _image_cs(cs):
    """Classify an image colorspace.

    Returns (type, indexed, cs_array, lookup) where type is cmyk/rgb/gray/other,
    indexed says whether it's an /Indexed palette, and cs_array/lookup point at
    the palette pieces (for rewriting) when indexed."""
    try:
        if isinstance(cs, pikepdf.Name):
            return _cs_type(cs), False, None, None
        if isinstance(cs, pikepdf.Array) and len(cs) >= 1:
            if str(cs[0]) == "/Indexed" and len(cs) >= 4:
                return _cs_type(cs[1]), True, cs, cs[3]
            return _cs_type(cs), False, None, None
    except Exception:
        pass
    return "other", False, None, None


def _process_image(pdf, img, channels):
    """Zero selected CMYK channels in one image XObject. Returns 1 if changed.

    DeviceCMYK images have the channels zeroed directly. RGB/Gray images are
    separated to CMYK first -- matching how the vector pass converts rg/RG and
    g/G colors to CMYK before zeroing -- and written back as DeviceCMYK with the
    selected channels dropped. Spot/other images are left untouched."""
    try:
        cs = img.get("/ColorSpace")
        t, indexed, cs_arr, lookup = _image_cs(cs)
        if t not in ("cmyk", "rgb", "gray"):
            return 0  # only process (CMYK/RGB/Gray) images carry process ink

        if t == "cmyk" and indexed:
            # Rewrite the 4-bytes-per-entry CMYK palette in place.
            raw = bytearray(lookup.read_bytes() if hasattr(lookup, "read_bytes")
                            else bytes(lookup))
            if len(raw) % 4:
                return 0
            for off in range(0, len(raw), 4):
                for ch in channels:
                    raw[off + ch] = 0
            new = bytes(raw)
            if hasattr(lookup, "write"):       # palette is a stream
                lookup.write(new)
            else:                               # palette is a byte string
                cs_arr[3] = pikepdf.String(new)
            return 1

        # Direct DeviceCMYK/ICC-CMYK image, or any RGB/Gray image: separate to
        # CMYK and rewrite the pixel data. (PIL decodes indexed images for us,
        # so an Indexed RGB/Gray palette is expanded to a full CMYK image.)
        if not _HAVE_PIL:
            return 0
        if not indexed and int(img.get("/BitsPerComponent", 8)) != 8:
            return 0
        src = pikepdf.PdfImage(img).as_pil_image()
        if t == "cmyk":
            pil = src.convert("CMYK")
            # Adobe CMYK JPEGs decode to inverted samples (255 = no ink). Flip
            # them to true ink values so zeroing a channel means "no ink", and
            # so the data is valid plain DeviceCMYK once re-encoded as Flate.
            try:
                if ("DCTDecode" in str(img.get("/Filter"))
                        and b"Adobe" in img.read_raw_bytes()):
                    pil = _ImageChops.invert(pil)
            except Exception:
                pass
        else:
            # RGB/Gray: separate to CMYK via the ICC profile (matching Acrobat),
            # falling back to PIL's naive conversion if the profile is missing.
            tf = _cmyk_transform()
            if tf is not None:
                pil = _ImageCms.applyTransform(src.convert("RGB"), tf)
            else:
                pil = src.convert("CMYK")
        bands = list(pil.split())
        blank = _PILImage.new("L", pil.size, 0)
        for ch in channels:
            bands[ch] = blank
        merged = _PILImage.merge("CMYK", bands)
        img.write(zlib.compress(merged.tobytes()), filter=Name("/FlateDecode"))
        img.ColorSpace = Name("/DeviceCMYK")
        img.BitsPerComponent = 8
        for key in ("/Decode", "/DecodeParms"):
            if key in img:
                del img[key]
        return 1
    except Exception:
        return 0


# --------------------------------------------------------------------------- #
# Shadings / gradients
# --------------------------------------------------------------------------- #
# Gradients store their colours inside a Shading dictionary's Function (the
# C0/C1 stops of a type-2 exponential, the sub-functions of a type-3 stitch, or
# the sample data of a type-0 table) -- never in the page content stream. The
# vector/image passes above therefore miss them, so a gradient keeps its colour
# even when the flat art around it is separated. This pass rewrites those
# function colours the same way (zero the selected channels; RGB gradients are
# separated to CMYK first, matching the rg/RG handling).

def _zero_color_vec(vals, cs_type, channels):
    """Zero the selected channels of one colour, returning (new_vals, new_cs_type).

    Mirrors the vector op handling: CMYK is zeroed in place; RGB is separated to
    CMYK first (so the result is a 4-vector under DeviceCMYK); Gray maps to K."""
    if cs_type == "cmyk" and len(vals) == 4:
        return [0.0 if i in channels else vals[i] for i in range(4)], "cmyk"
    if cs_type == "rgb" and len(vals) == 3:
        cmyk = _rgb_to_cmyk(*vals)
        return [0.0 if i in channels else cmyk[i] for i in range(4)], "cmyk"
    if cs_type == "gray" and len(vals) == 1:
        return ([1.0] if 3 in channels else list(vals)), "gray"  # remove K -> white
    return None, cs_type


def _const_zero_function():
    """A 1-out function that is 0 everywhere (to blank one channel of an array)."""
    return pikepdf.Dictionary(
        FunctionType=2, Domain=pikepdf.Array([0, 1]), N=1,
        C0=pikepdf.Array([0.0]), C1=pikepdf.Array([0.0]))


def _rewrite_type2(fn, cs_type, channels):
    """Rewrite the C0/C1 stops of a type-2 exponential function. Returns changed."""
    changed = 0
    for key in ("/C0", "/C1"):
        arr = fn.get(key)
        if arr is None:
            continue
        try:
            vals = [float(v) for v in arr]
        except Exception:
            continue
        new, ncs = _zero_color_vec(vals, cs_type, channels)
        if new is not None and (new != vals or ncs != cs_type):
            fn[key] = pikepdf.Array([float(x) for x in new])
            changed = 1
    return changed


def _rewrite_sampled(fn, cs_type, channels):
    """Zero the selected component in a type-0 (sampled) CMYK function's data."""
    if cs_type != "cmyk":
        return 0  # RGB/Gray sampled tables can't be zeroed per-channel in place
    try:
        bps = int(fn.get("/BitsPerSample"))
        if bps not in (8, 16):
            return 0
        rng = fn.get("/Range")
        n = len(rng) // 2
        if n != 4:
            return 0
        step = bps // 8
        rec = step * n
        data = bytearray(fn.read_bytes())
        if rec == 0 or len(data) % rec:
            return 0
        for off in range(0, len(data), rec):
            for ch in channels:
                base = off + ch * step
                for b in range(step):
                    data[base + b] = 0  # raw 0 -> Range low (0 ink) after decode
        fn.write(bytes(data))
        return 1
    except Exception:
        return 0


def _rewrite_shading_fn(fn, cs_type, channels):
    """Rewrite a shading's Function colours (single fn, stitch, or per-channel array)."""
    try:
        if isinstance(fn, pikepdf.Array):
            # One 1-out function per output component. Only cleanly handled for
            # CMYK: replace each selected channel's function with a constant 0.
            if cs_type != "cmyk":
                return 0
            changed = 0
            for i in list(channels):
                if 0 <= i < len(fn):
                    fn[i] = _const_zero_function()
                    changed = 1
            return changed
        ftype = int(fn.get("/FunctionType", -1))
        if ftype == 2:
            return _rewrite_type2(fn, cs_type, channels)
        if ftype == 3:
            subs = fn.get("/Functions")
            changed = 0
            if subs is not None:
                for j in range(len(subs)):
                    changed |= _rewrite_shading_fn(subs[j], cs_type, channels)
            return changed
        if ftype == 0:
            return _rewrite_sampled(fn, cs_type, channels)
    except Exception:
        return 0
    return 0  # type 4 (PostScript calculator) and anything else: left as-is


def _is_shading(obj):
    try:
        return obj is not None and obj.get("/ShadingType") is not None
    except Exception:
        return False


def _process_shading(sh, channels):
    """Rewrite one shading dict's gradient colours. Returns 1 if changed."""
    try:
        t = _cs_type(sh.get("/ColorSpace"))
        if t not in ("cmyk", "rgb", "gray"):
            return 0  # spot/other gradients are left alone
        fn = sh.get("/Function")
        if fn is None:
            return 0  # mesh shadings (types 4-7) carry colour in their stream
        if _rewrite_shading_fn(fn, t, channels):
            if t == "rgb":
                sh.ColorSpace = Name("/DeviceCMYK")  # now a 4-component function
            return 1
    except Exception:
        return 0
    return 0


def remove_process(infile, outfile, channels, progress=None):
    """Zero the given process channels. `channels` is an iterable of C/M/Y/K.

    Returns (removed_labels, ops_changed) where ops_changed counts both vector
    color operations and images modified.

    `progress`, if given, is called as progress(done, total) after each content
    owner (page/form) and each image is handled, where total is the number of
    such units. It lets a caller drive a progress bar; errors from it are ignored.
    """
    idx = {CHANNELS[c.upper()] for c in channels if c.upper() in CHANNELS}
    if not idx:
        raise ValueError("No valid CMYK channel given (use C, M, Y, K).")

    pdf = pikepdf.open(infile)
    owners = list(pdf.pages)
    images = []
    shadings = []
    seen_shadings = set()

    def add_shading(sh):
        if not _is_shading(sh):
            return
        # An indirect shading referenced by several patterns/pages is one object;
        # dedupe so it's rewritten once (rewriting is idempotent, but cheaper).
        key = getattr(sh, "objgen", None)
        if key is not None:
            if key in seen_shadings:
                return
            seen_shadings.add(key)
        shadings.append(sh)

    for o in pdf.objects:
        try:
            sub = o.get("/Subtype")
            if sub == Name("/Form"):
                owners.append(o)
            elif sub == Name("/Image"):
                images.append(o)
            else:
                pt = o.get("/PatternType")
                if pt == 1:            # tiling pattern: colour lives in its stream
                    owners.append(o)
                elif pt == 2:          # shading pattern: colour lives in /Shading
                    add_shading(o.get("/Shading"))
                elif _is_shading(o):   # standalone / indirectly-referenced shading
                    add_shading(o)
        except Exception:
            pass

    total_units = len(owners) + len(images) + len(shadings)
    done = 0

    def tick():
        nonlocal done
        done += 1
        if progress is not None:
            try:
                progress(done, total_units)
            except Exception:
                pass

    total = 0
    for ow in owners:
        total += _process_owner(pdf, ow, idx)
        tick()
    for im in images:
        total += _process_image(pdf, im, idx)
        tick()
    for sh in shadings:
        total += _process_shading(sh, idx)
        tick()
    pdf.save(outfile)
    labels = [CHANNEL_LABELS[c] for c in ("C", "M", "Y", "K") if CHANNELS[c] in idx]
    return labels, total


def default_output(infile, channels):
    stem = Path(infile).stem
    tag = "+".join(c.upper() for c in ("C", "M", "Y", "K")
                   if CHANNELS[c] in {CHANNELS[x.upper()] for x in channels if x.upper() in CHANNELS})
    return str(Path(infile).with_name(f"{stem} - no {tag}.pdf"))
