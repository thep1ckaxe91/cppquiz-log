#!/usr/bin/env python3
"""Git-backed CLI tool to log, track, and review failed C++23 questions from cppquiz.org."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
from datetime import date, timedelta
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from typing import Literal, Sequence
import urllib.error
import urllib.request

Status = Literal["open", "pass_1", "cleared"]
VALID_STATUSES: frozenset[str] = frozenset({"open", "pass_1", "cleared"})
VALID_DIFFICULTIES: frozenset[int] = frozenset({1, 2, 3})

CPPQUIZ_URL_TEMPLATE = "https://cppquiz.org/quiz/question/{question_id}"
QUESTION_ID_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?cppquiz\.org/quiz/question/(\d+)/?(?:\?.*)?(?:#.*)?$"
)
LEVEL_IMG_RE = re.compile(r"level-([123])\.png")
YAML_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n?(.*)\Z", re.DOTALL)
SECTION_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class ScrapedQuestion:
    question_id: int
    code: str
    difficulty: int | None


@dataclass(frozen=True)
class QuestionMeta:
    id: int
    url: str
    difficulty: int | None
    category: str
    std_ref: str
    status: Status
    miss_count: int
    logged_date: str
    retest_date: str


@dataclass(frozen=True)
class QuestionDoc:
    meta: QuestionMeta
    body: str


@dataclass(frozen=True)
class QuestionSections:
    code: str
    trigger: str
    wrong_model: str
    actual_rule: str


@dataclass(frozen=True)
class IndexStats:
    total: int
    open_count: int
    pass_1_count: int
    cleared_count: int
    due_today: int


# ---------------------------------------------------------------------------
# Pure / Honest Core Functions
# ---------------------------------------------------------------------------


def normalize_question_id(raw: str) -> int:
    """Normalize a numeric ID or cppquiz.org question URL to a positive integer ID."""
    cleaned = raw.strip()
    if cleaned.startswith("#"):
        cleaned = cleaned[1:]
    if cleaned.isdigit():
        qid = int(cleaned)
        if qid <= 0:
            raise ValueError(f"Question ID must be positive, got: {raw!r}")
        return qid

    match = QUESTION_ID_URL_RE.match(cleaned)
    if match:
        qid = int(match.group(1))
        if qid <= 0:
            raise ValueError(f"Question ID must be positive, got: {raw!r}")
        return qid

    raise ValueError(
        f"Invalid question ID or cppquiz.org URL: {raw!r}. "
        "Expected an integer (e.g. 178) or https://cppquiz.org/quiz/question/178."
    )


def question_url(question_id: int) -> str:
    return CPPQUIZ_URL_TEMPLATE.format(question_id=question_id)


def question_filename(question_id: int) -> str:
    return f"{question_id:04d}.md"


class _CppQuizHTMLParser(HTMLParser):
    """Extracts the first C++ <code class='...cpp...'> block and difficulty level."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_pre: bool = False
        self._in_cpp_code: bool = False
        self._code_depth: int = 0
        self._code_chunks: list[str] = []
        self._found_code: bool = False
        self._in_about_span: bool = False
        self._about_depth: int = 0
        self.difficulty: int | None = None

    @property
    def code(self) -> str | None:
        if not self._found_code:
            return None
        raw = "".join(self._code_chunks)
        return raw.replace("\r\n", "\n").replace("\r", "\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        tag_lower = tag.lower()

        if tag_lower == "pre":
            self._in_pre = True
        elif tag_lower == "code" and self._in_pre and not self._found_code:
            classes = set(attr_map.get("class", "").split())
            if "cpp" in classes:
                self._in_cpp_code = True
                self._code_depth = 1
                self._found_code = True
        elif self._in_cpp_code:
            self._code_depth += 1

        if tag_lower == "span":
            classes = set(attr_map.get("class", "").split())
            if "about_the_question" in classes:
                self._in_about_span = True
                self._about_depth = 1
            elif self._in_about_span:
                self._about_depth += 1
        elif tag_lower == "img" and self._in_about_span and self.difficulty is None:
            self.difficulty = _extract_difficulty_from_img_attrs(attr_map)

    def handle_endtag(self, tag: str) -> None:
        tag_lower = tag.lower()
        if self._in_cpp_code:
            self._code_depth -= 1
            if self._code_depth <= 0 and tag_lower == "code":
                self._in_cpp_code = False
        if tag_lower == "pre":
            self._in_pre = False
        if self._in_about_span and tag_lower == "span":
            self._about_depth -= 1
            if self._about_depth <= 0:
                self._in_about_span = False

    def handle_data(self, data: str) -> None:
        if self._in_cpp_code:
            self._code_chunks.append(data)


def _extract_difficulty_from_img_attrs(attr_map: dict[str, str]) -> int | None:
    alt = attr_map.get("alt", "").strip()
    if alt.isdigit() and int(alt) in VALID_DIFFICULTIES:
        return int(alt)
    src = attr_map.get("src", "")
    match = LEVEL_IMG_RE.search(src)
    if match:
        return int(match.group(1))
    return None


def parse_cppquiz_html(html_text: str, question_id: int) -> ScrapedQuestion:
    """Parse C++ code snippet and optional difficulty rating from cppquiz.org HTML."""
    parser = _CppQuizHTMLParser()
    parser.feed(html_text)
    parser.close()

    if parser.code is None or not parser.code.strip():
        raise ValueError(f"Could not find C++ code snippet in HTML for question #{question_id}")

    return ScrapedQuestion(
        question_id=question_id,
        code=parser.code.strip("\n"),
        difficulty=parser.difficulty,
    )


def _format_yaml_string(value: str) -> str:
    if value == "":
        return '""'
    needs_quotes = (
        value != value.strip()
        or any(ch in value for ch in (":", "#", '"', "'", "\n", "[", "]", "{", "}", ","))
        or value.lower() in {"true", "false", "null", "~"}
    )
    if needs_quotes:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'"{escaped}"'
    return value


def _strip_yaml_inline_comment(raw: str) -> str:
    """Strip a trailing YAML inline comment (# preceded by whitespace) outside quotes."""
    val = raw.strip()
    if not val:
        return ""
    if val[0] == '"':
        i = 1
        while i < len(val):
            if val[i] == "\\" and i + 1 < len(val):
                i += 2
                continue
            if val[i] == '"':
                return val[: i + 1]
            i += 1
        return val
    if val[0] == "'":
        i = 1
        while i < len(val):
            if val[i] == "'":
                if i + 1 < len(val) and val[i + 1] == "'":
                    i += 2
                    continue
                return val[: i + 1]
            i += 1
        return val
    for i, ch in enumerate(val):
        if ch == "#" and (i == 0 or val[i - 1].isspace()):
            return val[:i].rstrip()
    return val


def _parse_yaml_scalar(raw: str) -> str:
    val = _strip_yaml_inline_comment(raw)
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        return inner.replace('\\n', "\n").replace('\\"', '"').replace("\\\\", "\\")
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    return val


def serialize_frontmatter(meta: QuestionMeta) -> str:
    diff_val = str(meta.difficulty) if meta.difficulty is not None else '""'
    lines = [
        "---",
        f"id: {meta.id}  # auto: DO NOT EDIT (cppquiz.org question ID)",
        f"url: {meta.url}  # auto: DO NOT EDIT (source URL)",
        f"difficulty: {diff_val}  # 1 (easy) | 2 (medium) | 3 (hard)",
        f"category: {_format_yaml_string(meta.category)}  # topic slug, e.g. template-instantiation, value-categories, ub",
        f"std_ref: {_format_yaml_string(meta.std_ref)}  # C++23 std ref(s), comma-separated in quotes, e.g. \"[temp.expl.spec]/5, [over.match.best]/2\"",
        f"status: {meta.status}  # auto: DO NOT EDIT (managed automatically: open -> pass_1 -> cleared)",
        f"miss_count: {meta.miss_count}  # auto: DO NOT EDIT (managed automatically)",
        f"logged_date: {_format_yaml_string(meta.logged_date)}  # auto: DO NOT EDIT (first logged YYYY-MM-DD)",
        f"retest_date: {_format_yaml_string(meta.retest_date)}  # auto: DO NOT EDIT (managed automatically)",
        "---",
    ]
    return "\n".join(lines)


def serialize_question_doc(doc: QuestionDoc) -> str:
    frontmatter = serialize_frontmatter(doc.meta)
    body = doc.body.lstrip("\n")
    if body:
        return f"{frontmatter}\n\n{body.rstrip()}\n"
    return f"{frontmatter}\n"


def parse_question_markdown(text: str) -> QuestionDoc:
    """Parse a question markdown file with YAML frontmatter into a typed QuestionDoc."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    match = YAML_FRONTMATTER_RE.match(normalized)
    if not match:
        raise ValueError("Missing or malformed YAML frontmatter block")

    raw_yaml, body = match.group(1), match.group(2)
    fields: dict[str, str] = {}
    for line in raw_yaml.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"Malformed YAML frontmatter line: {line!r}")
        key, raw_val = line.split(":", 1)
        fields[key.strip()] = _parse_yaml_scalar(raw_val)

    qid_raw = fields.get("id", "")
    if not qid_raw.isdigit():
        raise ValueError(f"Invalid or missing 'id' in frontmatter: {qid_raw!r}")
    qid = int(qid_raw)

    diff_raw = fields.get("difficulty", "")
    difficulty: int | None
    if diff_raw == "":
        difficulty = None
    elif diff_raw.isdigit() and int(diff_raw) in VALID_DIFFICULTIES:
        difficulty = int(diff_raw)
    else:
        raise ValueError(f"Invalid 'difficulty' in frontmatter: {diff_raw!r}")

    status_raw = fields.get("status", "open")
    if status_raw not in VALID_STATUSES:
        raise ValueError(f"Invalid 'status' in frontmatter: {status_raw!r}")
    status: Status = status_raw  # type: ignore[assignment]

    miss_raw = fields.get("miss_count", "1")
    if not miss_raw.isdigit():
        raise ValueError(f"Invalid 'miss_count' in frontmatter: {miss_raw!r}")

    meta = QuestionMeta(
        id=qid,
        url=fields.get("url", question_url(qid)),
        difficulty=difficulty,
        category=fields.get("category", ""),
        std_ref=fields.get("std_ref", ""),
        status=status,
        miss_count=int(miss_raw),
        logged_date=fields.get("logged_date", ""),
        retest_date=fields.get("retest_date", ""),
    )
    return QuestionDoc(meta=meta, body=body.lstrip("\n"))


def render_new_question(meta: QuestionMeta, code: str) -> str:
    """Render a fresh question markdown file from metadata and C++23 source code."""
    body = (
        f"# CppQuiz #{meta.id}\n\n"
        f"- **Link:** [{meta.url}]({meta.url})\n\n"
        "## Code\n"
        "```cpp\n"
        f"{code.rstrip()}\n"
        "```\n\n"
        "## Trigger\n\n"
        "## My Wrong Model\n\n"
        "## Actual Rule\n"
    )
    return serialize_question_doc(QuestionDoc(meta=meta, body=body))


def extract_sections(body: str) -> QuestionSections:
    """Extract the four review sections from a question Markdown body."""
    matches = list(SECTION_HEADING_RE.finditer(body))
    sections: dict[str, str] = {}
    for idx, match in enumerate(matches):
        name = match.group(1).strip().lower()
        start = match.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(body)
        sections[name] = body[start:end].strip()

    return QuestionSections(
        code=sections.get("code", ""),
        trigger=sections.get("trigger", ""),
        wrong_model=sections.get("my wrong model", ""),
        actual_rule=sections.get("actual rule", ""),
    )


def create_initial_meta(
    question_id: int,
    difficulty: int | None,
    category: str,
    today: date,
) -> QuestionMeta:
    return QuestionMeta(
        id=question_id,
        url=question_url(question_id),
        difficulty=difficulty,
        category=category,
        std_ref="",
        status="open",
        miss_count=1,
        logged_date=today.isoformat(),
        retest_date=(today + timedelta(days=7)).isoformat(),
    )


def record_repeat_miss(
    meta: QuestionMeta,
    today: date,
    difficulty: int | None = None,
    category: str | None = None,
) -> QuestionMeta:
    return replace(
        meta,
        difficulty=difficulty if difficulty is not None else meta.difficulty,
        category=category if category is not None else meta.category,
        status="open",
        miss_count=meta.miss_count + 1,
        retest_date=(today + timedelta(days=7)).isoformat(),
    )


def apply_review_pass(meta: QuestionMeta, today: date) -> QuestionMeta:
    if meta.status == "open":
        return replace(
            meta,
            status="pass_1",
            retest_date=(today + timedelta(days=7)).isoformat(),
        )
    if meta.status == "pass_1":
        return replace(
            meta,
            status="cleared",
            retest_date="",
        )
    return meta


def apply_review_fail(meta: QuestionMeta, today: date) -> QuestionMeta:
    return replace(
        meta,
        status="open",
        miss_count=meta.miss_count + 1,
        retest_date=(today + timedelta(days=3)).isoformat(),
    )


def is_due(meta: QuestionMeta, today: date) -> bool:
    if meta.status == "cleared":
        return False
    if not meta.retest_date:
        return True
    return meta.retest_date <= today.isoformat()


def select_review_queue(
    docs: Sequence[QuestionDoc],
    today: date,
    *,
    difficulty: int | None = None,
    category: str | None = None,
    include_all: bool = False,
) -> list[QuestionDoc]:
    """Filter and sort questions for an active review session."""
    cat_filter = category.strip().lower() if category else None
    selected: list[QuestionDoc] = []

    for doc in docs:
        meta = doc.meta
        if meta.status == "cleared":
            continue
        if not include_all and not is_due(meta, today):
            continue
        if difficulty is not None and meta.difficulty != difficulty:
            continue
        if cat_filter is not None and meta.category.strip().lower() != cat_filter:
            continue
        selected.append(doc)

    selected.sort(
        key=lambda d: (
            d.meta.retest_date,
            -(d.meta.difficulty if d.meta.difficulty is not None else 0),
            d.meta.id,
        )
    )
    return selected


def compute_index_stats(metas: Sequence[QuestionMeta], today: date) -> IndexStats:
    open_count = sum(1 for m in metas if m.status == "open")
    pass_1_count = sum(1 for m in metas if m.status == "pass_1")
    cleared_count = sum(1 for m in metas if m.status == "cleared")
    due_today = sum(1 for m in metas if is_due(m, today))
    return IndexStats(
        total=len(metas),
        open_count=open_count,
        pass_1_count=pass_1_count,
        cleared_count=cleared_count,
        due_today=due_today,
    )


def _render_difficulty_table(title: str, metas: Sequence[QuestionMeta]) -> str:
    lines = [
        f"## {title}",
        "",
        "| ID | Category | Status | Misses | Retest Date |",
        "| --- | --- | --- | ---: | --- |",
    ]
    sorted_metas = sorted(metas, key=lambda m: m.id)
    if not sorted_metas:
        lines.append("| _None_ | | | | |")
    else:
        for meta in sorted_metas:
            rel_path = f"questions/{question_filename(meta.id)}"
            id_link = f"[#{meta.id:04d}]({rel_path})"
            cat_cell = meta.category or "-"
            retest_cell = meta.retest_date or "-"
            lines.append(
                f"| {id_link} | {cat_cell} | {meta.status} | {meta.miss_count} | {retest_cell} |"
            )
    return "\n".join(lines)


def render_readme(metas: Sequence[QuestionMeta], today: date) -> str:
    """Generate the complete README.md dashboard and difficulty-grouped index."""
    stats = compute_index_stats(metas, today)
    lines = [
        "# CppQuiz Log",
        "",
        "Git-backed spaced-repetition log for failed C++23 questions from [cppquiz.org](https://cppquiz.org).",
        "",
        "## Summary",
        "",
        "| Metric | Count |",
        "| --- | ---: |",
        f"| Total Logged | {stats.total} |",
        f"| Open | {stats.open_count} |",
        f"| 1x Pass | {stats.pass_1_count} |",
        f"| Cleared | {stats.cleared_count} |",
        f"| Due Today ({today.isoformat()}) | {stats.due_today} |",
        "",
    ]

    for diff in (3, 2, 1):
        group = [m for m in metas if m.difficulty == diff]
        lines.append(_render_difficulty_table(f"Difficulty {diff}", group))
        lines.append("")

    unknown_group = [m for m in metas if m.difficulty not in VALID_DIFFICULTIES]
    if unknown_group:
        lines.append(_render_difficulty_table("Difficulty Unknown", unknown_group))
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Dishonest I/O Boundary (HTTP, Filesystem, Editor, Git, Terminal)
# ---------------------------------------------------------------------------


def fetch_question_html(question_id: int, timeout: float = 15.0) -> str:
    url = question_url(question_id)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "cppquiz-log/1.0 (+https://cppquiz.org)"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            charset = resp.headers.get_content_charset() or "utf-8"
            return resp.read().decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} fetching {url}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error fetching {url}: {exc.reason}") from exc
    except TimeoutError as exc:
        raise RuntimeError(f"Timed out fetching {url}") from exc


def resolve_editor() -> list[str]:
    micro = shutil.which("micro")
    if micro:
        return [micro]
    env_editor = os.environ.get("EDITOR", "").strip()
    if env_editor:
        parts = shlex.split(env_editor)
        if parts and shutil.which(parts[0]):
            return parts
    nano = shutil.which("nano")
    if nano:
        return [nano]
    raise RuntimeError("No supported editor found (tried micro, $EDITOR, nano).")


def open_in_editor(path: Path) -> None:
    editor_cmd = resolve_editor()
    subprocess.run([*editor_cmd, str(path)], check=True)


def prompt_difficulty() -> int:
    while True:
        raw = input("Difficulty not found in HTML. Enter difficulty (1 | 2 | 3): ").strip()
        if raw in {"1", "2", "3"}:
            return int(raw)
        print("Invalid input. Enter 1, 2, or 3.")


def load_all_questions(questions_dir: Path) -> list[QuestionDoc]:
    if not questions_dir.exists():
        return []
    docs: list[QuestionDoc] = []
    for path in sorted(questions_dir.glob("*.md")):
        docs.append(parse_question_markdown(path.read_text(encoding="utf-8")))
    return docs


def write_question_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def regenerate_readme(repo_root: Path, today: date) -> Path:
    docs = load_all_questions(repo_root / "questions")
    readme_text = render_readme([d.meta for d in docs], today)
    readme_path = repo_root / "README.md"
    readme_path.write_text(readme_text, encoding="utf-8")
    return readme_path


def git_commit_question(
    repo_root: Path,
    rel_question_path: Path,
    question_id: int,
    miss_count: int,
) -> None:
    subprocess.run(
        ["git", "add", str(rel_question_path), "README.md"],
        cwd=repo_root,
        check=True,
    )
    msg = f"log: cppquiz #{question_id:04d} (miss #{miss_count})"
    subprocess.run(
        ["git", "commit", "-m", msg],
        cwd=repo_root,
        check=True,
    )


def _clear_terminal() -> None:
    if sys.stdout.isatty():
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()
    else:
        print("\n" + "=" * 72 + "\n")


def _print_review_prompt(doc: QuestionDoc, sections: QuestionSections) -> None:
    meta = doc.meta
    diff_label = str(meta.difficulty) if meta.difficulty is not None else "?"
    cat_label = meta.category or "-"
    print(
        f"#{meta.id:04d} | Diff {diff_label} | {cat_label} | "
        f"{meta.status} | Misses: {meta.miss_count}"
    )
    print("-" * 72)
    print("## Code")
    print(sections.code or "(empty)")
    print()
    print("## Trigger")
    print(sections.trigger or "(empty)")
    print("-" * 72)


def _print_review_reveal(doc: QuestionDoc, sections: QuestionSections) -> None:
    meta = doc.meta
    print("## My Wrong Model")
    print(sections.wrong_model or "(empty)")
    print()
    print("## Actual Rule")
    print(sections.actual_rule or "(empty)")
    print()
    print(f"std_ref: {meta.std_ref or '(none)'}")
    print(f"url:     {meta.url}")
    print("-" * 72)


def cmd_log(args: argparse.Namespace, repo_root: Path, today: date) -> int:
    try:
        qid = normalize_question_id(args.id)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    rel_path = Path("questions") / question_filename(qid)
    full_path = repo_root / rel_path

    if full_path.exists():
        existing = parse_question_markdown(full_path.read_text(encoding="utf-8"))
        updated_meta = record_repeat_miss(
            existing.meta,
            today=today,
            difficulty=args.diff,
            category=args.cat,
        )
        updated_doc = QuestionDoc(meta=updated_meta, body=existing.body)
        write_question_file(full_path, serialize_question_doc(updated_doc))
        miss_count = updated_meta.miss_count
    else:
        try:
            html_text = fetch_question_html(qid)
            scraped = parse_cppquiz_html(html_text, qid)
        except (RuntimeError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        difficulty = args.diff if args.diff is not None else scraped.difficulty
        if difficulty is None:
            difficulty = prompt_difficulty()

        meta = create_initial_meta(
            question_id=qid,
            difficulty=difficulty,
            category=args.cat or "",
            today=today,
        )
        write_question_file(full_path, render_new_question(meta, scraped.code))
        miss_count = meta.miss_count

    open_in_editor(full_path)
    regenerate_readme(repo_root, today)

    if args.commit:
        git_commit_question(repo_root, rel_path, qid, miss_count)

    return 0


def cmd_review(args: argparse.Namespace, repo_root: Path, today: date) -> int:
    questions_dir = repo_root / "questions"
    docs = load_all_questions(questions_dir)
    queue = select_review_queue(
        docs,
        today,
        difficulty=args.diff,
        category=args.cat,
        include_all=args.all,
    )

    if not queue:
        print("No questions due for review.")
        return 0

    for doc in queue:
        path = questions_dir / question_filename(doc.meta.id)
        current_doc = doc
        while True:
            sections = extract_sections(current_doc.body)
            _clear_terminal()
            _print_review_prompt(current_doc, sections)
            try:
                input("Press Enter to reveal answer...")
            except (EOFError, KeyboardInterrupt):
                print()
                regenerate_readme(repo_root, today)
                return 0

            _print_review_reveal(current_doc, sections)

            while True:
                try:
                    choice = input("[p]ass  [f]ail  [e]dit  [s]kip  [q]uit > ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    print()
                    regenerate_readme(repo_root, today)
                    return 0

                if choice == "p":
                    new_meta = apply_review_pass(current_doc.meta, today)
                    new_doc = QuestionDoc(meta=new_meta, body=current_doc.body)
                    write_question_file(path, serialize_question_doc(new_doc))
                    break
                if choice == "f":
                    new_meta = apply_review_fail(current_doc.meta, today)
                    new_doc = QuestionDoc(meta=new_meta, body=current_doc.body)
                    write_question_file(path, serialize_question_doc(new_doc))
                    break
                if choice == "e":
                    open_in_editor(path)
                    current_doc = parse_question_markdown(path.read_text(encoding="utf-8"))
                    break
                if choice == "s":
                    break
                if choice == "q":
                    regenerate_readme(repo_root, today)
                    return 0
                print("Invalid choice. Enter p, f, e, s, or q.")

            if choice != "e":
                break

    regenerate_readme(repo_root, today)
    return 0


def cmd_index(_args: argparse.Namespace, repo_root: Path, today: date) -> int:
    readme_path = regenerate_readme(repo_root, today)
    print(f"Regenerated {readme_path}")
    return 0


class _DetailedHelpParser(argparse.ArgumentParser):
    """ArgumentParser whose top-level --help includes full help for all subcommands."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._subcommand_parsers: list[tuple[str, argparse.ArgumentParser]] = []

    def register_subcommand_help(self, name: str, subparser: argparse.ArgumentParser) -> None:
        self._subcommand_parsers.append((name, subparser))

    def format_help(self) -> str:
        base = super().format_help().rstrip()
        if not self._subcommand_parsers:
            return base + "\n"
        blocks = [base, "", "subcommand details:"]
        for name, subparser in self._subcommand_parsers:
            sub_help = subparser.format_help().rstrip()
            indented = "\n".join(f"  {line}" if line else "" for line in sub_help.splitlines())
            blocks.append(f"\n[{name}]\n{indented}")
        return "\n".join(blocks) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = _DetailedHelpParser(
        prog="quiz.py",
        description="Git-backed CLI tool to log, track, and actively review failed C++23 questions from cppquiz.org.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    log_parser = subparsers.add_parser(
        "log",
        help="Log a new or repeat missed CppQuiz question.",
        description=(
            "Fetch a CppQuiz question into questions/XXXX.md (or increment miss_count and "
            "reset retest_date to +7d without overwriting notes if it already exists), "
            "open it in micro/$EDITOR/nano, and regenerate README.md."
        ),
    )
    log_parser.add_argument("id", help="Question ID (e.g. 178) or full cppquiz.org URL.")
    log_parser.add_argument(
        "--diff",
        type=int,
        choices=[1, 2, 3],
        help="Override difficulty rating (1, 2, or 3). Auto-scraped from HTML if omitted.",
    )
    log_parser.add_argument(
        "--cat",
        type=str,
        help="Question category slug (e.g. template-instantiation).",
    )
    log_parser.add_argument(
        "--commit",
        action="store_true",
        help="Stage questions/XXXX.md + README.md and commit with 'log: cppquiz #XXXX (miss #N)'.",
    )

    review_parser = subparsers.add_parser(
        "review",
        help="Run an interactive spaced-repetition review session.",
        description=(
            "Review due non-cleared questions (retest_date <= today, sorted by\n"
            "retest_date asc then difficulty desc).\n\n"
            "Interactive actions after reveal:\n"
            "  [p]ass : open -> pass_1 (+7d), pass_1 -> cleared\n"
            "  [f]ail : reset to open, miss_count + 1, retest_date = +3d\n"
            "  [e]dit : open question file in editor and reload\n"
            "  [s]kip : leave untouched and continue\n"
            "  [q]uit : exit review and regenerate README.md"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    review_parser.add_argument(
        "--diff",
        type=int,
        choices=[1, 2, 3],
        help="Filter review queue by difficulty (1, 2, or 3).",
    )
    review_parser.add_argument(
        "--cat",
        type=str,
        help="Filter review queue by category (case-insensitive).",
    )
    review_parser.add_argument(
        "--all",
        action="store_true",
        help="Ignore retest_date and review all non-cleared matching entries.",
    )

    index_parser = subparsers.add_parser(
        "index",
        help="Rebuild README.md from questions/*.md.",
        description=(
            "Scan questions/*.md and regenerate README.md with summary metrics "
            "and difficulty-grouped Markdown tables (3, 2, 1)."
        ),
    )

    parser.register_subcommand_help("log", log_parser)
    parser.register_subcommand_help("review", review_parser)
    parser.register_subcommand_help("index", index_parser)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parent
    today = date.today()

    if args.command == "log":
        return cmd_log(args, repo_root, today)
    if args.command == "review":
        return cmd_review(args, repo_root, today)
    if args.command == "index":
        return cmd_index(args, repo_root, today)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
