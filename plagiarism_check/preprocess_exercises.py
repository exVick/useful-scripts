import argparse
import re
from pathlib import Path

# Matches exercise headings in converted notebooks, in two styles:
#   HTML:     <h3>Exercise 1</h3>          (any level h1-h6)
#   Markdown: ## Exercise 1: Title         (level 2-6; in .py files the
#             markdown line is prefixed with "# ", i.e. "# ## Exercise 1")
# Level-1 markdown ("# Exercise 1") is deliberately not matched, because in
# .py files it is indistinguishable from an ordinary code comment.
EXERCISE_HEADER_RE = re.compile(
    r'^[ \t#>*-]*<h([1-6])[^>]*>\s*Exercise\s+(?P<num>\d+)\b.*?</h\1>\s*$'
    r'|^[ \t>]*(?:#[ \t]+)?#{2,6}[ \t]+Exercise\s+(?P<num_md>\d+)\b.*$',
    re.IGNORECASE | re.MULTILINE,
)


def parse_exercise_list(raw):
    exercises = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if not token.isdigit():
            raise ValueError(f"Invalid exercise value: {token}")
        number = int(token)
        if number <= 0:
            raise ValueError(f"Exercise number must be > 0: {number}")
        exercises.add(number)

    if not exercises:
        raise ValueError("At least one exercise must be provided.")

    return exercises


def filter_exercises_from_text(content, keep_exercises):
    matches = list(EXERCISE_HEADER_RE.finditer(content))
    if not matches:
        return content, []

    kept_sections = []
    found = []

    for idx, match in enumerate(matches):
        exercise_number = int(match.group("num") or match.group("num_md"))
        found.append(exercise_number)

        start = match.start()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(content)

        if exercise_number in keep_exercises:
            kept_sections.append(content[start:end].strip("\n"))

    filtered = "\n\n".join(section for section in kept_sections if section)
    if filtered:
        filtered += "\n"

    return filtered, found


def preprocess_directory(target_dir, extension, keep_exercises):
    ext = extension.lstrip(".").lower()
    files = list(Path(target_dir).rglob(f"*.{ext}"))

    processed = 0
    changed = 0
    without_headers = 0

    for path in files:
        original = path.read_text(encoding="utf-8")
        filtered, found = filter_exercises_from_text(original, keep_exercises)

        processed += 1
        if not found:
            without_headers += 1
            continue

        if filtered != original:
            path.write_text(filtered, encoding="utf-8")
            changed += 1

    return {
        "processed": processed,
        "changed": changed,
        "without_headers": without_headers,
        "extension": ext,
    }


def load_boilerplate(boilerplate_dir, extension):
    """Reads the converted boilerplate files.

    Returns (files, chunks, line_set): the boilerplate files, their full
    texts (used for whole-chunk removal) and the set of their non-empty
    stripped lines (used for line-by-line removal).
    """
    ext = extension.lstrip(".").lower()
    boilerplate_files = list(Path(boilerplate_dir).rglob(f"*.{ext}"))

    chunks = []
    line_set = set()
    for b_path in boilerplate_files:
        text = b_path.read_text(encoding="utf-8")
        if text.strip():
            chunks.append(text)
            for line in text.splitlines():
                stripped = line.strip()
                if stripped:
                    line_set.add(stripped)

    return boilerplate_files, chunks, line_set


def remove_boilerplate(text, chunks, line_set):
    """Removes boilerplate from one text.

    First removes whole boilerplate files that appear verbatim, then every
    line that is identical (ignoring indentation) to a boilerplate line.
    Returns (updated_text, chunk_replacements, line_replacements).
    """
    updated = text
    chunk_replacements = 0
    for chunk in chunks:
        if chunk in updated:
            updated = updated.replace(chunk, "\n")
            chunk_replacements += 1

    kept_lines = []
    line_replacements = 0
    for line in updated.splitlines(keepends=True):
        # Keep markdown code fences (```python / ```): Copydetect only
        # compares code that is inside a fence in .md files.
        if line.strip().startswith("```"):
            kept_lines.append(line)
            continue
        if line.strip() in line_set:
            line_replacements += 1
            continue
        kept_lines.append(line)

    return "".join(kept_lines), chunk_replacements, line_replacements


def subtract_boilerplate_from_submissions(submissions_dir, boilerplate_dir, extension):
    ext = extension.lstrip(".").lower()
    boilerplate_files, boilerplate_chunks, boilerplate_line_set = load_boilerplate(
        boilerplate_dir, ext
    )
    submission_files = list(Path(submissions_dir).rglob(f"*.{ext}"))

    if not boilerplate_chunks:
        return {
            "processed": 0,
            "changed": 0,
            "chunk_replacements": 0,
            "line_replacements": 0,
            "boilerplate_files": len(boilerplate_files),
            "submission_files": len(submission_files),
            "extension": ext,
        }

    processed = 0
    changed = 0
    total_chunk_replacements = 0
    total_line_replacements = 0

    for s_path in submission_files:
        original = s_path.read_text(encoding="utf-8")
        updated, chunk_replacements, line_replacements = remove_boilerplate(
            original, boilerplate_chunks, boilerplate_line_set
        )

        processed += 1
        total_chunk_replacements += chunk_replacements
        total_line_replacements += line_replacements

        if updated != original:
            s_path.write_text(updated, encoding="utf-8")
            changed += 1

    return {
        "processed": processed,
        "changed": changed,
        "chunk_replacements": total_chunk_replacements,
        "line_replacements": total_line_replacements,
        "boilerplate_files": len(boilerplate_files),
        "submission_files": len(submission_files),
        "extension": ext,
    }


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="Keep only selected exercise blocks in converted files."
    )
    parser.add_argument(
        "--target-dir",
        required=True,
        help="Directory containing converted files to preprocess.",
    )
    parser.add_argument(
        "--extension",
        choices=["py", "md"],
        required=True,
        help="File extension to preprocess.",
    )
    parser.add_argument(
        "--keep-exercises",
        required=True,
        help="Comma-separated exercise numbers to keep (example: 1,4).",
    )
    return parser


def main():
    parser = build_arg_parser()
    args = parser.parse_args()

    keep_exercises = parse_exercise_list(args.keep_exercises)
    result = preprocess_directory(args.target_dir, args.extension, keep_exercises)

    print(
        f"Preprocessing complete for .{result['extension']} files in {args.target_dir}: "
        f"processed={result['processed']}, changed={result['changed']}, "
        f"without_headers={result['without_headers']}"
    )


if __name__ == "__main__":
    main()
