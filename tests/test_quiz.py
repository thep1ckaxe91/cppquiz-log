"""Unit tests for pure/honest core functions in quiz.py."""

from __future__ import annotations

from datetime import date
import unittest

import quiz


SAMPLE_HTML_Q1 = """<!doctype html>
<html lang="en">
<body>
<div id="main_col">
<p>
<span class="about_the_question"><a href="/quiz/question/1">Question #1</a> Difficulty: <img src="https://static.cppquiz.org/level-2.png" alt="2"></span>
</p>
<pre>
    <code class="cpp hljs">#include &lt;iostream&gt;\r\n\r\ntemplate &lt;class T&gt; void f(T &amp;i) { std::cout &lt;&lt; &quot;1&quot;; }\r\n\r\nint main() {\r\n  int i = 42;\r\n  f(i);\r\n}</code>
</pre>
</div>
</body>
</html>
"""

SAMPLE_HTML_NO_DIFF = """<!doctype html>
<html>
<body>
<pre><code class="cpp">int main() { return 0 &lt; 1 &amp;&amp; 2 &gt; 1; }</code></pre>
</body>
</html>
"""


class TestIdNormalization(unittest.TestCase):
    def test_numeric_and_url_inputs(self) -> None:
        self.assertEqual(quiz.normalize_question_id("178"), 178)
        self.assertEqual(quiz.normalize_question_id("#178"), 178)
        self.assertEqual(
            quiz.normalize_question_id("https://cppquiz.org/quiz/question/178"),
            178,
        )
        self.assertEqual(
            quiz.normalize_question_id("http://www.cppquiz.org/quiz/question/42/?foo=bar"),
            42,
        )

    def test_invalid_inputs_raise(self) -> None:
        for bad in ("", "0", "-5", "abc", "https://example.com/quiz/question/1"):
            with self.assertRaises(ValueError):
                quiz.normalize_question_id(bad)


class TestHtmlExtraction(unittest.TestCase):
    def test_extracts_code_unescapes_entities_and_normalizes_crlf(self) -> None:
        scraped = quiz.parse_cppquiz_html(SAMPLE_HTML_Q1, 1)
        self.assertEqual(scraped.question_id, 1)
        self.assertEqual(scraped.difficulty, 2)
        self.assertNotIn("\r", scraped.code)
        self.assertIn('#include <iostream>', scraped.code)
        self.assertIn('template <class T> void f(T &i) { std::cout << "1"; }', scraped.code)

    def test_missing_difficulty_returns_none(self) -> None:
        scraped = quiz.parse_cppquiz_html(SAMPLE_HTML_NO_DIFF, 99)
        self.assertIsNone(scraped.difficulty)
        self.assertEqual(scraped.code, "int main() { return 0 < 1 && 2 > 1; }")

    def test_missing_code_block_raises(self) -> None:
        with self.assertRaises(ValueError):
            quiz.parse_cppquiz_html("<html><body><p>Not found</p></body></html>", 999)


class TestFrontmatterAndMarkdown(unittest.TestCase):
    def test_frontmatter_round_trip(self) -> None:
        today = date(2026, 11, 27)
        meta = quiz.QuestionMeta(
            id=178,
            url="https://cppquiz.org/quiz/question/178",
            difficulty=2,
            category="template-instantiation",
            std_ref="[temp.expl.spec]/5",
            status="open",
            miss_count=2,
            logged_date=today.isoformat(),
            retest_date="2026-12-04",
        )
        rendered = quiz.render_new_question(meta, "int main() { return 0; }")
        parsed = quiz.parse_question_markdown(rendered)

        self.assertEqual(parsed.meta, meta)
        self.assertEqual(quiz.serialize_question_doc(parsed), rendered)
        self.assertIn("# auto: DO NOT EDIT (managed automatically: open -> pass_1 -> cleared)", rendered)
        self.assertIn('"[temp.expl.spec]/5, [over.match.best]/2"', rendered)

    def test_frontmatter_multi_std_ref_round_trip(self) -> None:
        meta = quiz.QuestionMeta(
            id=1,
            url="https://cppquiz.org/quiz/question/1",
            difficulty=2,
            category="templates",
            std_ref="[temp.expl.spec]/5, [over.match.best]/2",
            status="open",
            miss_count=1,
            logged_date="2026-11-27",
            retest_date="2026-12-04",
        )
        rendered = quiz.render_new_question(meta, "int main() {}")
        parsed = quiz.parse_question_markdown(rendered)
        self.assertEqual(parsed.meta, meta)
        self.assertEqual(quiz.serialize_question_doc(parsed), rendered)

    def test_frontmatter_preserves_hash_inside_quoted_values(self) -> None:
        meta = quiz.QuestionMeta(
            id=42,
            url="https://cppquiz.org/quiz/question/42",
            difficulty=3,
            category="preprocessor#macro",
            std_ref="[cpp.replace]#2",
            status="open",
            miss_count=1,
            logged_date="2026-11-27",
            retest_date="2026-12-04",
        )
        rendered = quiz.render_new_question(meta, "int main() {}")
        parsed = quiz.parse_question_markdown(rendered)
        self.assertEqual(parsed.meta, meta)

    def test_extract_sections_isolates_prompt_and_reveal(self) -> None:
        body = (
            "# CppQuiz #1\n\n"
            "## Code\n```cpp\nint main() {}\n```\n\n"
            "## Trigger\nExplicit specialization vs overload.\n\n"
            "## My Wrong Model\nThought specialization was picked first.\n\n"
            "## Actual Rule\nOverload resolution ignores explicit specializations.\n"
        )
        sections = quiz.extract_sections(body)
        self.assertIn("int main() {}", sections.code)
        self.assertEqual(sections.trigger, "Explicit specialization vs overload.")
        self.assertEqual(sections.wrong_model, "Thought specialization was picked first.")
        self.assertEqual(
            sections.actual_rule,
            "Overload resolution ignores explicit specializations.",
        )


class TestStateTransitions(unittest.TestCase):
    def test_pass_transitions_open_to_pass1_to_cleared(self) -> None:
        day1 = date(2026, 11, 27)
        meta = quiz.create_initial_meta(178, 3, "lexing", day1)
        self.assertEqual(meta.status, "open")
        self.assertEqual(meta.miss_count, 1)
        self.assertEqual(meta.retest_date, "2026-12-04")

        day2 = date(2026, 12, 4)
        after_first_pass = quiz.apply_review_pass(meta, day2)
        self.assertEqual(after_first_pass.status, "pass_1")
        self.assertEqual(after_first_pass.retest_date, "2026-12-11")

        day3 = date(2026, 12, 11)
        after_second_pass = quiz.apply_review_pass(after_first_pass, day3)
        self.assertEqual(after_second_pass.status, "cleared")
        self.assertEqual(after_second_pass.retest_date, "")

    def test_fail_resets_to_open_increments_miss_and_sets_3_days(self) -> None:
        meta = quiz.QuestionMeta(
            id=1,
            url="https://cppquiz.org/quiz/question/1",
            difficulty=2,
            category="templates",
            std_ref="",
            status="pass_1",
            miss_count=1,
            logged_date="2026-11-20",
            retest_date="2026-11-27",
        )
        failed = quiz.apply_review_fail(meta, date(2026, 11, 27))
        self.assertEqual(failed.status, "open")
        self.assertEqual(failed.miss_count, 2)
        self.assertEqual(failed.retest_date, "2026-11-30")

    def test_repeat_miss_log_preserves_notes_and_sets_7_days(self) -> None:
        meta = quiz.QuestionMeta(
            id=1,
            url="https://cppquiz.org/quiz/question/1",
            difficulty=2,
            category="templates",
            std_ref="[temp.expl.spec]",
            status="cleared",
            miss_count=2,
            logged_date="2026-11-01",
            retest_date="",
        )
        updated = quiz.record_repeat_miss(meta, date(2026, 11, 27))
        self.assertEqual(updated.status, "open")
        self.assertEqual(updated.miss_count, 3)
        self.assertEqual(updated.retest_date, "2026-12-04")
        self.assertEqual(updated.std_ref, "[temp.expl.spec]")
        self.assertEqual(updated.category, "templates")


class TestQueueAndReadme(unittest.TestCase):
    def setUp(self) -> None:
        self.today = date(2026, 11, 27)
        self.metas = [
            quiz.QuestionMeta(
                id=178,
                url="https://cppquiz.org/quiz/question/178",
                difficulty=3,
                category="lexing",
                std_ref="",
                status="open",
                miss_count=2,
                logged_date="2026-11-20",
                retest_date="2026-11-27",
            ),
            quiz.QuestionMeta(
                id=1,
                url="https://cppquiz.org/quiz/question/1",
                difficulty=2,
                category="templates",
                std_ref="",
                status="pass_1",
                miss_count=1,
                logged_date="2026-11-15",
                retest_date="2026-11-25",
            ),
            quiz.QuestionMeta(
                id=10,
                url="https://cppquiz.org/quiz/question/10",
                difficulty=1,
                category="init",
                std_ref="",
                status="open",
                miss_count=1,
                logged_date="2026-11-26",
                retest_date="2026-12-03",
            ),
            quiz.QuestionMeta(
                id=5,
                url="https://cppquiz.org/quiz/question/5",
                difficulty=2,
                category="templates",
                std_ref="",
                status="cleared",
                miss_count=1,
                logged_date="2026-11-01",
                retest_date="",
            ),
        ]

    def test_select_review_queue_default_and_all(self) -> None:
        docs = [quiz.QuestionDoc(meta=m, body="") for m in self.metas]
        due = quiz.select_review_queue(docs, self.today)
        self.assertEqual([d.meta.id for d in due], [1, 178])

        all_open = quiz.select_review_queue(docs, self.today, include_all=True)
        self.assertEqual([d.meta.id for d in all_open], [1, 178, 10])

        filtered = quiz.select_review_queue(
            docs, self.today, difficulty=3, category="lexing"
        )
        self.assertEqual([d.meta.id for d in filtered], [178])

    def test_render_readme_metrics_and_grouped_tables(self) -> None:
        readme = quiz.render_readme(self.metas, self.today)
        self.assertIn("| Total Logged | 4 |", readme)
        self.assertIn("| Open | 2 |", readme)
        self.assertIn("| 1x Pass | 1 |", readme)
        self.assertIn("| Cleared | 1 |", readme)
        self.assertIn("| Due Today (2026-11-27) | 2 |", readme)

        idx_d3 = readme.index("## Difficulty 3")
        idx_d2 = readme.index("## Difficulty 2")
        idx_d1 = readme.index("## Difficulty 1")
        self.assertTrue(idx_d3 < idx_d2 < idx_d1)

        self.assertIn("[#0178](questions/0178.md)", readme)
        self.assertIn("[#0001](questions/0001.md)", readme)
        self.assertIn("[#0005](questions/0005.md)", readme)
        self.assertIn("[#0010](questions/0010.md)", readme)
        self.assertNotIn("## Difficulty Unknown", readme)


class TestCliHelp(unittest.TestCase):
    def test_top_level_help_includes_all_subcommand_details_and_options(self) -> None:
        help_text = quiz.build_parser().format_help()
        for expected in (
            "[log]",
            "[review]",
            "[index]",
            "--diff {1,2,3}",
            "--cat CAT",
            "--commit",
            "--all",
            "[p]ass",
            "[f]ail",
        ):
            self.assertIn(expected, help_text)


if __name__ == "__main__":
    unittest.main()
