import os
import sys
import subprocess
import re
import shutil
import statistics
import argparse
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

# Zip archives are extracted into a sibling folder with this suffix, e.g.
# "A1.zip" -> "A1_unzipped/". Reruns reuse the existing folder.
UNZIP_SUFFIX = "_unzipped"


def student_of(path, submissions_dir):
    """Name of the student a file belongs to: its top-level folder inside
    the submissions directory (Moodle creates one folder per student)."""
    return Path(path).relative_to(submissions_dir).parts[0]


def _is_extracted_copy(path):
    return any(part.endswith(UNZIP_SUFFIX) for part in Path(path).parts)


def _wanted_zip_member(name):
    """Only notebooks are extracted; macOS metadata and Jupyter
    checkpoint copies are ignored."""
    parts = Path(name).parts
    return (
        name.lower().endswith(".ipynb")
        and "__MACOSX" not in parts
        and ".ipynb_checkpoints" not in parts
        and not Path(name).name.startswith("._")
    )


def extract_zip_submissions(submissions_dir):
    """Extracts the notebooks from every .zip in the submissions directory
    and prints a short summary. Runs in every mode."""
    print("Step 0: Extracting zipped submissions...")
    submissions_dir = Path(submissions_dir)
    students = sorted(p.name for p in submissions_dir.iterdir() if p.is_dir())

    def students_with_notebooks(include_extracted):
        found = set()
        for nb in submissions_dir.rglob("*.ipynb"):
            if include_extracted or not _is_extracted_copy(nb.relative_to(submissions_dir)):
                found.add(student_of(nb, submissions_dir))
        return found

    before = students_with_notebooks(include_extracted=False)

    zips = sorted(
        p for p in submissions_dir.rglob("*")
        if p.is_file() and p.suffix.lower() == ".zip"
        and not _is_extracted_copy(p.relative_to(submissions_dir))
    )
    zip_students = {student_of(z, submissions_dir) for z in zips}
    extracted = 0
    zips_without_notebook = []
    broken_zips = []

    for z in zips:
        dest = z.parent / f"{z.stem}{UNZIP_SUFFIX}"
        dest_resolved = dest.resolve()
        try:
            with zipfile.ZipFile(z) as zf:
                members = [m for m in zf.infolist()
                           if not m.is_dir() and _wanted_zip_member(m.filename)]
                if not members:
                    zips_without_notebook.append(z)
                    continue
                for m in members:
                    target = (dest / m.filename).resolve()
                    # Refuse paths that would escape the destination folder.
                    if not target.is_relative_to(dest_resolved):
                        print(f"    WARNING: skipped unsafe path {m.filename!r} in {z.name}")
                        continue
                    if target.exists():
                        continue  # already extracted in an earlier run
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(m) as src, open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
                    extracted += 1
        except zipfile.BadZipFile:
            broken_zips.append(z)

    after = students_with_notebooks(include_extracted=True)
    gained = after - before

    print(f"--> Student folders: {len(students)}")
    print(f"--> Students who submitted a zip: {len(zip_students)} ({len(zips)} zip file(s))")
    print(
        f"--> Notebooks newly extracted: {extracted} "
        f"(students who only had their notebook inside a zip: {len(gained)})"
    )
    if zips_without_notebook:
        print(f"--> Zips without any notebook: {len(zips_without_notebook)}")
        for z in zips_without_notebook:
            print(f"      - {student_of(z, submissions_dir)}: {z.name}")
    if broken_zips:
        print(f"--> Unreadable zips: {len(broken_zips)}")
        for z in broken_zips:
            print(f"      - {student_of(z, submissions_dir)}: {z.name}")
    print(f"--> Students with a notebook: {len(before)} before unzipping, {len(after)} after")
    missing = [s for s in students if s not in after]
    if missing:
        print(f"--> Students without any notebook (not checked): {len(missing)}")
        for s in missing:
            files = ", ".join(sorted(p.name for p in (submissions_dir / s).iterdir())) or "empty folder"
            print(f"      - {s}: {files}")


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
    for f in skipped:
        print(f"      - skipped {student_of(f, submissions_dir)} ({sizes[f]} tokens)")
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


def clean_jupyter_noise(filepath):
    """Removes the '# In[...]:' lines that break boilerplate matching."""
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            content = f.read()
        
        # Regex to strip "# In[9]:", "# In[ ]:", etc.
        cleaned_content = re.sub(r'# In\[.*?\]:\n', '', content)
        
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(cleaned_content)
    except Exception as e:
        pass # Skip if file can't be read

def prepare_files(submissions_dir, boilerplate_dir, output_format="py", force_reconvert=False):
    if output_format == "md":
        print(f"Step 1: Converting Notebooks to Markdown{' (FORCE MODE)' if force_reconvert else ''}...")
    else:
        print(f"Step 1: Converting Notebooks to Scripts{' (FORCE MODE)' if force_reconvert else ''}...")
    
    # 1. Convert and clean the skeleton file
    skeleton_notebooks = list(Path(boilerplate_dir).glob("*.ipynb"))
    if not skeleton_notebooks:
        print(f"ERROR: No .ipynb file found in {boilerplate_dir}.")
        sys.exit(1)
    if len(skeleton_notebooks) > 1:
        print(
            f"ERROR: Expected exactly 1 .ipynb in {boilerplate_dir}, "
            f"but found {len(skeleton_notebooks)}."
        )
        sys.exit(1)

    skeleton_path = skeleton_notebooks[0]

    if output_format == "md":
        target_suffix = ".md"
        convert_to = "markdown"
    else:
        target_suffix = ".py"
        convert_to = "script"

    skeleton_target = skeleton_path.with_suffix(target_suffix)
    if force_reconvert or not skeleton_target.exists():
        subprocess.run(
            ["jupyter", "nbconvert", "--to", convert_to, str(skeleton_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True
        )

    if output_format == "py":
        clean_jupyter_noise(skeleton_target) # Only needed for python conversion

    # 2. Find and convert student files
    notebooks = list(Path(submissions_dir).rglob("*.ipynb"))
    if not notebooks:
        print(f"No .ipynb files found in {submissions_dir}")
        return False

    failed = []
    for nb in tqdm(notebooks, desc="Converting & Cleaning", unit="file", leave=True):
        target_file = nb.with_suffix(target_suffix)
        if force_reconvert or not target_file.exists():
            try:
                subprocess.run(
                    ["jupyter", "nbconvert", "--to", convert_to, str(nb)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True
                )
            except subprocess.CalledProcessError:
                failed.append(nb)  # e.g. corrupted or empty notebook file
                continue
        if output_format == "py":
            clean_jupyter_noise(target_file) # Only needed for python conversion

    if failed:
        print(f"--> Could not convert {len(failed)} notebook(s) (not checked):")
        for nb in failed:
            print(f"      - {student_of(nb, submissions_dir)}: {nb.relative_to(submissions_dir)}")

    return True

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
        "--force-reconvert",
        action="store_true",
        help="Reconvert all notebooks even if .py files already exist."
    )
    return parser.parse_args()

if __name__ == "__main__":
    args = parse_args()
    extract_zip_submissions(args.submissions_dir)
    prepare_files(
        submissions_dir=args.submissions_dir,
        boilerplate_dir=args.boilerplate_dir,
        output_format=args.output_format,
        force_reconvert=args.force_reconvert,
    )
    preprocess_before_detection(
        submissions_dir=args.submissions_dir,
        boilerplate_dir=args.boilerplate_dir,
        output_format=args.output_format,
        keep_exercises_arg=args.keep_exercises,
    )
    subtract_boilerplate_before_detection(
        submissions_dir=args.submissions_dir,
        boilerplate_dir=args.boilerplate_dir,
        output_format=args.output_format,
        subtract_boilerplate=args.subtract_boilerplate,
    )
    files_to_compare = select_files_for_detection(
        submissions_dir=args.submissions_dir,
        boilerplate_dir=args.boilerplate_dir,
        output_format=args.output_format,
        min_own_tokens=args.min_own_tokens,
    )
    run_detection(
        submissions_dir=args.submissions_dir,
        boilerplate_dir=args.boilerplate_dir,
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