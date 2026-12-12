import unittest
from pathlib import Path
from unittest.mock import patch

from blog_workflow import (
    MAX_REVISION_ATTEMPTS,
    MODERATION_MODEL,
    TEXT_MODEL,
    ContentModerationError,
    Research,
    ResearchFact,
    ask_json,
    build_clarification_brief,
    clarification_questions,
    ensure_content_allowed,
    markdown_to_html,
    make_html,
    pass_review_gate,
    review_draft,
    run_workflow,
    slugify,
    write_draft,
)


class BlogWorkflowTests(unittest.TestCase):
    def test_text_generation_uses_gpt_6_luna_model(self):
        client = unittest.mock.Mock()
        client.responses.create.return_value.output_text = '{"ok": true}'

        result = ask_json(
            client,
            name="test_response",
            schema={
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
                "required": ["ok"],
                "additionalProperties": False,
            },
            prompt="Test prompt",
        )

        self.assertEqual(result, {"ok": True})
        self.assertEqual(TEXT_MODEL, "gpt-6-luna")
        self.assertEqual(
            client.responses.create.call_args.kwargs["model"],
            "gpt-6-luna",
        )

    def test_content_moderation_uses_requested_model_and_combines_brief(self):
        client = unittest.mock.Mock()
        client.moderations.create.return_value.results = [
            unittest.mock.Mock(flagged=False)
        ]

        ensure_content_allowed(client, "  A topic  ", "  A clarification  ")

        client.moderations.create.assert_called_once_with(
            model=MODERATION_MODEL,
            input="Blog topic: A topic\nClarifications: A clarification",
        )

    def test_flagged_content_stops_with_user_facing_rejection(self):
        client = unittest.mock.Mock()
        client.moderations.create.return_value.results = [
            unittest.mock.Mock(flagged=True)
        ]

        with self.assertRaisesRegex(
            ContentModerationError, "This isn't content we can generate"
        ):
            ensure_content_allowed(client, "A harmful topic")

    def test_workflow_rechecks_clarifications_before_research(self):
        client = unittest.mock.Mock()
        client.moderations.create.side_effect = [
            unittest.mock.Mock(results=[unittest.mock.Mock(flagged=False)]),
            unittest.mock.Mock(results=[unittest.mock.Mock(flagged=True)]),
        ]
        with (
            patch("blog_workflow.clarify_topic", return_value="User answer"),
            patch("blog_workflow.research_topic") as research,
            self.assertRaises(ContentModerationError),
        ):
            run_workflow("A topic", Path("unused"), client=client)

        self.assertEqual(client.moderations.create.call_count, 2)
        self.assertIn(
            "Clarifications: User answer",
            client.moderations.create.call_args_list[1].kwargs["input"],
        )
        research.assert_not_called()

    def test_clarification_questions_are_trimmed_and_validated(self):
        with patch(
            "blog_workflow.ask_json",
            return_value={"questions": ["  Who is the audience?  "]},
        ):
            self.assertEqual(
                clarification_questions(object(), "Topic"),
                ["Who is the audience?"],
            )

        with (
            patch(
                "blog_workflow.ask_json",
                return_value={"questions": [" "]},
            ),
            self.assertRaisesRegex(RuntimeError, "empty question"),
        ):
            clarification_questions(object(), "Topic")

    def test_build_clarification_brief_omits_blank_answers(self):
        brief = build_clarification_brief(
            ["Who is the audience?", "What tone?"],
            ["developers", "  "],
        )
        self.assertEqual(brief, "Q: Who is the audience?\nA: developers")
        self.assertEqual(
            build_clarification_brief(["Question"], [" "]),
            "No additional clarification.",
        )
        with self.assertRaisesRegex(ValueError, "one answer"):
            build_clarification_brief(["Question"], [])

    def test_slugify_produces_safe_non_empty_path_component(self):
        self.assertEqual(slugify("  What’s New in Python? "), "what-s-new-in-python")
        self.assertEqual(slugify("..."), "blog-post")

    def test_markdown_to_html_escapes_untrusted_html(self):
        rendered = markdown_to_html(
            "# Title\n\n<script>alert(1)</script>\n\n- first\n- second"
        )
        self.assertIn("<h1>Title</h1>", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertNotIn("<script>", rendered)
        self.assertIn("<ul><li>first</li><li>second</li></ul>", rendered)

    def test_make_html_includes_sources_and_tags(self):
        research = Research(
            facts=[
                ResearchFact(
                    "A cited fact",
                    "A supporting excerpt.",
                    "Example Source",
                    "https://example.com/fact",
                )
            ]
        )
        page = make_html("Example", "An article.", ["gardening"], research, "header.png")
        self.assertIn('<img class="hero" src="header.png"', page)
        self.assertIn("Example Source", page)
        self.assertIn("gardening", page)

    def test_writer_prompt_grounds_revisions_in_evidence(self):
        research = Research(
            facts=[
                ResearchFact(
                    "A measured finding",
                    "The study reported a specific result.",
                    "Example Source",
                    "https://example.com/fact",
                )
            ]
        )
        with patch(
            "blog_workflow.ask_json",
            return_value={"title": "A Title", "markdown": "An article. [1]"},
        ) as ask:
            write_draft(
                object(),
                "Topic",
                "Audience: tech enthusiasts; tone: conversational",
                research,
                previous_draft="Previous article.",
                feedback="Support the efficiency claim with evidence.",
            )

        prompt = ask.call_args.kwargs["prompt"]
        self.assertIn("immediately after the claim it supports", prompt)
        self.assertIn("address each actionable point", prompt)
        self.assertIn("Support the efficiency claim with evidence.", prompt)
        self.assertIn("specific paraphrased examples or findings", prompt)

    def test_verifier_prompt_requires_specific_evidence_based_feedback(self):
        research = Research(
            facts=[
                ResearchFact(
                    "A measured finding",
                    "The study reported a specific result.",
                    "Example Source",
                    "https://example.com/fact",
                )
            ]
        )
        with patch(
            "blog_workflow.ask_json",
            return_value={"approved": False, "feedback": "Revise."},
        ) as ask:
            review_draft(
                object(),
                stage="content_verifier",
                title="A Title",
                markdown="An article. [1]",
                research=research,
            )

        prompt = ask.call_args.kwargs["prompt"]
        self.assertIn("which research evidence is insufficient", prompt)
        self.assertIn("do not demand new evidence", prompt)
        self.assertIn("do not reject solely to suggest", prompt)

    def test_review_gate_stops_after_three_revisions(self):
        research = Research(
            facts=[
                ResearchFact(
                    f"Fact {index}",
                    f"Evidence {index}",
                    f"Source {index}",
                    f"https://example.com/{index}",
                )
                for index in range(1, 5)
            ]
        )
        with (
            patch("blog_workflow.review_draft", return_value=(False, "Revise")) as review,
            patch(
                "blog_workflow.write_draft",
                side_effect=[
                    (f"Title {index}", f"Draft {index} [1] [2] [3] [4]")
                    for index in range(1, MAX_REVISION_ATTEMPTS + 1)
                ],
            ) as writer,
            self.assertRaisesRegex(RuntimeError, "3 revision attempts"),
        ):
            pass_review_gate(
                object(),
                stage="editor",
                topic="Topic",
                brief="Brief",
                research=research,
                title="Title",
                markdown="Draft [1] [2] [3] [4]",
            )
        self.assertEqual(review.call_count, MAX_REVISION_ATTEMPTS + 1)
        self.assertEqual(writer.call_count, MAX_REVISION_ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
