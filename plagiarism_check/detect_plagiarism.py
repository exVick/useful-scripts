import sys
import re
import shutil
import statistics
import argparse
import warnings
import zipfile
from pathlib import Path
from tqdm import tqdm
from copydetect import CopyDetector
from copydetect.utils import filter_code
from preprocess_exercises import (
    parse_exercise_list,
    preprocess_directory,
    subtract_boilerplate_from_submissions,
    load_boilerplate,
    remove_boilerplate,
)

# The original submissions and boilerplate folders are never modified.
# Everything the pipeline produces lives in the work folder:
#   unzipped/   files extracted from zip submissions      (cache)
#   converted/  notebooks converted to .py/.md            (cache)
#   prepared/   fresh copies for this run; exercise filtering and
#               boilerplate subtraction rewrite these, and Copydetect
#               compares them. Rebuilt on every run.
WORK_MARKER = ".plagiarism_check_work"
UNZIP_SUFFIX = "_unzipped"  # "A1.zip" is extracted to "A1_unzipped/"
SUBMISSION_SUFFIXES = (".ipynb", ".py")


def student_of(path, base_dir):
    """Name of the student a file belongs to: its top-level folder inside
    the submissions folder (Moodle creates one folder per student)."""
    return Path(path).relative_to(base_dir).parts[0]


def setup_work_dir(work_dir, submissions_dir, boilerplate_dir):
    work_dir = Path(work_dir).resolve()
    for protected in (Path(submissions_dir).resolve(), Path(boilerplate_dir).resolve()):
        if work_dir == protected or work_dir.is_relative_to(protected) or protected.is_relative_to(work_dir):
            print(f"ERROR: --work-dir must be outside {protected} (and must not contain it).")
            sys.exit(1)
    if work_dir.exists() and any(work_dir.iterdir()) and not (work_dir / WORK_MARKER).exists():
        print(f"ERROR: {work_dir} exists and was not created by this script. Choose another --work-dir.")
        sys.exit(1)
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / WORK_MARKER).touch()
    return work_dir


def _wanted_zip_member(name):
    """Only notebooks and .py files are extracted; macOS metadata and
    Jupyter checkpoint copies are ignored."""
    parts = Path(name).parts
    return (
        name.lower().endswith(SUBMISSION_SUFFIXES)
        and "__MACOSX" not in parts
        and ".ipynb_checkpoints" not in parts
        and not Path(name).name.startswith("._")
    )


def _submission_files(base_dir):
    return sorted(
        p for p in Path(base_dir).rglob("*")
        if p.is_file() and p.suffix.lower() in SUBMISSION_SUFFIXES
        and ".ipynb_checkpoints" not in p.parts
    )


def collect_submissions(submissions_dir, unzip_dir, force=False):
    """Extracts notebooks and .py files from every zip into the work
    folder, prints a short summary and returns the source files as a list
    of (source_path, relative_path). relative_path is where the file
    lives in the student's folder; files from a zip get
    "<zip name>_unzipped/" in their path."""
    print("Step 0: Collecting submissions and extracting zips...")
    submissions_dir = Path(submissions_dir)
    students = sorted(p.name for p in submissions_dir.iterdir() if p.is_dir())

    sources = [(p, p.relative_to(submissions_dir)) for p in _submission_files(submissions_dir)]
    before = {rel.parts[0] for _, rel in sources}

    # Same-named .py next to a notebook: older versions of this script
    # wrote converted files into the submissions folder.
    twins = [p for p, _ in sources if p.suffix.lower() == ".py" and p.with_suffix(".ipynb").exists()]

    zips = sorted(p for p in submissions_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".zip")
    zip_students = {student_of(z, submissions_dir) for z in zips}
    zips_without_submission = []
    broken_zips = []
    from_zips = 0

    for z in zips:
        rel_dest = z.parent.relative_to(submissions_dir) / f"{z.stem}{UNZIP_SUFFIX}"
        dest = (Path(unzip_dir) / rel_dest).resolve()
        try:
            with zipfile.ZipFile(z) as zf:
                members = [m for m in zf.infolist()
                           if not m.is_dir() and _wanted_zip_member(m.filename)]
                if not members:
                    zips_without_submission.append(z)
                    continue
                for m in members:
                    target = (dest / m.filename).resolve()
                    # Refuse paths that would escape the destination folder.
                    if not target.is_relative_to(dest):
                        print(f"    WARNING: skipped unsafe path {m.filename!r} in {z.name}")
                        continue
                    if force or not target.exists() or target.stat().st_mtime < z.stat().st_mtime:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(m) as src, open(target, "wb") as out:
                            shutil.copyfileobj(src, out)
                    sources.append((target, rel_dest / target.relative_to(dest)))
                    from_zips += 1
        except zipfile.BadZipFile:
            broken_zips.append(z)

    after = {rel.parts[0] for _, rel in sources}

    print(f"--> Student folders: {len(students)}")
    print(f"--> Students who submitted a zip: {len(zip_students)} ({len(zips)} zip file(s), "
          f"{from_zips} notebook/.py file(s) inside)")
    if zips_without_submission:
        print(f"--> Zips without any notebook or .py file: {len(zips_without_submission)}")
        for z in zips_without_submission:
            print(f"      - {student_of(z, submissions_dir)}: {z.name}")
    if broken_zips:
        print(f"--> Unreadable zips: {len(broken_zips)}")
        for z in broken_zips:
            print(f"      - {student_of(z, submissions_dir)}: {z.name}")
    print(f"--> Students with a notebook or .py file: {len(before)} before unzipping, {len(after)} after")
    missing = [s for s in students if s not in after]
    if missing:
        print(f"--> Students without any notebook or .py file (not checked): {len(missing)}")
        for s in missing:
            files = ", ".join(sorted(p.name for p in (submissions_dir / s).iterdir())) or "empty folder"
            print(f"      - {s}: {files}")
    if twins:
        print(
            f"--> NOTE: {len(twins)} .py file(s) have the same name as a notebook next to them. "
            "Both are checked. If these .py files were written by an older version of this "
            "script (it used to save conversions into the submissions folder), delete them."
        )
    return sources


EMBEDDED_IMAGE_PATTERNS = [
    re.compile(r"!\[[^\]\n]*\]\(\s*data:[^)\s]*\)"),                 # ![x](data:...)
    re.compile(r"<img\b[^>]*?src\s*=\s*[\"']data:[^\"']*[\"'][^>]*>", re.I),  # <img src="data:...">
    re.compile(r"data:image/[\w.+-]+;base64,[A-Za-z0-9+/=]{100,}"),     # anything left over
]


# Any other image reference: ![alt](file.png) or <img src="...">. In .md
# files Copydetect turns these into tokens (alt text, file name), so e.g.
# nbconvert's plot references "![jpeg](output_3_0.jpg)" would match between
# all students with plots. Images are compared by find_duplicate_images.py.
IMAGE_LINK_PATTERNS = [
    re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)"),
    re.compile(r"<img\b[^>]*>", re.I),
]


def strip_images(text):
    """Removes images and image references from a converted file.
    Returns (text, embedded_images_removed, image_links_removed)."""
    embedded = links = 0
    for pattern in EMBEDDED_IMAGE_PATTERNS:
        text, n = pattern.subn("", text)
        embedded += n
    for pattern in IMAGE_LINK_PATTERNS:
        text, n = pattern.subn("", text)
        links += n
    return text, embedded, links


def clean_jupyter_noise(text):
    """Removes the '# In[...]:' lines that break boilerplate matching."""
    return re.sub(r"# In\[.*?\]:\n", "", text)


def convert_notebook(nb_path, output_format):
    from nbconvert import MarkdownExporter, ScriptExporter
    exporter = MarkdownExporter() if output_format == "md" else ScriptExporter()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # e.g. "IPython is needed to transform IPython syntax"
        body, _ = exporter.from_filename(str(nb_path))
    if output_format == "py":
        body = clean_jupyter_noise(body)
    return body


def to_detection_text(src, output_format, converted_dir, rel, force):
    """Returns (text, prepared_relative_path) for one source file.
    Notebooks are converted (cached in converted_dir) and named
    "<name>.ipynb.<format>"; a submitted .py is used as is in py mode and
    wrapped in a python code block ("<name>.py.md") in md mode."""
    if src.suffix.lower() == ".ipynb":
        out_rel = rel.with_name(rel.name + f".{output_format}")
        cache = Path(converted_dir) / out_rel
        if force or not cache.exists() or cache.stat().st_mtime < src.stat().st_mtime:
            text = convert_notebook(src, output_format)
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(text, encoding="utf-8")
        return cache.read_text(encoding="utf-8"), out_rel

    text = src.read_text(encoding="utf-8", errors="replace")
    if output_format == "md":
        return f"```python\n{text}\n```\n", rel.with_name(rel.name + ".md")
    return text, rel


def prepare_files(sources, boilerplate_dir, work_dir, output_format="py", force_reconvert=False):
    """Converts everything into work_dir/prepared/{submissions,boilerplate}
    and returns those two folders."""
    kind = "Markdown" if output_format == "md" else "Scripts"
    print(f"Step 1: Converting to {kind}{' (FORCE MODE)' if force_reconvert else ''}...")

    skeleton_notebooks = list(Path(boilerplate_dir).glob("*.ipynb"))
    if len(skeleton_notebooks) != 1:
        print(f"ERROR: Expected exactly 1 .ipynb in {boilerplate_dir}, but found {len(skeleton_notebooks)}.")
        sys.exit(1)

    converted_dir = work_dir / "converted"
    prepared = work_dir / "prepared"
    if prepared.exists():
        shutil.rmtree(prepared)  # only ever inside the marked work folder
    prepared_subs = prepared / "submissions"
    prepared_bp = prepared / "boilerplate"
    prepared_bp.mkdir(parents=True)

    skeleton = skeleton_notebooks[0]
    bp_text = strip_images(convert_notebook(skeleton, output_format))[0]
    (prepared_bp / f"{skeleton.name}.{output_format}").write_text(bp_text, encoding="utf-8")

    failed = []
    embedded_removed = links_removed = files_with_images = 0
    for src, rel in tqdm(sources, desc="Converting & Cleaning", unit="file", leave=True):
        try:
            text, out_rel = to_detection_text(src, output_format, converted_dir, rel, force_reconvert)
        except Exception:
            failed.append(rel)  # e.g. corrupted or empty notebook file
            continue
        text, n_embedded, n_links = strip_images(text)
        if n_embedded or n_links:
            embedded_removed += n_embedded
            links_removed += n_links
            files_with_images += 1
        target = prepared_subs / out_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    print(f"--> Prepared {len(sources) - len(failed)} file(s) in {prepared_subs}")
    if files_with_images:
        print(
            f"--> Removed {embedded_removed} pasted image(s) and {links_removed} image reference(s) "
            f"(e.g. plots) from {files_with_images} file(s). Images are not compared here; "
            f"use find_duplicate_images.py to find copied images."
        )
    if failed:
        print(f"--> Could not convert {len(failed)} file(s) (not checked):")
        for rel in failed:
            print(f"      - {rel.parts[0]}: {Path(*rel.parts[1:])}")

    return prepared_subs, prepared_bp


def select_files_for_detection(submissions_dir, boilerplate_dir, output_format, min_own_tokens):
    """Measures how much of each submission is the student's own code and
    drops files below min_own_tokens. Own code = what is left after removing
    the boilerplate (in memory; files are not changed), counted in
    Copydetect tokens: comments are ignored and each name counts as one
    token, the same units as --min-token-overlap and the report.
    Returns the list of files to compare."""
    files = sorted(Path(submissions_dir).rglob(f"*.{output_format}"))
    _, chunks, line_set = load_boilerplate(boilerplate_dir, output_format)

    sizes = {}
    for f in files:
        text = f.read_text(encoding="utf-8", errors="replace")
        own, _, _ = remove_boilerplate(text, chunks, line_set)
        sizes[f] = len(filter_code(own, str(f))[0])

    if min_own_tokens <= 0:
        print("Step 1.7: Near-empty filter disabled (--min-own-tokens 0).")
        return files
    if not files:
        return files

    kept = [f for f in files if sizes[f] >= min_own_tokens]
    skipped = sorted((f for f in files if sizes[f] < min_own_tokens), key=lambda f: sizes[f])

    print(
        f"Step 1.7: Skipping near-empty submissions "
        f"(< {min_own_tokens} tokens of own code)..."
    )
    print(f"--> Files: {len(files)} | compared: {len(kept)} | skipped: {len(skipped)}")
    if kept:
        kept_sizes = [sizes[f] for f in kept]
        print(
            f"--> Own code in compared files: min {min(kept_sizes)}, "
            f"median {int(statistics.median(kept_sizes))}, max {max(kept_sizes)} tokens"
        )
    # for f in skipped:
        # print(f"      - skipped {student_of(f, submissions_dir)} ({sizes[f]} tokens)")

    # Suggest a lower threshold when the submissions are generally short
    # (e.g. only one small exercise kept) or many of them were skipped.
    median_all = statistics.median(sizes.values())
    if len(skipped) > 0.1 * len(files) or median_all < 3 * min_own_tokens:
        suggestion = max(10, int(round(median_all / 5, -1)))
        if suggestion < min_own_tokens:
            print(
                f"--> HINT: the submissions are short (median {int(median_all)} tokens of own code) "
                f"and {len(skipped)} of {len(files)} were skipped. If you kept only short exercises, "
                f"try a lower threshold, e.g. --min-own-tokens {suggestion}."
            )
    return kept


def apply_report_filters(detector, submissions_dir, min_token_overlap, min_both_similarity):
    """Hides pairs from the report that should not be listed:
    - two files from the same student (e.g. a notebook submitted both
      plainly and inside a zip),
    - pairs sharing fewer than min_token_overlap tokens,
    - pairs where either file's similarity is below min_both_similarity.
    Copydetect lists a pair when a similarity is above display_t, so a
    hidden pair's similarities are capped at display_t. That only changes
    those pairs' values in the report's matrix plot and histogram."""
    files = detector.test_files
    if detector.ref_files != files or len(detector.similarity_matrix) == 0:
        return
    S = detector.similarity_matrix
    overlap = detector.token_overlap_matrix
    display_t = detector.conf.display_t

    shown = removed_same = removed_overlap = removed_both = 0
    total = 0
    for i in range(len(files)):
        for j in range(i + 1, len(files)):
            sim_i, sim_j = S[i, j, 0], S[j, i, 0]
            if max(sim_i, sim_j) <= display_t:
                continue
            total += 1
            if student_of(files[i], submissions_dir) == student_of(files[j], submissions_dir):
                removed_same += 1
            elif overlap[i, j] < min_token_overlap:
                removed_overlap += 1
            elif min(sim_i, sim_j) < min_both_similarity:
                removed_both += 1
            else:
                shown += 1
                continue
            S[i, j, 0] = min(sim_i, display_t)
            S[j, i, 0] = min(sim_j, display_t)

    print(f"--> Pairs above display threshold ({display_t}): {total}")
    print(
        f"--> Hidden: same student {removed_same}, "
        f"fewer than {min_token_overlap} shared tokens {removed_overlap}, "
        f"a similarity below {min_both_similarity} {removed_both}"
    )
    print(f"--> Pairs in report: {shown}")


def run_detection(
    submissions_dir,
    boilerplate_dir,
    report_output,
    output_format="py",
    guarantee_t=60,
    noise_t=60,
    display_t=0.85,
    include_boilerplate=True,
    files=None,
    min_token_overlap=0,
    min_both_similarity=0.0,
):
    print("\nStep 2: Running Copydetect...")

    if guarantee_t < noise_t:
        print(
            f"Warning: guarantee_t ({guarantee_t}) was less than noise_t ({noise_t}). "
            f"Setting guarantee_t = noise_t ({noise_t})."
        )
        guarantee_t = noise_t
    
    detector = CopyDetector(
        test_dirs=[],
        extensions=[output_format],
        guarantee_t=guarantee_t,
        noise_t=noise_t,
        display_t=display_t,
        out_file=report_output
    )
    if files is None:
        files = sorted(Path(submissions_dir).rglob(f"*.{output_format}"))
    for f in files:
        detector.add_file(str(f), "testref")
    print(f"--> Comparing {len(files)} file(s).")

    if include_boilerplate:
        # EXPLICITLY LOAD BOILERPLATE (Bulletproof method)
        added_boilerplates = 0
        for b_file in Path(boilerplate_dir).rglob(f"*.{output_format}"):
            detector.add_file(str(b_file), "boilerplate")
            added_boilerplates += 1

        print(f"--> Loaded {added_boilerplates} boilerplate file(s).")
        if added_boilerplates == 0:
            print("CRITICAL WARNING: No boilerplate loaded! Check your folder paths.")
            sys.exit(1)
    else:
        print("--> Boilerplate loading disabled because subtraction mode is enabled.")
        
    detector.run()
    apply_report_filters(detector, submissions_dir, min_token_overlap, min_both_similarity)
    detector.generate_html_report()
    print(f"\nFinished! Open {report_output} to see results.")


def preprocess_before_detection(submissions_dir, boilerplate_dir, output_format, keep_exercises_arg):
    if not keep_exercises_arg:
        print("Step 1.5: Preprocessing skipped (no --keep-exercises provided).")
        return

    keep_exercises = parse_exercise_list(keep_exercises_arg)
    selected = ", ".join(str(x) for x in sorted(keep_exercises))
    print(f"Step 1.5: Keeping exercises [{selected}] in .{output_format} files...")

    submissions_result = preprocess_directory(submissions_dir, output_format, keep_exercises)
    boilerplate_result = preprocess_directory(boilerplate_dir, output_format, keep_exercises)

    print(
        "--> Submissions preprocessing: "
        f"processed={submissions_result['processed']}, "
        f"changed={submissions_result['changed']}, "
        f"without_headers={submissions_result['without_headers']}"
    )
    print(
        "--> Boilerplate preprocessing: "
        f"processed={boilerplate_result['processed']}, "
        f"changed={boilerplate_result['changed']}, "
        f"without_headers={boilerplate_result['without_headers']}"
    )


def subtract_boilerplate_before_detection(submissions_dir, boilerplate_dir, output_format, subtract_boilerplate):
    if not subtract_boilerplate:
        print("Step 1.6: Boilerplate subtraction skipped.")
        return

    print(f"Step 1.6: Subtracting boilerplate content from .{output_format} submission files...")
    result = subtract_boilerplate_from_submissions(
        submissions_dir=submissions_dir,
        boilerplate_dir=boilerplate_dir,
        extension=output_format,
    )

    if result["boilerplate_files"] == 0:
        print("ERROR: No converted boilerplate files found for subtraction.")
        sys.exit(1)

    print(
        "--> Subtraction result: "
        f"processed={result['processed']}, "
        f"changed={result['changed']}, "
        f"chunk_replacements={result['chunk_replacements']}, "
        f"line_replacements={result['line_replacements']}"
    )


def parse_args():
    parser = argparse.ArgumentParser(
        description="Convert notebooks to Python and run plagiarism detection with Copydetect."
    )
    parser.add_argument("--submissions-dir", required=True, help="Path to the folder containing student submissions.")
    parser.add_argument("--boilerplate-dir", required=True, help="Path to the folder containing boilerplate files.")
    parser.add_argument("--report-output", required=True, help="Output report path prefix for Copydetect.")
    parser.add_argument(
        "--output-format",
        choices=["py", "md"],
        default="py",
        help="File format used for conversion and detection (default: py)."
    )
    parser.add_argument(
        "--keep-exercises",
        default="",
        help="Comma-separated exercise numbers to keep before detection (example: 1,4)."
    )
    parser.add_argument(
        "--subtract-boilerplate",
        action="store_true",
        help="Subtract boilerplate content from submissions before detection. Disabled by default."
    )
    parser.add_argument(
        "--guarantee-t",
        type=int,
        default=60,
        help="Minimum copied characters to guarantee a match (default: 60)."
    )
    parser.add_argument(
        "--noise-t",
        type=int,
        default=60,
        help="Ignore copied segments below this threshold (default: 60)."
    )
    parser.add_argument(
        "--display-t",
        type=float,
        default=0.85,
        help="Similarity threshold shown in the report (default: 0.85)."
    )
    parser.add_argument(
        "--min-own-tokens",
        type=int,
        default=150,
        help="Skip submissions with fewer tokens of own code (after removing "
             "boilerplate) than this. 0 disables (default: 150)."
    )
    parser.add_argument(
        "--min-token-overlap",
        type=int,
        default=0,
        help="Only list pairs in the report that share at least this many "
             "tokens (default: 0 = no limit)."
    )
    parser.add_argument(
        "--min-both-similarity",
        type=float,
        default=0.0,
        help="Only list pairs in the report where BOTH files' similarity is at "
             "least this value, e.g. 0.5 (default: 0 = no limit)."
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        help="Folder for unzipped, converted and filtered copies. The original "
             "submissions are never changed (default: 'plagiarism_work' next to "
             "the submissions folder)."
    )
    parser.add_argument(
        "--force-reconvert",
        action="store_true",
        help="Re-extract zips and reconvert all notebooks instead of reusing the "
             "copies cached in the work folder."
    )
    return parser.parse_args()

if __name__ == "__main__":
    args = parse_args()
    work_dir = setup_work_dir(
        args.work_dir or Path(args.submissions_dir).resolve().parent / "plagiarism_work",
        args.submissions_dir,
        args.boilerplate_dir,
    )
    print(f"Work folder: {work_dir} (original submissions are not changed)\n")
    sources = collect_submissions(
        args.submissions_dir, work_dir / "unzipped", force=args.force_reconvert
    )
    subs_dir, bp_dir = prepare_files(
        sources,
        boilerplate_dir=args.boilerplate_dir,
        work_dir=work_dir,
        output_format=args.output_format,
        force_reconvert=args.force_reconvert,
    )
    preprocess_before_detection(
        submissions_dir=subs_dir,
        boilerplate_dir=bp_dir,
        output_format=args.output_format,
        keep_exercises_arg=args.keep_exercises,
    )
    subtract_boilerplate_before_detection(
        submissions_dir=subs_dir,
        boilerplate_dir=bp_dir,
        output_format=args.output_format,
        subtract_boilerplate=args.subtract_boilerplate,
    )
    files_to_compare = select_files_for_detection(
        submissions_dir=subs_dir,
        boilerplate_dir=bp_dir,
        output_format=args.output_format,
        min_own_tokens=args.min_own_tokens,
    )
    run_detection(
        submissions_dir=subs_dir,
        boilerplate_dir=bp_dir,
        report_output=args.report_output,
        output_format=args.output_format,
        guarantee_t=args.guarantee_t,
        noise_t=args.noise_t,
        display_t=args.display_t,
        include_boilerplate=not args.subtract_boilerplate,
        files=files_to_compare,
        min_token_overlap=args.min_token_overlap,
        min_both_similarity=args.min_both_similarity,
    )
