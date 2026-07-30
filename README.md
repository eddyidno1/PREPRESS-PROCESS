# Prepress Process

One local web app combining several prepress tools on a single page with tabs:

- **Remove Colors** — upload a PDF, see its spot/Separation plates (PERF LINE, HOLE
  PUNCH, DIE CUT, …) and CMYK process channels, pick the ones to remove, preview the
  page before/after, and download the cleaned PDF.
- **Split Booklet** — split a reader-spread booklet PDF (single covers, facing-page
  spreads inside) into an all-single-page, print-ready PDF — keeping bleed and adding
  trim marks on the cut edge.
- **Split in Half** — cut every page in half, turning one sheet into two (e.g. an A4 spread
  into two A5 pages). Unlike Split Booklet it needs no cover/spread structure, so it works on a
  lone spread. Auto cuts the longer side (landscape → left/right, portrait → top/bottom), or
  force vertical/horizontal. Bleed & mark modes: **Keep original — just split** (default) cuts
  the whole sheet in half and leaves each half exactly as-is (for artwork whose bleed and crop
  marks are already baked in — nothing is doubled) and reads those crop marks to set each half's
  real TrimBox/BleedBox so a reader reports the correct page size; or cut on the TrimBox and add
  fresh marks with **keep real bleed**, **mirrored**, or **content-aware** bleed. Vector/CMYK is
  preserved.
- **Add Bleed** — add a 5 mm bleed and crop/trim marks to artwork exported with none.
  The bleed is filled either by **mirroring** the edge artwork outward (default; keeps
  everything vector/CMYK) or by **content-aware fill** (OpenCV inpainting that extends the
  image content into the bleed — rasterizes only the bleed to a CMYK image while the printed
  trim stays vector, and falls back to mirror on vector/text or rotated pages). Pages that
  already have bleed keep their artwork and bleed and just get trim marks added.
- **Preflight** — scan a PDF (read-only) and report common print problems: RGB colour,
  spot plates, low-resolution images (effective PPI), non-embedded fonts, missing bleed,
  and inconsistent page sizes.
- **Artwork Size** — report an artwork's real size: if the page has crop/trim marks (drawn as
  strokes or thin filled bars), the trim size those marks define (the inner marks when they're
  doubled with bleed marks); otherwise the page (MediaBox) size. Also reports the bleed — from
  bleed marks when present, else estimated from how far the artwork colour extends past the trim.
  Read-only.
- **RGB → CMYK** — convert RGB colours and images to CMYK (ICC / US Web Coated SWOP) so
  nothing reaches plate as RGB; CMYK, spot and gray content is left untouched.
- **Scale to Size** — resize every page by a percentage or to a target trim size (mm),
  keeping the artwork vector/CMYK and rescaling all page boxes (Media/Trim/Bleed/Crop)
  together. Keep proportions (uniform fit) or stretch to an exact width and height.
- **Separations** — preview each printing plate on its own — the process plates (Cyan,
  Magenta, Yellow, Black) and every named spot plate — then download them as **real vector
  PDFs**. Each plate is the whole document with only that ink kept (a process plate = Remove
  Colors on the other three channels, spots dropped; a spot plate = all process and the other
  spots removed), so it stays full-resolution vector/CMYK — exactly as Adobe Acrobat's Output
  Preview shows that single plate. Per-plate downloads give one plate; "Download all plates"
  concatenates them (grouped by plate). The on-screen grid is just a low-res raster preview.

Everything runs locally on your machine; nothing is uploaded anywhere.

## Run

```bash
./run.sh
```

or manually:

```bash
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Then open <http://127.0.0.1:5050>. Override the port with `PORT=...`.

## How it's put together

The PDF logic is reused unchanged from the two original projects:

| Module             | Tool          | What it does                                            |
| ------------------ | ------------- | ------------------------------------------------------- |
| `process_color.py` | Remove Colors | Zeroes selected CMYK process channels.                  |
| `skill_bridge.py`  | Remove Colors | Removes spot (Separation) plates via the `remove-spot-color` skill. |
| `split_engine.py`  | Split Booklet | Splits reader-spread pages into single pages.           |
| `pagesplit.py`     | Split in Half | Cuts every page in half (e.g. A4 → 2×A5), any orientation. |
| `bleed_engine.py`  | Add Bleed     | Adds mirrored / content-aware bleed + crop marks.       |
| `preflight.py`     | Preflight     | Read-only scan for RGB, low-res images, fonts, bleed, sizes. |
| `artsize.py`       | Artwork Size  | Reports trim size from crop marks (inner when doubled), else page size. |
| `to_cmyk.py`       | RGB → CMYK    | Converts RGB colours/images to CMYK (reuses `process_color`'s ICC transform). |
| `scale_engine.py`  | Scale to Size | Scales pages by percent or to a target trim size, rescaling all page boxes. |
| `separations.py`   | Separations   | Renders each plate (C/M/Y/K + spots) for the separations/overprint preview. |

`skill_bridge.py` loads the skill from
`~/.claude/skills/remove-spot-color/remove_spot_color.py` (override with the
`SPOT_COLOR_SKILL` env var). `app.py` is a single Flask app exposing every tool under
namespaced routes (`/spot/*`, `/split/*`, `/half/*`, `/bleed/*`, `/preflight/*`, `/artsize/*`, `/cmyk/*`, `/scale/*`, `/sep/*`);
`templates/index.html` is the one tabbed page that drives them via fetch.
