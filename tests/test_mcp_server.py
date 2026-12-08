"""Tests for the MCP tool surface in pattern_vault/server/mcp_server.py.

A Claude Code (or claude.ai) session only ever sees what these async functions
return as JSON strings — it never touches store/db.py directly. These tests call
the tool functions the same way the MCP runtime does (`asyncio.run(tool(...))`,
parse the JSON string) against a throwaway database, so a change to db.py or to a
tool's output shape fails a test instead of silently changing what the client sees.
"""

import asyncio
import json

import pytest

from pattern_vault.server import mcp_server
from pattern_vault.store.db import get_connection, get_insight, init_db, insert_pattern


@pytest.fixture
def vault_db(tmp_path, monkeypatch):
    """Point both PATTERN_VAULT_DB and the tool module's cached DB_PATH at a temp file.

    mcp_server.DB_PATH is resolved once at import time, so setting the env var alone
    would not reach a module already imported by an earlier test file; tests still set
    the env var too, since that's the documented, supported way to point the server at
    a vault and other code (e.g. resolve_db_path called fresh) honors it directly.
    """
    db_path = tmp_path / "patterns.db"
    monkeypatch.setenv("PATTERN_VAULT_DB", str(db_path))
    monkeypatch.setattr(mcp_server, "DB_PATH", db_path)
    return db_path


def _call(coro):
    return json.loads(asyncio.run(coro))


RETRY_CODE = (
    "def retry_with_backoff(fn, attempts=3):\n"
    "    for i in range(attempts):\n"
    "        try:\n"
    "            return fn()\n"
    "        except Exception:\n"
    "            if i == attempts - 1:\n"
    "                raise\n"
)


def test_add_pattern_is_searchable_by_a_word_in_its_summary(vault_db):
    # A client that just saved a pattern must be able to find it again by meaning,
    # not just by id — that's the whole point of add_pattern + search_patterns.
    add_result = _call(
        mcp_server.add_pattern(
            name="Retry with backoff",
            summary="Retries a flaky call a fixed number of times before giving up.",
            code_text=RETRY_CODE,
            category="resilience",
            language="python",
            tags="retry,resilience",
        )
    )
    assert add_result["status"] == "stored"
    pattern_id = add_result["pattern_id"]

    search_result = _call(mcp_server.search_patterns("flaky"))
    assert search_result["count"] == 1
    assert search_result["results"][0]["id"] == pattern_id
    assert search_result["results"][0]["name"] == "Retry with backoff"


def test_add_pattern_dedupes_identical_code_by_content_hash(vault_db):
    # If a client (or a reindex) re-saves code it has already stored, it must get
    # back the same pattern id rather than create a duplicate the vault then has
    # to de-duplicate again at search time.
    first = _call(
        mcp_server.add_pattern(
            name="Retry with backoff",
            summary="Retries a flaky call before giving up.",
            code_text=RETRY_CODE,
            category="resilience",
            language="python",
        )
    )
    second = _call(
        mcp_server.add_pattern(
            name="Retry with backoff (renamed)",
            summary="A different summary for the exact same code.",
            code_text=RETRY_CODE,
            category="resilience",
            language="python",
        )
    )

    assert first["pattern_id"] == second["pattern_id"]

    conn = get_connection(vault_db)
    try:
        init_db(conn)
        count = conn.execute("SELECT COUNT(*) FROM patterns").fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_search_patterns_results_are_compact(vault_db):
    # search_patterns is the tool a client calls first and often; if it ever starts
    # returning full code text, every search response balloons in size for no benefit
    # (get_pattern exists for that). It must still surface quality_score, since that's
    # the only numeric ranking signal a client has to prefer one result over another.
    conn = get_connection(vault_db)
    try:
        init_db(conn)
        insert_pattern(
            conn,
            name="Retry with backoff",
            summary="Retries a flaky call before giving up.",
            code_text=RETRY_CODE,
            category="resilience",
            language="python",
            quality_score=0.87,
        )
    finally:
        conn.close()

    result = _call(mcp_server.search_patterns("flaky"))
    compact = result["results"][0]

    assert compact["quality_score"] == 0.87
    assert "code_text" not in compact
    assert "code" not in compact
    assert RETRY_CODE not in json.dumps(compact)


def test_get_pattern_tool_returns_full_code_for_an_existing_id(vault_db):
    # get_pattern is the only tool that should hand back code text; a client calls it
    # after search_patterns once it has decided a result is worth reading in full.
    add_result = _call(
        mcp_server.add_pattern(
            name="Retry with backoff",
            summary="Retries a flaky call before giving up.",
            code_text=RETRY_CODE,
            category="resilience",
            language="python",
        )
    )

    full = _call(mcp_server.get_pattern_tool(add_result["pattern_id"]))

    assert full["name"] == "Retry with backoff"
    assert any(chunk["code_text"] == RETRY_CODE for chunk in full["chunks"])


def test_get_pattern_tool_reports_a_clear_error_for_a_missing_id(vault_db):
    # A client that gets a malformed id (e.g. a stale search result) needs an
    # unambiguous error object back, not a crash or a silently empty pattern.
    result = _call(mcp_server.get_pattern_tool(999_999))

    assert "error" in result
    assert "999999" in result["error"]


def test_save_insight_persists_the_observation_for_the_repo(vault_db):
    # save_insight is for repo-level observations that aren't tied to one pattern;
    # the client only gets an id back, so the only way to check "did it really get
    # stored" is to read it back from the vault directly.
    result = _call(
        mcp_server.save_insight(
            repo_path="/repos/example",
            insight_text="Uses dependency injection consistently across services.",
            tags="architecture,di",
        )
    )
    assert result["status"] == "saved"

    conn = get_connection(vault_db)
    try:
        init_db(conn)
        stored = get_insight(conn, result["insight_id"])
    finally:
        conn.close()

    assert stored["repo_path"] == "/repos/example"
    assert stored["tags"] == ["architecture", "di"]


def test_list_tags_tool_without_category_returns_the_union_of_all_tags(vault_db):
    # Discovery: a client exploring an unfamiliar vault calls list_tags with no
    # filter first to see what's there at all.
    _call(
        mcp_server.add_pattern(
            name="Retry with backoff",
            summary="Retries a flaky call.",
            code_text=RETRY_CODE,
            category="resilience",
            tags="retry,async",
        )
    )
    _call(
        mcp_server.add_pattern(
            name="Config loader",
            summary="Loads config from a TOML file.",
            code_text="def load():\n    return {}\n",
            category="config",
            tags="config,toml",
        )
    )

    result = _call(mcp_server.list_tags_tool())

    assert result["tags"] == ["async", "config", "retry", "toml"]
    assert result["count"] == 4


def test_list_tags_tool_with_category_filters_to_that_categorys_tags(vault_db):
    # Once a client knows which category it cares about, filtering avoids tags
    # from unrelated categories cluttering the suggestion list.
    _call(
        mcp_server.add_pattern(
            name="Retry with backoff",
            summary="Retries a flaky call.",
            code_text=RETRY_CODE,
            category="resilience",
            tags="retry,async",
        )
    )
    _call(
        mcp_server.add_pattern(
            name="Config loader",
            summary="Loads config from a TOML file.",
            code_text="def load():\n    return {}\n",
            category="config",
            tags="config,toml",
        )
    )

    result = _call(mcp_server.list_tags_tool(category="config"))

    assert result["tags"] == ["config", "toml"]


def test_list_categories_tool_returns_only_categories_actually_in_use(vault_db):
    # A client should never be offered a category filter that would return zero
    # results — list_categories must reflect stored data, not the full taxonomy
    # from the extraction prompt.
    _call(
        mcp_server.add_pattern(
            name="Retry with backoff",
            summary="Retries a flaky call.",
            code_text=RETRY_CODE,
            category="resilience",
        )
    )
    _call(
        mcp_server.add_pattern(
            name="Config loader",
            summary="Loads config from a TOML file.",
            code_text="def load():\n    return {}\n",
            category="config",
        )
    )

    result = _call(mcp_server.list_categories_tool())

    assert result["categories"] == ["config", "resilience"]
    assert result["count"] == 2


def test_vault_stats_reflects_stored_patterns_and_insights(vault_db):
    # vault_stats is how a client (or a human in the UI) sanity-checks the vault
    # is non-empty and sized the way they expect before relying on search results.
    _call(
        mcp_server.add_pattern(
            name="Retry with backoff",
            summary="Retries a flaky call.",
            code_text=RETRY_CODE,
            category="resilience",
            language="python",
        )
    )
    _call(
        mcp_server.save_insight(
            repo_path="/repos/example",
            insight_text="Consistent error handling across modules.",
        )
    )

    stats = _call(mcp_server.vault_stats())

    assert stats["patterns"] == 1
    assert stats["chunks"] == 1
    assert stats["insights"] == 1
    assert stats["categories"] == ["resilience"]
    assert stats["languages"] == ["python"]


def test_reindex_dry_run_reports_files_and_chunks_without_calling_the_model(
    vault_db, tmp_path, monkeypatch
):
    # dry_run exists so a client can preview the cost/size of an index job before
    # spending any model calls on it. If this ever reaches the extractor, it would
    # make network calls and spend tokens the dry run promised not to spend.
    from pattern_vault.indexer import batch as batch_module

    def _fail_if_called(*_args, **_kwargs):
        raise AssertionError("dry_run must not call the extractor")

    monkeypatch.setattr(batch_module, "extract_patterns_sync", _fail_if_called)

    fixture_dir = tmp_path / "fixture_repo"
    fixture_dir.mkdir()
    (fixture_dir / "service.py").write_text(
        "def useful_retry(value):\n"
        "    if not value:\n"
        "        return 'fallback'\n"
        "    return value\n",
        encoding="utf-8",
    )

    result = _call(
        mcp_server.reindex(str(fixture_dir), repo_name="fixture", dry_run=True)
    )

    assert result["files_scanned"] == 1
    assert result["chunks_extracted"] == 1
    assert result["patterns_stored"] == 0
    assert result["errors"] == []
    assert any("Dry run" in line for line in result["log"])
