import pytest

from pattern_vault.store.db import (
    get_connection,
    get_stats,
    init_db,
    insert_insight,
    insert_pattern,
    search_fts,
    update_pattern,
)
from pattern_vault.store.vault_io import (
    EXPORT_FORMAT_VERSION,
    ImportFormatError,
    export_vault,
    import_vault,
)


def _seed(conn):
    insert_pattern(
        conn,
        name="Exponential retry helper",
        summary="Retries transient failures with exponential backoff.",
        code_text="def retry():\n    pass\n",
        category="resilience",
        language="python",
        tags=["retry", "backoff"],
        quality_signal="strong",
        quality_score=0.9,
        source_repo="acme/widgets",
        source_file="widgets/retry.py",
        line_start=1,
        line_end=5,
        source_url="https://github.com/acme/widgets/blob/main/widgets/retry.py",
    )
    insert_pattern(
        conn,
        name="JWT auth middleware",
        summary="Verifies a bearer token before handling the request.",
        code_text="def auth_middleware():\n    pass\n",
        category="api_pattern",
        language="python",
        tags=["auth", "jwt"],
    )
    insert_insight(
        conn,
        repo_path="acme/widgets",
        insight_text="Uses exponential backoff everywhere network calls happen.",
        tags=["resilience"],
    )


def test_export_contains_version_and_tool_version(tmp_path):
    conn = get_connection(tmp_path / "patterns.db")
    try:
        init_db(conn)
        _seed(conn)
        data = export_vault(conn)
    finally:
        conn.close()

    assert data["format_version"] == EXPORT_FORMAT_VERSION
    assert "pattern-vault" in data["exported_by"]
    assert len(data["patterns"]) == 2
    assert len(data["insights"]) == 1


def test_export_excludes_internal_fields_and_includes_user_fields(tmp_path):
    conn = get_connection(tmp_path / "patterns.db")
    try:
        init_db(conn)
        _seed(conn)
        data = export_vault(conn)
    finally:
        conn.close()

    retry = next(p for p in data["patterns"] if p["name"] == "Exponential retry helper")

    # Every user-visible field is present.
    for field in (
        "name", "category", "language", "tags", "summary",
        "quality_signal", "quality_score", "source_repo", "source_file",
        "line_start", "line_end", "source_url", "user_notes",
        "created_at", "updated_at", "code_text",
    ):
        assert field in retry

    assert retry["code_text"] == "def retry():\n    pass\n"
    assert retry["tags"] == ["retry", "backoff"]

    # No id, content_hash, chunk ids, or embeddings leak through.
    assert "id" not in retry
    assert "content_hash" not in retry
    assert "chunks" not in retry


def test_export_filters_by_category_and_language(tmp_path):
    conn = get_connection(tmp_path / "patterns.db")
    try:
        init_db(conn)
        _seed(conn)
        by_category = export_vault(conn, category="api_pattern")
        by_language = export_vault(conn, language="python")
        by_both_miss = export_vault(conn, category="api_pattern", language="go")
    finally:
        conn.close()

    assert [p["name"] for p in by_category["patterns"]] == ["JWT auth middleware"]
    assert len(by_language["patterns"]) == 2
    assert by_both_miss["patterns"] == []


def test_import_rejects_unknown_format_version(tmp_path):
    conn = get_connection(tmp_path / "patterns.db")
    try:
        init_db(conn)
        with pytest.raises(ImportFormatError):
            import_vault(conn, {"format_version": 999, "patterns": [], "insights": []})
    finally:
        conn.close()


def test_import_into_empty_vault_then_search_finds_pattern(tmp_path):
    source = get_connection(tmp_path / "source.db")
    target = get_connection(tmp_path / "target.db")
    try:
        init_db(source)
        init_db(target)
        _seed(source)
        data = export_vault(source)

        stats = import_vault(target, data)

        found = search_fts(target, "backoff", limit=5)
        target_stats = get_stats(target)
    finally:
        source.close()
        target.close()

    assert stats == {
        "patterns_imported": 2,
        "patterns_skipped": 0,
        "insights_imported": 1,
        "insights_skipped": 0,
    }
    assert [r["name"] for r in found] == ["Exponential retry helper"]
    assert target_stats["patterns"] == 2
    assert target_stats["insights"] == 1


def test_import_is_idempotent_and_keeps_local_user_notes(tmp_path):
    source = get_connection(tmp_path / "source.db")
    target = get_connection(tmp_path / "target.db")
    try:
        init_db(source)
        init_db(target)
        _seed(source)
        data = export_vault(source)

        first = import_vault(target, data)

        # The local vault adds its own note after the first import.
        pattern_id = search_fts(target, "retry", limit=1)[0]["id"]
        update_pattern(target, pattern_id, user_notes="Use this one, not the old copy.")

        second = import_vault(target, data)

        patterns_after = search_fts(target, "retry", limit=1)
        all_insights_after = get_stats(target)["insights"]
    finally:
        source.close()
        target.close()

    assert first["patterns_imported"] == 2
    assert second == {
        "patterns_imported": 0,
        "patterns_skipped": 2,
        "insights_imported": 0,
        "insights_skipped": 1,
    }
    assert patterns_after[0]["user_notes"] == "Use this one, not the old copy."
    assert all_insights_after == 1


def test_export_import_roundtrip_is_stable_ignoring_ids(tmp_path):
    source = get_connection(tmp_path / "source.db")
    target = get_connection(tmp_path / "target.db")
    try:
        init_db(source)
        init_db(target)
        _seed(source)

        first_export = export_vault(source)
        import_vault(target, first_export)
        second_export = export_vault(target)
    finally:
        source.close()
        target.close()

    # Compare patterns/insights independent of export timing metadata.
    def _sorted(data):
        return sorted(data["patterns"], key=lambda p: p["name"]), sorted(
            data["insights"], key=lambda i: i["insight_text"]
        )

    assert _sorted(first_export) == _sorted(second_export)
