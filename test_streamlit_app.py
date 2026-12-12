import base64
import io
import os
import time
import unittest
from zipfile import ZipFile
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

from app import (
    _build_download_archive,
    _build_download_filename,
    _format_openai_error,
    _topic_validation_error,
)
from blog_workflow import ContentModerationError, GeneratedPost


class StreamlitAppTests(unittest.TestCase):
    @staticmethod
    def _generated_post(
        *,
        title="Example",
        html="<html></html>",
        header_image=b"image",
        markdown="# Example",
    ):
        return GeneratedPost(
            title=title,
            markdown=markdown,
            header_image=header_image,
            html=html,
            metadata={"title": title, "tags": [], "sources": []},
        )

    def test_missing_model_request_scope_has_actionable_error(self):
        error = unittest.mock.Mock(
            code=None,
            body={"error": {"code": "missing_scope"}},
        )

        message = _format_openai_error(error, "Could not prepare clarifying questions")

        self.assertIn("missing the `model.request` permission", message)
        self.assertIn("organization and project roles", message)

    def test_flagged_topic_is_rejected_before_clarification(self):
        with (
            patch.dict(
                os.environ,
                {"OPENAI_API_KEY": "test-key", "PYTHON_DOTENV_DISABLED": "true"},
            ),
            patch(
                "blog_workflow.ensure_content_allowed",
                side_effect=ContentModerationError(),
            ) as moderation,
            patch("blog_workflow.clarification_questions") as clarifier,
        ):
            app = AppTest.from_file("app.py")
            app.session_state["app_started"] = True
            app.run()
            app.text_input(key="blog_topic").set_value("A harmful topic").run()
            app.button(key="start_clarification").click().run()

        moderation.assert_called_once()
        clarifier.assert_not_called()
        self.assertIn("This isn't content we can generate", app.error[0].value)
        self.assertEqual(len(app.exception), 0)

    def test_gibberish_topic_is_rejected_before_api_calls(self):
        with (
            patch.dict(
                os.environ,
                {"OPENAI_API_KEY": "test-key", "PYTHON_DOTENV_DISABLED": "true"},
            ),
            patch("blog_workflow.ensure_content_allowed") as moderation,
            patch("blog_workflow.clarification_questions") as clarifier,
        ):
            app = AppTest.from_file("app.py")
            app.session_state["app_started"] = True
            app.run()
            app.text_input(key="blog_topic").set_value("asdfghjkl").run()
            app.button(key="start_clarification").click().run()

        moderation.assert_not_called()
        clarifier.assert_not_called()
        self.assertIn("doesn't seem to make sense", app.error[0].value)
        self.assertNotIn("_rate_limit_clarification", app.session_state)
        self.assertEqual(len(app.exception), 0)

    def test_topic_validation_allows_short_and_specialist_topics(self):
        self.assertIsNone(_topic_validation_error("AI"))
        self.assertIsNone(_topic_validation_error("3D printing"))
        self.assertIsNone(_topic_validation_error("Rhythms and crypts"))
        self.assertIsNotNone(_topic_validation_error("12345"))
        self.assertIsNotNone(_topic_validation_error("asdfghjkl"))

    def test_topic_clarification_is_limited_per_session(self):
        with (
            patch.dict(
                os.environ,
                {"OPENAI_API_KEY": "test-key", "PYTHON_DOTENV_DISABLED": "true"},
            ),
            patch("blog_workflow.ensure_content_allowed"),
            patch("blog_workflow.clarification_questions", return_value=[]) as clarifier,
        ):
            app = AppTest.from_file("app.py")
            app.session_state["app_started"] = True
            app.session_state["blog_topic"] = "Example topic"
            app.session_state["_rate_limit_clarification"] = [
                time.monotonic()
            ] * 5
            app.run()
            app.button(key="start_clarification").click().run()

            self.assertEqual(clarifier.call_count, 0)
            self.assertIn("Rate limit reached", app.warning[0].value)

            app.session_state["_rate_limit_clarification"] = [
                time.monotonic() - 3601
            ] * 5
            app.button(key="start_clarification").click().run()

        clarifier.assert_called_once()
        self.assertEqual(len(app.exception), 0)

    def test_article_generation_is_limited_per_session(self):
        with (
            patch.dict(
                os.environ,
                {"OPENAI_API_KEY": "test-key", "PYTHON_DOTENV_DISABLED": "true"},
            ),
            patch("blog_workflow.generate_post") as workflow,
        ):
            app = AppTest.from_file("app.py")
            app.session_state["app_started"] = True
            app.session_state["blog_topic"] = "Example topic"
            app.session_state["clarification_questions"] = []
            app.session_state["clarification_topic"] = "Example topic"
            app.session_state["_rate_limit_generation"] = [
                time.monotonic()
            ] * 3
            app.run()
            app.button(key="generate_article").click().run()

        workflow.assert_not_called()
        self.assertIn("Rate limit reached", app.warning[0].value)
        self.assertEqual(len(app.exception), 0)

    def test_app_shows_welcome_before_blog_inputs(self):
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "", "PYTHON_DOTENV_DISABLED": "true"},
        ):
            app = AppTest.from_file("app.py").run()

        self.assertEqual(len(app.exception), 0)
        self.assertEqual(app.title[0].value, "Welcome to Blog Generator")
        self.assertIn("Understood", [button.label for button in app.button])
        self.assertEqual(len(app.text_input), 0)

    def test_instructions_navigation_returns_to_existing_blog_state(self):
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "", "PYTHON_DOTENV_DISABLED": "true"},
        ):
            app = AppTest.from_file("app.py").run()
            app.button(key="welcome_understood").click().run()
            app.text_input(key="blog_topic").set_value("A saved topic").run()
            app.session_state["clarification_questions"] = ["Who is the audience?"]
            app.session_state["clarification_topic"] = "A saved topic"
            app.run()
            app.text_area(key="clarification_answer_0").set_value(
                "Gardeners"
            ).run()
            app.button(key="nav_instructions").click().run()

            self.assertEqual(app.title[0].value, "How to use Blog Generator")
            self.assertIn(
                "Blog Generator App",
                [button.label for button in app.button],
            )
            app.button(key="nav_generator").click().run()

        self.assertEqual(app.text_input(key="blog_topic").value, "A saved topic")
        self.assertEqual(
            app.text_area(key="clarification_answer_0").value,
            "Gardeners",
        )
        self.assertEqual(app.title[0].value, "Blog Generator")
        self.assertEqual(len(app.exception), 0)

    def test_understood_opens_the_existing_blog_generator(self):
        with (
            patch.dict(
                os.environ,
                {"OPENAI_API_KEY": "", "PYTHON_DOTENV_DISABLED": "true"},
            ),
            patch("app.load_dotenv"),
        ):
            app = AppTest.from_file("app.py").run()
            app.button(key="welcome_understood").click().run()

        self.assertEqual(app.title[0].value, "Blog Generator")
        self.assertNotIn(
            "Output directory",
            [element.label for element in app.text_input],
        )
        self.assertIn(
            "Set `OPENAI_API_KEY`",
            "\n".join(element.value for element in app.info),
        )
        self.assertTrue(app.get("download_button")[0].disabled)

    def test_clarification_answers_are_sent_to_the_workflow(self):
        with (
            patch.dict(
                os.environ,
                {"OPENAI_API_KEY": "test-key", "PYTHON_DOTENV_DISABLED": "true"},
            ),
            patch("blog_workflow.ensure_content_allowed"),
            patch(
                "blog_workflow.clarification_questions",
                side_effect=[
                    ["Who is the audience?"],
                    ["What tone should the article use?"],
                ],
            ) as clarifier,
            patch(
                "blog_workflow.generate_post",
                side_effect=RuntimeError("Expected test failure"),
            ) as workflow,
        ):
            app = AppTest.from_file("app.py")
            app.session_state["app_started"] = True
            app.run()
            app.text_input(key="blog_topic").set_value("Example topic").run()
            app.button(key="start_clarification").click().run()
            app.text_area(key="clarification_answer_0").set_value(
                "Software developers"
            ).run()
            app.text_input(key="blog_topic").set_value("A different topic").run()
            app.button(key="start_clarification").click().run()
            self.assertEqual(app.text_area[0].value, "")
            app.text_area(key="clarification_answer_0").set_value(
                "Conversational"
            ).run()
            app.button(key="generate_article").click().run()

        self.assertEqual(clarifier.call_count, 2)
        workflow.assert_called_once()
        self.assertEqual(workflow.call_args.args, ("A different topic",))
        self.assertEqual(
            workflow.call_args.kwargs["brief"],
            "Q: What tone should the article use?\nA: Conversational",
        )
        self.assertEqual(len(app.exception), 0)
        self.assertIn("Expected test failure", app.error[0].value)

    def test_reset_clears_topic_and_entered_api_key(self):
        with (
            patch.dict(
                os.environ,
                {"OPENAI_API_KEY": "", "PYTHON_DOTENV_DISABLED": "true"},
            ),
            patch("app.load_dotenv"),
        ):
            app = AppTest.from_file("app.py")
            app.session_state["app_started"] = True
            app.session_state["clarification_questions"] = ["Who is the audience?"]
            app.session_state["clarification_topic"] = "Example topic"
            app.run()
            app.text_input(key="blog_topic").set_value("Example topic").run()
            app.text_input(key="openai_api_key").set_value("test-key").run()
            app.text_area(key="clarification_answer_0").set_value("Developers").run()
            app.session_state["generated_post"] = self._generated_post()
            app.button(key="reset_app").click().run()

        self.assertEqual(app.text_input(key="blog_topic").value, "")
        self.assertEqual(app.text_input(key="openai_api_key").value, "")
        self.assertNotIn("clarification_questions", app.session_state)
        self.assertNotIn("clarification_answer_0", app.session_state)
        self.assertNotIn("generated_post", app.session_state)
        self.assertEqual(len(app.exception), 0)

    def test_download_archive_contains_only_page_and_header_image(self):
        post = self._generated_post()
        archive_data = _build_download_archive(post)

        with ZipFile(io.BytesIO(archive_data)) as archive:
            self.assertEqual(
                set(archive.namelist()),
                {"index.html", "header.png"},
            )
            self.assertEqual(archive.read("index.html"), b"<html></html>")
            self.assertEqual(archive.read("header.png"), b"image")

    def test_download_filename_uses_a_safe_slug_of_the_article_title(self):
        post = self._generated_post(title="A Garden Blog: Tips & Tricks")
        filename = _build_download_filename(post)

        self.assertEqual(filename, "a-garden-blog-tips-tricks.zip")

    def test_sidebar_download_uses_article_kept_in_session_memory(self):
        image_data = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
            "/x8AAwMCAO+/pWQAAAAASUVORK5CYII="
        )
        with (
            patch.dict(
                os.environ,
                {"OPENAI_API_KEY": "", "PYTHON_DOTENV_DISABLED": "true"},
            ),
            patch("app.load_dotenv"),
        ):
            app = AppTest.from_file("app.py")
            app.session_state["app_started"] = True
            app.session_state["blog_topic"] = "Example topic"
            app.session_state["generated_post"] = self._generated_post(
                header_image=image_data
            )
            app.session_state["generated_topic"] = "Example topic"
            app.run(timeout=10)

        self.assertFalse(app.get("download_button")[0].disabled)
        self.assertIn(
            "posts are not stored by the app",
            "\n".join(element.value for element in app.info),
        )
        self.assertEqual(len(app.exception), 0)


if __name__ == "__main__":
    unittest.main()
