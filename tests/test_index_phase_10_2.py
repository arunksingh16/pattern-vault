import asyncio
import json
from types import SimpleNamespace

from pattern_vault.api.routes import workspace
from pattern_vault.indexer import batch as batch_module
from pattern_vault.indexer import chunker
from pattern_vault.indexer.batch import index_directory
from pattern_vault.indexer.extractor import (
    ExtractionResponseError,
    ExtractionResult,
    extract_patterns_sync,
)
from pattern_vault.indexer.profiles import INDEXING_PROFILES, IndexingProfile
from pattern_vault.server import mcp_server
from pattern_vault.store.db import get_connection, get_index_job, init_db


class _FakeMessages:
    def __init__(self, response):
        self.response = response

    def create(self, **_kwargs):
        return self.response


class _FakeClient:
    def __init__(self, response):
        self.messages = _FakeMessages(response)


def test_extract_patterns_sync_rejects_empty_content(monkeypatch, tmp_path):
    monkeypatch.setenv("PATTERN_VAULT_BACKEND", "anthropic")
    monkeypatch.delenv("PATTERN_VAULT_MODEL", raising=False)
    response = SimpleNamespace(content=[], usage=None)
    monkeypatch.setattr("pattern_vault.client.make_client", lambda *_args, **_kwargs: _FakeClient(response))

    try:
        extract_patterns_sync([_chunk_payload()], db_path=tmp_path / "patterns.db")
    except ExtractionResponseError as exc:
        assert "no content blocks returned" in str(exc)
        assert "anthropic/claude-opus-5-5" in str(exc)
    else:
        raise AssertionError("Expected empty extraction content to fail")


def test_extract_patterns_sync_uses_first_text_block(monkeypatch, tmp_path):
    response = SimpleNamespace(
        content=[
            SimpleNamespace(type="tool_use", input={}),
            SimpleNamespace(
                type="text",
                text='[{"chunk_index": 0, "is_pattern": true, "name": "Retry helper"}]',
            ),
        ],
        usage=None,
    )
    monkeypatch.setattr("pattern_vault.client.make_client", lambda *_args, **_kwargs: _FakeClient(response))

    results = extract_patterns_sync([_chunk_payload()], db_path=tmp_path / "patterns.db")

    assert len(results) == 1
    assert results[0].is_pattern is True
    assert results[0].name == "Retry helper"


def test_extract_patterns_sync_rejects_invalid_json(monkeypatch, tmp_path):
    response = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="not json")],
        usage=None,
    )
    monkeypatch.setattr("pattern_vault.client.make_client", lambda *_args, **_kwargs: _FakeClient(response))

    try:
        extract_patterns_sync([_chunk_payload()], db_path=tmp_path / "patterns.db")
    except ExtractionResponseError as exc:
        assert "invalid JSON" in str(exc)
    else:
        raise AssertionError("Expected malformed extraction JSON to fail")


def test_extract_patterns_sync_rejects_malformed_result_shape(monkeypatch, tmp_path):
    response = SimpleNamespace(
        content=[SimpleNamespace(type="text", text='[{"chunk_index": "0", "is_pattern": true}]')],
        usage=None,
    )
    monkeypatch.setattr("pattern_vault.client.make_client", lambda *_args, **_kwargs: _FakeClient(response))

    try:
        extract_patterns_sync([_chunk_payload()], db_path=tmp_path / "patterns.db")
    except ExtractionResponseError as exc:
        assert "chunk_index is not an integer" in str(exc)
    else:
        raise AssertionError("Expected malformed extraction result shape to fail")


def test_index_directory_retries_extraction_and_continues(monkeypatch, tmp_path):
    source = tmp_path / "service.py"
    source.write_text(
        "def useful_retry(value):\n"
        "    if not value:\n"
        "        return 'fallback'\n"
        "    return value\n",
        encoding="utf-8",
    )
    attempts = 0
    logs = []

    def flaky_extract(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("temporary provider failure")
        return []

    monkeypatch.setattr(batch_module, "extract_patterns_sync", flaky_extract)
    monkeypatch.setattr(batch_module, "EXTRACTION_BACKOFF_SECONDS", 0)

    stats = index_directory(
        tmp_path,
        db_path=tmp_path / "patterns.db",
        on_progress=logs.append,
    )

    assert attempts == 3
    assert stats.errors == []
    assert any("Retrying extraction for batch 1 (chunks 1-1)" in line for line in logs)


def test_index_directory_reports_human_batch_and_chunk_range(monkeypatch, tmp_path):
    source = tmp_path / "service.py"
    source.write_text(
        "def useful_retry(value):\n"
        "    if not value:\n"
        "        return 'fallback'\n"
        "    return value\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        batch_module,
        "extract_patterns_sync",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("bad response")),
    )
    monkeypatch.setattr(batch_module, "EXTRACTION_BACKOFF_SECONDS", 0)

    stats = index_directory(tmp_path, db_path=tmp_path / "patterns.db")

    assert stats.errors == [
        "Extraction error at batch 1 (chunks 1-1) after 3 attempts: bad response"
    ]


def test_index_directory_curated_profile_rejects_low_quality_pattern(monkeypatch, tmp_path):
    source = tmp_path / "service.py"
    source.write_text(
        "def useful_retry(value):\n"
        "    if not value:\n"
        "        return 'fallback'\n"
        "    return value\n",
        encoding="utf-8",
    )
    logs = []

    monkeypatch.setattr(
        batch_module,
        "extract_patterns_sync",
        lambda *_args, **_kwargs: [
            ExtractionResult(
                chunk_index=0,
                is_pattern=True,
                name="Small helper",
                category="utility",
                quality_score=0.6,
            )
        ],
    )

    stats = index_directory(
        tmp_path,
        db_path=tmp_path / "patterns.db",
        on_progress=logs.append,
        profile="curated",
    )

    assert stats.patterns_found == 1
    assert stats.patterns_stored == 0
    assert stats.patterns_rejected == 1
    assert any("Rejected: [utility] Small helper" in line for line in logs)


def test_index_directory_filters_manifest_before_chunking(tmp_path):
    src_dir = tmp_path / "src"
    tests_dir = tmp_path / "tests"
    src_dir.mkdir()
    tests_dir.mkdir()

    (src_dir / "service.py").write_text(
        "def useful_retry(value):\n"
        "    if not value:\n"
        "        return 'fallback'\n"
        "    return value\n",
        encoding="utf-8",
    )
    (src_dir / "ignored.ts").write_text(
        "export function ignored(value: string) {\n"
        "  return value\n"
        "}\n",
        encoding="utf-8",
    )
    (tests_dir / "test_service.py").write_text(
        "def test_retry():\n"
        "    assert True\n",
        encoding="utf-8",
    )

    stats = index_directory(
        tmp_path,
        db_path=tmp_path / "patterns.db",
        dry_run=True,
        include_languages=["python"],
        include_paths=["src/**"],
        exclude_paths=["tests/**"],
    )

    assert stats.files_scanned == 1
    assert stats.chunks_extracted == 1


def test_index_directory_reindex_skips_stored_chunks_not_files(monkeypatch, tmp_path):
    # files_skipped must mean files the scanner dropped; the dashboard shows it as such
    # during a job, so the final stats must not overwrite it with a chunk count.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "service.py").write_text(
        "def useful_retry(value):\n"
        "    if not value:\n"
        "        return 'fallback'\n"
        "    return value\n",
        encoding="utf-8",
    )
    (repo / "notes.txt").write_text("not source\n", encoding="utf-8")
    db_path = tmp_path / "patterns.db"
    extracted_batches = []

    def fake_extract(chunks, **_kwargs):
        extracted_batches.append(chunks)
        return [
            ExtractionResult(
                chunk_index=0,
                is_pattern=True,
                name="Retry fallback",
                category="resilience",
                quality_score=0.95,
            )
        ]

    monkeypatch.setattr(batch_module, "extract_patterns_sync", fake_extract)

    first = index_directory(repo, db_path=db_path)
    second = index_directory(repo, db_path=db_path)

    assert first.patterns_stored == 1
    # A chunk already stored as a pattern is not sent to the model again.
    assert len(extracted_batches) == 1
    assert second.chunks_skipped == 1
    assert second.chunks_extracted == 0
    assert first.files_skipped == second.files_skipped == 1


def test_index_directory_stores_quality_score_for_search(monkeypatch, tmp_path):
    # The score is the only numeric quality signal we get from the model; it must
    # survive storage so search can rank by it and agents can see it.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "service.py").write_text(
        "def useful_retry(value):\n"
        "    if not value:\n"
        "        return 'fallback'\n"
        "    return value\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "patterns.db"
    monkeypatch.setattr(
        batch_module,
        "extract_patterns_sync",
        lambda *_args, **_kwargs: [
            ExtractionResult(
                chunk_index=0,
                is_pattern=True,
                name="Retry fallback",
                category="resilience",
                summary="Retry with a fallback value",
                quality_score=0.9,
            )
        ],
    )
    monkeypatch.setattr(mcp_server, "DB_PATH", db_path)

    index_directory(repo, db_path=db_path)
    results = json.loads(asyncio.run(mcp_server.search_patterns("retry")))["results"]

    assert results[0]["quality_score"] == 0.9


def test_index_directory_splits_oversized_function_into_pieces(monkeypatch, tmp_path):
    # A ~50k-token function with no inner symbols or blank lines must be split on raw
    # line count into pieces that fit, instead of being dropped whole.
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "service.py").write_text(
        "def useful_retry(value):\n"
        "    if not value:\n"
        "        return 'fallback'\n"
        "    return value\n"
        "\n"
        "\n"
        "def generated_table():\n" + "    x = 1\n" * 20_000,
        encoding="utf-8",
    )
    sent_symbols = []

    def fake_extract(chunks, **_kwargs):
        sent_symbols.extend(chunk["symbol_name"] for chunk in chunks)
        return []

    monkeypatch.setattr(batch_module, "extract_patterns_sync", fake_extract)

    stats = index_directory(repo, db_path=tmp_path / "patterns.db")
    dry_stats = index_directory(repo, db_path=tmp_path / "patterns.db", dry_run=True)

    assert "useful_retry" in sent_symbols
    assert sum(name.startswith("generated_table") for name in sent_symbols) > 1
    assert stats.chunks_split == 1
    assert stats.chunks_oversized == 0
    assert stats.chunks_extracted == len(sent_symbols)
    # A dry run must show the same counts, so users see the effect before paying for a run.
    assert dry_stats.chunks_split == 1
    assert dry_stats.chunks_oversized == 0
    assert dry_stats.chunks_extracted == stats.chunks_extracted


def test_index_directory_splits_oversized_class_into_methods(monkeypatch, tmp_path):
    # A class over the limit whose methods each fit must be indexed as its methods,
    # with correct line ranges, instead of being dropped whole.
    repo = tmp_path / "repo"
    repo.mkdir()
    method_count = 500
    source_lines = ["class Big:"]
    for index in range(method_count):
        source_lines.append(f"    def method_{index}(self):")
        source_lines.append(f"        return {index}")
        source_lines.append("")
    (repo / "service.py").write_text("\n".join(source_lines) + "\n", encoding="utf-8")

    sent_chunks = []

    def fake_extract(chunks, **_kwargs):
        sent_chunks.extend(chunks)
        return []

    monkeypatch.setattr(batch_module, "extract_patterns_sync", fake_extract)

    stats = index_directory(repo, db_path=tmp_path / "patterns.db")

    assert stats.chunks_split == 1
    assert stats.chunks_oversized == 0
    names = [chunk["symbol_name"] for chunk in sent_chunks]
    assert "Big.method_0" in names
    assert f"Big.method_{method_count - 1}" in names
    assert len(names) == method_count
    for chunk in sent_chunks:
        line = source_lines[chunk["line_start"] - 1]
        assert line.strip().startswith("def method_")


def test_index_directory_drops_piece_that_still_cannot_be_split(monkeypatch, tmp_path):
    # Splitting pulls the short header line out on its own, but one single enormous
    # line can't be split further without cutting mid-line, so it stays dropped.
    repo = tmp_path / "repo"
    repo.mkdir()
    huge_line = "    x = " + "1" * 20_000
    (repo / "service.py").write_text(
        "def generated_blob():\n" + huge_line + "\n    return 1\n",
        encoding="utf-8",
    )
    sent_symbols = []

    def fake_extract(chunks, **_kwargs):
        sent_symbols.extend(chunk["symbol_name"] for chunk in chunks)
        return []

    monkeypatch.setattr(batch_module, "extract_patterns_sync", fake_extract)

    stats = index_directory(repo, db_path=tmp_path / "patterns.db")

    assert stats.chunks_split == 1
    assert stats.chunks_oversized == 1
    assert all("generated_blob" in name for name in sent_symbols)
    # The header and return lines were small enough to send; the huge line was not.
    assert len(sent_symbols) == 2


def test_workspace_job_reports_languages_without_ast_grammar(monkeypatch, tmp_path):
    # The Ingestion panel warns from this list: files in these languages are split on
    # blank lines, so their patterns can be fragments instead of whole functions.
    monkeypatch.setitem(chunker.GRAMMAR_MODULES, "go", "tree_sitter_not_installed")
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "main.go").write_text("package main\n\nfunc main() {\n\tprintln(1)\n}\n", encoding="utf-8")
    (repo / "service.py").write_text("def handler():\n    return 1\n", encoding="utf-8")
    db_path = tmp_path / "patterns.db"
    monkeypatch.setattr(workspace, "DB_PATH", db_path)

    async def run_job():
        manager = workspace.WorkspaceIndexManager()
        job = await manager.create_job(repo, "repo", "path", "repo", True, "curated")
        await job.task
        return job

    job = asyncio.run(run_job())

    conn = get_connection(db_path)
    try:
        init_db(conn)
        record = get_index_job(conn, job.job_id)
    finally:
        conn.close()

    assert job.stats["fallback_languages"] == ["go"]
    # Persisted, so the warning survives a page refresh and job replay.
    assert record["stats"]["fallback_languages"] == ["go"]


def test_index_directory_profile_budget_stops_after_limit(monkeypatch, tmp_path):
    for index in range(6):
        source = tmp_path / f"service_{index}.py"
        source.write_text(
            f"def useful_retry_{index}(value):\n"
            "    if not value:\n"
            "        return 'fallback'\n"
            "    return value\n",
            encoding="utf-8",
        )

    monkeypatch.setattr(batch_module, "BATCH_SIZE", 2)
    monkeypatch.setattr(
        "pattern_vault.indexer.profiles.INDEXING_PROFILES",
        {
            **INDEXING_PROFILES,
            "curated": IndexingProfile(
                name="curated",
                label="Curated",
                min_quality_score=0.8,
                small_repo_budget=1,
                medium_repo_budget=1,
                large_repo_budget=1,
                guidance="test guidance",
            ),
        },
    )
    calls = 0

    def fake_extract(chunks, **_kwargs):
        nonlocal calls
        calls += 1
        return [
            ExtractionResult(
                chunk_index=index,
                is_pattern=True,
                name=f"Pattern {index}",
                category="utility",
                quality_score=0.95,
            )
            for index, _chunk in enumerate(chunks)
        ]

    monkeypatch.setattr(batch_module, "extract_patterns_sync", fake_extract)

    stats = index_directory(
        tmp_path,
        db_path=tmp_path / "patterns.db",
        profile="curated",
    )

    assert calls == 1
    assert stats.patterns_stored == 1


def test_workspace_job_persists_completed_with_errors(monkeypatch, tmp_path):
    db_path = tmp_path / "patterns.db"
    monkeypatch.setattr(workspace, "DB_PATH", db_path)

    def fake_index_directory(
        _path,
        _db_path,
        _repo_name,
        _api_key,
        on_progress,
        _dry_run,
        _profile,
        _include_languages,
        _include_paths,
        _exclude_paths,
    ):
        on_progress("Done. Found 1 patterns, stored 1.")
        return batch_module.IndexStats(
            files_scanned=1,
            chunks_extracted=1,
            patterns_found=1,
            patterns_stored=1,
            patterns_rejected=0,
            errors=["Extraction error at batch 1 (chunks 1-1) after 3 attempts: bad response"],
        )

    monkeypatch.setattr(workspace, "index_directory", fake_index_directory)

    async def run_job():
        manager = workspace.WorkspaceIndexManager()
        job = await manager.create_job(tmp_path, "repo", "path", "repo", False, "curated")
        await job.task
        return job

    job = asyncio.run(run_job())

    conn = get_connection(db_path)
    try:
        init_db(conn)
        record = get_index_job(conn, job.job_id)
    finally:
        conn.close()

    assert job.status == "completed_with_errors"
    assert job.error.startswith("Completed with 1 error. First error:")
    assert record["status"] == "completed_with_errors"
    assert record["error"] == job.error
    assert record["profile"] == "curated"


def test_workspace_job_persists_filter_selections(monkeypatch, tmp_path):
    db_path = tmp_path / "patterns.db"
    monkeypatch.setattr(workspace, "DB_PATH", db_path)

    async def run_job():
        manager = workspace.WorkspaceIndexManager()
        job = await manager.create_job(
            tmp_path,
            "repo",
            "path",
            "repo",
            True,
            "balanced",
            ["python", "typescript"],
            ["src/**"],
            ["tests/**"],
        )
        await job.task
        return job

    job = asyncio.run(run_job())

    conn = get_connection(db_path)
    try:
        init_db(conn)
        record = get_index_job(conn, job.job_id)
    finally:
        conn.close()

    assert job.include_languages == ["python", "typescript"]
    assert job.include_paths == ["src/**"]
    assert job.exclude_paths == ["tests/**"]
    assert record["profile"] == "balanced"
    assert record["include_languages"] == ["python", "typescript"]
    assert record["include_paths"] == ["src/**"]
    assert record["exclude_paths"] == ["tests/**"]


def test_stream_index_replay_starts_with_job_summary(monkeypatch, tmp_path):
    db_path = tmp_path / "patterns.db"
    monkeypatch.setattr(workspace, "DB_PATH", db_path)

    conn = get_connection(db_path)
    try:
        init_db(conn)
        workspace_id = "job-1"
        stats = {
            "files_discovered": 2,
            "files_skipped": 1,
            "files_scanned": 1,
            "chunks_extracted": 3,
            "patterns_found": 0,
            "patterns_stored": 0,
            "patterns_rejected": 0,
            "current_stage": "scan",
        }
        from pattern_vault.store.db import append_index_job_event, create_index_job

        create_index_job(
            conn,
            workspace_id,
            "repo",
            "path",
            str(tmp_path),
            repo_name="repo",
            dry_run=False,
            index_profile="balanced",
            include_languages=["python"],
            include_paths=["src/**"],
            exclude_paths=["tests/**"],
            status="running",
            stats=stats,
        )
        append_index_job_event(
            conn,
            workspace_id,
            {"type": "log", "message": "Scanning repo", "stats": stats},
        )
    finally:
        conn.close()

    class _Request:
        def __init__(self):
            self.app = SimpleNamespace(
                state=SimpleNamespace(workspace_index_manager=workspace.WorkspaceIndexManager())
            )

        async def is_disconnected(self):
            return False

    async def collect_chunks():
        response = await workspace.stream_index(workspace_id, _Request())
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(collect_chunks())
    payloads = [
        json.loads(chunk.removeprefix("data: ").strip())
        for chunk in chunks
        if chunk.startswith("data: ")
    ]

    assert payloads[0]["type"] == "job_summary"
    assert payloads[0]["job"]["profile"] == "balanced"
    assert payloads[0]["job"]["include_languages"] == ["python"]
    assert payloads[0]["job"]["include_paths"] == ["src/**"]
    assert payloads[0]["job"]["exclude_paths"] == ["tests/**"]
    assert payloads[1]["type"] == "log"


def _chunk_payload() -> dict:
    return {
        "code": "def useful_retry(value):\n    return value\n",
        "file_path": "service.py",
        "language": "python",
        "symbol_name": "useful_retry",
        "symbol_type": "function",
        "line_start": 1,
        "line_end": 2,
    }


def test_running_job_keeps_its_backend_after_a_settings_save(monkeypatch, tmp_path, write_config):
    # Spec: a Settings save applies to the next job; a running job must not jump to a
    # different (possibly paid) backend halfway through.
    from pattern_vault import client as client_module

    for name in ("PATTERN_VAULT_BACKEND", "PATTERN_VAULT_MODEL"):
        monkeypatch.delenv(name, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    for index in range(3):
        (repo / f"service_{index}.py").write_text(
            f"def handler_{index}(value):\n    return value + {index}\n", encoding="utf-8"
        )
    write_config('[model]\nbackend = "anthropic"\nmodel = "first-model"\n')
    calls = []

    class FakeClient:
        def __init__(self, backend):
            self.backend = backend
            self.messages = self

        def create(self, **kwargs):
            calls.append((self.backend, kwargs["model"]))
            write_config('[model]\nbackend = "ollama"\nmodel = "second-model"\n')
            return SimpleNamespace(content=[SimpleNamespace(type="text", text="[]")], usage=None)

    monkeypatch.setattr(
        client_module,
        "make_client",
        lambda overrides=None, **_kwargs: FakeClient(client_module.get_backend(overrides)),
    )
    monkeypatch.setattr(batch_module, "BATCH_SIZE", 1)

    index_directory(repo, db_path=tmp_path / "patterns.db")

    assert calls == [("anthropic", "first-model")] * 3
