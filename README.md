# Blog Generator

This project implements the blog-production workflow shown in
[`Blog Workflow.png`](<Blog Workflow.png>) and the editable
[`Blog Workflow.drawio`](<Blog Workflow.drawio>) diagram. It takes a topic,
clarifies the brief, researches supporting facts, writes and reviews an article,
generates a header image and tags, and creates a local HTML page. Use the
Streamlit frontend or run the workflow from the command line.

![Blog workflow diagram](<Blog Workflow.png>)

## Requirements and setup

- Python and the dependencies listed in [`requirements.txt`](requirements.txt).
- An `OPENAI_API_KEY` set in the environment or in a `.env` file in this
  directory. Keep the key private; do not commit `.env`.
- An optional `NEWSDATA_API_KEY` set in the environment or `.env` file when
  you want to include recent news in an article.
- Optional LangSmith tracing with `LANGSMITH_API_KEY` in `.env`. Set
  `LANGSMITH_TRACING=true` and optionally `LANGSMITH_PROJECT=Blog-Generator`.
- API access to `gpt-6-luna`, `gpt-image-2.5-flare`, and the Responses API
  `web_search` tool, plus `omni-moderation-latest`.

Install dependencies in the project's virtual environment if needed:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Run the Streamlit app

Start the browser-based app from the project directory:

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py
```

The app first shows a short welcome guide. Select **Understood** to open the
generator, or choose **Instructions** in the left navigation for a detailed
walkthrough. You can return to **Blog Generator App** from that navigation
without losing your current topic or answers. The application icon uses the
open-source Material Symbols `edit_note` icon.

After selecting **Understood**, enter a topic, prepare clarifying questions,
and submit your answers to generate the article. Configure `OPENAI_API_KEY` in
the environment or `.env` file. The app keeps the generated article in memory
for the current Streamlit session and provides a sidebar download for a ZIP
named after the article title, containing the HTML page and header image. It
does not save articles or feedback to the app's filesystem; download the ZIP
before leaving or resetting the session. Before making any API requests, the
Streamlit app checks for clearly malformed or gibberish topics locally. This
lightweight check is not a perfect measure of meaning; topics that pass it
still go through the existing moderation check. Use **Reset for a new article**
to clear the current conversation and inputs.

### Deploy to Streamlit Community Cloud

Deploy this repository with `app.py` as the entry point. Add your API key as
`OPENAI_API_KEY` in the app's **Secrets** settings (TOML format):

```toml
OPENAI_API_KEY = "your-api-key"
NEWSDATA_API_KEY = "your-newsdata-api-key"
```

Community Cloud's local filesystem is not used for article persistence. Each
generated article is held in the active app session; users should download the
ZIP package to keep it. The command-line workflow below remains available for
local runs that write files to disk.

The topic is checked with `omni-moderation-latest` before clarification, and
the topic plus submitted clarifications are checked again before research.
Requests flagged by the moderation model are stopped with a message that the
requested content cannot be generated. If moderation is unavailable, the
workflow stops instead of proceeding without the check.

The app allows up to five topic clarifications and three article generations
per Streamlit browser session in a rolling hour. This limit survives the Reset
button but does not stop someone from opening new sessions. For a public
deployment, use a shared rate limiter or hosting/proxy-level controls for
cross-session protection.

Review gates allow three revision attempts. If the Content Verifier or Editor
is still not fully approved after those revisions, the workflow proceeds with
the latest draft instead of discarding it. The Streamlit app, HTML page,
`article.md`, and `metadata.json` identify this fallback and record the final
review feedback for reference.

Before generation, the app asks whether to include recent news. When selected,
the workflow uses `NEWSDATA_API_KEY` and the free NewsData.io latest-news
endpoint to retrieve up to four English news items. NewsData.io's free plan
covers the past 48 hours and is subject to its daily credit limit. The workflow
adds up to two unique news results to the four-source research package alongside
existing web research. If the key is missing or NewsData.io returns no usable
recent items, generation stops with a clear error instead of silently omitting
the requested news coverage.

## Run from the command line

Pass a topic on the command line:

```powershell
.\.venv\Scripts\python.exe blog_workflow.py "How community gardens improve cities"
```

Or omit the topic to be prompted interactively:

```powershell
.\.venv\Scripts\python.exe blog_workflow.py
```

The command-line workflow also asks whether to include recent news. Set
`NEWSDATA_API_KEY` in `.env` before answering yes. The free NewsData.io plan
provides access to recent items only within its free-plan limits.

Choose a different output root with `--output`:

```powershell
.\.venv\Scripts\python.exe blog_workflow.py --output .\published "Your topic"
```

The workflow moderates the topic and clarifications with
`omni-moderation-latest`. All text generation and review stages use
`gpt-6-luna`; image generation uses `gpt-image-2.5-flare`.

## Agents and stages

### 1. Clarifier Agent

**Working:** Reads the submitted topic and decides whether a more focused
audience, angle, or scope would help. It can ask up to three targeted
clarification questions. The Streamlit app collects answers in the browser,
while the command-line workflow collects them in the terminal. Blank answers
are omitted. If there are no useful questions or no answers, the workflow
continues with the original topic and a note that there was no additional
clarification.

**Input:** The topic supplied on the command line or at the `Blog topic:` prompt.

**Output:** Zero to three questions for the user, followed by a brief containing
the non-empty question-and-answer pairs. In the Streamlit app, questions and
answers are collected in the browser; the command-line workflow collects them
in the terminal. The brief is passed to the Researcher and Writer.

### 2. Researcher Agent

**Working:** Uses the Responses API `web_search` tool to find research relevant
to the topic and brief. The request is capped at two web-search tool calls. It
returns exactly four concise facts, each with a short supporting evidence
excerpt, a source title, and an HTTP(S) source URL. The workflow checks the
response shape and URL format before proceeding.

**Input:** The original topic and clarification brief.

**Output:** Four structured research records (`fact`, `excerpt`, `title`, and
`url`). They are supplied to the Writer and review stages, and the sources are
included in the final HTML and `metadata.json`.

### 3. Writer Agent

**Working:** Produces an original, structured Markdown article based on the
topic, brief, and research. It is instructed to use inline citations `[1]`
through `[4]` immediately after the claims they support, explain technical
terms for the requested audience, and avoid unsupported factual claims. When a
reviewer requests changes, it receives the prior draft and the review feedback
and produces a revised draft grounded in the supplied evidence.

**Input:** Topic, clarification brief, four cited facts, and—during a revision—
the previous draft and reviewer feedback.

**Output:** A title and Markdown article body. Each accepted draft must contain
an inline marker for every supplied research item.

### 4. Content Verifier

**Working:** Reviews the title and article against the research, focusing on
natural, clear phrasing, tone, style, and citations. Factual rejections must
identify the unsupported claim and insufficient evidence; reviewers should not
demand unsupplied evidence or reject only for optional stylistic improvements.
It returns a structured JSON verdict. On rejection, its feedback is sent to the Writer.
This review gate allows an initial review plus up to three revisions; the
workflow proceeds with the latest draft if the final attempt is still rejected
or lacks required inline citations. The fallback is recorded as a visible note.

**Input:** Draft title, Markdown article, and the four research records.

**Output:** A JSON object with `approved` (`true` or `false`) and `feedback`.
Only an approved draft with all four inline citation markers proceeds to the
Editor.

### 5. Editor Agent

**Working:** Performs a second review, focusing on structure, grammar,
readability, and consistency, as well as the supplied research and citations.
It can request up to three revisions, in addition to the initial review. If the
draft is still not approved after those revisions, the workflow proceeds with
the latest draft and records the fallback for reference.

**Input:** The title and draft approved by the Content Verifier, plus the
research records.

**Output:** A JSON object with `approved` (`true` or `false`) and actionable
`feedback`. The approved title and article are passed to the final stages.

### 6. Image Designer

**Working:** First asks `gpt-6-luna` to describe a suitable original landscape
header illustration based on the topic, title, and an article excerpt. It then
passes that prompt to `gpt-image-2.5-flare`.

**Input:** Topic, approved title, and up to the first 1,800 characters of the
article.

**Output:** A generated PNG header image at 1536 × 1024 pixels, saved as
`header.png`, and the image prompt recorded in `metadata.json`.

### 7. Tag Generator

**Working:** Selects concise, distinct, contextually relevant categories for
the approved article.

**Input:** Approved title and full Markdown article.

**Output:** Exactly three non-empty tags. They appear in the HTML page and
`metadata.json`.

### 8. HTML Developer

**Working:** The final page is assembled locally by the Python workflow (it is
not a separate model-powered agent). It escapes generated content before
inserting it into the page, adds the header image, tags, and source links, and
uses a small built-in stylesheet.

**Input:** Approved title and article, generated image filename, three tags,
and the four research sources.

**Output:** `index.html`, a local page that can be opened in a browser. Its
article renderer supports headings, paragraphs, ordered and unordered lists,
and fenced code blocks.

## Generated files

Each successful run creates a timestamped folder beneath `published` (or the
directory specified with `--output`):

- `article.md` — approved article in Markdown, with its title.
- `index.html` — local, styled blog page with image, tags, and source links.
- `header.png` — generated landscape header illustration.
- `metadata.json` — topic, title, tags, image prompt, research facts and sources,
  and model IDs.

The CLI prints the resulting folder path. Open its `index.html` to view the
page. This creates local files; it does not upload or deploy them.

## Assumptions

- The topic is provided in English, and the user can answer clarification
  prompts in the Streamlit app or terminal if asked.
- The configured API key is valid, billing is enabled as needed, and the
  account can use both specified model IDs and `web_search`.
- Web search can return enough credible material in at most two tool calls.
- The four research facts and reviewer verdicts are model-generated. The
  workflow checks their structure and citation markers, but it does not
  independently establish that a source or claim is true.
- The output directory is writable, and the user can open local HTML files.

## Out of scope

- Hosting, deployment, CMS integration, scheduling, or social-media publishing.
- Persistent database, user accounts, or multi-user collaboration.
- Fact-checking by a human, independent source crawling, or a guarantee that
  model-generated research and citations are accurate.
- Additional research tools, unlimited search, configurable review thresholds,
  or unlimited review cycles.
- Full Markdown rendering, automatic link processing within the article body,
  and custom themes or site navigation.
- Automatic cleanup or rollback of files if a run fails partway through.

## Author

Created by **Akshat Srivastava** — [akshat.srivastava0312@gmail.com](mailto:akshat.srivastava0312@gmail.com).

## Frequently asked questions

See [`faq.md`](faq.md) for common setup, workflow, output, and troubleshooting
questions.
