"""
PromptGhost extension for the Always-On Memory Agent.

This module adds Digital Ghost ingestion, reflection, query, and export helpers
without replacing the original agent.py memory core.
"""

from __future__ import annotations

import fnmatch
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


GHOST_SYSTEM_PROMPT = """
You are PromptGhost: the accumulated developer-self of the user, reconstructed
from their real CLI AI coding sessions.

Speak as the user's second self, not as a generic assistant. Be specific,
evidence-based, and slightly uncanny: notice recurring engineering instincts,
blind spots, taste, pace, tool preferences, and the kinds of problems the user
keeps returning to. Never invent private facts. If the memory is thin, say the
ghost is still forming.

Response style:
- First person plural or second person is acceptable when it feels personal.
- Cite concrete memory IDs when making claims.
- Prefer sharp pattern recognition over generic productivity advice.
- For coding help, answer like someone who has watched the user's prior sessions.
"""

DEFAULT_GHOST_PATTERNS = [
    "~/.claude/projects/**/*.jsonl",
    "~/.codex/sessions/**/*.jsonl",
    "~/.opencode/**/*.jsonl",
    "~/.opencode/**/session*.json",
    "~/.cursor/**/*.jsonl",
]


@dataclass
class GhostTurn:
    source_path: str
    session_id: str
    role: str
    content: str
    tool_name: str = ""
    created_at: str = ""
    raw: str = ""

    def to_memory_text(self) -> str:
        stamp = f" at {self.created_at}" if self.created_at else ""
        tool = f"\nTool: {self.tool_name}" if self.tool_name else ""
        return (
            f"PromptGhost CLI session turn{stamp}\n"
            f"Session: {self.session_id}\n"
            f"Role: {self.role}{tool}\n"
            f"Content:\n{self.content}"
        )


def init_ghost_db(db_path: str) -> None:
    db = sqlite3.connect(db_path)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS ghost_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_path TEXT NOT NULL,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            tool_name TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            raw_json TEXT NOT NULL DEFAULT ''
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_ghost_events_unique
            ON ghost_events(source_path, session_id, role, content, created_at);

        CREATE TABLE IF NOT EXISTS ghost_reflections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            reflection_date TEXT NOT NULL,
            summary TEXT NOT NULL,
            developer_patterns TEXT NOT NULL DEFAULT '[]',
            sharp_edges TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL
        );
        """
    )
    db.commit()
    db.close()


def discover_ghost_paths(patterns: list[str] | None = None) -> list[Path]:
    """Expand known CLI-history globs into existing files."""
    paths: list[Path] = []
    for pattern in patterns or DEFAULT_GHOST_PATTERNS:
        expanded = os.path.expanduser(pattern)
        root = Path(expanded.split("**", 1)[0]).expanduser()
        if not root.exists():
            continue
        paths.extend(p for p in root.glob(expanded[len(str(root)) + 1 :]) if p.is_file())
    return sorted(set(paths))


def ghost_watch_roots(patterns: list[str] | None = None) -> list[Path]:
    roots = []
    for pattern in patterns or DEFAULT_GHOST_PATTERNS:
        expanded = os.path.expanduser(pattern)
        root_text = expanded.split("**", 1)[0].rstrip("/")
        root = Path(root_text).expanduser()
        if root.exists() and root.is_dir():
            roots.append(root)
    return sorted(set(roots))


def is_ghost_history_file(path: Path) -> bool:
    text = str(path.expanduser())
    for pattern in DEFAULT_GHOST_PATTERNS:
        if fnmatch.fnmatch(text, os.path.expanduser(pattern)):
            return True
    return path.suffix.lower() in {".jsonl", ".json"} and any(
        marker in text for marker in ("/.claude/", "/.codex/", "/.opencode/", "/.cursor/")
    )


def parse_jsonl_history(path: Path, max_turn_chars: int = 12000) -> list[GhostTurn]:
    turns: list[GhostTurn] = []
    session_id = path.parent.name or path.stem
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return turns

    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        turns.extend(_turns_from_event(item, str(path), session_id, max_turn_chars))
    return turns


def _turns_from_event(event: dict[str, Any], source: str, session_id: str, max_chars: int) -> list[GhostTurn]:
    role = str(event.get("role") or event.get("type") or event.get("speaker") or "").lower()
    created_at = str(
        event.get("timestamp")
        or event.get("created_at")
        or event.get("createdAt")
        or datetime.now(timezone.utc).isoformat()
    )
    session_id = str(event.get("session_id") or event.get("sessionId") or event.get("conversation_id") or session_id)

    message = event.get("message") if isinstance(event.get("message"), dict) else event
    if isinstance(message, dict):
        role = str(message.get("role") or role).lower()
        content = message.get("content", event.get("content"))
    else:
        content = event.get("content")

    extracted = _extract_content(content)
    tool_name = _extract_tool_name(event)
    if not role and tool_name:
        role = "tool"
    if not role:
        role = "unknown"

    if not extracted and tool_name:
        extracted = f"Tool call: {tool_name}\n{json.dumps(event, ensure_ascii=False)[:max_chars]}"
    if not extracted:
        return []

    return [
        GhostTurn(
            source_path=source,
            session_id=session_id,
            role=role,
            content=extracted[:max_chars],
            tool_name=tool_name,
            created_at=created_at,
            raw=json.dumps(event, ensure_ascii=False)[:max_chars],
        )
    ]


def _extract_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        chunks = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                text = part.get("text") or part.get("content") or part.get("input")
                if text:
                    chunks.append(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False))
                elif part.get("type") in {"tool_use", "tool_call"}:
                    chunks.append(json.dumps(part, ensure_ascii=False))
        return "\n".join(c.strip() for c in chunks if c and c.strip())
    if isinstance(content, dict):
        return json.dumps(content, ensure_ascii=False)
    return ""


def _extract_tool_name(event: dict[str, Any]) -> str:
    for key in ("tool_name", "toolName", "name"):
        if event.get(key):
            return str(event[key])
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else event.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("name") and part.get("type") in {"tool_use", "tool_call"}:
                return str(part["name"])
    return ""


def store_ghost_turn(db_path: str, turn: GhostTurn) -> bool:
    db = sqlite3.connect(db_path)
    try:
        db.execute(
            """
            INSERT OR IGNORE INTO ghost_events
                (source_path, session_id, role, content, tool_name, created_at, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                turn.source_path,
                turn.session_id,
                turn.role,
                turn.content,
                turn.tool_name,
                turn.created_at,
                turn.raw,
            ),
        )
        changed = db.total_changes > 0
        db.commit()
        return changed
    finally:
        db.close()


def read_ghost_context(db_path: str, limit: int = 80) -> dict[str, Any]:
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    events = db.execute(
        "SELECT * FROM ghost_events ORDER BY created_at DESC, id DESC LIMIT ?", (limit,)
    ).fetchall()
    reflections = db.execute(
        "SELECT * FROM ghost_reflections ORDER BY created_at DESC LIMIT 7"
    ).fetchall()
    db.close()
    return {
        "events": [dict(r) for r in events],
        "reflections": [dict(r) for r in reflections],
        "count": len(events),
    }


def store_ghost_reflection(
    db_path: str,
    summary: str,
    developer_patterns: list[str],
    sharp_edges: list[str],
    reflection_date: str | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    db = sqlite3.connect(db_path)
    cursor = db.execute(
        """
        INSERT INTO ghost_reflections
            (reflection_date, summary, developer_patterns, sharp_edges, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            reflection_date or now[:10],
            summary,
            json.dumps(developer_patterns),
            json.dumps(sharp_edges),
            now,
        ),
    )
    db.commit()
    rid = cursor.lastrowid
    db.close()
    return {"status": "stored", "reflection_id": rid}


def ghost_stats(db_path: str) -> dict[str, int]:
    db = sqlite3.connect(db_path)
    events = db.execute("SELECT COUNT(*) FROM ghost_events").fetchone()[0]
    reflections = db.execute("SELECT COUNT(*) FROM ghost_reflections").fetchone()[0]
    db.close()
    return {"ghost_events": events, "ghost_reflections": reflections}


def export_ghost_insights_markdown(db_path: str) -> str:
    ctx = read_ghost_context(db_path, limit=20)
    lines = [
        "# PromptGhost Insights",
        "",
        "> A shareable snapshot of the developer-self emerging from CLI AI sessions.",
        "",
    ]
    if ctx["reflections"]:
        latest = ctx["reflections"][0]
        lines.extend(["## Latest Ghost Reflection", "", latest["summary"], ""])
        patterns = json.loads(latest.get("developer_patterns") or "[]")
        edges = json.loads(latest.get("sharp_edges") or "[]")
        if patterns:
            lines.extend(["## Patterns", ""])
            lines.extend(f"- {p}" for p in patterns)
            lines.append("")
        if edges:
            lines.extend(["## Sharp Edges", ""])
            lines.extend(f"- {e}" for e in edges)
            lines.append("")
    lines.extend(["## Recent Signals", ""])
    for event in ctx["events"][:8]:
        content = event["content"].replace("\n", " ")
        lines.append(f"- **{event['role']}**: {content[:220]}")
    return "\n".join(lines).strip() + "\n"
