import unittest
import json
import os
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
    fetch_newsdata_articles,
    markdown_to_html,
    make_html,
    merge_news_research,
    pass_review_gate,
    review_draft,
    repair_citation_placement,
    apply_requested_citation_placement,
    run_workflow,
    slugify,
    write_draft,
)


class BlogWorkflowTests(unittest.TestCase):
    def test_explicit_verifier_citation_instruction_is_applied_programmatically(self):
        markdown = (
            "The Insights IAS entry published on October 12, 2024 offers only "
            "a short excerpt. Other claims appear elsewhere."
        )
        feedback = (
            "Add citation [1] to the sentence about the Insights IAS entry's "
            "date and the limits of its excerpt."
        )

        repaired = apply_requested_citation_placement(markdown, feedback)

        self.assertIn(
            "Insights IAS entry published on October 12, 2024 offers only "
            "a short excerpt [1].",
            repaired,
        )

    def test_newsdata_fetch_returns_recent_news_facts(self):
        payload = {
            "status": "success",
            "results": [
                {
                    "title": "A recent development",
                    "description": "A brief description of the development.",
                    "link": "https://example.com/news/1",
                    "source_name": "Example News",
                }
            ],
        }
        response = unittest.mock.MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(payload).encode("utf-8")

        with patch("blog_workflow.urlopen", return_value=response) as request_url:
            articles = fetch_newsdata_articles(
                "Example topic",
                api_key="test-news-key",
                max_items=4,
            )

        self.assertEqual(len(articles), 1)
        self.assertEqual(articles[0].fact, "A recent development")
        self.assertEqual(articles[0].title, "Example News")
        request = request_url.call_args.args[0]
        self.assertIn("newsdata.io/api/1/latest", request.full_url)
        self.assertIn("apikey=test-news-key", request.full_url)
        self.assertIn("size=4", request.full_url)

    def test_newsdata_fetch_requires_an_api_key(self):
        with patch.dict(os.environ, {"NEWSDATA_API_KEY": ""}, clear=False):
            with self.assertRaisesRegex(RuntimeError, "NEWSDATA_API_KEY"):
                fetch_newsdata_articles("Example topic", api_key="")

    def test_news_research_is_combined_with_web_research(self):
        news = [
            ResearchFact(
                "Recent news fact",
                "Recent evidence",
                "News Source",
                "https://news.example.com/article",
            ),
            ResearchFact(
                "Second recent news fact",
                "Second recent evidence",
                "Another News Source",
                "https://news.example.com/article-2",
            ),
        ]
        web = [
            ResearchFact(
                f"Reference fact {index}",
                f"Reference evidence {index}",
                f"Reference source {index}",
                f"https://reference.example.com/{index}",
            )
            for index in range(1, 5)
        ]

        combined = merge_news_research(Research(facts=web), news)

        self.assertEqual(len(combined.facts), 4)
        self.assertEqual(combined.facts[0].title, "News Source")
        self.assertEqual(combined.facts[1].title, "Another News Source")
        self.assertEqual(combined.facts[2].url, "https://reference.example.com/1")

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

    def test_make_html_includes_review_fallback_notice(self):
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
        page = make_html(
            "Example",
            "An article.",
            ["gardening"],
            research,
            "header.png",
            review_notice="Automated review fallback after 3 revision attempts.",
        )
        self.assertIn("Review note:", page)
        self.assertIn("Automated review fallback", page)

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
        self.assertIn("Preserve the meaning of the numbered research records", prompt)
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
        self.assertIn("citation-to-evidence mapping", prompt)
        self.assertIn("cite each relevant record immediately", prompt)
        self.assertIn("do not demand new evidence", prompt)
        self.assertIn("do not reject solely to suggest", prompt)

    def test_citation_repair_prompt_preserves_numbered_evidence_mapping(self):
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
        with patch(
            "blog_workflow.ask_json",
            return_value={"title": "A Title", "markdown": "A revised [1] [2] [3] [4]"},
        ) as ask:
            repair_citation_placement(
                object(),
                "Topic",
                "Brief",
                research,
                title="A Title",
                markdown="An original draft",
                feedback="[3] belongs after the heat-wave claim.",
            )

        prompt = ask.call_args.kwargs["prompt"]
        self.assertIn("smallest", prompt)
        self.assertIn("Do not rewrite unrelated paragraphs", prompt)
        self.assertIn("[1] supports only the [1] research record", prompt)
        self.assertIn("remove or soften that claim", prompt)

    def test_citation_placement_feedback_is_hardened_for_the_writer(self):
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
            patch(
                "blog_workflow.review_draft",
                side_effect=[
                    (
                        False,
                        "Add citations immediately after the introductory claim.",
                    ),
                    (True, ""),
                ],
            ),
            patch(
                "blog_workflow.repair_citation_placement",
                return_value=("Revised title", "Revised [1] [2] [3] [4]"),
            ) as repair,
        ):
            title, markdown, feedback = pass_review_gate(
                object(),
                stage="content_verifier",
                topic="Topic",
                brief="Brief",
                research=research,
                title="Title",
                markdown="Draft [1] [2] [3] [4]",
            )

        repair_feedback = repair.call_args.kwargs["feedback"]
        self.assertIn("immediately after the claim", repair_feedback)
        self.assertIn("Do not move citations", repair_feedback)
        self.assertEqual(title, "Revised title")
        self.assertIn("[4]", markdown)
        self.assertIsNone(feedback)

    def test_review_gate_proceeds_after_three_revisions(self):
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
        ):
            title, markdown, feedback = pass_review_gate(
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
        self.assertEqual(title, "Title 3")
        self.assertEqual(markdown, "Draft 3 [1] [2] [3] [4]")
        self.assertEqual(feedback, "Revise")


if __name__ == "__main__":
    unittest.main()
