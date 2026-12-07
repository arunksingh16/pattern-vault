"""
Pattern Vault — export/import of the vault as a portable JSON file.

Exports every user-visible pattern field plus code text and repo insights.
Excludes chat sessions, index jobs, token usage, cloned repo paths, and
embeddings — none of which are portable or meaningful on another machine.

Import reuses `insert_pattern`/`insert_insight` from `store/db.py` so FTS
triggers and the existing `content_hash` dedup stay in sync; it never writes
SQL of its own.
"""

import json
import time
from importlib.metadata import PackageNotFoundError, version
from typing import Optional

from . import db

# Bump this when the JSON shape changes in a way older imports can't read.
EXPORT_FORMAT_VERSION = 1


class ImportFormatError(ValueError):
    """Raised when a file's format_version isn't one this build understands."""


def _tool_version() -> str:
    try:
        return version("pattern-vault")
    except PackageNotFoundError:
        return "unknown"


def export_vault(
    conn,
    category: Optional[str] = None,
    language: Optional[str] = None,
) -> dict:
    """Build a JSON-serializable snapshot of patterns (with code) and insights.

    `category`/`language` filter which patterns are included; insights have
    neither field, so they're always exported in full.
    """
    query = "SELECT * FROM patterns"
    conditions = []
    params: list = []
    if category:
        conditions.append("category = ?")
        params.append(category)
    if language:
        conditions.append("language = ?")
        params.append(language)
    if conditions:
        query += " WHERE " + " AND ".join(conditions)
    query += " ORDER BY id"

    patterns = []
    for row in conn.execute(query, params).fetchall():
        p = dict(row)
        chunk = conn.execute(
            "SELECT code_text FROM chunks WHERE pattern_id = ? ORDER BY id LIMIT 1",
            (p["id"],),
        ).fetchone()
        patterns.append(
            {
                "name": p["name"],
                "category": p["category"],
                "language": p["language"],
                "tags": json.loads(p["tags"]),
                "summary": p["summary"],
                "quality_signal": p["quality_signal"],
                "quality_score": p["quality_score"],
                "source_repo": p["source_repo"],
                "source_file": p["source_file"],
                "line_start": p["line_start"],
                "line_end": p["line_end"],
                "source_url": p["source_url"],
                "user_notes": p["user_notes"],
                "created_at": p["created_at"],
                "updated_at": p["updated_at"],
                "code_text": chunk["code_text"] if chunk else "",
            }
        )

    insight_rows = conn.execute(
        "SELECT repo_path, insight_text, tags, created_at FROM repo_insights ORDER BY id"
    ).fetchall()
    insights = [
        {
            "repo_path": row["repo_path"],
            "insight_text": row["insight_text"],
            "tags": json.loads(row["tags"]),
            "created_at": row["created_at"],
        }
        for row in insight_rows
    ]

    return {
        "format_version": EXPORT_FORMAT_VERSION,
        "exported_by": f"pattern-vault {_tool_version()}",
        "exported_at": time.time(),
        "patterns": patterns,
        "insights": insights,
    }


def import_vault(conn, data: dict) -> dict:
    """Load an export produced by `export_vault` into the current vault.

    Idempotent: re-importing the same file adds nothing new. Patterns dedup on
    `content_hash` (via `insert_pattern`), so an existing pattern is left as-is
    — including its local `user_notes` — rather than overwritten. Insights
    dedup on an exact (repo_path, insight_text) match.

    Raises `ImportFormatError` if `data["format_version"]` isn't one this
    build understands.
    """
    format_version = data.get("format_version")
    if format_version != EXPORT_FORMAT_VERSION:
        raise ImportFormatError(
            f"Unknown export format_version {format_version!r}. "
            f"This build of pattern-vault reads format_version {EXPORT_FORMAT_VERSION}."
        )

    patterns_imported = 0
    patterns_skipped = 0
    for p in data.get("patterns", []):
        code_text = p.get("code_text", "")
        already_present = db.pattern_exists(conn, code_text) is not None
        new_id = db.insert_pattern(
            conn,
            name=p["name"],
            summary=p["summary"],
            code_text=code_text,
            category=p.get("category", "general"),
            language=p.get("language", "unknown"),
            tags=p.get("tags"),
            quality_signal=p.get("quality_signal"),
            quality_score=p.get("quality_score"),
            source_repo=p.get("source_repo"),
            source_file=p.get("source_file"),
            line_start=p.get("line_start"),
            line_end=p.get("line_end"),
            source_url=p.get("source_url"),
            created_at=p.get("created_at"),
            updated_at=p.get("updated_at"),
        )
        if already_present:
            patterns_skipped += 1
        else:
            patterns_imported += 1
            # insert_pattern has no user_notes param (only update_pattern sets it);
            # apply it here, but only for a pattern we just created — an existing
            # one keeps whatever local user_notes it already has.
            if p.get("user_notes"):
                db.update_pattern(conn, new_id, user_notes=p["user_notes"])

    insights_imported = 0
    insights_skipped = 0
    for i in data.get("insights", []):
        repo_path = i["repo_path"]
        insight_text = i["insight_text"]
        if db.find_insight(conn, repo_path, insight_text) is not None:
            insights_skipped += 1
            continue
        db.insert_insight(
            conn, repo_path, insight_text, i.get("tags"), created_at=i.get("created_at")
        )
        insights_imported += 1

    return {
        "patterns_imported": patterns_imported,
        "patterns_skipped": patterns_skipped,
        "insights_imported": insights_imported,
        "insights_skipped": insights_skipped,
    }
