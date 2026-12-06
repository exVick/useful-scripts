# Plagiarism Check Pipeline

This repo provides a two-stage workflow for notebook-based assignments:
1) Convert notebooks to .py or .md.
2) Optionally filter to specific exercises and/or subtract boilerplate.
3) Run Copydetect to generate an HTML report.

The main entry point is detect_plagiarism.py. A standalone preprocessing script is also available for filtering converted files before you run detection or for one-off cleanup.

## Setup

Requires Python 3.12+. Dependencies: `copydetect`, `nbconvert` (converts the notebooks) and `tqdm`.

### Option A: uv (recommended)

With [uv](https://docs.astral.sh/uv/) installed, run from this folder:

```bash
uv sync
```

This creates a `.venv` with the exact versions pinned in `uv.lock`. Then run the scripts with `uv run`, e.g.
`uv run python detect_plagiarism.py --help`.

### Option B: pip + requirements.txt

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Keep the environment activated when running the scripts.

`requirements.txt` is generated from the uv lockfile. After changing dependencies (`uv add ...`), regenerate it with:
`uv export --no-hashes --no-dev --no-emit-project -o requirements.txt`

## How the pipeline works

**The submissions folder and the boilerplate folder are never changed.** All
generated files go into a work folder (`--work-dir`, default: `plagiarism_work`
next to the submissions folder):

- `unzipped/`: notebooks and .py files extracted from zip submissions (reused on later runs)
- `converted/`: notebooks converted to .py/.md (reused on later runs)
- `prepared/`: fresh copies made on every run. Exercise filtering and
  boilerplate subtraction change these copies, and Copydetect compares them.

Sequence in the main script:
0) Submissions are collected: every .ipynb and .py file in the submissions
   folder, plus the .ipynb and .py files inside zips (always, in every mode).
   A summary shows how many students submitted a zip, how many students have a
   notebook or .py file before and after unzipping, and lists students without any.
1) Notebooks are converted to .py or .md. All images are removed from the
   copies: pasted images (long base64 strings) and image references such as
   `![jpeg](output_3_0.jpg)` (plots in .md output) or `<img ...>`. Copydetect
   would otherwise match their alt texts and file names between students.
   Use find_duplicate_images.py to compare the images themselves. Files that
   cannot be converted (e.g. corrupted notebooks) are listed and skipped.
2) Optional keep-exercises filtering of the prepared copies.
3) Optional subtract-boilerplate on the prepared copies.
4) Near-empty submissions are skipped (see --min-own-tokens), with a short
   summary and a hint to lower the threshold when most submissions are short.
5) Copydetect compares the prepared copies and generates the report.
   Pairs of files from the same student are never listed. Optional filters
   (--min-token-overlap, --min-both-similarity) hide further pairs.

Important details:
- Notebooks are only reconverted when they changed, or with --force-reconvert.
- Submitted .py files are checked just like notebooks. In the report, a
  converted notebook shows as `name.ipynb.py` and a submitted .py file as `name.py`.
  With `--output-format md`, a submitted .py file is wrapped in a python code
  block (`name.py.md`). A submitted .py file that has no exercise headings
  (e.g. a helper script) is compared in full, because --keep-exercises cannot cut it.
- If a .py file has the same name as a notebook next to it, the run prints a
  note. Older versions of this script saved their conversions into the
  submissions folder. Delete those leftovers, otherwise every such
  student is checked twice.

## Reading the report

Copydetect compares code after normalising it: comments and whitespace are
dropped and every variable, function or object name becomes a single
placeholder. A *token* is one character of this normalised code, so
`model.W = np.random.uniform(-0.01, 0.01, (I, D))` is about 30 tokens.
Markdown text and comments are not compared at all, in either output format,
only code.

Every pair has two similarity percentages, one per file: the share of file A's
tokens that also appear in file B, and the share of file B's tokens that appear
in file A. "100% / 30%" means all of A's code is found in B, but that is only
30% of B, because B is longer. This usually happens when A is very short (e.g.
only one small exercise solved) or when A copied only part of B. Copydetect lists
a pair when either percentage is above --display-t. Use --min-both-similarity
to require both.

## CLI arguments (detect_plagiarism.py)

Required:
- --submissions-dir
  Folder containing student submissions (.ipynb). The script searches recursively.
- --boilerplate-dir
  Folder containing the boilerplate notebook and converted boilerplate files.
  The boilerplate directory must contain exactly one .ipynb file.
- --report-output
  Output path for the Copydetect report (HTML is generated at the end).

Optional:
- --output-format {py, md}
  Output file type used for conversion and detection. Default: py.
  If py, notebook cell markers like "# In[1]:" are removed.
- --keep-exercises 1,4
  Comma-separated exercise numbers to keep. Filtering happens after conversion
  and rewrites the prepared copies in the work folder.
  Exercises are detected by their headings in the notebook's markdown cells:
  either markdown headings of level 2-6 (`## Exercise 1: ...`) or HTML headings
  (`<h3>Exercise 1</h3>`, any of h1-h6). A level-1 heading (`# Exercise 1`) is
  not recognised. Each section runs until the next exercise heading.
- --subtract-boilerplate
  Removes boilerplate chunks and boilerplate lines from converted submission
  copies in the work folder. When this is enabled, Copydetect does not load boilerplate
  files (to avoid double subtraction). Usually, this works better than the boilerplate subtraction of Copydetect.
- --guarantee-t 60
  Minimum copied characters to guarantee a match. Default: 60.
- --noise-t 60
  Ignore copied segments below this threshold. Default: 60.
  If guarantee-t < noise-t, guarantee-t is bumped up to noise-t.
- --display-t 0.85
  Similarity threshold shown in the report. Default: 0.85.
  A pair is listed if either file's similarity is above it.
- --min-own-tokens 150
  Skip submissions with fewer tokens of own code than this. Own code is what
  remains after removing the boilerplate (measured in memory in both modes;
  files are not changed). Default: 150. Use 0 to disable. The skipped students
  are printed. Lower it when you keep only one or two short exercises. The
  run prints a suggested value when most submissions are short.
- --min-token-overlap 0
  Only list pairs that share at least this many tokens. Default: 0 (off).
  (--noise-t and --guarantee-t only set the minimum length of a single
  matching segment, not the total shared amount.)
- --min-both-similarity 0
  Only list pairs where both files' similarity is at least this value,
  e.g. 0.5. Default: 0 (off).
- --work-dir /path/to/folder
  Where unzipped, converted and filtered copies are stored. Default:
  `plagiarism_work` next to the submissions folder. It must be outside the
  submissions and boilerplate folders.
- --force-reconvert
  Re-extract all zips and reconvert all notebooks instead of reusing the
  copies in the work folder.

## When to use the standalone preprocessing script

Use preprocess_exercises.py when you want to filter already-converted files
without running the full detection pipeline. Unlike the main script, it
rewrites the files in the folder you give it, so point it at copies (e.g.
`plagiarism_work/converted/`), never at the original submissions.

## Usage examples

Standalone preprocessing script usage:
`python preprocess_exercises.py --target-dir "/path/to/converted/files" --extension py --keep-exercises 1,4`

Main pipeline usage example:
`python detect_plagiarism.py --submissions-dir "/path/submissions" --boilerplate-dir "/path/boilerplate" --report-output "/path/report.html" --output-format md --keep-exercises 1,4`

Recommended setup (own boilerplate subtraction, both files must be similar):
`python detect_plagiarism.py --submissions-dir "/path/submissions" --boilerplate-dir "/path/boilerplate" --report-output "/path/report.html" --keep-exercises 3,4,5 --subtract-boilerplate --min-both-similarity 0.5`

With uv, prefix the commands with `uv run`, e.g.
`uv run python detect_plagiarism.py --submissions-dir ...`

## Finding copied images (find_duplicate_images.py)

Copydetect only compares code. Use this separate script to find images that
are **byte-identical** in two or more students' submissions, such as the same
pasted screenshot or the same photo of a handwritten solution. It checks:
- images pasted into markdown cells (Jupyter cell attachments and embedded
  `data:image/...;base64,...` strings, e.g. from Colab),
- image files handed in next to the notebook or inside a zip (zips are read
  directly, nothing is extracted),
- with `--include-outputs`, also images in code cell outputs (plots). Identical
  code can produce identical plots, so treat these matches with care.

The submissions folder is only read, never changed. Images from the same student
(e.g. a notebook handed in both plainly and inside a zip) are not reported.
Only exact copies are found. A re-saved, cropped or re-compressed image has
different bytes and is not detected.

Arguments:
- --submissions-dir (required): folder with one subfolder per student.
- --boilerplate-dir: images that also appear here (e.g. figures in the
  assignment notebook) are ignored.
- --report-output: write an HTML report with previews of the duplicate images.
- --include-outputs: also compare code cell output images.
- --min-bytes 1024: ignore tiny images (icons etc.).
- --common-threshold 5: images shared by this many students or more are listed
  separately as probably common material (e.g. a lecture slide).

Example:
`uv run python find_duplicate_images.py --submissions-dir "/path/submissions" --boilerplate-dir "/path/boilerplate" --report-output "/path/duplicate_images.html"`
