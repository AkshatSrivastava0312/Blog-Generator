"""Streamlit frontend for the AI-assisted blog workflow."""

from __future__ import annotations

import io
import math
import os
import re
import time
import zipfile

import streamlit as st
from dotenv import load_dotenv
from openai import OpenAI, OpenAIError
from streamlit.errors import StreamlitSecretNotFoundError

from blog_workflow import (
    ContentModerationError,
    GeneratedPost,
    build_clarification_brief,
    clarification_questions,
    configure_langsmith_tracing,
    create_traced_openai_client,
    ensure_content_allowed,
    generate_post,
    slugify,
)


_RATE_LIMITS: dict[str, tuple[int, int, str]] = {
    "clarification": (5, 60 * 60, "topic clarifications"),
    "generation": (3, 60 * 60, "article generations"),
}

_TOPIC_VALIDATION_ERROR = (
    "The text doesn't seem to make sense as a blog topic. "
    "Please try framing it in a different way."
)


def _topic_validation_error(topic: str) -> str | None:
    words = re.findall(r"[^\W\d_]+", topic, flags=re.UNICODE)
    letters = "".join(words)
    compact = "".join(character for character in topic if character.isalnum())
    has_short_acronym = (
        len(letters) == 1
        and len(compact) >= 2
        and topic.strip().isupper()
    )
    if len(letters) < 2 and not has_short_acronym:
        return _TOPIC_VALIDATION_ERROR

    normalized_words = [word.casefold() for word in words]
    normalized_letters = "".join(normalized_words)
    if len(normalized_letters) >= 4 and len(set(normalized_letters)) == 1:
        return _TOPIC_VALIDATION_ERROR
    if len(normalized_words) >= 3 and len(set(normalized_words)) == 1:
        return _TOPIC_VALIDATION_ERROR
    if (
        len(normalized_words) == 1
        and re.fullmatch(r"(.{1,3})\1{2,}", normalized_words[0])
    ):
        return _TOPIC_VALIDATION_ERROR
    if len(normalized_words) == 1 and normalized_words[0] in {
        "qwertyuiop",
        "asdfghjkl",
        "zxcvbnm",
    }:
        return _TOPIC_VALIDATION_ERROR

    for word in words:
        if not word.isascii() or len(word) < 6:
            continue
        normalized_word = word.casefold()
        if not any(character in "aeiouy" for character in normalized_word):
            return _TOPIC_VALIDATION_ERROR

        consonant_run = 0
        for character in normalized_word:
            if character in "aeiouy":
                consonant_run = 0
            else:
                consonant_run += 1
                if consonant_run >= 6:
                    return _TOPIC_VALIDATION_ERROR

    return None


def _allow_rate_limited_action(action: str) -> bool:
    limit, window_seconds, label = _RATE_LIMITS[action]
    now = time.monotonic()
    state_key = f"_rate_limit_{action}"
    timestamps = [
        timestamp
        for timestamp in st.session_state.get(state_key, [])
        if timestamp > now - window_seconds
    ]

    if len(timestamps) >= limit:
        retry_after = max(
            1,
            math.ceil(window_seconds - (now - timestamps[0])),
        )
        st.session_state[state_key] = timestamps
        st.warning(
            f"Rate limit reached: you can make up to {limit} {label} per hour. "
            f"Try again in about {retry_after} seconds."
        )
        return False

    timestamps.append(now)
    st.session_state[state_key] = timestamps
    return True


def _build_download_archive(post: GeneratedPost) -> bytes:
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("index.html", post.html.encode("utf-8"))
        archive.writestr("header.png", post.header_image)
    return archive_buffer.getvalue()


def _build_download_filename(post: GeneratedPost) -> str:
    return f"{slugify(post.title)}.zip"


def _format_openai_error(error: OpenAIError, operation: str) -> str:
    error_code = getattr(error, "code", None)
    if error_code != "missing_scope":
        body = getattr(error, "body", None)
        details = body.get("error") if isinstance(body, dict) else None
        error_code = (
            details.get("code") if isinstance(details, dict) else error_code
        )

    if error_code == "missing_scope":
        return (
            "The OpenAI API key is missing the `model.request` permission. "
            "Use a key with model-request access for this project, and check "
            "that your organization and project roles allow model requests."
        )
    return f"{operation}: {error}"


def _configured_api_key() -> str:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if api_key:
        return api_key
    try:
        secret = st.secrets.get("OPENAI_API_KEY", "")
    except StreamlitSecretNotFoundError:
        return ""
    if not isinstance(secret, str):
        raise TypeError("The OPENAI_API_KEY Streamlit secret must be a string.")
    return secret.strip()


def _reset_app_state() -> None:
    app_state_keys = {
        "blog_topic",
        "include_recent_news",
        "openai_api_key",
        "clarification_questions",
        "clarification_topic",
        "generated_post",
        "generated_topic",
    }
    for key in list(st.session_state):
        if key in app_state_keys or key.startswith(
            ("clarification_answer_", "_saved_generator_input_")
        ):
            del st.session_state[key]


def _render_generated_post(post: GeneratedPost) -> None:
    metadata = post.metadata
    st.success("Your article is ready.")
    if metadata.get("review_fallback"):
        st.warning(
            metadata.get("review_notice")
            or "Review fallback: the article proceeded after 3 revision attempts."
        )
    st.subheader(metadata["title"])
    st.caption(" | ".join(metadata["tags"]))
    st.image(post.header_image, width="stretch")
    st.info(
        "This article is available only in the current app session. Download "
        "the ZIP package to keep a copy; posts are not stored by the app."
    )

    with st.expander("Article preview", expanded=True):
        st.markdown(post.markdown, unsafe_allow_html=False)

    with st.expander("Research sources"):
        for index, source in enumerate(metadata["sources"], start=1):
            st.link_button(f"[{index}] {source['title']}", source["url"])

def _set_app_page(page: str) -> None:
    if page == "instructions":
        input_keys = {
            "blog_topic",
            "include_recent_news",
            "openai_api_key",
        }
        for key in list(st.session_state):
            if key in input_keys or key.startswith("clarification_answer_"):
                st.session_state[f"_saved_generator_input_{key}"] = (
                    st.session_state[key]
                )
    else:
        for key in list(st.session_state):
            if key.startswith("_saved_generator_input_"):
                input_key = key.removeprefix("_saved_generator_input_")
                st.session_state[input_key] = st.session_state.pop(key)
    st.session_state["app_page"] = page


def _render_welcome() -> None:
    st.title("Welcome to Blog Generator")
    st.write(
        "Create a complete blog post in a few simple steps. You choose the "
        "topic, help shape the article, and then review and download the result."
    )
    st.subheader("How it works")
    st.markdown(
        """
        1. Tell us what you would like your blog post to be about.
        2. Answer a few optional questions so the article fits your needs.
        3. Let the app prepare the article, then read it and download it.
        """
    )
    st.caption(
        "You can open **Instructions** in the left navigation for a detailed "
        "walkthrough at any time."
    )
    if st.button("Understood", type="primary", key="welcome_understood"):
        st.session_state["app_started"] = True
        st.session_state["app_page"] = "generator"
        st.rerun()


def _render_instructions() -> None:
    st.title("How to use Blog Generator")
    st.write(
        "Follow these steps to turn an idea into a reviewed blog post. "
        "You can return to the app from the button in the left navigation."
    )

    st.subheader("1. Open the Blog Generator App")
    st.write(
        "Choose **Blog Generator App** in the left navigation whenever you "
        "are ready to continue. If you have already started, your topic, "
        "answers, and generated article will still be there."
    )

    st.subheader("2. Enter your topic")
    st.write(
        "In the box asking what the blog post should be about, write the "
        "subject you want the article to cover. A short, clear idea is enough. "
        "For example, you could enter “How community gardens help cities.” "
        "You can make the topic more specific if you already know who the "
        "article is for or what you want readers to learn."
    )

    st.subheader("3. Start shaping the article")
    st.write(
        "Select **Start: clarify the topic**. The app may take a short time to "
        "prepare. If it has questions that could make the article more useful, "
        "they will appear below the topic."
    )
    st.write(
        "If no questions appear, that is fine—the app has enough information "
        "to continue with the topic you entered."
    )

    st.subheader("4. Answer any questions")
    st.write(
        "Answer the questions in your own words. These may ask who should read "
        "the article, which part of the subject to focus on, or what style you "
        "prefer. Your answers help tailor the article. If a question does not "
        "apply, you can leave it blank."
    )

    st.subheader("5. Create the article")
    st.write(
        "Select **Generate and review article** when you are ready. The app "
        "will research the subject, write and review a draft, and prepare a "
        "header image and a web page. This can take a few minutes. A progress "
        "message will let you know what is happening, so please wait for it to "
        "finish before starting another article."
    )

    st.subheader("6. Read and download your result")
    st.write(
        "When the article is ready, its title, tags, header image, and article "
        "text will appear on the page. Open **Article preview** to read it. "
        "Open **Research sources** to see the links used while preparing it. "
        "Use **Download article package** in the left sidebar to save a ZIP "
        "file named after the article title, containing the web page and its "
        "header image."
    )

    st.subheader("7. Save your article or start another one")
    st.write(
        "The app keeps the article only for your current session. Download the "
        "ZIP package to keep it. Select **Reset for a new article** when you "
        "want to clear the current topic and begin again."
    )

    st.subheader("A note about access")
    st.write(
        "If the app asks for an OpenAI API key, enter the key supplied by the "
        "person who provided access to this app. It is used only for your "
        "current browser session. If you do not have a key, ask the app owner "
        "for help."
    )


def _render_blog_generator(api_key: str) -> None:
    st.title("Blog Generator")
    st.write(
        "Turn a topic into a researched, reviewed article with a generated "
        "header image and downloadable article package."
    )

    topic = st.text_input(
        "What should the blog post be about?",
        key="blog_topic",
        placeholder="For example: How AI is changing software development",
    ).strip()
    include_recent_news = st.checkbox(
        "Include recent news from NewsData.io "
        "(free plan: past 48 hours)",
        key="include_recent_news",
        help="Uses NEWSDATA_API_KEY to add recent news coverage to the research.",
    )

    start_requested = st.button(
        "Start: clarify the topic",
        type="primary",
        disabled=not topic or not api_key,
        key="start_clarification",
    )
    if start_requested:
        validation_error = _topic_validation_error(topic)
        if validation_error:
            st.error(validation_error)
        elif _allow_rate_limited_action("clarification"):
            for key in list(st.session_state):
                if key.startswith("clarification_answer_"):
                    del st.session_state[key]
            st.session_state.pop("clarification_questions", None)
            st.session_state.pop("clarification_topic", None)
            st.session_state.pop("generated_post", None)
            st.session_state["generated_topic"] = None
            try:
                with st.spinner("Preparing clarifying questions..."):
                    client = create_traced_openai_client(api_key)
                    ensure_content_allowed(client, topic)
                    questions = clarification_questions(client, topic)
            except ContentModerationError as error:
                st.error(str(error))
            except OpenAIError as error:
                st.error(
                    _format_openai_error(
                        error, "Could not prepare clarifying questions"
                    )
                )
            except (RuntimeError, ValueError) as error:
                st.error(f"Could not prepare clarifying questions: {error}")
            else:
                st.session_state["clarification_questions"] = questions
                st.session_state["clarification_topic"] = topic

    if not api_key:
        st.info(
            "Set `OPENAI_API_KEY` in your environment or `.env` file, or enter "
            "it in the sidebar to start."
        )

    questions = st.session_state.get("clarification_questions")
    active_topic = st.session_state.get("clarification_topic")
    if questions is not None and active_topic == topic:
        st.subheader("Shape the brief")
        if questions:
            st.caption("Answer any questions that will help tailor the article.")
        else:
            st.info("No additional clarification is needed for this topic.")

        with st.form("blog_generation_form"):
            answers = [
                st.text_area(question, key=f"clarification_answer_{index}")
                for index, question in enumerate(questions)
            ]
            submitted = st.form_submit_button(
                "Generate and review article",
                type="primary",
                disabled=not api_key,
                key="generate_article",
            )

        if submitted and _allow_rate_limited_action("generation"):
            brief = build_clarification_brief(questions, answers)
            st.session_state.pop("generated_post", None)
            st.session_state["generated_topic"] = None

            try:
                with st.status("Preparing your article...", expanded=True) as status:
                    post = generate_post(
                        topic,
                        brief=brief,
                        include_news=include_recent_news,
                        client=create_traced_openai_client(api_key),
                        progress_callback=lambda message: status.update(
                            label=message
                        ),
                    )
                    status.update(
                        label="Article generated successfully.",
                        state="complete",
                    )
                st.session_state["generated_post"] = post
                st.session_state["generated_topic"] = topic
            except ContentModerationError as error:
                status.update(label="The workflow stopped.", state="error")
                st.error(str(error))
            except OpenAIError as error:
                status.update(label="The workflow failed.", state="error")
                st.error(_format_openai_error(error, "An OpenAI API request failed"))
            except (RuntimeError, ValueError) as error:
                status.update(label="The workflow failed.", state="error")
                st.error(f"Could not generate the article: {error}")

    post = st.session_state.get("generated_post")
    has_current_article = bool(
        post and st.session_state.get("generated_topic") == topic
    )
    with st.sidebar:
        st.download_button(
            "Download article package",
            data=_build_download_archive(post) if has_current_article else b"",
            file_name=(
                _build_download_filename(post) if has_current_article
                else "blog-post.zip"
            ),
            mime="application/zip",
            disabled=not has_current_article,
            key="download_article_package",
        )

    if has_current_article:
        _render_generated_post(post)

    st.button(
        "Reset for a new article",
        on_click=_reset_app_state,
        key="reset_app",
    )


def _render_footer() -> None:
    st.markdown(
        """
        <style>
        [data-testid="stMain"] .block-container {
            padding-bottom: 4.5rem;
        }
        #blog-generator-footer {
            position: fixed;
            bottom: 0;
            left: 0;
            z-index: 999;
            width: 100%;
            padding: 0.75rem 1rem;
            background: var(--background-color);
            border-top: 1px solid var(--secondary-background-color);
            color: var(--text-color);
            text-align: center;
        }
        #blog-generator-footer p {
            margin: 0;
        }
        </style>
        <div id="blog-generator-footer">
            © Akshat Srivastava ·
            <a href="https://www.linkedin.com/in/akshat-srivastava-408048185/"
               target="_blank" rel="noopener noreferrer">LinkedIn</a> ·
            <a href="https://github.com/akshatsrivastava0312"
               target="_blank" rel="noopener noreferrer">GitHub</a> ·
            <a href="mailto:akshat.srivastava0312@gmail.com">Email</a>
        </div>
        """,
        unsafe_allow_html=True,
    )


def main() -> None:
    st.set_page_config(
        page_title="Blog Generator",
        page_icon=":material/edit_note:",
        layout="wide",
    )
    st.markdown(
        """
        <style>
        [data-testid="stAppDeployButton"] {
            display: none;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    load_dotenv(override=True)
    configure_langsmith_tracing()

    if "app_started" not in st.session_state:
        st.session_state["app_started"] = False
    if "app_page" not in st.session_state:
        st.session_state["app_page"] = (
            "generator" if st.session_state["app_started"] else "welcome"
        )

    api_key = ""
    with st.sidebar:
        st.header("Navigation")
        if st.session_state["app_page"] == "instructions":
            st.button(
                "Blog Generator App",
                on_click=_set_app_page,
                args=("generator",),
                key="nav_generator",
                width="stretch",
            )
        else:
            st.button(
                "App Instructions",
                on_click=_set_app_page,
                args=("instructions",),
                key="nav_instructions",
                width="stretch",
            )

        if st.session_state["app_started"]:
            st.divider()
            st.header("Settings")
            api_key = _configured_api_key()
            if api_key:
                st.success("Application is up and running. You are good to go!")
            else:
                api_key = st.text_input(
                    "OpenAI API key",
                    type="password",
                    help="Used only for this Streamlit session.",
                    key="openai_api_key",
                ).strip()

    if st.session_state["app_page"] == "instructions":
        _render_instructions()
    elif not st.session_state["app_started"]:
        _render_welcome()
    else:
        _render_blog_generator(api_key)

    _render_footer()


if __name__ == "__main__":
    main()
