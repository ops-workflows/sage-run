from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from shared.lib import knowledge_source_serving
from shared.lib.knowledge_source_publication import (
    KnowledgeSourcePublication,
    fail_knowledge_source_version,
    promote_knowledge_source_version,
)
from shared.lib.models import (
    BackgroundJobRun,
    KnowledgeSource,
    KnowledgeSourceVersion,
)

pytestmark = pytest.mark.asyncio


async def test_graph_diff_requires_exact_retained_head_and_compatible_baseline(
    db_session, async_engine, tmp_path, monkeypatch
):
    source = KnowledgeSource(
        canonical_alias="example",
        repository_url="https://github.example.com/org/application.git",
        default_ref="main",
    )
    db_session.add(source)
    await db_session.flush()
    base, head = [
        KnowledgeSourceVersion(
            source_id=source.id,
            commit_sha=sha,
            status="succeeded",
            graphify_version="test",
            extraction_config_hash="a" * 64,
        )
        for sha in ("1" * 40, "2" * 40)
    ]
    db_session.add_all([base, head])
    await db_session.flush()
    source.current_successful_version_id = head.id
    await db_session.commit()
    base_sha, base_id = base.commit_sha, base.id
    head_sha, head_id = head.commit_sha, head.id
    registry = knowledge_source_serving.KnowledgeSourceServingRegistry(cache_root=tmp_path, bucket="knowledge")
    monkeypatch.setattr(registry, "authorize", lambda *_: None)
    monkeypatch.setattr(
        knowledge_source_serving,
        "read_version_graph",
        lambda source, version, **_: {"nodes": [{"id": version.commit_sha}], "links": []},
    )
    catalog = knowledge_source_serving.KnowledgeSourceCatalog(registry)

    describe = knowledge_source_serving._describe_graph_diff

    def describe_after_release(*args, **kwargs):
        assert not db_session.in_transaction()
        return describe(*args, **kwargs)

    monkeypatch.setattr(knowledge_source_serving, "_describe_graph_diff", describe_after_release)
    async with async_engine.begin() as other_reader:
        lock_key = int.from_bytes(source.id.bytes[:8], byteorder="big", signed=True)
        await other_reader.execute(text("SELECT pg_advisory_xact_lock_shared(:key)"), {"key": lock_key})
        diff = await catalog.get_graph_diff(db_session, "reader", "example", base_sha, head_sha, head_id)
    assert diff["base_version_id"] == str(base_id)
    assert diff["counts"]["new_nodes"] == diff["counts"]["removed_nodes"] == 1
    with pytest.raises(knowledge_source_serving.KnowledgeSourceServingError, match="compatible retained baseline"):
        await catalog.get_graph_diff(db_session, "reader", "example", "3" * 40, head_sha, head_id)
    historical = await catalog.get_graph_diff(db_session, "reader", "example", base_sha, base_sha, base_id)
    assert historical["status"] == "no_changes"
    summary = await catalog.get_graph_diff(db_session, "reader", "example", base_sha, head_sha, head_id, view="paths")
    assert summary["paths"] == []
    assert summary["unanchored_changes"] == 2
    with pytest.raises(knowledge_source_serving.KnowledgeSourceServingError, match="retained successful version"):
        await catalog.get_graph_diff(db_session, "reader", "example", base_sha, head_sha, base_id)


async def test_persist_source_version_and_linked_run(db_session):
    source = KnowledgeSource(
        canonical_alias="example-org/application",
        repository_url="https://github.example.com/example-org/application.git",
        default_ref="main",
        include_paths=["src/**"],
    )
    db_session.add(source)
    await db_session.flush()

    version = KnowledgeSourceVersion(
        source_id=source.id,
        commit_sha="a" * 40,
        graphify_version="0.1.0",
        extraction_config_hash="b" * 64,
        status="succeeded",
        artifact_keys={
            "manifest": f"knowledge-sources/{source.id}/{'a' * 40}/manifest.json",
            "graph": f"knowledge-sources/{source.id}/{'a' * 40}/graph.json",
            "source": f"knowledge-sources/{source.id}/{'a' * 40}/source.tar.zst",
        },
        artifact_checksums={"graph": "sha256:graph", "source": "sha256:source"},
        file_count=12,
        node_count=48,
        edge_count=72,
    )
    db_session.add(version)
    await db_session.flush()

    source.current_successful_version_id = version.id
    run = BackgroundJobRun(
        job_type="knowledge_source_sync",
        scope=source.canonical_alias,
        trigger="manual",
        knowledge_source_id=source.id,
        knowledge_source_version_id=version.id,
        status="succeeded",
        summary={"commit_sha": version.commit_sha},
    )
    db_session.add(run)
    await db_session.commit()

    persisted_source = await db_session.get(KnowledgeSource, source.id)
    persisted_run = await db_session.get(BackgroundJobRun, run.id)

    assert persisted_source is not None
    assert persisted_source.current_successful_version_id == version.id
    assert persisted_run is not None
    assert persisted_run.knowledge_source_id == source.id
    assert persisted_run.knowledge_source_version_id == version.id


async def test_successful_publication_atomically_promotes_version_and_run(db_session):
    started_at = datetime.now(UTC) - timedelta(seconds=5)
    source = KnowledgeSource(
        canonical_alias="org/application",
        repository_url="https://github.example.com/org/application.git",
        default_ref="main",
    )
    db_session.add(source)
    await db_session.flush()
    version = KnowledgeSourceVersion(
        source_id=source.id,
        commit_sha="c" * 40,
        status="running",
        graphify_version="0.9.40",
        extraction_config_hash="d" * 64,
        started_at=started_at,
    )
    db_session.add(version)
    await db_session.flush()
    run = BackgroundJobRun(
        job_type="knowledge_source_sync",
        scope=source.canonical_alias,
        trigger="manual",
        knowledge_source_id=source.id,
        knowledge_source_version_id=version.id,
        status="running",
        started_at=started_at,
        heartbeat_at=started_at,
    )
    db_session.add(run)
    await db_session.commit()
    publication = KnowledgeSourcePublication(
        bucket="knowledge",
        artifact_keys={"graph": "knowledge-sources/source/commit/graph.json"},
        artifact_checksums={"graph": "sha256:abc"},
    )

    await promote_knowledge_source_version(
        db_session,
        source_id=source.id,
        version_id=version.id,
        run_id=run.id,
        publication=publication,
        file_count=3,
        node_count=8,
        edge_count=13,
        phase_timings={"extract": 1.25, "publish": 0.5},
    )

    await db_session.refresh(source)
    await db_session.refresh(run)
    assert source.current_successful_version_id == version.id
    assert version.status == "succeeded"
    assert version.artifact_keys == publication.artifact_keys
    assert run.status == "succeeded"
    assert run.summary["node_count"] == 8
    assert run.finished_at is not None


async def test_failed_version_preserves_previous_successful_pointer(db_session):
    started_at = datetime.now(UTC) - timedelta(seconds=5)
    source = KnowledgeSource(
        canonical_alias="org/application",
        repository_url="https://github.example.com/org/application.git",
        default_ref="main",
    )
    db_session.add(source)
    await db_session.flush()
    previous = KnowledgeSourceVersion(
        source_id=source.id,
        commit_sha="a" * 40,
        status="succeeded",
        graphify_version="0.9.40",
        extraction_config_hash="b" * 64,
    )
    attempted = KnowledgeSourceVersion(
        source_id=source.id,
        commit_sha="c" * 40,
        status="running",
        graphify_version="0.9.40",
        extraction_config_hash="d" * 64,
        started_at=started_at,
    )
    db_session.add_all([previous, attempted])
    await db_session.flush()
    source.current_successful_version_id = previous.id
    run = BackgroundJobRun(
        job_type="knowledge_source_sync",
        scope=source.canonical_alias,
        trigger="scheduled",
        knowledge_source_id=source.id,
        knowledge_source_version_id=attempted.id,
        status="running",
        started_at=started_at,
        heartbeat_at=started_at,
    )
    db_session.add(run)
    await db_session.commit()

    await fail_knowledge_source_version(
        db_session,
        source_id=source.id,
        version_id=attempted.id,
        run_id=run.id,
        failure_phase="publish",
        error="checksum mismatch",
        phase_timings={"extract": 1.25, "publish": 0.1},
    )

    await db_session.refresh(source)
    await db_session.refresh(run)
    assert source.current_successful_version_id == previous.id
    assert attempted.status == "failed"
    assert attempted.error == "checksum mismatch"
    assert run.status == "failed"
    assert run.summary["failure_phase"] == "publish"
