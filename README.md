# PromptGhost

PromptGhost is an always-on memory layer for AI coding tools. It watches real CLI AI coding history from Claude Code, Codex, Cursor, OpenCode, and similar tools, stores it in SQLite, consolidates it over time, and lets you talk to a persistent "Digital Ghost" of your developer self.

It is built as an extension on top of the original Always On Memory Agent architecture: `agent.py`, ADK orchestration, `IngestAgent`, `ConsolidateAgent`, `QueryAgent`, SQLite memory, file watcher, and Streamlit dashboard remain intact. PromptGhost extends the base instead of replacing it.

## What It Does

- Watches `./inbox` for normal memory files.
- Auto-discovers CLI AI coding histories:
  - `~/.claude/projects/**/*.jsonl`
  - `~/.codex/sessions/**/*.jsonl`
  - `~/.opencode/**/*.jsonl`
  - `~/.opencode/**/session*.json`
  - `~/.cursor/**/*.jsonl`
- Parses JSONL sessions into user prompts, assistant responses, tool calls, and context.
- Stores structured memories in SQLite without a vector database.
- Runs periodic consolidation, like a lightweight memory "sleep cycle."
- Adds Ghost Mode: a persona that answers as the accumulated version of you.
- Exports shareable Ghost Insights as Markdown.
- Works with Gemini ADK, OpenAI, and OpenAI-compatible `/v1/chat/completions` APIs.

## Demo Prompts

Try these once PromptGhost has ingested some CLI history:

```text
What kind of developer am I becoming?
```

```text
What do I repeatedly overthink?
```

```text
What would my past sessions warn me about before this refactor?
```

```text
Which engineering instincts show up again and again?
```

## Architecture

```mermaid
flowchart TD
    A["CLI AI histories<br/>Claude Code, Codex, Cursor, OpenCode"] --> B["PromptGhost JSONL Parser"]
    C["Inbox files<br/>text, media, PDFs"] --> D["Original File Watcher"]
    B --> E["IngestAgent / OpenAI-compatible Ingest"]
    D --> E
    E --> F[("SQLite memory.db")]
    F --> G["ConsolidateAgent<br/>sleep-cycle summaries"]
    G --> F
    F --> H["QueryAgent"]
    F --> I["GhostAgent"]
    I --> J["Talk to My Ghost"]
    I --> K["Daily Ghost Reflection"]
    I --> L["Ghost Insights Markdown Export"]
    H --> M["HTTP API"]
    I --> M
    M --> N["Streamlit Dashboard"]
```

## Runtime Modes

| Provider | Command | Best For | Notes |
|---|---|---|---|
| Gemini ADK | `python agent.py --provider gemini` | Original ADK orchestration and multimodal ingestion | Uses `GOOGLE_API_KEY`. |
| OpenAI | `python agent.py --provider openai --model gpt-4.1-mini` | Easiest hosted setup for most developers | Uses `OPENAI_API_KEY`. |
| OpenAI-compatible | `python agent.py --provider openai-compatible --openai-base-url ...` | OpenRouter, LM Studio, vLLM, local servers, enterprise gateways | Uses `/v1/chat/completions`. |

OpenAI-compatible mode supports text ingestion, consolidation, querying, JSONL CLI history ingestion, and PromptGhost. Multimodal file ingestion remains Gemini-only in this version.

## Tech Stack

- Python 3.11+
- Google ADK for the original Gemini orchestration path
- Gemini models for default ADK + multimodal operation
- OpenAI-compatible Chat Completions API for portable text operation
- SQLite for durable memory
- aiohttp for the local HTTP API
- Streamlit for the dashboard
- JSONL parsers for CLI coding histories

## Project Structure

```text
prompt-ghost/
├── agent.py          # Original memory agent extended with providers and Ghost Mode
├── promptghost.py    # CLI-history parser, ghost tables, reflections, export helpers
├── dashboard.py      # Streamlit dashboard with PromptGhost tab
├── requirements.txt  # Runtime dependencies
├── docs/             # Existing visual assets from the base project
├── inbox/            # Local watched folder, ignored except .gitkeep
├── README.md         # Project documentation
├── BLOG.md           # Technical article
├── SOCIAL.md         # X thread and LinkedIn post
└── .gitignore        # Keeps local memory/private files out of GitHub
```

## Installation

```bash
git clone https://github.com/harishkotra/prompt-ghost.git
cd prompt-ghost
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create the inbox folder if it does not exist:

```bash
mkdir -p inbox
touch inbox/.gitkeep
```

## Running With Gemini

```bash
export GOOGLE_API_KEY="your-gemini-api-key"
python agent.py --provider gemini --enable-ghost
```

Then start the dashboard in another terminal:

```bash
streamlit run dashboard.py
```

Open Streamlit at `http://localhost:8501`.

## Running With OpenAI

```bash
export OPENAI_API_KEY="your-openai-api-key"
python agent.py \
  --provider openai \
  --model gpt-4.1-mini \
  --enable-ghost
```

## Running With OpenAI-Compatible APIs

OpenRouter example:

```bash
export OPENAI_API_KEY="your-provider-key"
python agent.py \
  --provider openai-compatible \
  --openai-base-url https://openrouter.ai/api/v1 \
  --model openai/gpt-4.1-mini \
  --enable-ghost
```

Local model server example:

```bash
python agent.py \
  --provider openai-compatible \
  --openai-base-url http://localhost:1234/v1 \
  --model local-model \
  --enable-ghost
```

## CLI Options

```bash
python agent.py [options]

  --provider PROVIDER      gemini, openai, or openai-compatible
  --model MODEL            Model name
  --openai-base-url URL    OpenAI-compatible /v1 base URL
  --openai-api-key KEY     API key, defaults to OPENAI_API_KEY
  --watch DIR              Folder to watch, defaults to ./inbox
  --port PORT              HTTP API port, defaults to 8888
  --consolidate-every MIN  Consolidation interval, defaults to 30
  --enable-ghost           Enable PromptGhost history ingestion and Ghost Mode
```

## HTTP API

| Endpoint | Method | Description |
|---|---|---|
| `/status` | GET | Memory, provider, model, and ghost status |
| `/memories` | GET | List recent stored memories |
| `/ingest` | POST | Ingest text: `{"text": "...", "source": "..."}` |
| `/query?q=...` | GET | Ask normal memory questions |
| `/consolidate` | POST | Run memory consolidation manually |
| `/delete` | POST | Delete a memory: `{"memory_id": 1}` |
| `/clear` | POST | Clear memory and processed file state |
| `/ghost/query?q=...` | GET | Talk to your Ghost |
| `/ghost/reflect` | POST | Generate and store a Ghost Reflection |
| `/ghost/status` | GET | Recent ghost events and reflections |
| `/ghost/export` | GET | Export Ghost Insights as Markdown |

Example:

```bash
curl -X POST http://localhost:8888/ingest \
  -H "Content-Type: application/json" \
  -d '{"text":"I prefer explicit error handling over clever abstractions.","source":"manual-note"}'
```

```bash
curl "http://localhost:8888/ghost/query?q=what+kind+of+developer+am+I+becoming"
```

## How PromptGhost Parses CLI History

`promptghost.py` is deliberately defensive because AI coding tools do not share a single JSONL schema. The parser looks for common fields such as:

```python
role = event.get("role") or event.get("type") or event.get("speaker")
message = event.get("message") if isinstance(event.get("message"), dict) else event
content = message.get("content", event.get("content"))
```

It then normalizes each useful event into a `GhostTurn`:

```python
@dataclass
class GhostTurn:
    source_path: str
    session_id: str
    role: str
    content: str
    tool_name: str = ""
    created_at: str = ""
    raw: str = ""
```

That gives the rest of the system one stable shape to ingest, query, reflect on, and export.

## Database Tables

The original memory tables are preserved:

- `memories`
- `consolidations`
- `processed_files`

PromptGhost adds:

- `ghost_events`: normalized CLI turns from coding sessions
- `ghost_reflections`: daily reflections about recurring developer patterns

The database is local runtime state and is intentionally ignored by Git.

## Dashboard

The Streamlit dashboard includes:

- Ingest tab for manual text and file upload.
- Query tab for normal memory questions.
- PromptGhost tab with:
  - Ghost avatar
  - "Talk to My Ghost" query box
  - sample ghost prompts
  - reflection feed
  - recent ghost signals
  - Markdown export button
- Memory Bank tab for browsing and deleting stored memories.

## Contributing

Fork the repo, create a branch, make a focused change, and open a pull request.

```bash
git clone <your-fork-url>
cd prompt-ghost
git checkout -b feature/my-improvement
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m py_compile agent.py promptghost.py dashboard.py
```

Before opening a PR:

- Keep the original memory agent behavior working.
- Avoid committing `memory.db`, `.env`, local inbox files, or CLI history.
- Add docs for new flags or API routes.
- Run `python agent.py --help`.
- Add a smoke test or a clear manual verification note.

## Feature Ideas

Good first features:

- Add support for more CLI history formats, such as Aider, Continue, Cline, Roo Code, or Windsurf.
- Add a `--ghost-pattern` CLI flag for custom JSONL glob paths.
- Add import/export for encrypted Ghost archives.
- Add per-project Ghost profiles instead of one global identity.
- Add a privacy scrubber for secrets, file paths, and customer names before storage.
- Add a retention policy such as "forget events older than 90 days."
- Add a local embeddings option for faster retrieval while keeping SQLite as the source of truth.
- Add a static image generator for shareable Ghost Insight cards.
- Add tests for parser fixtures from each supported coding tool.
- Add Docker Compose for one-command local startup.

## Privacy Notes

PromptGhost reads local CLI AI coding histories. Those histories can contain prompts, code snippets, file paths, tool calls, and accidental secrets. Treat `memory.db` as private data.

Recommended practices:

- Keep `memory.db` out of Git.
- Use a local or enterprise OpenAI-compatible gateway if your code history is sensitive.
- Add a scrubber before sharing exports publicly.
- Review `Ghost Insights` before posting them.

## Credits

PromptGhost is built on the [Always On Memory Agent concept](https://github.com/GoogleCloudPlatform/generative-ai/tree/main/gemini/agents/always-on-memory-agent) and preserves the base architecture while adding Digital Ghost ingestion, OpenAI-compatible runtime support, and a Streamlit Ghost Mode interface.

#### Screenshots

<img width="1741" height="1226" alt="Screenshot at Jul 19 23-20-45" src="https://github.com/user-attachments/assets/b71e61a3-9fee-4afb-8831-15d409b365df" />
<img width="1346" height="821" alt="Screenshot at Jul 19 23-21-51" src="https://github.com/user-attachments/assets/ba75b80e-debf-4c2c-9ca2-6616da44c69b" />
<img width="1696" height="775" alt="Screenshot at Jul 19 23-23-17" src="https://github.com/user-attachments/assets/5992379b-e380-4f50-bee5-bf56f3fc44c5" />
<img width="1278" height="648" alt="Screenshot at Jul 19 23-24-22" src="https://github.com/user-attachments/assets/58e7389e-5a67-4706-846b-5027529de4f6" />

## License

MITNC-1.1: MIT-style terms plus a No Capture clause.

Use, copy, modify, merge, publish, distribute and sell this freely, commercial use included.

It is not OSI open source. A lab that trains on public knowledge and then restricts public
research, or VIP-gates frontier models to a hand-picked few, is excluded from the license
until that conduct has been cured publicly for 30 consecutive days.

See [LICENSE](LICENSE) for the full text.
