"""Interactive AI-assisted blog publishing workflow."""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from json import JSONDecodeError
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from dotenv import load_dotenv
from openai import OpenAI, OpenAIError
from langsmith.wrappers import wrap_openai

TEXT_MODEL = "gpt-6-luna"
IMAGE_MODEL = "gpt-image-2.5-flare"
MODERATION_MODEL = "omni-moderation-latest"
MAX_REVISION_ATTEMPTS = 3
CONTENT_REJECTION_MESSAGE = (
    "This isn't content we can generate. Please choose a different topic "
    "that doesn't promote harm or unsafe behavior."
)


class ContentModerationError(RuntimeError):
    """Raised when a requested blog topic is flagged by content moderation."""

    def __init__(self) -> None:
        super().__init__(CONTENT_REJECTION_MESSAGE)


def configure_langsmith_tracing() -> None:
    load_dotenv(override=True)
    api_key = os.getenv("LANGSMITH_API_KEY", "").strip()
    placeholder = "replace-with-new-langsmith-api-key"
    tracing_requested = os.getenv("LANGSMITH_TRACING", "").strip().lower() in {
        "true",
        "1",
        "yes",
    }
    if api_key and api_key != placeholder:
        os.environ.setdefault("LANGSMITH_TRACING", "true")
        os.environ.setdefault("LANGCHAIN_TRACING_V2", "true")
        os.environ.setdefault("LANGSMITH_PROJECT", "Blog-Generator")
    elif tracing_requested:
        os.environ["LANGSMITH_TRACING"] = "false"
        os.environ["LANGCHAIN_TRACING_V2"] = "false"


def create_traced_openai_client(api_key: str | None = None) -> OpenAI:
    configure_langsmith_tracing()
    client = OpenAI(api_key=api_key) if api_key else OpenAI()
    if os.getenv("LANGSMITH_TRACING", "").strip().lower() in {
        "true",
        "1",
        "yes",
    }:
        return wrap_openai(client)
    return client


@dataclass(frozen=True)
class ResearchFact:
    fact: str
    excerpt: str
    title: str
    url: str


@dataclass(frozen=True)
class Research:
    facts: list[ResearchFact]


@dataclass(frozen=True)
class GeneratedPost:
    title: str
    markdown: str
    header_image: bytes
    html: str
    metadata: dict[str, Any]


def ensure_content_allowed(
    client: OpenAI, topic: str, brief: str | None = None
) -> None:
    moderation_input = f"Blog topic: {topic.strip()}"
    if brief:
        moderation_input += f"\nClarifications: {brief.strip()}"

    response = client.moderations.create(
        model=MODERATION_MODEL,
        input=moderation_input,
    )
    if not response.results:
        raise RuntimeError("The moderation API returned no results.")
    if any(result.flagged for result in response.results):
        raise ContentModerationError()


def ask_json(
    client: OpenAI,
    *,
    name: str,
    schema: dict[str, Any],
    prompt: str,
    tools: list[dict[str, Any]] | None = None,
    max_tool_calls: int | None = None,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        "model": TEXT_MODEL,
        "input": prompt,
        "text": {
            "format": {
                "type": "json_schema",
                "name": name,
                "strict": True,
                "schema": schema,
            }
        },
    }
    if tools is not None:
        request["tools"] = tools
    if max_tool_calls is not None:
        request["max_tool_calls"] = max_tool_calls

    response = client.responses.create(**request)
    if not response.output_text:
        raise RuntimeError(f"{name} returned an empty response.")
    result = json.loads(response.output_text)
    if not isinstance(result, dict):
        raise RuntimeError(f"{name} returned an invalid response shape.")
    return result


def clarification_questions(client: OpenAI, topic: str) -> list[str]:
    result = ask_json(
        client,
        name="blog_clarifications",
        schema={
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 3,
                }
            },
            "required": ["questions"],
            "additionalProperties": False,
        },
        prompt=(
            "You are the Clarifier Agent. Formulate up to 3 targeted questions "
            "that would materially improve a blog post based on this topic. You may ask about the intended audience, tone, style, scope, or any other aspect of the topic.\n"
            "If the topic is already clear enough, return no questions.\n"
            f"Topic: {topic}"
        ),
    )
    questions = result["questions"]
    if not isinstance(questions, list) or len(questions) > 3:
        raise RuntimeError("Clarifier Agent returned more than 3 questions.")
    if any(not isinstance(question, str) or not question.strip() for question in questions):
        raise RuntimeError("Clarifier Agent returned an empty question.")
    return [question.strip() for question in questions]


def build_clarification_brief(
    questions: list[str], answers: list[str]
) -> str:
    if len(questions) != len(answers):
        raise ValueError("Each clarification question must have one answer.")
    included_answers: list[str] = []
    for question, answer in zip(questions, answers):
        if answer.strip():
            included_answers.append(f"Q: {question}\nA: {answer.strip()}")
    return (
        "\n".join(included_answers)
        if included_answers
        else "No additional clarification."
    )


def clarify_topic(client: OpenAI, topic: str) -> str:
    questions = clarification_questions(client, topic)
    answers: list[str] = []
    for index, question in enumerate(questions, start=1):
        answers.append(input(f"\nClarification {index}/{len(questions)}: {question}\n> "))
    return build_clarification_brief(questions, answers)


def fetch_newsdata_articles(
    topic: str,
    *,
    api_key: str | None = None,
    max_items: int = 4,
    timeout_seconds: int = 15,
) -> list[ResearchFact]:
    """Fetch recent English news from NewsData.io's free-plan latest endpoint."""
    key = (api_key if api_key is not None else os.getenv("NEWSDATA_API_KEY", "")).strip()
    if not key:
        raise RuntimeError(
            "Recent-news research requires NEWSDATA_API_KEY in the environment "
            "or .env file."
        )
    if max_items < 1:
        return []

    query = urlencode(
        {
            "apikey": key,
            "q": topic,
            "language": "en",
            "size": min(max_items, 10),
        }
    )
    request = Request(
        f"https://newsdata.io/api/1/latest?{query}",
        headers={"Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise RuntimeError(
            f"NewsData.io returned HTTP {error.code}. "
            "Verify the free-plan API key and available daily credits."
        ) from error
    except (URLError, TimeoutError) as error:
        raise RuntimeError(
            f"Could not reach NewsData.io: {error}"
        ) from error
    except (JSONDecodeError, UnicodeDecodeError) as error:
        raise RuntimeError(
            "NewsData.io returned an invalid JSON response."
        ) from error

    if not isinstance(payload, dict):
        raise RuntimeError("NewsData.io returned an invalid response shape.")
    if payload.get("status") != "success":
        message = payload.get("message")
        raise RuntimeError(
            f"NewsData.io could not complete the news request"
            f"{': ' + str(message) if message else '.'}"
        )

    raw_articles = payload.get("results")
    if not isinstance(raw_articles, list):
        raise RuntimeError("NewsData.io returned no usable news results.")

    articles: list[ResearchFact] = []
    seen_urls: set[str] = set()
    for item in raw_articles:
        if not isinstance(item, dict):
            continue
        title = item.get("title")
        url = item.get("link")
        if not isinstance(title, str) or not title.strip():
            continue
        if not isinstance(url, str):
            continue
        parsed_url = urlparse(url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
            continue
        normalized_url = url.strip()
        if normalized_url in seen_urls:
            continue

        excerpt = item.get("description") or item.get("content") or item.get("title")
        if not isinstance(excerpt, str) or not excerpt.strip():
            excerpt = title.strip()
        source_name = item.get("source_name") or item.get("source_id") or "NewsData.io"
        if not isinstance(source_name, str) or not source_name.strip():
            source_name = "NewsData.io"

        articles.append(
            ResearchFact(
                fact=title.strip(),
                excerpt=excerpt.strip(),
                title=source_name.strip(),
                url=normalized_url,
            )
        )
        seen_urls.add(normalized_url)
        if len(articles) == max_items:
            break

    if not articles:
        raise RuntimeError(
            "NewsData.io returned no recent English news articles for this topic "
            "within the free-plan coverage window."
        )
    return articles


def merge_news_research(
    web_research: Research,
    news_articles: list[ResearchFact],
) -> Research:
    """Combine up to two current-news items with four-source web research."""
    facts: list[ResearchFact] = []
    seen_urls: set[str] = set()
    for fact in news_articles[:2] + web_research.facts:
        if fact.url in seen_urls:
            continue
        facts.append(fact)
        seen_urls.add(fact.url)
        if len(facts) == 4:
            break
    if len(facts) != 4:
        raise RuntimeError(
            "Could not combine NewsData.io and web research into four unique sources."
        )
    return Research(facts=facts)


def research_topic(client: OpenAI, topic: str, brief: str) -> Research:
    result = ask_json(
        client,
        name="blog_research",
        schema={
            "type": "object",
            "properties": {
                "facts": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "fact": {"type": "string"},
                            "excerpt": {"type": "string"},
                            "title": {"type": "string"},
                            "url": {"type": "string"},
                        },
                        "required": ["fact", "excerpt", "title", "url"],
                        "additionalProperties": False,
                    },
                    "minItems": 4,
                    "maxItems": 4,
                }
            },
            "required": ["facts"],
            "additionalProperties": False,
        },
        prompt=(
            "You are the Researcher Agent. Research the topic using web search. "
            "Return exactly 4 concise, useful facts, each verified against a "
            "credible source. For each fact include that source's exact title "
            "and URL, plus a short paraphrase of the relevant supporting passage "
            "as an evidence excerpt. Prefer concrete findings, named examples, "
            "or measured results when the sources provide them; do not invent "
            "numbers or imply that a source proves more than it does. Do not "
            "invent citations or copy long passages verbatim. Prefer primary "
            "or authoritative sources and avoid repeating the same source.\n"
            f"Topic: {topic}\nBrief: {brief}"
        ),
        tools=[{"type": "web_search"}],
        max_tool_calls=2,
    )
    raw_facts = result["facts"]
    if not isinstance(raw_facts, list) or len(raw_facts) != 4:
        raise RuntimeError("Researcher Agent must return exactly 4 cited facts.")

    facts: list[ResearchFact] = []
    for item in raw_facts:
        if not isinstance(item, dict):
            raise RuntimeError("Researcher Agent returned an invalid fact.")
        fact = item.get("fact")
        excerpt = item.get("excerpt")
        title = item.get("title")
        url = item.get("url")
        parsed_url = urlparse(url) if isinstance(url, str) else None
        if (
            not isinstance(fact, str)
            or not fact.strip()
            or not isinstance(excerpt, str)
            or not excerpt.strip()
            or not isinstance(title, str)
            or not title.strip()
            or parsed_url is None
            or parsed_url.scheme not in {"http", "https"}
            or not parsed_url.netloc
        ):
            raise RuntimeError("Researcher Agent returned an invalid fact citation.")
        facts.append(
            ResearchFact(
                fact=fact.strip(),
                excerpt=excerpt.strip(),
                title=title.strip(),
                url=url.strip(),
            )
        )
    return Research(facts=facts)


def render_facts(research: Research) -> str:
    return "\n".join(
        f"[{index}] {fact.fact} (Evidence excerpt: {fact.excerpt}) "
        f"(Source: {fact.title} - {fact.url})"
        for index, fact in enumerate(research.facts, start=1)
    )


def write_draft(
    client: OpenAI,
    topic: str,
    brief: str,
    research: Research,
    *,
    previous_draft: str | None = None,
    feedback: str | None = None,
) -> tuple[str, str]:
    result = ask_json(
        client,
        name="blog_draft",
        schema={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "markdown": {"type": "string"},
            },
            "required": ["title", "markdown"],
            "additionalProperties": False,
        },
        prompt=(
            "You are the Writer Agent. Write an original, useful, well-structured "
            "Markdown blog post based on the topic, brief, and cited research. "
            "Honor the audience and tone in the brief, explain technical terms "
            "in plain language, and connect sections with natural transitions. "
            "Use the supplied citations inline as [1] through [4], placing each "
            "marker immediately after the claim it supports. Integrate research "
            "as specific paraphrased examples or findings, and do not make broad "
            "claims the supplied evidence does not establish. Do not invent "
            "statistics or use quotation marks for paraphrased excerpts. On "
            "revision, address each actionable point in the feedback without "
            "adding unsupported claims. Citation markers must stay beside the "
            "exact sentence or clause that uses the corresponding evidence; do "
            "not move a marker to a later paragraph or collect citations at the "
            "end of a section. On a citation-placement rejection, revise the "
            "original claim sentence itself so the required marker appears "
            "immediately afterward. Preserve the meaning of the numbered research "
            "records: [1] may support only fact [1], [2] only fact [2], and so "
            "on. Do not attach a marker to a combined claim unless that same "
            "source record explicitly supports every part of the claim. Return "
            "a concise title and the complete "
            "post body (do not include a duplicate title heading).\n"
            f"Topic: {topic}\nBrief and clarifications: {brief}\n"
            f"Verified research:\n{render_facts(research)}\n"
            f"Previous draft:\n{previous_draft or 'None'}\n"
            f"Revision feedback:\n{feedback or 'None'}"
        ),
    )
    title = result.get("title")
    markdown = result.get("markdown")
    if (
        not isinstance(title, str)
        or not title.strip()
        or not isinstance(markdown, str)
        or not markdown.strip()
    ):
        raise RuntimeError("Writer Agent returned an empty title or article.")
    return title.strip(), markdown.strip()


def repair_citation_placement(
    client: OpenAI,
    topic: str,
    brief: str,
    research: Research,
    *,
    title: str,
    markdown: str,
    feedback: str,
) -> tuple[str, str]:
    """Rewrite only citation placement and unsupported citation mappings."""
    result = ask_json(
        client,
        name="blog_citation_repair",
        schema={
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "markdown": {"type": "string"},
            },
            "required": ["title", "markdown"],
            "additionalProperties": False,
        },
        prompt=(
            "You are a citation-placement repair agent. Make only the smallest "
            "prose changes needed to correct the citation mapping in the draft. "
            "Do not rewrite unrelated paragraphs, add new facts, or change the "
            "article structure. Split a combined claim into separate claims when "
            "needed, and place each marker immediately after the exact claim "
            "supported by that numbered research record.\n"
            "Citation rule: [1] supports only the [1] research record, [2] only "
            "the [2] record, and so on. If one record does not support a claim, "
            "remove or soften that claim rather than attaching the wrong marker.\n"
            f"Topic: {topic}\nBrief and clarifications: {brief}\n"
            f"Title: {title}\n"
            f"Current draft:\n{markdown}\n"
            f"Research records:\n{render_facts(research)}\n"
            f"Verifier feedback:\n{feedback}\n"
            "Return the existing title unless it is factually invalid, and return "
            "the complete Markdown article with corrected citation placement."
        ),
    )
    repaired_title = result.get("title")
    repaired_markdown = result.get("markdown")
    if (
        not isinstance(repaired_title, str)
        or not repaired_title.strip()
        or not isinstance(repaired_markdown, str)
        or not repaired_markdown.strip()
    ):
        raise RuntimeError("Citation repair returned an empty title or article.")
    return repaired_title.strip(), repaired_markdown.strip()


def apply_requested_citation_placement(
    markdown: str,
    feedback: str,
) -> str:
    """Apply explicit verifier sentence-location instructions without rewriting prose."""
    requested = re.findall(
        r"\b(?:Add|add)\s+(?:citation\s*)?\[(\d+)\]\s+(?:to\s+(?:the\s+)?"
        r"sentence\s+about\s+|after\s+(?:the\s+)?)([^.;]+)",
        feedback,
    )
    if not requested:
        return markdown

    repaired = markdown
    for citation_number, description in requested:
        marker = f"[{citation_number}]"

        words = {
            word.casefold()
            for word in re.findall(r"[^\W\d_]+", description, flags=re.UNICODE)
            if len(word) >= 4
        }
        if not words:
            continue

        sentence_pattern = re.compile(r"[^.!?\n]+(?:[.!?](?:\s|$)|\n|$)")
        best_match = None
        best_score = 0
        for match in sentence_pattern.finditer(repaired):
            sentence = match.group(0).strip()
            sentence_words = {
                word.casefold()
                for word in re.findall(r"[^\W\d_]+", sentence, flags=re.UNICODE)
                if len(word) >= 4
            }
            score = len(words & sentence_words)
            if score > best_score:
                best_match = match
                best_score = score

        if best_match is None or best_score == 0:
            continue

        sentence = best_match.group(0).rstrip()
        trailing_newline = "\n" if sentence.endswith("\n") else ""
        sentence = sentence.rstrip("\n")
        terminal = re.search(r"[.!?]$", sentence)
        if terminal:
            updated_sentence = (
                sentence[:terminal.start()]
                + " "
                + marker
                + sentence[terminal.start():]
            )
        else:
            updated_sentence = f"{sentence} {marker}"
        updated_sentence += trailing_newline
        repaired = repaired[:best_match.start()] + updated_sentence + repaired[best_match.end():]

    return repaired


def review_draft(
    client: OpenAI,
    *,
    stage: str,
    title: str,
    markdown: str,
    research: Research,
) -> tuple[bool, str]:
    result = ask_json(
        client,
        name=f"blog_{stage}_review",
        schema={
            "type": "object",
            "properties": {
                "approved": {"type": "boolean"},
                "feedback": {"type": "string"},
            },
            "required": ["approved", "feedback"],
            "additionalProperties": False,
        },
        prompt=(
            f"You are the {stage.replace('_', ' ').title()} Agent. Review this "
            "draft and return a programmatic approval verdict with concise, "
            "specific, actionable feedback. Check material factual claims "
            "against the supplied research and verify both citation presence and "
            "citation-to-evidence mapping. Match each marker to the numbered "
            "research record it follows: [1] must support the [1] record, [2] "
            "the [2] record, and likewise for [3] and [4]. If a sentence combines "
            "multiple trends, cite each relevant record immediately after its own "
            "claim rather than using one unrelated marker for the combined sentence. "
            "Reject a factual claim "
            "only when you can identify what is unsupported or mismatched and "
            "which research evidence is insufficient; do not demand new evidence "
            "that is not supplied, direct quotations of paraphrased excerpts, or "
            "extra statistics when the sources provide none. For the Content "
            "Verifier, also check whether the language is natural, clear, and "
            "appropriate for the requested audience and tone. For the Editor, "
            "focus on structure, grammar, readability, and consistency. Approve "
            "when the relevant checks pass, and do not reject solely to suggest "
            "optional stylistic improvements.\n"
            f"Title: {title}\nArticle:\n{markdown}\n"
            f"Research sources:\n{render_facts(research)}"
        ),
    )
    approved = result.get("approved")
    feedback = result.get("feedback")
    if not isinstance(approved, bool) or not isinstance(feedback, str):
        raise RuntimeError(f"{stage} Agent returned an invalid review verdict.")
    return approved, feedback


def pass_review_gate(
    client: OpenAI,
    *,
    stage: str,
    topic: str,
    brief: str,
    research: Research,
    title: str,
    markdown: str,
) -> tuple[str, str, str | None]:
    for revision_attempt in range(MAX_REVISION_ATTEMPTS + 1):
        approved, feedback = review_draft(
            client,
            stage=stage,
            title=title,
            markdown=markdown,
            research=research,
        )
        missing_citations = [
            str(index)
            for index in range(1, len(research.facts) + 1)
            if not re.search(rf"(?<!\d)\[{index}\](?!\d)", markdown)
        ]
        if approved and not missing_citations:
            return title, markdown, None
        if approved:
            feedback = (
                "Add inline citations for each researched fact using these "
                f"citation numbers: {', '.join(missing_citations)}."
            )
        elif stage == "content_verifier" and re.search(
            r"citation|cited|cite|inline",
            feedback,
            flags=re.IGNORECASE,
        ):
            feedback = (
                f"{feedback} Revise the exact claim sentence so each disputed "
                "citation appears immediately after the claim it supports. "
                "Do not move citations to a later sentence or add them only at "
                "the end of the paragraph."
            )
        if revision_attempt == MAX_REVISION_ATTEMPTS:
            break
        print(
            f"{stage.replace('_', ' ').title()} requested revision "
            f"{revision_attempt + 1}/{MAX_REVISION_ATTEMPTS}."
        )
        citation_feedback = (
            stage == "content_verifier"
            and re.search(
                r"citation|cited|cite|inline",
                feedback,
                flags=re.IGNORECASE,
            )
        )
        if citation_feedback:
            title, markdown = repair_citation_placement(
                client,
                topic,
                brief,
                research,
                title=title,
                markdown=markdown,
                feedback=feedback,
            )
        else:
            title, markdown = write_draft(
                client,
                topic,
                brief,
                research,
                previous_draft=markdown,
                feedback=feedback,
            )
        markdown = apply_requested_citation_placement(markdown, feedback)
    print(
        f"{stage.replace('_', ' ').title()} was not fully approved after "
        f"{MAX_REVISION_ATTEMPTS} revision attempts. Proceeding with the latest "
        "draft and recording the reviewer feedback."
    )
    return title, markdown, feedback


def generate_header_image(
    client: OpenAI, topic: str, title: str, markdown: str
) -> tuple[str, bytes]:
    result = ask_json(
        client,
        name="blog_image_prompt",
        schema={
            "type": "object",
            "properties": {"prompt": {"type": "string"}},
            "required": ["prompt"],
            "additionalProperties": False,
        },
        prompt=(
            "You are the Image Designer. Create a detailed image-generation "
            "prompt for a tasteful, original landscape blog header image. "
            "Describe visual composition, subject, lighting, and palette. "
            "Do not request text or lettering in the image.\n"
            f"Topic: {topic}\nTitle: {title}\nArticle excerpt:\n{markdown[:1800]}"
        ),
    )
    image_prompt = result.get("prompt")
    if not isinstance(image_prompt, str) or not image_prompt.strip():
        raise RuntimeError("Image Designer returned an empty image prompt.")

    image_response = client.images.generate(
        model=IMAGE_MODEL,
        prompt=image_prompt.strip(),
        size="1536x1024",
        output_format="png",
    )
    if not image_response.data or not image_response.data[0].b64_json:
        raise RuntimeError("Image generation returned no image data.")
    return image_prompt.strip(), base64.b64decode(image_response.data[0].b64_json)


def generate_tags(client: OpenAI, title: str, markdown: str) -> list[str]:
    result = ask_json(
        client,
        name="blog_tags",
        schema={
            "type": "object",
            "properties": {
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 3,
                    "maxItems": 3,
                }
            },
            "required": ["tags"],
            "additionalProperties": False,
        },
        prompt=(
            "You are the Tag Generator. Generate exactly 3 concise, distinct, "
            "high-relevance tags for article categorization. Return tags without "
            "a leading #.\n"
            f"Title: {title}\nArticle:\n{markdown}"
        ),
    )
    tags = result.get("tags")
    if (
        not isinstance(tags, list)
        or len(tags) != 3
        or any(not isinstance(tag, str) or not tag.strip() for tag in tags)
    ):
        raise RuntimeError("Tag Generator must return exactly 3 non-empty tags.")
    return [tag.strip().lstrip("#") for tag in tags]


def markdown_to_html(markdown: str) -> str:
    blocks: list[str] = []
    paragraph: list[str] = []
    list_items: list[str] = []
    list_tag: str | None = None
    code_lines: list[str] = []
    in_code = False

    def flush_paragraph() -> None:
        if paragraph:
            text = "<br>\n".join(paragraph)
            blocks.append(f"<p>{text}</p>")
            paragraph.clear()

    def flush_list() -> None:
        nonlocal list_tag
        if list_items and list_tag:
            blocks.append(f"<{list_tag}>{''.join(list_items)}</{list_tag}>")
        list_items.clear()
        list_tag = None

    for raw_line in markdown.splitlines():
        line = html.escape(raw_line.strip())
        if raw_line.strip().startswith("```"):
            flush_paragraph()
            flush_list()
            if in_code:
                code = "\n".join(code_lines)
                blocks.append(f"<pre><code>{code}</code></pre>")
                code_lines.clear()
            in_code = not in_code
            continue
        if in_code:
            code_lines.append(html.escape(raw_line))
            continue
        if not line:
            flush_paragraph()
            flush_list()
            continue
        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading:
            flush_paragraph()
            flush_list()
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{heading.group(2)}</h{level}>")
            continue
        item = re.match(r"^\s*[-*+]\s+(.+)$", line)
        if item:
            flush_paragraph()
            if list_tag != "ul":
                flush_list()
                list_tag = "ul"
            list_items.append(f"<li>{item.group(1)}</li>")
            continue
        item = re.match(r"^\s*\d+[.)]\s+(.+)$", line)
        if item:
            flush_paragraph()
            if list_tag != "ol":
                flush_list()
                list_tag = "ol"
            list_items.append(f"<li>{item.group(1)}</li>")
            continue
        flush_list()
        paragraph.append(line)
    flush_paragraph()
    flush_list()
    if in_code:
        code = "\n".join(code_lines)
        blocks.append(f"<pre><code>{code}</code></pre>")
    return "\n".join(blocks)


def make_html(
    title: str,
    markdown: str,
    tags: list[str],
    research: Research,
    image_name: str,
    review_notice: str | None = None,
) -> str:
    source_list = "\n".join(
        f'<li><a href="{html.escape(fact.url, quote=True)}" '
        f'rel="noopener noreferrer">{html.escape(fact.title)}</a></li>'
        for fact in research.facts
    )
    tag_list = " ".join(
        f'<span class="tag">{html.escape(tag)}</span>' for tag in tags
    )
    notice_html = ""
    if review_notice:
        notice_html = (
            '<aside class="review-note"><strong>Review note:</strong> '
            f"{html.escape(review_notice)}</aside>"
        )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="description" content="{html.escape(title, quote=True)}">
  <title>{html.escape(title)}</title>
  <style>
    :root {{ color-scheme: light; font-family: system-ui, sans-serif; color: #172033; background: #f4f6fa; }}
    body {{ margin: 0; }}
    main {{ max-width: 780px; margin: 3rem auto; padding: 2rem; background: white; border-radius: 16px; box-shadow: 0 8px 32px #17203312; }}
    h1 {{ line-height: 1.15; }}
    .hero {{ width: 100%; aspect-ratio: 3 / 2; object-fit: cover; border-radius: 12px; }}
    article {{ line-height: 1.75; }}
    article h2, article h3 {{ margin-top: 2rem; }}
    .tag {{ display: inline-block; margin: .25rem .4rem .25rem 0; padding: .3rem .7rem; border-radius: 999px; background: #edf2ff; }}
    .review-note {{ margin: 1rem 0; padding: .8rem 1rem; border-left: 4px solid #d97706; background: #fff7ed; }}
    .sources {{ border-top: 1px solid #e5e9f2; margin-top: 2rem; padding-top: 1rem; }}
    a {{ color: #3159b8; }}
  </style>
</head>
<body>
  <main>
    <header>
      <h1>{html.escape(title)}</h1>
      <img class="hero" src="{html.escape(image_name, quote=True)}" alt="">
      <p>{tag_list}</p>
    </header>
    {notice_html}
    <article>
      {markdown_to_html(markdown)}
    </article>
    <section class="sources" aria-labelledby="sources-heading">
      <h2 id="sources-heading">Sources</h2>
      <ol>{source_list}</ol>
    </section>
  </main>
</body>
</html>
"""


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:60].strip("-") or "blog-post"


def generate_post(
    topic: str,
    *,
    brief: str | None = None,
    include_news: bool = False,
    client: OpenAI | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> GeneratedPost:
    configure_langsmith_tracing()
    workflow_client = (
        client
        if client is not None
        else create_traced_openai_client()
    )

    def announce(message: str) -> None:
        print(message)
        if progress_callback is not None:
            progress_callback(message)

    if brief is None:
        announce("Moderation: checking the requested topic...")
        ensure_content_allowed(workflow_client, topic)
        announce("Clarifier Agent: preparing targeted questions...")
        brief = clarify_topic(workflow_client, topic)
    announce("Moderation: checking the topic and clarifications...")
    ensure_content_allowed(workflow_client, topic, brief)
    announce("Researcher Agent: searching for verified facts and sources...")
    research = research_topic(workflow_client, topic, brief)
    if include_news:
        announce("NewsData.io: fetching recent news for the selected topic...")
        news_articles = fetch_newsdata_articles(topic, max_items=4)
        research = merge_news_research(research, news_articles)
        announce("Researcher Agent: combining recent news with reference sources...")
    announce("Writer Agent: drafting the article...")
    title, markdown = write_draft(workflow_client, topic, brief, research)
    review_fallbacks: list[dict[str, str]] = []

    announce("Content Verifier: checking tone, style, authenticity, and citations...")
    title, markdown, content_feedback = pass_review_gate(
        workflow_client,
        stage="content_verifier",
        topic=topic,
        brief=brief,
        research=research,
        title=title,
        markdown=markdown,
    )
    if content_feedback:
        review_fallbacks.append({
            "stage": "Content Verifier",
            "feedback": content_feedback,
        })
    announce("Editor Agent: checking editorial quality...")
    title, markdown, editor_feedback = pass_review_gate(
        workflow_client,
        stage="editor",
        topic=topic,
        brief=brief,
        research=research,
        title=title,
        markdown=markdown,
    )
    if editor_feedback:
        review_fallbacks.append({
            "stage": "Editor",
            "feedback": editor_feedback,
        })

    review_notice = None
    if review_fallbacks:
        review_notice = (
            "Automated review fallback: this article did not receive full "
            "approval after 3 revision attempts. "
        )
        review_notice += " ".join(
            f"{item['stage']} last feedback: {item['feedback']}"
            for item in review_fallbacks
        )

    announce("Image Designer: creating the landscape header image...")
    image_prompt, header_image = generate_header_image(
        workflow_client, topic, title, markdown
    )
    announce("Tag Generator: generating article tags...")
    tags = generate_tags(workflow_client, title, markdown)

    metadata = {
        "title": title,
        "topic": topic,
        "tags": tags,
        "image_prompt": image_prompt,
        "sources": [
            {
                "fact": fact.fact,
                "excerpt": fact.excerpt,
                "title": fact.title,
                "url": fact.url,
            }
            for fact in research.facts
        ],
        "text_model": TEXT_MODEL,
        "image_model": IMAGE_MODEL,
        "review_fallback": bool(review_fallbacks),
        "review_fallbacks": review_fallbacks,
        "review_notice": review_notice,
    }
    markdown_with_notice = markdown
    if review_notice:
        markdown_with_notice = (
            f"# {title}\n\n"
            f"**Review note:** {review_notice}\n\n"
            f"{markdown}\n"
        )
    else:
        markdown_with_notice = f"# {title}\n\n{markdown}\n"
    return GeneratedPost(
        title=title,
        markdown=markdown_with_notice,
        header_image=header_image,
        html=make_html(
            title,
            markdown,
            tags,
            research,
            "header.png",
            review_notice=review_notice,
        ),
        metadata=metadata,
    )


def run_workflow(
    topic: str,
    output_root: Path,
    *,
    brief: str | None = None,
    include_news: bool = False,
    client: OpenAI | None = None,
    progress_callback: Callable[[str], None] | None = None,
) -> Path:
    post = generate_post(
        topic,
        brief=brief,
        include_news=include_news,
        client=client,
        progress_callback=progress_callback,
    )
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    publish_dir = output_root / f"{timestamp}-{slugify(post.title)}"
    publish_dir.mkdir(parents=True, exist_ok=False)
    (publish_dir / "article.md").write_text(post.markdown, encoding="utf-8")
    (publish_dir / "index.html").write_text(post.html, encoding="utf-8")
    (publish_dir / "header.png").write_bytes(post.header_image)
    (publish_dir / "metadata.json").write_text(
        json.dumps(post.metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return publish_dir


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Research, write, review, illustrate, and publish a blog post."
    )
    parser.add_argument("topic", nargs="?", help="Topic for the blog post")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("published"),
        help="Directory for generated blog posts (default: published)",
    )
    args = parser.parse_args()
    topic = (args.topic or input("Blog topic: ")).strip()
    if not topic:
        parser.error("A non-empty blog topic is required.")

    try:
        include_news_answer = input(
            "Include recent news from NewsData.io? (free plan, past 48 hours) [y/N]: "
        ).strip().casefold()
        include_news = include_news_answer in {"y", "yes"}
        publish_dir = run_workflow(
            topic,
            args.output,
            include_news=include_news,
        )
    except ContentModerationError as error:
        print(str(error), file=sys.stderr)
        return 1
    except OpenAIError as error:
        print(f"OpenAI API error: {error}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as error:
        print(f"Workflow failed: {error}", file=sys.stderr)
        return 1

    print(f"\nPublished blog files: {publish_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
