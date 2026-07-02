"""Convert a PDF's RGB colours and images to CMYK (ICC-based).

Reuses the ICC separation and colorspace classifiers from process_color, so
vector RGB fills/strokes and RGB raster images separate exactly the way the
colour-remover does (Adobe "U.S. Web Coated (SWOP) v2" by default). CMYK, spot
(Separation/DeviceN) and Gray content is left untouched — Gray already prints on
the black plate.

Handled:
  * vector fills/strokes: rg -> k, RG -> K, and colours set through a DeviceRGB /
    CalRGB / ICCBased(3) colorspace (cs + scn) -> DeviceCMYK.
  * raster images: DeviceRGB / CalRGB / ICCBased(3) images (incl. indexed RGB
    palettes) -> DeviceCMYK, re-encoded losslessly with Flate.

Not converted (rare, left as-is): Lab colours, RGB used inside shadings/patterns.

Requires: pikepdf, Pillow (via process_color).
"""
import zlib

import pikepdf
from pikepdf import Name, Operator, ContentStreamInstruction

import process_color as pc


def _floats(ops):
    try:
        return [float(o) for o in ops]
    except Exception:
        return None


def _convert_owner(pdf, owner):
    """Convert RGB vector colours to CMYK in one content owner. Returns ops changed."""
    try:
        res = owner.get("/Resources")
    except Exception:
        return 0
    csdict = res.get("/ColorSpace") if res is not None else None

    def lookup_type(name_op):
        if csdict is None:
            return "other"
        try:
            return pc._cs_type(csdict.get(name_op))
        except Exception:
            return "other"

    try:
        instrs = pikepdf.parse_content_stream(owner)
    except Exception:
        return 0

    # Active fill/stroke colorspace kind, tracked through the q/Q stack. "rgb"
    # here means "was RGB, now emitted as DeviceCMYK" so scn/sc get converted.
    fill_cs = stroke_cs = "other"
    stack = []
    changed = 0
    out = []

    for ins in instrs:
        op = str(ins.operator)
        ops = ins.operands

        if op == "q":
            stack.append((fill_cs, stroke_cs))
        elif op == "Q":
            if stack:
                fill_cs, stroke_cs = stack.pop()
        elif op in ("rg", "RG"):
            vals = _floats(ops)
            if vals and len(vals) == 3:
                cmyk = pc._rgb_to_cmyk(*vals)
                tgt = "k" if op == "rg" else "K"
                if op == "rg":
                    fill_cs = "cmyk"
                else:
                    stroke_cs = "cmyk"
                out.append(ContentStreamInstruction([pc._num(v) for v in cmyk], Operator(tgt)))
                changed += 1
                continue
        elif op in ("g", "G"):
            if op == "g":
                fill_cs = "gray"
            else:
                stroke_cs = "gray"
        elif op in ("k", "K"):
            if op == "k":
                fill_cs = "cmyk"
            else:
                stroke_cs = "cmyk"
        elif op in ("cs", "CS"):
            t = lookup_type(ops[0]) if ops else "other"
            if t == "rgb":
                # switch the space to DeviceCMYK; scn/sc below convert their comps
                if op == "cs":
                    fill_cs = "rgb"
                else:
                    stroke_cs = "rgb"
                out.append(ContentStreamInstruction([Name("/DeviceCMYK")], Operator(op)))
                changed += 1
                continue
            if op == "cs":
                fill_cs = t
            else:
                stroke_cs = t
        elif op in ("sc", "scn", "SC", "SCN"):
            t = fill_cs if op in ("sc", "scn") else stroke_cs
            nums = _floats(ops)
            if t == "rgb" and nums is not None and len(nums) == 3:
                cmyk = pc._rgb_to_cmyk(*nums)
                out.append(ContentStreamInstruction([pc._num(v) for v in cmyk], Operator(op)))
                changed += 1
                continue  # keep fill_cs == "rgb" so further scn also convert

        out.append(ins)

    if changed:
        if isinstance(owner, pikepdf.Page):
            owner.obj.Contents = pdf.make_stream(pikepdf.unparse_content_stream(out))
        else:
            owner.write(pikepdf.unparse_content_stream(out))
    return changed


def _convert_image(pdf, img):
    """Convert one RGB(-ish) image XObject to DeviceCMYK. Returns 1 if changed."""
    try:
        t, indexed, _cs_arr, _lookup = pc._image_cs(img.get("/ColorSpace"))
        if t != "rgb":
            return 0  # only RGB images; leave CMYK/gray/spot untouched
        if not pc._HAVE_PIL:
            return 0
        if not indexed and int(img.get("/BitsPerComponent", 8)) != 8:
            return 0
        src = pikepdf.PdfImage(img).as_pil_image()
        tf = pc._cmyk_transform()
        if tf is not None:
            pil = pc._ImageCms.applyTransform(src.convert("RGB"), tf)
        else:
            pil = src.convert("CMYK")
        img.write(zlib.compress(pil.tobytes()), filter=Name("/FlateDecode"))
        img.ColorSpace = Name("/DeviceCMYK")
        img.BitsPerComponent = 8
        for key in ("/Decode", "/DecodeParms"):
            if key in img:
                del img[key]
        return 1
    except Exception:
        return 0


def convert_to_cmyk(infile, outfile):
    """Convert RGB colours/images to CMYK. Returns (vector_ops, images_changed)."""
    pdf = pikepdf.open(infile)
    owners = list(pdf.pages)
    images = []
    for o in pdf.objects:
        try:
            sub = o.get("/Subtype")
            if sub == Name("/Form"):
                owners.append(o)
            elif sub == Name("/Image"):
                images.append(o)
        except Exception:
            pass

    vec = sum(_convert_owner(pdf, ow) for ow in owners)
    imgs = sum(_convert_image(pdf, im) for im in images)
    pdf.save(outfile)
    return vec, imgs
