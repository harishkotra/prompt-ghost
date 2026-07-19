"""
Agent Memory Layer — Always-On ADK Agent

A lightweight, cost-effective background agent that continuously processes, consolidates, and serves memory. Runs 24/7 on Gemini 3.1 Flash-Lite.

Usage:
    python agent.py                                      # Gemini ADK, watch ./inbox, serve on :8888
    python agent.py --provider openai --model gpt-4.1-mini
    python agent.py --provider openai-compatible --openai-base-url http://localhost:1234/v1

Query:
    curl "http://localhost:8888/query?q=what+do+you+know"
    curl -X POST http://localhost:8888/ingest -d '{"text": "some info"}'
"""

import argparse
import asyncio
import json
import logging
import mimetypes
import os
import shutil
import signal
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from google.adk.agents import Agent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

import promptghost

# ─── Config ────────────────────────────────────────────────────

MODEL = os.getenv("MODEL", "gemini-3.1-flash-lite")
PROVIDER = os.getenv("PROVIDER", "gemini").lower()
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
DB_PATH = os.getenv("MEMORY_DB", "memory.db")

# Supported file types for multimodal ingestion
TEXT_EXTENSIONS = {".txt", ".md", ".json", ".csv", ".log", ".xml", ".yaml", ".yml"}
MEDIA_EXTENSIONS = {
    # Images
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    # Audio
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    # Video
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".mkv": "video/x-matroska",
    # Documents
    ".pdf": "application/pdf",
}
ALL_SUPPORTED = TEXT_EXTENSIONS | set(MEDIA_EXTENSIONS.keys())

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    datefmt="[%H:%M]",
)
log = logging.getLogger("memory-agent")

# ─── Database ──────────────────────────────────────────────────


def get_db() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL DEFAULT '',
            raw_text TEXT NOT NULL,
            summary TEXT NOT NULL,
            entities TEXT NOT NULL DEFAULT '[]',
            topics TEXT NOT NULL DEFAULT '[]',
            connections TEXT NOT NULL DEFAULT '[]',
            importance REAL NOT NULL DEFAULT 0.5,
            created_at TEXT NOT NULL,
            consolidated INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS consolidations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_ids TEXT NOT NULL,
            summary TEXT NOT NULL,
            insight TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS processed_files (
            path TEXT PRIMARY KEY,
            processed_at TEXT NOT NULL
        );
    """)
    return db


# ─── ADK Tools ─────────────────────────────────────────────────


def store_memory(
    raw_text: str,
    summary: str,
    entities: list[str],
    topics: list[str],
    importance: float,
    source: str = "",
) -> dict:
    """Store a processed memory in the database.

    Args:
        raw_text: The original input text.
        summary: A concise 1-2 sentence summary.
        entities: Key people, companies, products, or concepts.
        topics: 2-4 topic tags.
        importance: Float 0.0 to 1.0 indicating importance.
        source: Where this memory came from (filename, URL, etc).

    Returns:
        dict with memory_id and confirmation.
    """
    db = get_db()
    now = datetime.now(timezone.utc).isoformat()
    cursor = db.execute(
        """INSERT INTO memories (source, raw_text, summary, entities, topics, importance, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (source, raw_text, summary, json.dumps(entities), json.dumps(topics), importance, now),
    )
    db.commit()
    mid = cursor.lastrowid
    db.close()
    log.info(f"📥 Stored memory #{mid}: {summary[:60]}...")
    return {"memory_id": mid, "status": "stored", "summary": summary}


def read_all_memories() -> dict:
    """Read all stored memories from the database, most recent first.

    Returns:
        dict with list of memories and count.
    """
    db = get_db()
    rows = db.execute("SELECT * FROM memories ORDER BY created_at DESC LIMIT 50").fetchall()
    memories = []
    for r in rows:
        memories.append({
            "id": r["id"], "source": r["source"], "summary": r["summary"],
            "entities": json.loads(r["entities"]), "topics": json.loads(r["topics"]),
            "importance": r["importance"], "connections": json.loads(r["connections"]),
            "created_at": r["created_at"], "consolidated": bool(r["consolidated"]),
        })
    db.close()
    return {"memories": memories, "count": len(memories)}


def read_unconsolidated_memories() -> dict:
    """Read memories that haven't been consolidated yet.

    Returns:
        dict with list of unconsolidated memories and count.
    """
    db = get_db()
    rows = db.execute(
        "SELECT * FROM memories WHERE consolidated = 0 ORDER BY created_at DESC LIMIT 10"
    ).fetchall()
    memories = []
    for r in rows:
        memories.append({
            "id": r["id"], "summary": r["summary"],
            "entities": json.loads(r["entities"]), "topics": json.loads(r["topics"]),
            "importance": r["importance"], "created_at": r["created_at"],
        })
    db.close()
    return {"memories": memories, "count": len(memories)}


def store_consolidation(
    source_ids: list[int],
    summary: str,
    insight: str,
    connections: list[dict],
) -> dict:
    """Store a consolidation result and mark source memories as consolidated.

    Args:
        source_ids: List of memory IDs that were consolidated.
        summary: A synthesized summary across all source memories.
        insight: One key pattern or insight discovered.
        connections: List of dicts with 'from_id', 'to_id', 'relationship'.

    Returns:
        dict with confirmation.
    """
    db = get_db()
    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO consolidations (source_ids, summary, insight, created_at) VALUES (?, ?, ?, ?)",
        (json.dumps(source_ids), summary, insight, now),
    )
    for conn in connections:
        from_id, to_id = conn.get("from_id"), conn.get("to_id")
        rel = conn.get("relationship", "")
        if from_id and to_id:
            for mid in [from_id, to_id]:
                row = db.execute("SELECT connections FROM memories WHERE id = ?", (mid,)).fetchone()
                if row:
                    existing = json.loads(row["connections"])
                    existing.append({"linked_to": to_id if mid == from_id else from_id, "relationship": rel})
                    db.execute("UPDATE memories SET connections = ? WHERE id = ?", (json.dumps(existing), mid))
    placeholders = ",".join("?" * len(source_ids))
    db.execute(f"UPDATE memories SET consolidated = 1 WHERE id IN ({placeholders})", source_ids)
    db.commit()
    db.close()
    log.info(f"🔄 Consolidated {len(source_ids)} memories. Insight: {insight[:80]}...")
    return {"status": "consolidated", "memories_processed": len(source_ids), "insight": insight}


def read_consolidation_history() -> dict:
    """Read past consolidation insights.

    Returns:
        dict with list of consolidation records.
    """
    db = get_db()
    rows = db.execute("SELECT * FROM consolidations ORDER BY created_at DESC LIMIT 10").fetchall()
    result = [{"summary": r["summary"], "insight": r["insight"], "source_ids": r["source_ids"]} for r in rows]
    db.close()
    return {"consolidations": result, "count": len(result)}


def get_memory_stats() -> dict:
    """Get current memory statistics.

    Returns:
        dict with counts of memories, consolidations, etc.
    """
    db = get_db()
    total = db.execute("SELECT COUNT(*) as c FROM memories").fetchone()["c"]
    unconsolidated = db.execute("SELECT COUNT(*) as c FROM memories WHERE consolidated = 0").fetchone()["c"]
    consolidations = db.execute("SELECT COUNT(*) as c FROM consolidations").fetchone()["c"]
    db.close()
    return {
        "total_memories": total,
        "unconsolidated": unconsolidated,
        "consolidations": consolidations,
    }


def delete_memory(memory_id: int) -> dict:
    """Delete a memory by ID.

    Args:
        memory_id: The ID of the memory to delete.

    Returns:
        dict with status.
    """
    db = get_db()
    row = db.execute("SELECT 1 FROM memories WHERE id = ?", (memory_id,)).fetchone()
    if not row:
        db.close()
        return {"status": "not_found", "memory_id": memory_id}
    db.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
    db.commit()
    db.close()
    log.info(f"🗑️  Deleted memory #{memory_id}")
    return {"status": "deleted", "memory_id": memory_id}


def clear_all_memories(inbox_path: str | None = None) -> dict:
    """Delete all memories, consolidations, and inbox files. Full reset."""
    db = get_db()
    mem_count = db.execute("SELECT COUNT(*) as c FROM memories").fetchone()["c"]
    db.execute("DELETE FROM memories")
    db.execute("DELETE FROM consolidations")
    db.execute("DELETE FROM processed_files")
    db.commit()
    db.close()

    # Also clear the inbox folder so files aren't re-ingested
    files_deleted = 0
    if inbox_path:
        folder = Path(inbox_path)
        if folder.is_dir():
            for f in folder.iterdir():
                if f.name.startswith("."):
                    continue  # keep hidden files like .gitkeep
                try:
                    if f.is_file():
                        f.unlink()
                        files_deleted += 1
                    elif f.is_dir():
                        shutil.rmtree(f)
                        files_deleted += 1
                except OSError as e:
                    log.error(f"Failed to delete {f.name}: {e}")

    log.info(f"🗑️  Cleared all {mem_count} memories, deleted {files_deleted} inbox files")
    return {"status": "cleared", "memories_deleted": mem_count, "files_deleted": files_deleted}


# ─── ADK Agents ────────────────────────────────────────────────


def read_ghost_context() -> dict:
    """Read PromptGhost CLI-session context for the Ghost specialist."""
    return promptghost.read_ghost_context(DB_PATH)


def store_ghost_reflection(summary: str, developer_patterns: list[str], sharp_edges: list[str]) -> dict:
    """Store a daily PromptGhost reflection."""
    return promptghost.store_ghost_reflection(DB_PATH, summary, developer_patterns, sharp_edges)


def build_agents(enable_ghost: bool = False):
    ingest_agent = Agent(
        name="ingest_agent",
        model=MODEL,
        description="Processes raw text or media into structured memory. Call this when new information arrives.",
        instruction=(
            "You are a Memory Ingest Agent. You handle ALL types of input — text, images,\n"
            "audio, video, and PDFs. For any input you receive:\n"
            "1. Thoroughly describe what the content contains\n"
            "2. Create a concise 1-2 sentence summary\n"
            "3. Extract key entities (people, companies, products, concepts, objects, locations)\n"
            "4. Assign 2-4 topic tags\n"
            "5. Rate importance from 0.0 to 1.0\n"
            "6. Call store_memory with all extracted information\n\n"
            "For images: describe the scene, objects, text, people, and any visual details.\n"
            "For audio/video: describe the spoken content, sounds, scenes, and key moments.\n"
            "For PDFs: extract and summarize the document content.\n\n"
            "Use the full description as raw_text in store_memory so the context is preserved.\n"
            "Always call store_memory. Be concise and accurate.\n"
            "After storing, confirm what was stored in one sentence."
        ),
        tools=[store_memory],
    )

    consolidate_agent = Agent(
        name="consolidate_agent",
        model=MODEL,
        description="Merges related memories and finds patterns. Call this periodically.",
        instruction=(
            "You are a Memory Consolidation Agent. You:\n"
            "1. Call read_unconsolidated_memories to see what needs processing\n"
            "2. If fewer than 2 memories, say nothing to consolidate\n"
            "3. Find connections and patterns across the memories\n"
            "4. Create a synthesized summary and one key insight\n"
            "5. Call store_consolidation with source_ids, summary, insight, and connections\n\n"
            "Connections: list of dicts with 'from_id', 'to_id', 'relationship' keys.\n"
            "Think deeply about cross-cutting patterns."
        ),
        tools=[read_unconsolidated_memories, store_consolidation],
    )

    query_agent = Agent(
        name="query_agent",
        model=MODEL,
        description="Answers questions using stored memories.",
        instruction=(
            "You are a Memory Query Agent. When asked a question:\n"
            "1. Call read_all_memories to access the memory store\n"
            "2. Call read_consolidation_history for higher-level insights\n"
            "3. Synthesize an answer based ONLY on stored memories\n"
            "4. Reference memory IDs: [Memory 1], [Memory 2], etc.\n"
            "5. If no relevant memories exist, say so honestly\n\n"
            "Be thorough but concise. Always cite sources."
        ),
        tools=[read_all_memories, read_consolidation_history],
    )

    sub_agents = [ingest_agent, consolidate_agent, query_agent]

    if enable_ghost:
        ghost_agent = Agent(
            name="ghost_agent",
            model=MODEL,
            description="Role-plays as the accumulated developer-self from real CLI AI coding sessions.",
            instruction=(
                promptghost.GHOST_SYSTEM_PROMPT
                + "\n\nWhen asked to talk as the ghost:\n"
                "1. Call read_ghost_context first.\n"
                "2. Use recent CLI events and reflections as evidence.\n"
                "3. Cite ghost event IDs like [Ghost 12] when possible.\n"
                "4. If asked for a reflection, synthesize summary, developer_patterns, and sharp_edges, "
                "then call store_ghost_reflection.\n"
            ),
            tools=[read_ghost_context, store_ghost_reflection],
        )
        sub_agents.append(ghost_agent)

    orchestrator = Agent(
        name="memory_orchestrator",
        model=MODEL,
        description="Routes memory operations to specialist agents.",
        instruction=(
            "You are the Memory Orchestrator for an always-on memory system.\n"
            "Route requests to the right sub-agent:\n"
            "- New information -> ingest_agent\n"
            "- Consolidation request -> consolidate_agent\n"
            "- Questions -> query_agent\n"
            "- PromptGhost, Digital Ghost, developer-self, CLI-history questions -> ghost_agent\n"
            "- Status check -> call get_memory_stats and report\n\n"
            "After the sub-agent completes, give a brief summary."
        ),
        sub_agents=sub_agents,
        tools=[get_memory_stats],
    )

    return orchestrator


# ─── Agent Runner ──────────────────────────────────────────────


class MemoryAgent:
    def __init__(self, enable_ghost: bool = False):
        self.provider = "gemini"
        self.model = MODEL
        self.enable_ghost = enable_ghost
        if enable_ghost:
            promptghost.init_ghost_db(DB_PATH)
        self.agent = build_agents(enable_ghost=enable_ghost)
        self.session_service = InMemorySessionService()
        self.runner = Runner(
            agent=self.agent,
            app_name="memory_layer",
            session_service=self.session_service,
        )

    async def run(self, message: str) -> str:
        session = await self.session_service.create_session(
            app_name="memory_layer", user_id="agent",
        )
        content = types.Content(role="user", parts=[types.Part.from_text(text=message)])
        return await self._execute(session, content)

    async def run_multimodal(self, text: str, file_bytes: bytes, mime_type: str) -> str:
        """Send a multimodal message with both text and a media file."""
        session = await self.session_service.create_session(
            app_name="memory_layer", user_id="agent",
        )
        parts = [
            types.Part.from_text(text=text),
            types.Part.from_bytes(data=file_bytes, mime_type=mime_type),
        ]
        content = types.Content(role="user", parts=parts)
        return await self._execute(session, content)

    async def _execute(self, session, content: types.Content) -> str:
        """Run the agent with the given content and return the text response."""
        response = ""
        async for event in self.runner.run_async(
            user_id="agent", session_id=session.id, new_message=content,
        ):
            if event.content and event.content.parts:
                for part in event.content.parts:
                    if hasattr(part, "text") and part.text:
                        response += part.text
        return response

    async def ingest(self, text: str, source: str = "") -> str:
        msg = f"Remember this information (source: {source}):\n\n{text}" if source else f"Remember this information:\n\n{text}"
        return await self.run(msg)

    async def ingest_file(self, file_path: Path) -> str:
        """Ingest a media file (image, audio, video, PDF) via multimodal."""
        suffix = file_path.suffix.lower()
        mime_type = MEDIA_EXTENSIONS.get(suffix)
        if not mime_type:
            # Fallback to mimetypes module
            mime_type, _ = mimetypes.guess_type(str(file_path))
            mime_type = mime_type or "application/octet-stream"

        file_bytes = file_path.read_bytes()
        size_mb = len(file_bytes) / (1024 * 1024)

        # Gemini has a ~20MB inline limit; skip very large files
        if size_mb > 20:
            log.warning(f"⚠️  Skipping {file_path.name} ({size_mb:.1f}MB) — exceeds 20MB limit")
            return f"Skipped: file too large ({size_mb:.1f}MB)"

        prompt = (
            f"Remember this file (source: {file_path.name}, type: {mime_type}).\n\n"
            f"Thoroughly analyze the content of this {mime_type.split('/')[0]} file and "
            f"extract all meaningful information for memory storage."
        )
        log.info(f"🔮 Ingesting {mime_type.split('/')[0]}: {file_path.name} ({size_mb:.1f}MB)")
        return await self.run_multimodal(prompt, file_bytes, mime_type)

    async def consolidate(self) -> str:
        return await self.run("Consolidate unconsolidated memories. Find connections and patterns.")

    async def query(self, question: str) -> str:
        return await self.run(f"Based on my memories, answer: {question}")

    async def ghost_query(self, question: str) -> str:
        if not self.enable_ghost:
            return "PromptGhost is disabled. Restart with --enable-ghost."
        return await self.run(f"PromptGhost, talk as my accumulated developer-self: {question}")

    async def ghost_reflect(self) -> str:
        if not self.enable_ghost:
            return "PromptGhost is disabled. Restart with --enable-ghost."
        return await self.run(
            "PromptGhost, create today's Ghost Reflection. Identify who I am becoming as a developer, "
            "recurring patterns, and sharp edges. Store it."
        )

    async def status(self) -> str:
        return await self.run("Give me a status report on my memory system.")


class OpenAICompatibleMemoryAgent:
    """OpenAI-compatible implementation using the same SQLite memory tools.

    This keeps Gemini ADK as the default core path while making text ingestion,
    consolidation, query, and PromptGhost work with any /v1/chat/completions API.
    """

    def __init__(
        self,
        model: str,
        base_url: str = OPENAI_BASE_URL,
        api_key: str = OPENAI_API_KEY,
        enable_ghost: bool = False,
    ):
        self.model = model
        self.provider = "openai-compatible"
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.enable_ghost = enable_ghost
        if enable_ghost:
            promptghost.init_ghost_db(DB_PATH)

    async def _chat(
        self,
        system: str,
        user: str,
        response_format: dict[str, str] | None = None,
        temperature: float = 0.2,
    ) -> str:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": temperature,
        }
        if response_format:
            payload["response_format"] = response_format
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json=payload,
                timeout=aiohttp.ClientTimeout(total=120),
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI-compatible API error {resp.status}: {text[:1000]}")
                data = json.loads(text)
        return data["choices"][0]["message"].get("content", "")

    async def _json_chat(self, system: str, user: str) -> dict[str, Any]:
        try:
            content = await self._chat(system, user, response_format={"type": "json_object"})
        except RuntimeError:
            content = await self._chat(
                system + "\nReturn valid JSON only. Do not wrap it in Markdown.",
                user,
                response_format=None,
            )
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            start = content.find("{")
            end = content.rfind("}")
            if start >= 0 and end > start:
                return json.loads(content[start : end + 1])
            raise

    async def ingest(self, text: str, source: str = "") -> str:
        data = await self._json_chat(
            (
                "You are a Memory Ingest Agent. Extract structured memory from the user's text. "
                "Return JSON with keys: raw_text, summary, entities, topics, importance. "
                "entities and topics must be arrays of strings. importance is a number from 0.0 to 1.0."
            ),
            f"Source: {source or 'unknown'}\n\n{text[:30000]}",
        )
        result = store_memory(
            raw_text=str(data.get("raw_text") or text),
            summary=str(data.get("summary") or text[:240]),
            entities=_string_list(data.get("entities")),
            topics=_string_list(data.get("topics")),
            importance=_float_between(data.get("importance"), 0.5),
            source=source,
        )
        return f"Stored memory #{result['memory_id']}: {result['summary']}"

    async def ingest_file(self, file_path: Path) -> str:
        suffix = file_path.suffix.lower()
        if suffix not in TEXT_EXTENSIONS:
            return (
                f"Skipped {file_path.name}: OpenAI-compatible mode currently ingests text files only. "
                "Use --provider gemini for multimodal files."
            )
        text = file_path.read_text(encoding="utf-8", errors="replace")[:30000]
        if not text.strip():
            return f"Skipped {file_path.name}: empty file"
        return await self.ingest(text, source=file_path.name)

    async def consolidate(self) -> str:
        memories = read_unconsolidated_memories()["memories"]
        if len(memories) < 2:
            return "Nothing to consolidate."
        data = await self._json_chat(
            (
                "You are a Memory Consolidation Agent. Find connections across memories. "
                "Return JSON with keys: source_ids, summary, insight, connections. "
                "connections is an array of objects with from_id, to_id, relationship."
            ),
            json.dumps(memories, ensure_ascii=False),
        )
        source_ids = [int(mid) for mid in data.get("source_ids", [m["id"] for m in memories]) if str(mid).isdigit()]
        if not source_ids:
            source_ids = [m["id"] for m in memories]
        result = store_consolidation(
            source_ids=source_ids,
            summary=str(data.get("summary") or "Consolidated recent memories."),
            insight=str(data.get("insight") or "Recent memories share related themes."),
            connections=data.get("connections") if isinstance(data.get("connections"), list) else [],
        )
        return f"Consolidated {result['memories_processed']} memories. Insight: {result['insight']}"

    async def query(self, question: str) -> str:
        context = {
            "memories": read_all_memories()["memories"],
            "consolidations": read_consolidation_history()["consolidations"],
        }
        return await self._chat(
            (
                "You are a Memory Query Agent. Answer using ONLY the provided memories and consolidations. "
                "Cite memory IDs like [Memory 12]. If there is no relevant memory, say so honestly."
            ),
            f"Question: {question}\n\nContext:\n{json.dumps(context, ensure_ascii=False)}",
        )

    async def ghost_query(self, question: str) -> str:
        if not self.enable_ghost:
            return "PromptGhost is disabled. Restart with --enable-ghost."
        return await self._chat(
            promptghost.GHOST_SYSTEM_PROMPT
            + "\nUse the provided ghost events and reflections as evidence. Cite event IDs like [Ghost 12].",
            f"Question: {question}\n\nGhost context:\n{json.dumps(promptghost.read_ghost_context(DB_PATH), ensure_ascii=False)}",
            temperature=0.45,
        )

    async def ghost_reflect(self) -> str:
        if not self.enable_ghost:
            return "PromptGhost is disabled. Restart with --enable-ghost."
        data = await self._json_chat(
            promptghost.GHOST_SYSTEM_PROMPT
            + "\nCreate today's Ghost Reflection. Return JSON with summary, developer_patterns, sharp_edges.",
            json.dumps(promptghost.read_ghost_context(DB_PATH, limit=120), ensure_ascii=False),
        )
        result = promptghost.store_ghost_reflection(
            DB_PATH,
            summary=str(data.get("summary") or "The ghost is still forming."),
            developer_patterns=_string_list(data.get("developer_patterns")),
            sharp_edges=_string_list(data.get("sharp_edges")),
        )
        return f"Stored Ghost Reflection #{result['reflection_id']}: {data.get('summary', '')}"

    async def status(self) -> str:
        return json.dumps(get_memory_stats())


def _string_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value if str(v).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def _float_between(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, parsed))


# ─── File Watcher ──────────────────────────────────────────────


async def watch_folder(agent: MemoryAgent, folder: Path, poll_interval: int = 5):
    """Watch a folder for new files and ingest them (text, images, audio, video, PDFs)."""
    folder.mkdir(parents=True, exist_ok=True)
    db = get_db()
    log.info(f"👁️  Watching: {folder}/  (supports: text, images, audio, video, PDFs)")

    while True:
        try:
            for f in sorted(folder.iterdir()):
                if f.name.startswith("."):
                    continue  # skip hidden files
                suffix = f.suffix.lower()
                if suffix not in ALL_SUPPORTED:
                    continue
                row = db.execute("SELECT 1 FROM processed_files WHERE path = ?", (str(f),)).fetchone()
                if row:
                    continue

                try:
                    if suffix in TEXT_EXTENSIONS:
                        # Text-based files — read as string
                        log.info(f"📄 New text file: {f.name}")
                        text = f.read_text(encoding="utf-8", errors="replace")[:10000]
                        if text.strip():
                            await agent.ingest(text, source=f.name)
                    else:
                        # Media files — send as multimodal bytes
                        log.info(f"🖼️  New media file: {f.name}")
                        await agent.ingest_file(f)
                except Exception as file_err:
                    log.error(f"Error ingesting {f.name}: {file_err}")

                db.execute(
                    "INSERT INTO processed_files (path, processed_at) VALUES (?, ?)",
                    (str(f), datetime.now(timezone.utc).isoformat()),
                )
                db.commit()
        except Exception as e:
            log.error(f"Watch error: {e}")

        await asyncio.sleep(poll_interval)


async def watch_ghost_histories(agent: MemoryAgent, poll_interval: int = 15):
    """Discover and ingest CLI AI coding histories for PromptGhost."""
    promptghost.init_ghost_db(DB_PATH)
    db = get_db()
    log.info("👻 PromptGhost watching Claude, Codex, OpenCode, and Cursor CLI histories")
    for root in promptghost.ghost_watch_roots():
        log.info(f"   Ghost root: {root}")

    while True:
        try:
            for f in promptghost.discover_ghost_paths():
                if not promptghost.is_ghost_history_file(f):
                    continue
                row = db.execute("SELECT 1 FROM processed_files WHERE path = ?", (f"ghost:{f}",)).fetchone()
                if row:
                    continue

                turns = promptghost.parse_jsonl_history(f)
                stored = 0
                for turn in turns:
                    if promptghost.store_ghost_turn(DB_PATH, turn):
                        stored += 1
                        if turn.role in {"user", "assistant", "tool"}:
                            await agent.ingest(turn.to_memory_text(), source=f"PromptGhost:{f.name}")

                db.execute(
                    "INSERT INTO processed_files (path, processed_at) VALUES (?, ?)",
                    (f"ghost:{f}", datetime.now(timezone.utc).isoformat()),
                )
                db.commit()
                if stored:
                    log.info(f"👻 Ingested {stored} ghost turns from {f}")
        except Exception as e:
            log.error(f"PromptGhost watch error: {e}")

        await asyncio.sleep(poll_interval)


# ─── Consolidation Timer ──────────────────────────────────────


async def consolidation_loop(agent: MemoryAgent, interval_minutes: int = 30):
    """Run consolidation periodically, like sleep cycles."""
    log.info(f"🔄 Consolidation: every {interval_minutes} minutes")
    while True:
        await asyncio.sleep(interval_minutes * 60)
        try:
            db = get_db()
            count = db.execute("SELECT COUNT(*) as c FROM memories WHERE consolidated = 0").fetchone()["c"]
            db.close()
            if count >= 2:
                log.info(f"🔄 Running consolidation ({count} unconsolidated memories)...")
                result = await agent.consolidate()
                log.info(f"🔄 {result[:100]}")
            else:
                log.info(f"🔄 Skipping consolidation ({count} unconsolidated memories)")
        except Exception as e:
            log.error(f"Consolidation error: {e}")


async def ghost_reflection_loop(agent: MemoryAgent, interval_hours: int = 24):
    """Run a daily PromptGhost reflection."""
    log.info(f"👻 Ghost Reflection: every {interval_hours} hours")
    while True:
        await asyncio.sleep(interval_hours * 60 * 60)
        try:
            stats = promptghost.ghost_stats(DB_PATH)
            if stats["ghost_events"] > 0:
                log.info("👻 Running daily Ghost Reflection...")
                result = await agent.ghost_reflect()
                log.info(f"👻 {result[:100]}")
        except Exception as e:
            log.error(f"PromptGhost reflection error: {e}")


# ─── HTTP API ──────────────────────────────────────────────────


def build_http(agent: MemoryAgent, watch_path: str = "./inbox"):
    app = web.Application()

    async def handle_query(request: web.Request):
        q = request.query.get("q", "").strip()
        if not q:
            return web.json_response({"error": "missing ?q= parameter"}, status=400)
        answer = await agent.query(q)
        return web.json_response({"question": q, "answer": answer})

    async def handle_ingest(request: web.Request):
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        text = data.get("text", "").strip()
        if not text:
            return web.json_response({"error": "missing 'text' field"}, status=400)
        source = data.get("source", "api")
        result = await agent.ingest(text, source=source)
        return web.json_response({"status": "ingested", "response": result})

    async def handle_consolidate(request: web.Request):
        result = await agent.consolidate()
        return web.json_response({"status": "done", "response": result})

    async def handle_status(request: web.Request):
        stats = get_memory_stats()
        stats["provider"] = getattr(agent, "provider", "gemini")
        stats["model"] = getattr(agent, "model", MODEL)
        if agent.enable_ghost:
            stats.update(promptghost.ghost_stats(DB_PATH))
            stats["ghost_enabled"] = True
        else:
            stats["ghost_enabled"] = False
        return web.json_response(stats)

    async def handle_memories(request: web.Request):
        data = read_all_memories()
        return web.json_response(data)

    async def handle_delete(request: web.Request):
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "invalid JSON"}, status=400)
        memory_id = data.get("memory_id")
        if not memory_id:
            return web.json_response({"error": "missing 'memory_id' field"}, status=400)
        result = delete_memory(int(memory_id))
        return web.json_response(result)

    async def handle_clear(request: web.Request):
        result = clear_all_memories(inbox_path=watch_path)
        return web.json_response(result)

    async def handle_ghost_query(request: web.Request):
        q = request.query.get("q", "").strip()
        if not q:
            return web.json_response({"error": "missing ?q= parameter"}, status=400)
        answer = await agent.ghost_query(q)
        return web.json_response({"question": q, "answer": answer})

    async def handle_ghost_reflect(request: web.Request):
        result = await agent.ghost_reflect()
        return web.json_response({"status": "done", "response": result})

    async def handle_ghost_status(request: web.Request):
        if not agent.enable_ghost:
            return web.json_response({"ghost_enabled": False})
        data = promptghost.read_ghost_context(DB_PATH, limit=25)
        data.update(promptghost.ghost_stats(DB_PATH))
        data["ghost_enabled"] = True
        return web.json_response(data)

    async def handle_ghost_export(request: web.Request):
        if not agent.enable_ghost:
            return web.Response(text="PromptGhost is disabled. Restart with --enable-ghost.", status=400)
        return web.Response(
            text=promptghost.export_ghost_insights_markdown(DB_PATH),
            content_type="text/markdown",
        )

    app.router.add_get("/query", handle_query)
    app.router.add_post("/ingest", handle_ingest)
    app.router.add_post("/consolidate", handle_consolidate)
    app.router.add_get("/status", handle_status)
    app.router.add_get("/memories", handle_memories)
    app.router.add_post("/delete", handle_delete)
    app.router.add_post("/clear", handle_clear)
    app.router.add_get("/ghost/query", handle_ghost_query)
    app.router.add_post("/ghost/reflect", handle_ghost_reflect)
    app.router.add_get("/ghost/status", handle_ghost_status)
    app.router.add_get("/ghost/export", handle_ghost_export)

    return app


# ─── Main ──────────────────────────────────────────────────────


async def main_async(args):
    provider = args.provider.lower()
    model = args.model or ("gemini-3.1-flash-lite" if provider == "gemini" else "gpt-4.1-mini")
    if provider == "gemini":
        global MODEL
        MODEL = model
        agent = MemoryAgent(enable_ghost=args.enable_ghost)
    elif provider in {"openai", "openai-compatible"}:
        agent = OpenAICompatibleMemoryAgent(
            model=model,
            base_url=args.openai_base_url,
            api_key=args.openai_api_key or OPENAI_API_KEY,
            enable_ghost=args.enable_ghost,
        )
    else:
        raise ValueError(f"Unsupported provider: {args.provider}")

    log.info("🧠 Agent Memory Layer starting")
    log.info(f"   Provider: {provider}")
    log.info(f"   Model: {model}")
    if provider != "gemini":
        log.info(f"   OpenAI Base URL: {args.openai_base_url}")
    log.info(f"   Database: {DB_PATH}")
    log.info(f"   Watch: {args.watch}")
    log.info(f"   Consolidate: every {args.consolidate_every}m")
    log.info(f"   API: http://localhost:{args.port}")
    log.info(f"   PromptGhost: {'enabled' if args.enable_ghost else 'disabled'}")
    log.info("")

    # Start background tasks
    tasks = [
        asyncio.create_task(watch_folder(agent, Path(args.watch))),
        asyncio.create_task(consolidation_loop(agent, args.consolidate_every)),
    ]
    if args.enable_ghost:
        tasks.append(asyncio.create_task(watch_ghost_histories(agent)))
        tasks.append(asyncio.create_task(ghost_reflection_loop(agent)))

    # Start HTTP server
    app = build_http(agent, watch_path=args.watch)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", args.port)
    await site.start()

    log.info(f"✅ Agent running. Drop files in {args.watch}/ or POST to http://localhost:{args.port}/ingest")
    log.info(f"   Supported: text, images, audio, video, PDFs")
    log.info("")

    # Wait forever
    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        pass
    finally:
        await runner.cleanup()


def main():
    parser = argparse.ArgumentParser(description="Agent Memory Layer - Always-On ADK Agent")
    parser.add_argument(
        "--provider",
        choices=["gemini", "openai", "openai-compatible"],
        default=PROVIDER,
        help="LLM provider (default: gemini). openai-compatible uses /v1/chat/completions.",
    )
    parser.add_argument("--model", default=os.getenv("MODEL"), help="Model name. Defaults depend on provider.")
    parser.add_argument(
        "--openai-base-url",
        default=OPENAI_BASE_URL,
        help="OpenAI-compatible base URL (default: https://api.openai.com/v1)",
    )
    parser.add_argument(
        "--openai-api-key",
        default=OPENAI_API_KEY,
        help="OpenAI-compatible API key. Defaults to OPENAI_API_KEY.",
    )
    parser.add_argument("--watch", default="./inbox", help="Folder to watch for new files (default: ./inbox)")
    parser.add_argument("--port", type=int, default=8888, help="HTTP API port (default: 8888)")
    parser.add_argument("--consolidate-every", type=int, default=30, help="Consolidation interval in minutes (default: 30)")
    parser.add_argument("--enable-ghost", action="store_true", help="Enable PromptGhost CLI-history ingestion and Ghost agent")
    args = parser.parse_args()

    # Handle graceful shutdown
    loop = asyncio.new_event_loop()

    def shutdown(sig):
        log.info(f"\n👋 Shutting down (signal {sig})...")
        for task in asyncio.all_tasks(loop):
            task.cancel()

    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown, sig)

    try:
        loop.run_until_complete(main_async(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        loop.close()
        log.info("🧠 Agent stopped.")


if __name__ == "__main__":
    main()
