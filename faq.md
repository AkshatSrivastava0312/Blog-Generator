# Blog Generator FAQ

## What does this project do?

It takes a blog topic through clarification, web research, drafting, two review
gates, header-image generation, tag generation, and local HTML generation.
You can use the Streamlit app or the command-line interface.

## How do I run the Streamlit app?

From the project directory, start the app with:

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py
```

The browser app collects the topic and clarification answers, shows workflow
progress, previews the article, and provides a ZIP download containing
`index.html` and `header.png`. The ZIP filename is based on the article title.
The app keeps the article in memory for the current session and does not save
generated posts to the app's filesystem. Download the ZIP before leaving or
resetting the session.

## Are actions rate-limited?

Yes. In a rolling hour, each Streamlit browser session allows up to five topic
clarification requests and three article-generation requests. Resetting the app
does not reset these limits. The limit is session-local, so it does not prevent
other browser sessions or users from making requests. A public deployment should
also use a shared or hosting-level rate limiter.

## Can I still run it from the command line?

From the project directory, run:

```powershell
.\.venv\Scripts\python.exe blog_workflow.py "Your blog topic"
```

You can leave out the topic to enter it when prompted. Use `--output` to select
a different output directory.

## Which models and API features are required?

Text generation and review use `gpt-6-luna`; header-image generation uses
`gpt-image-2.5-flare`. Topic screening uses `omni-moderation-latest`, and
research requires the Responses API `web_search` tool. Your API account must
have access to all of them.

## What topics can the app generate?

The app checks the topic before asking clarification questions, then checks the
topic and any submitted clarifications again before research. Requests flagged
by `omni-moderation-latest` are stopped with the message: “This isn't content we
can generate. Please choose a different topic that doesn't promote harm or
unsafe behavior.” If the moderation service fails or returns no result, the
workflow stops rather than generating without a moderation decision.
In the Streamlit app, a local check first rejects clearly malformed or
gibberish-looking topics before any API request is made. It is a lightweight
check rather than a full understanding of meaning, so a topic that passes still
goes through the normal moderation step.

## Where do I put my API key?

Set `OPENAI_API_KEY` in your environment or in a `.env` file for local use. On
Streamlit Community Cloud, add it to the app's **Secrets** settings:

```toml
OPENAI_API_KEY = "your-api-key"
NEWSDATA_API_KEY = "your-newsdata-api-key"
```

Do not share the key or commit `.env` to source control.

## Will the workflow always ask clarification questions?

No. The Clarifier can ask up to three questions if it believes the topic would
benefit from more detail. Answer in the browser when using Streamlit or in the
terminal when using the command-line interface. Blank answers are ignored.

## How many sources and searches are used?

The Researcher is asked for exactly four cited facts and the API request limits
web-search tool calls to two. The workflow validates each result's fields and
URL format, but it does not independently verify the source contents.

## Can the article include recent news?

Yes. In the Streamlit app, select **Include recent news from NewsData.io**.
In the command-line workflow, answer yes when asked at startup. Set
`NEWSDATA_API_KEY` in `.env` or the environment. The workflow uses NewsData.io's
free `latest` endpoint, subject to its 48-hour coverage and daily credit limits.
It adds up to two unique news items to the research, for a total of four sources.
If the key or usable recent results are unavailable, the workflow reports the
problem rather than pretending that news was included.

## What happens if a reviewer rejects the article?

The Writer receives feedback and revises the draft. The Content Verifier and
Editor each perform an initial review and may then request up to three revisions.
For the Content Verifier, an approved draft must also contain inline citations
`[1]` through `[4]`; missing markers are converted into revision feedback even
if the model returned `approved: true`. If a gate still rejects the draft after
the revision limit, the workflow proceeds with the latest draft and adds a
review-fallback note to the app, HTML, Markdown, and metadata for reference.

## Can I submit feedback?

The Streamlit app does not collect or store feedback.

## What does Reset for a new article clear?

Reset clears the topic, clarification questions and answers, and the current
article. It does not clear the rolling session rate-limit counters.

## What does “published” mean here?

The Streamlit app prepares an article and offers a downloadable HTML package;
it does not host or persistently publish the page.

## Where are the generated files?

The Streamlit app keeps articles only in the active session. The command-line
workflow writes a timestamped output folder, containing `article.md`,
`index.html`, `header.png`, and `metadata.json`.

## Can I change the output location?

Yes. For example:

```powershell
.\.venv\Scripts\python.exe blog_workflow.py --output .\my-posts "Your topic"
```

## What Markdown is supported in the generated page?

The built-in renderer handles headings, paragraphs, ordered and unordered
lists, and fenced code blocks. It is not a full Markdown implementation.

## What if a model is unavailable or the API request fails?

Check that the API key is configured correctly, that the account has access to
the requested model and web-search feature, and that network access is
available. The command-line interface exits unsuccessfully and the Streamlit
app displays the API or workflow error. Because files are created during the
final stages, a failure may leave a partially populated timestamped output
folder.

If the API reports `missing_scope` or says `model.request` is missing, use an
API key that has model-request permission for the selected project. For a
restricted key, enable the `model.request` scope; also verify the organization
and project roles assigned to the key.

## Does a generated citation guarantee that a claim is correct?

No. The workflow asks the model to research and cite credible sources, and the
review stages assess the draft, but these are not a guarantee of accuracy.
Verify important claims and links before using or publishing the content.

## Will using the workflow incur API charges?

API calls may incur charges according to the provider account's pricing and
usage terms. Research, revisions, text generation, and image generation all
make API requests.

## Author

Created by **Akshat Srivastava** — [akshat.srivastava0312@gmail.com](mailto:akshat.srivastava0312@gmail.com).
