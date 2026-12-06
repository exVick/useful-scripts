"""Find byte-identical images in different students' submissions.

Looks at
  - images pasted into markdown cells of notebooks (cell attachments and
    base64 "data:image/..." strings),
  - image files handed in next to the notebooks or inside zip files
    (e.g. photos of handwritten solutions),
  - optionally (--include-outputs) images in code cell outputs, such as plots.

Two images count as identical only if their bytes are exactly the same
(same SHA-256 hash). The submissions folder is only read, never changed.
"""

import argparse
import base64
import binascii
import hashlib
import html
import json
import re
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff", ".heic", ".svg"}
DATA_URI_RE = re.compile(r"data:(image/[\w.+-]+);base64,([A-Za-z0-9+/=\s]+)")
SHOWABLE = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/svg+xml"}
MIME_BY_SUFFIX = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".bmp": "image/bmp", ".webp": "image/webp", ".svg": "image/svg+xml",
    ".tif": "image/tiff", ".tiff": "image/tiff", ".heic": "image/heic",
}


def sniff_mime(img, fallback):
    """The real image format, read from the first bytes (file names and
    declared types can be wrong)."""
    if img.startswith(b"\x89PNG"):
        return "image/png"
    if img.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if img[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if img[:4] == b"RIFF" and img[8:12] == b"WEBP":
        return "image/webp"
    if img.startswith(b"BM"):
        return "image/bmp"
    return fallback


def _decode_b64(data):
    if isinstance(data, list):
        data = "".join(data)
    try:
        return base64.b64decode(re.sub(r"\s", "", data), validate=False)
    except (binascii.Error, ValueError):
        return None


def images_in_notebook(raw_bytes, include_outputs):
    """Yields (where, mime, image_bytes) for every image in a notebook."""
    nb = json.loads(raw_bytes.decode("utf-8"))
    for i, cell in enumerate(nb.get("cells", []), start=1):
        kind = cell.get("cell_type")
        if kind in ("markdown", "raw"):
            for name, payload in (cell.get("attachments") or {}).items():
                for mime, data in payload.items():
                    if mime.startswith("image/"):
                        img = _decode_b64(data)
                        if img:
                            yield f"cell {i}, pasted image '{name}'", mime, img
            source = cell.get("source", "")
            source = "".join(source) if isinstance(source, list) else source
            for n, m in enumerate(DATA_URI_RE.finditer(source), start=1):
                img = _decode_b64(m.group(2))
                if img:
                    yield f"cell {i}, embedded image #{n}", m.group(1), img
        elif kind == "code" and include_outputs:
            for o in cell.get("outputs", []) or []:
                for mime, data in (o.get("data") or {}).items():
                    if mime.startswith("image/"):
                        img = data.encode() if mime == "image/svg+xml" and isinstance(data, str) else _decode_b64(data)
                        if img:
                            yield f"cell {i}, code output", mime, img


def student_of(rel_path):
    return Path(rel_path).parts[0]


def collect_images(submissions_dir, include_outputs, warnings):
    """Yields (student, location, mime, image_bytes) for all submissions,
    reading inside zip files without extracting them."""
    submissions_dir = Path(submissions_dir)

    def from_file(name, read, student, location_prefix):
        suffix = Path(name).suffix.lower()
        if suffix == ".ipynb":
            try:
                for where, mime, img in images_in_notebook(read(), include_outputs):
                    yield student, f"{location_prefix}{name}: {where}", mime, img
            except (ValueError, UnicodeDecodeError):
                warnings.append(f"{student}: could not read notebook {location_prefix}{name}")
        elif suffix in IMAGE_SUFFIXES:
            yield student, f"{location_prefix}{name}: image file", MIME_BY_SUFFIX[suffix], read()

    for path in sorted(p for p in submissions_dir.rglob("*") if p.is_file()):
        rel = path.relative_to(submissions_dir)
        student = student_of(rel)
        inner = str(Path(*rel.parts[1:])) if len(rel.parts) > 1 else rel.name
        if path.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(path) as zf:
                    for m in zf.infolist():
                        parts = Path(m.filename).parts
                        if m.is_dir() or "__MACOSX" in parts or ".ipynb_checkpoints" in parts \
                                or Path(m.filename).name.startswith("._"):
                            continue
                        yield from from_file(m.filename, lambda m=m: zf.read(m), student, f"{inner} -> ")
            except zipfile.BadZipFile:
                warnings.append(f"{student}: could not open {inner}")
        elif ".ipynb_checkpoints" not in rel.parts:
            yield from from_file(inner, path.read_bytes, student, "")


def boilerplate_hashes(boilerplate_dir, include_outputs):
    hashes = set()
    if boilerplate_dir:
        for nb in Path(boilerplate_dir).rglob("*"):
            if nb.suffix.lower() == ".ipynb":
                for _, _, img in images_in_notebook(nb.read_bytes(), include_outputs):
                    hashes.add(hashlib.sha256(img).hexdigest())
            elif nb.suffix.lower() in IMAGE_SUFFIXES:
                hashes.add(hashlib.sha256(nb.read_bytes()).hexdigest())
    return hashes


def write_html_report(path, groups, common, total_images, students_with_images):
    def section(title, note, items):
        out = [f"<h2>{html.escape(title)} ({len(items)})</h2><p class='note'>{html.escape(note)}</p>"]
        for n, (digest, g) in enumerate(items, start=1):
            mime, img = g["mime"], g["bytes"]
            thumb = (
                f"<img src='data:{mime};base64,{base64.b64encode(img).decode()}' alt='image {n}'>"
                if mime in SHOWABLE else "<div class='noprev'>no preview for this format</div>"
            )
            rows = "".join(
                f"<li><b>{html.escape(s)}</b><br><span>{html.escape(loc)}</span></li>"
                for s, loc in g["places"]
            )
            out.append(
                f"<div class='group'><div class='thumb'>{thumb}</div><div><p class='meta'>"
                f"{len(g['students'])} students · {len(img) / 1024:.0f} KB · {mime} · sha256 {digest[:12]}</p>"
                f"<ul>{rows}</ul></div></div>"
            )
        return "".join(out)

    page = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Duplicate Images</title><style>
:root {{ --bg:#fff; --fg:#1d1d1f; --muted:#6e6e73; --line:#d9d9de; --card:#f6f6f8; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#1b1b1d; --fg:#ececf0; --muted:#a1a1a8; --line:#3a3a3f; --card:#242427; }} }}
body {{ background:var(--bg); color:var(--fg); font:15px/1.5 system-ui,sans-serif; margin:0 auto; padding:16px; max-width:1100px; }}
.note, .meta, span {{ color:var(--muted); }}
.group {{ display:flex; gap:16px; padding:12px; margin:12px 0; background:var(--card); border:1px solid var(--line); border-radius:8px; flex-wrap:wrap; }}
.thumb img {{ max-width:320px; max-height:240px; display:block; background:#fff; }}
.noprev {{ width:200px; padding:24px; border:1px dashed var(--line); color:var(--muted); }}
ul {{ margin:0; padding-left:18px; }} li {{ margin-bottom:6px; overflow-wrap:anywhere; }}
</style></head><body>
<h1>Duplicate images</h1>
<p>{total_images} images from {students_with_images} students checked. Only byte-identical images are listed.</p>
{section("Shared by a few students", "Most suspicious: the exact same image file in different submissions.", groups)}
{section("Shared by many students", "Probably course material or a common source; check briefly.", common)}
</body></html>"""
    Path(path).write_text(page, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(
        description="Find byte-identical images (pasted into notebooks or handed in as files) "
                    "in different students' submissions."
    )
    parser.add_argument("--submissions-dir", required=True,
                        help="Folder with one subfolder per student (zips are read directly).")
    parser.add_argument("--boilerplate-dir", default=None,
                        help="Optional: images found here (e.g. in the assignment notebook) are ignored.")
    parser.add_argument("--report-output", default=None,
                        help="Optional: write an HTML report with image previews to this file.")
    parser.add_argument("--include-outputs", action="store_true",
                        help="Also compare images in code cell outputs (plots). Identical code can "
                             "produce identical plots, so treat these matches with care.")
    parser.add_argument("--min-bytes", type=int, default=1024,
                        help="Ignore images smaller than this many bytes (default: 1024).")
    parser.add_argument("--common-threshold", type=int, default=5,
                        help="Images shared by at least this many students are listed separately "
                             "as probably common material (default: 5).")
    args = parser.parse_args()

    if not Path(args.submissions_dir).is_dir():
        print(f"ERROR: {args.submissions_dir} is not a folder.")
        sys.exit(1)

    ignore = boilerplate_hashes(args.boilerplate_dir, args.include_outputs)
    warnings = []
    by_hash = defaultdict(lambda: {"students": set(), "places": [], "mime": None, "bytes": None})
    total = small = from_boilerplate = 0
    students_with_images = set()

    for student, location, mime, img in collect_images(args.submissions_dir, args.include_outputs, warnings):
        total += 1
        students_with_images.add(student)
        if len(img) < args.min_bytes:
            small += 1
            continue
        digest = hashlib.sha256(img).hexdigest()
        if digest in ignore:
            from_boilerplate += 1
            continue
        g = by_hash[digest]
        g["students"].add(student)
        g["places"].append((student, location))
        g["mime"], g["bytes"] = sniff_mime(img, mime), img

    shared = sorted(
        ((d, g) for d, g in by_hash.items() if len(g["students"]) >= 2),
        key=lambda x: (len(x[1]["students"]), -len(x[1]["bytes"])),
    )
    groups = [x for x in shared if len(x[1]["students"]) < args.common_threshold]
    common = [x for x in shared if len(x[1]["students"]) >= args.common_threshold]

    print(f"Images checked: {total} from {len(students_with_images)} students "
          f"(ignored: {small} smaller than {args.min_bytes} bytes, {from_boilerplate} from the boilerplate)")
    print(f"Identical images in 2+ students: {len(groups)} "
          f"(+ {len(common)} shared by {args.common_threshold}+ students, probably common material)")
    for title, items in (("SHARED BY A FEW STUDENTS", groups), ("SHARED BY MANY STUDENTS", common)):
        if not items:
            continue
        print(f"\n=== {title} ===")
        for n, (digest, g) in enumerate(items, start=1):
            print(f"\n[{n}] {len(g['students'])} students, {len(g['bytes']) / 1024:.0f} KB, "
                  f"{g['mime']}, sha256 {digest[:12]}")
            for student, location in g["places"]:
                print(f"     - {student}: {location}")
    for w in warnings:
        print(f"WARNING: {w}")

    if args.report_output:
        write_html_report(args.report_output, groups, common, total, len(students_with_images))
        print(f"\nReport with image previews: {args.report_output}")


if __name__ == "__main__":
    main()
