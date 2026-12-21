"""SQLAlchemy async engine and session factory."""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateIndex, CreateTable

from shared.lib.config import settings
from shared.lib.models import KnowledgeChunk, KnowledgeDocumentRevision, KnowledgeSourceVersionDocument

logger = logging.getLogger(__name__)

engine = create_async_engine(
    settings.dsn,
    pool_size=20,
    max_overflow=10,
    pool_pre_ping=True,
)

async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

_schema_ready = False


async def _ensure_knowledge_schema(conn: AsyncConnection) -> None:
    """Extend legacy Git registries without replacing identities or promoted pointers."""
    statements = (
        "CREATE EXTENSION IF NOT EXISTS vector",
        "ALTER TABLE control_plane.knowledge_sources ADD COLUMN IF NOT EXISTS display_name TEXT",
        "ALTER TABLE control_plane.knowledge_sources ADD COLUMN IF NOT EXISTS "
        "source_kind TEXT NOT NULL DEFAULT 'github'",
        "ALTER TABLE control_plane.knowledge_sources ADD COLUMN IF NOT EXISTS "
        "index_kind TEXT NOT NULL DEFAULT 'code_graph'",
        "ALTER TABLE control_plane.knowledge_sources ADD COLUMN IF NOT EXISTS "
        "source_config JSONB NOT NULL DEFAULT '{}'",
        "ALTER TABLE control_plane.knowledge_sources ADD COLUMN IF NOT EXISTS serving_suspended_at TIMESTAMPTZ",
        "ALTER TABLE control_plane.knowledge_sources ADD COLUMN IF NOT EXISTS serving_suspension_reason TEXT",
        "ALTER TABLE control_plane.knowledge_sources ALTER COLUMN repository_url DROP NOT NULL",
        "ALTER TABLE control_plane.knowledge_sources ALTER COLUMN default_ref DROP NOT NULL",
        "UPDATE control_plane.knowledge_sources SET display_name = canonical_alias WHERE display_name IS NULL",
        "UPDATE control_plane.knowledge_sources SET source_config = jsonb_build_object("
        "'repository_url', repository_url, 'default_ref', default_ref, "
        "'include_paths', include_paths, 'exclude_paths', exclude_paths) "
        "WHERE source_kind = 'github' AND source_config = '{}'::jsonb",
        "ALTER TABLE control_plane.knowledge_source_versions ADD COLUMN IF NOT EXISTS source_revision TEXT",
        "ALTER TABLE control_plane.knowledge_source_versions ADD COLUMN IF NOT EXISTS "
        "index_kind TEXT NOT NULL DEFAULT 'code_graph'",
        "ALTER TABLE control_plane.knowledge_source_versions ADD COLUMN IF NOT EXISTS indexer_version TEXT",
        "ALTER TABLE control_plane.knowledge_source_versions ADD COLUMN IF NOT EXISTS index_config_hash TEXT",
        "ALTER TABLE control_plane.knowledge_source_versions ADD COLUMN IF NOT EXISTS "
        "stats JSONB NOT NULL DEFAULT '{}'",
        "ALTER TABLE control_plane.knowledge_source_versions ALTER COLUMN commit_sha DROP NOT NULL",
        "ALTER TABLE control_plane.knowledge_source_versions ALTER COLUMN graphify_version DROP NOT NULL",
        "ALTER TABLE control_plane.knowledge_source_versions ALTER COLUMN extraction_config_hash DROP NOT NULL",
        "UPDATE control_plane.knowledge_source_versions SET "
        "source_revision = COALESCE(source_revision, commit_sha), "
        "indexer_version = COALESCE(indexer_version, graphify_version), "
        "index_config_hash = COALESCE(index_config_hash, extraction_config_hash) "
        "WHERE index_kind = 'code_graph' AND "
        "(source_revision IS NULL OR indexer_version IS NULL OR index_config_hash IS NULL)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_knowledge_source_versions_generic_identity "
        "ON control_plane.knowledge_source_versions (source_id, source_revision, index_config_hash) "
        "WHERE index_kind <> 'code_graph'",
    )
    for statement in statements:
        await conn.execute(text(statement))
    for statement in (
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
        "WHERE conname = 'ck_knowledge_sources_kind_pair' "
        "AND conrelid = 'control_plane.knowledge_sources'::regclass) "
        "THEN ALTER TABLE control_plane.knowledge_sources ADD CONSTRAINT ck_knowledge_sources_kind_pair "
        "CHECK ((source_kind = 'github' AND index_kind = 'code_graph') OR "
        "(source_kind = 'confluence' AND index_kind = 'hybrid_vector')); END IF; END $$",
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
        "WHERE conname = 'ck_knowledge_source_versions_index_identity' "
        "AND conrelid = 'control_plane.knowledge_source_versions'::regclass) "
        "THEN ALTER TABLE control_plane.knowledge_source_versions "
        "ADD CONSTRAINT ck_knowledge_source_versions_index_identity "
        "CHECK (index_kind = 'code_graph' OR (index_kind = 'hybrid_vector' AND "
        "source_revision IS NOT NULL AND indexer_version IS NOT NULL AND index_config_hash IS NOT NULL)); "
        "END IF; END $$",
    ):
        await conn.execute(text(statement))
    for model in (KnowledgeDocumentRevision, KnowledgeChunk, KnowledgeSourceVersionDocument):
        await conn.execute(CreateTable(model.__table__, if_not_exists=True))
        for index in sorted(model.__table__.indexes, key=lambda item: item.name):
            await conn.execute(CreateIndex(index, if_not_exists=True))


async def ensure_runtime_schema() -> None:
    """Backfill additive schema changes for long-lived local databases."""
    global _schema_ready
    if _schema_ready:
        return

    async with engine.begin() as conn:
        for status in (
            "waiting_approval",
            "waiting_user_input",
            "resume_pending",
        ):
            await conn.execute(text(f"ALTER TYPE task_queue.task_status ADD VALUE IF NOT EXISTS '{status}'"))
        await conn.execute(
            text(
                "UPDATE task_queue.tasks "
                "SET status = 'timed_out', "
                "error = COALESCE(error, 'Deprecated model availability wait state removed') "
                "WHERE status::text = 'waiting_model_availability'"
            )
        )
        await conn.execute(text("ALTER TABLE task_queue.tasks ADD COLUMN IF NOT EXISTS wait_reason TEXT"))
        await conn.execute(text("ALTER TABLE task_queue.tasks ADD COLUMN IF NOT EXISTS wait_deadline TIMESTAMPTZ"))
        await conn.execute(text("ALTER TABLE task_queue.tasks ADD COLUMN IF NOT EXISTS wait_started TIMESTAMPTZ"))
        await conn.execute(
            text("ALTER TABLE task_queue.tasks ADD COLUMN IF NOT EXISTS waited_sec FLOAT NOT NULL DEFAULT 0")
        )
        await conn.execute(text("ALTER TABLE task_queue.tasks ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ"))
        await conn.execute(text("ALTER TABLE task_queue.tasks ADD COLUMN IF NOT EXISTS initiator TEXT"))
        await conn.execute(text("ALTER TABLE task_queue.tasks ADD COLUMN IF NOT EXISTS dedupe_keys TEXT[]"))
        await conn.execute(
            text(
                "ALTER TABLE control_plane.schedules ADD COLUMN IF NOT EXISTS "
                "state JSONB NOT NULL DEFAULT '{}' CONSTRAINT ck_schedules_state_object "
                "CHECK (jsonb_typeof(state) = 'object')"
            )
        )
        await conn.execute(
            text(
                "ALTER TABLE control_plane.schedules ADD COLUMN IF NOT EXISTS state_revision BIGINT NOT NULL DEFAULT 0"
            )
        )
        await conn.execute(
            text(
                "ALTER TABLE control_plane.schedules "
                "ADD COLUMN IF NOT EXISTS continuation_requested BOOLEAN NOT NULL DEFAULT FALSE, "
                "ADD COLUMN IF NOT EXISTS continuations INTEGER NOT NULL DEFAULT 0"
            )
        )
        await conn.execute(
            text(
                "ALTER TABLE task_queue.tasks ADD COLUMN IF NOT EXISTS schedule_id UUID "
                "CONSTRAINT fk_tasks_schedule REFERENCES control_plane.schedules(id) ON DELETE SET NULL, "
                "ADD COLUMN IF NOT EXISTS schedule_state_token_digest TEXT"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_tasks_schedule ON task_queue.tasks (schedule_id) "
                "WHERE schedule_id IS NOT NULL"
            )
        )
        await conn.execute(
            text(
                "CREATE OR REPLACE FUNCTION task_queue.revoke_schedule_state_token() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                "IF NEW.status::text IN ('queued', 'succeeded', 'failed', 'lost', 'timed_out') "
                "OR NEW.schedule_id IS NULL OR NEW.archived_at IS NOT NULL "
                "THEN NEW.schedule_state_token_digest := NULL; END IF; RETURN NEW; END $$"
            )
        )
        await conn.execute(
            text(
                "CREATE OR REPLACE TRIGGER tasks_revoke_schedule_state_token "
                "BEFORE UPDATE OF status, schedule_id, archived_at ON task_queue.tasks FOR EACH ROW "
                "WHEN (OLD.schedule_state_token_digest IS NOT NULL) "
                "EXECUTE FUNCTION task_queue.revoke_schedule_state_token()"
            )
        )
        await conn.execute(text("DROP INDEX IF EXISTS task_queue.idx_tasks_coalesce"))
        await conn.execute(text("ALTER TABLE task_queue.tasks DROP COLUMN IF EXISTS coalesce_key"))
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS idx_tasks_dedupe_keys ON task_queue.tasks USING gin (dedupe_keys)")
        )
        await conn.execute(text("ALTER TABLE control_plane.sessions ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ"))
        await conn.execute(text("ALTER TABLE control_plane.sessions ADD COLUMN IF NOT EXISTS cost_usd FLOAT"))
        await conn.execute(
            text("ALTER TABLE control_plane.session_events ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ")
        )
        await conn.execute(text("ALTER TABLE control_plane.approvals ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS idx_tasks_archived_at ON task_queue.tasks (archived_at)"))
        await conn.execute(
            text("ALTER TABLE control_plane.agents ADD COLUMN IF NOT EXISTS paused BOOLEAN NOT NULL DEFAULT TRUE")
        )
        await conn.execute(text("ALTER TABLE control_plane.agents ALTER COLUMN paused SET DEFAULT TRUE"))
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS control_plane.connector_states ("
                "connector_id TEXT PRIMARY KEY, "
                "paused BOOLEAN NOT NULL DEFAULT TRUE, "
                "updated TIMESTAMPTZ NOT NULL DEFAULT now()"
                ")"
            )
        )
        await conn.execute(text("ALTER TABLE control_plane.connector_states ALTER COLUMN paused SET DEFAULT TRUE"))
        await conn.execute(text("ALTER TABLE control_plane.session_events DROP COLUMN IF EXISTS artifact_key"))
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS control_plane.approvals ("
                "id UUID PRIMARY KEY DEFAULT uuid_generate_v4(), "
                "task_id UUID NOT NULL REFERENCES task_queue.tasks(id) ON DELETE CASCADE, "
                "workflow TEXT, "
                "approval_kind TEXT NOT NULL DEFAULT 'operator_approval', "
                "tool_name TEXT NOT NULL, "
                "status TEXT NOT NULL DEFAULT 'pending', "
                "request_preview TEXT, "
                "reason TEXT, "
                "metadata JSONB NOT NULL DEFAULT '{}', "
                "requested_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "resolved_at TIMESTAMPTZ, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "updated_at TIMESTAMPTZ NOT NULL DEFAULT now()"
                ")"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_approvals_task ON control_plane.approvals (task_id, requested_at DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_approvals_status ON control_plane.approvals (status, requested_at DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS control_plane.background_job_runs ("
                "id UUID PRIMARY KEY DEFAULT uuid_generate_v4(), "
                "job_type TEXT NOT NULL, "
                "scope TEXT, "
                "status TEXT NOT NULL DEFAULT 'running', "
                "started_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "finished_at TIMESTAMPTZ, "
                "duration_sec FLOAT, "
                "summary JSONB NOT NULL DEFAULT '{}', "
                "warnings JSONB NOT NULL DEFAULT '[]', "
                "error TEXT"
                ")"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_background_job_runs_job_type "
                "ON control_plane.background_job_runs (job_type, started_at DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_background_job_runs_started_at "
                "ON control_plane.background_job_runs (started_at DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS control_plane.knowledge_sources ("
                "id UUID PRIMARY KEY DEFAULT uuid_generate_v4(), "
                "canonical_alias TEXT NOT NULL UNIQUE, "
                "repository_url TEXT NOT NULL, default_ref TEXT NOT NULL, "
                "include_paths JSONB NOT NULL DEFAULT '[]', exclude_paths JSONB NOT NULL DEFAULT '[]', "
                "credential_ref TEXT, sync_policy JSONB NOT NULL DEFAULT '{}', "
                "enabled BOOLEAN NOT NULL DEFAULT TRUE, current_successful_version_id UUID, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now()"
                ")"
            )
        )
        await conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS control_plane.knowledge_source_versions ("
                "id UUID PRIMARY KEY DEFAULT uuid_generate_v4(), "
                "source_id UUID NOT NULL REFERENCES control_plane.knowledge_sources(id) ON DELETE CASCADE, "
                "commit_sha TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', "
                "graphify_version TEXT NOT NULL, extraction_config_hash TEXT NOT NULL, "
                "artifact_keys JSONB NOT NULL DEFAULT '{}', artifact_checksums JSONB NOT NULL DEFAULT '{}', "
                "file_count INT NOT NULL DEFAULT 0, node_count INT NOT NULL DEFAULT 0, "
                "edge_count INT NOT NULL DEFAULT 0, "
                "warnings JSONB NOT NULL DEFAULT '[]', error TEXT, started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ, "
                "created_at TIMESTAMPTZ NOT NULL DEFAULT now(), "
                "CONSTRAINT uq_knowledge_source_versions_identity "
                "UNIQUE (source_id, commit_sha, graphify_version, extraction_config_hash)"
                ")"
            )
        )
        await conn.execute(
            text(
                "DO $$ BEGIN "
                "IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'fk_knowledge_sources_current_version') "
                "THEN ALTER TABLE control_plane.knowledge_sources "
                "ADD CONSTRAINT fk_knowledge_sources_current_version "
                "FOREIGN KEY (current_successful_version_id) "
                "REFERENCES control_plane.knowledge_source_versions(id) ON DELETE SET NULL; "
                "END IF; END $$"
            )
        )
        await conn.execute(text("ALTER TABLE control_plane.background_job_runs ADD COLUMN IF NOT EXISTS trigger TEXT"))
        await conn.execute(
            text(
                "ALTER TABLE control_plane.background_job_runs ADD COLUMN IF NOT EXISTS knowledge_source_id "
                "UUID REFERENCES control_plane.knowledge_sources(id) ON DELETE SET NULL"
            )
        )
        await conn.execute(
            text(
                "ALTER TABLE control_plane.background_job_runs ADD COLUMN IF NOT EXISTS knowledge_source_version_id "
                "UUID REFERENCES control_plane.knowledge_source_versions(id) ON DELETE SET NULL"
            )
        )
        await conn.execute(
            text("ALTER TABLE control_plane.background_job_runs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ")
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_sources_enabled ON control_plane.knowledge_sources (enabled)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_source_versions_source "
                "ON control_plane.knowledge_source_versions (source_id, created_at DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_source_versions_status "
                "ON control_plane.knowledge_source_versions (status, created_at DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_background_job_runs_source "
                "ON control_plane.background_job_runs (knowledge_source_id, started_at DESC)"
            )
        )
        await conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_background_job_runs_version "
                "ON control_plane.background_job_runs (knowledge_source_version_id)"
            )
        )
        await _ensure_knowledge_schema(conn)

    _schema_ready = True
    logger.info("Ensured runtime schema compatibility")


async def get_session() -> AsyncSession:
    """Dependency for FastAPI — yields an async DB session."""
    async with async_session_factory() as session:
        yield session
