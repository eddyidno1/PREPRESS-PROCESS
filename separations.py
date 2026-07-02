"""
separations.py
--------------
Split a PDF into its printing plates — the four process plates (Cyan, Magenta,
Yellow, Black) and every named spot / Separation plate.

Two jobs, using only libraries the app already ships (PyMuPDF, pikepdf, Pillow,
NumPy — no Ghostscript):

  * On-screen preview (raster): a plate is rendered to a small PNG shown in its
    ink colour. Process plates come from a DeviceCMYK render (channel split);
    spot plates from an isolated copy. This is only a thumbnail for the grid.

  * Download (vector): each plate is a real, full-resolution PDF that keeps the
    artwork vector/CMYK — identical to what the Remove Colors tool produces.
      - a process plate = the document with the *other three* channels removed
        (and spot plates dropped), so only that ink's content remains, in its
        own colour — exactly like Acrobat's Output Preview for that plate;
      - a spot plate = the document with all process ink and the *other* spots
        removed, leaving just that spot's marks.
    These reuse `process_color.remove_process` (now gradient-aware) and the
    `remove-spot-color` skill, so a plate looks exactly like the Remove Colors
    output for the complementary channels.
"""

from __future__ import annotations

import io
from typing import List

import fitz  # PyMuPDF
import numpy as np
import pikepdf
from PIL import Image

import process_color
import skill_bridge

# Order the process plates are always offered in.
PROCESS_PLATES = ["C", "M", "Y", "K"]
_LETTER_INDEX = {"C": 0, "M": 1, "Y": 2, "K": 3}
PLATE_LABELS = {"C": "Cyan", "M": "Magenta", "Y": "Yellow", "K": "Black"}

# Representative solid-ink RGB for the ink-tinted preview thumbnail (GRACoL-ish).
INK_RGB = {
    "C": (0, 159, 218),
    "M": (236, 0, 140),
    "Y": (255, 241, 0),
    "K": (0, 0, 0),
}

RESERVED_COLORANTS = {"all", "none"}


# --------------------------------------------------------------------------- #
# Listing
# --------------------------------------------------------------------------- #

def list_spot_plates(pdf_path: str) -> List[str]:
    """Return the selectable named spot / Separation plates in the file."""
    with pikepdf.open(pdf_path) as pdf:
        plates = skill_bridge.available_plates(pdf)
    return [p for p in plates if p.strip().lower() not in RESERVED_COLORANTS]


def page_count(pdf_path: str) -> int:
    doc = fitz.open(pdf_path)
    try:
        return doc.page_count
    finally:
        doc.close()


# --------------------------------------------------------------------------- #
# Preview thumbnails (raster, ink colour on white)
# --------------------------------------------------------------------------- #

def _density_to_ink(density: np.ndarray, ink_rgb) -> Image.Image:
    """Ink colour simulated on white: white = no ink, ink_rgb = full ink."""
    d = density.astype(np.float32) / 255.0
    out = np.empty((*density.shape, 3), np.uint8)
    for i, ch in enumerate(ink_rgb):
        out[:, :, i] = np.clip(255.0 - d * (255 - ch), 0, 255).astype(np.uint8)
    return Image.fromarray(out, "RGB")


def render_process_plate(pdf_path: str, page_index: int, letter: str,
                         zoom: float) -> Image.Image:
    """Preview thumbnail of one process (C/M/Y/K) plate, in its ink colour."""
    doc = fitz.open(pdf_path)
    try:
        pix = doc[page_index].get_pixmap(
            matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csCMYK, alpha=False)
        arr = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)
    finally:
        doc.close()
    density = arr[:, :, _LETTER_INDEX[letter]]  # MuPDF CMYK: 0 = no ink, 255 = full
    return _density_to_ink(density, INK_RGB[letter])


def render_isolated_plate(pdf_path: str, page_index: int, zoom: float) -> Image.Image:
    """Preview thumbnail of an already-isolated single-plate PDF page (as-is)."""
    doc = fitz.open(pdf_path)
    try:
        pix = doc[page_index].get_pixmap(matrix=fitz.Matrix(zoom, zoom),
                                         colorspace=fitz.csRGB, alpha=False)
        rgb = np.frombuffer(pix.samples, np.uint8).reshape(
            pix.height, pix.width, pix.n).copy()
    finally:
        doc.close()
    return Image.fromarray(rgb, "RGB")


# --------------------------------------------------------------------------- #
# Vector plate isolation (reuses the app's removal engines)
# --------------------------------------------------------------------------- #

def build_vector_process_plate(in_path: str, out_path: str, letter: str,
                               spots: List[str]) -> None:
    """Whole-document PDF holding only one process plate's ink, kept as vector.

    Every spot plate is dropped and the other three process channels are removed,
    so only `letter`'s ink remains in its own colour — the same result as running
    Remove Colors on the complementary channels. (Dropping spots keeps the plate
    a single colorant; a spot has its own plate.)"""
    import os
    import tempfile

    src = in_path
    tmp = None
    if spots:
        fd, tmp = tempfile.mkstemp(suffix=".pdf", dir=os.path.dirname(out_path))
        os.close(fd)
        skill_bridge.remove_plates(in_path, tmp, spots)
        src = tmp
    others = [c for c in PROCESS_PLATES if c != letter]
    process_color.remove_process(src, out_path, others)
    if tmp and os.path.exists(tmp):
        os.remove(tmp)


def build_spots_only(in_path: str, out_path: str) -> None:
    """Write a copy with all process ink knocked to white (spot marks remain)."""
    process_color.remove_process(in_path, out_path, ["C", "M", "Y", "K"])


def build_isolated_spot(spots_only_path: str, out_path: str,
                        other_spots: List[str]) -> None:
    """From a spots-only file, drop every plate except the target one."""
    skill_bridge.remove_plates(spots_only_path, out_path, other_spots)


# --------------------------------------------------------------------------- #
# Combine plates into one download
# --------------------------------------------------------------------------- #

def concat_plates(plate_paths: List[str]) -> bytes:
    """Concatenate whole-document single-plate PDFs into one, in plate order.

    For an N-page document with P plates the result has N·P pages, grouped by
    plate (all of plate 1's pages, then plate 2's, …), each page still vector."""
    out = pikepdf.Pdf.new()
    srcs = []
    try:
        for path in plate_paths:
            src = pikepdf.open(path)
            srcs.append(src)
            out.pages.extend(src.pages)
        buf = io.BytesIO()
        out.save(buf)
        return buf.getvalue()
    finally:
        for s in srcs:
            s.close()
