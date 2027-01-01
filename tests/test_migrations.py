"""Alembic migrations: fresh installs, legacy (pre-Alembic) installs, backfill and downgrade."""
import importlib.util
import json
from datetime import datetime

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import Base
from app.db_migrations import MIGRATIONS_DIR, alembic_config, head_revision, run_migrations
from app.models import Job
from app.services.ai_model_config import active_version, ensure_seeded
from app.services.lifecycle import ErrorCategory, WorkflowState
from app.services.model_resolution import resolve_model
from tests.conftest import reset_schema
from tests.test_ai_snapshot import old, worker

DISCOVERED_AT = datetime(2026, 3, 1, 9, 30)

# (legacy status, fit_score, application stage, has reviewed resume) -> expected state
LEGACY_CASES = [
    ("discovered", None, None, False, "DISCOVERED"),
    ("discovered", 55.0, None, False, "RANKED"),
    ("maybe", 70.0, None, False, "RANKED"),
    ("shortlisted", 81.0, None, False, "QUALIFIED"),
    ("archived", 40.0, None, False, "ARCHIVED"),
    ("dismissed", None, None, False, "SKIPPED"),
    ("tailored", 80.0, None, False, "TAILORED"),
    ("tailored", 80.0, None, True, "REVIEWED"),
    ("pending_approval", 80.0, None, True, "REVIEWED"),
    ("approved", 80.0, None, True, "READY_TO_APPLY"),
    ("applied", 80.0, "screening", True, "APPLIED"),
    ("applied", 80.0, "interviewing", True, "INTERVIEW"),
    ("applied", 80.0, "offer", True, "OFFER"),
    ("applied", 80.0, "rejected", True, "REJECTED"),
    ("applied", 80.0, "closed", True, "ARCHIVED"),
    ("rejected", 80.0, None, True, "REJECTED"),
    ("something_unknown", None, None, False, "DISCOVERED"),
]


def _migration_module(name: str):
    spec = importlib.util.spec_from_file_location(name, MIGRATIONS_DIR / "versions" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_frozen_migration_values_match_the_lifecycle():
    latest = _migration_module("0010_job_ranker")
    assert latest.WORKFLOW_STATES == tuple(WorkflowState)
    assert latest.ERROR_CATEGORIES == tuple(ErrorCategory)
    original = _migration_module("0002_workflow_state")
    assert latest.PREVIOUS_WORKFLOW_STATES == original.WORKFLOW_STATES
    assert set(original.WORKFLOW_STATES) == set(WorkflowState) - {WorkflowState.RANK_PENDING, WorkflowState.RANKING}


@pytest.fixture
def migration_engine(pg_engine):
    reset_schema(pg_engine)
    yield pg_engine
    # Leave the shared test database at head for the other PostgreSQL tests.
    reset_schema(pg_engine)
    run_migrations(pg_engine)


def test_fresh_database_upgrades_to_head_and_matches_the_models(migration_engine):
    run_migrations(migration_engine)
    run_migrations(migration_engine)  # idempotent
    with migration_engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == head_revision()
        diff = compare_metadata(MigrationContext.configure(connection, opts={"compare_type": True}), Base.metadata)
    assert diff == []


def _seed_legacy_rows(connection) -> dict[str, int]:
    ids = {}
    for index, (status, fit, stage, reviewed, _) in enumerate(LEGACY_CASES):
        job_id = connection.scalar(text(
            "INSERT INTO jobs (source, source_ref, title, company, location, url, description, raw, discovered_at,"
            " fit_score, fit_analysis, status) VALUES ('legacy', :ref, 'Role', 'Acme', '', '', '', '{}', :at, :fit,"
            " '{}', :status) RETURNING id"), {"ref": f"ref-{index}", "at": DISCOVERED_AT, "fit": fit, "status": status})
        if reviewed:
            connection.execute(text(
                "INSERT INTO resume_variants (job_id, version, content, markdown, cover_letter, reviewer_score,"
                " reviewer_notes, created_at) VALUES (:job, 1, '{}', '', '', 86, '{}', :at)"),
                {"job": job_id, "at": DISCOVERED_AT})
        if stage:
            connection.execute(text(
                "INSERT INTO applications (job_id, status, recruiter_name, recruiter_email, notes, stage, created_at)"
                " VALUES (:job, 'applied', '', '', '', :stage, :at)"),
                {"job": job_id, "stage": stage, "at": DISCOVERED_AT})
        ids[f"ref-{index}"] = job_id
    return ids


def test_pre_alembic_install_is_upgraded_and_backfilled(migration_engine):
    with migration_engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0001")
        connection.execute(text("DROP TABLE alembic_version"))  # what a create_all() install looks like
        connection.execute(text("DROP TABLE followups"))  # a table an older install never had
        ids = _seed_legacy_rows(connection)

    run_migrations(migration_engine)

    inspector = inspect(migration_engine)
    assert inspector.has_table("followups") and inspector.has_table("workflow_transitions")
    with migration_engine.connect() as connection:
        rows = {row.source_ref: row for row in connection.execute(text(
            "SELECT source_ref, state, attempt_count, created_at, updated_at FROM jobs"))}
        for index, (status, _, stage, _, expected) in enumerate(LEGACY_CASES):
            row = rows[f"ref-{index}"]
            assert row.state == expected, (status, stage)
            assert row.attempt_count == 0 and row.created_at == row.updated_at == DISCOVERED_AT
        history = connection.execute(text(
            "SELECT job_id, from_state, to_state, actor FROM workflow_transitions ORDER BY id")).all()
    assert [(h.job_id, h.from_state, h.actor) for h in history] == [(i, None, "migration:0002") for i in ids.values()]
    assert [h.to_state for h in history] == [case[-1] for case in LEGACY_CASES]


def test_downgrade_to_baseline_and_upgrade_again(migration_engine):
    run_migrations(migration_engine)
    with migration_engine.begin() as connection:
        command.downgrade(alembic_config(connection), "0001")
    columns = {c["name"] for c in inspect(migration_engine).get_columns("jobs")}
    assert "state" not in columns and not inspect(migration_engine).has_table("workflow_transitions")
    run_migrations(migration_engine)
    assert "lock_token" in {c["name"] for c in inspect(migration_engine).get_columns("jobs")}


def test_sqlite_local_installs_migrate_too(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'local.db'}")
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0001")
        connection.execute(text("DROP TABLE alembic_version"))
        connection.execute(text(
            "INSERT INTO jobs (source, source_ref, title, company, location, url, description, raw, discovered_at,"
            " fit_score, fit_analysis, status) VALUES ('legacy', 'r1', 'Role', 'Acme', '', '', '', '{}',"
            " '2026-03-01 09:30:00', 90, '{}', 'shortlisted')"))
    run_migrations(engine)
    with Session(engine) as session:
        legacy = session.query(Job).one()
        assert legacy.state is WorkflowState.QUALIFIED
        session.add(Job(source="manual", source_ref="r2", title="New", company="Beta"))
        session.commit()
        assert session.query(Job).filter_by(source_ref="r2").one().state is WorkflowState.DISCOVERED
    with pytest.raises(IntegrityError), engine.begin() as connection:
        connection.execute(text("UPDATE jobs SET state = 'BOGUS'"))
    engine.dispose()


def _insert(connection, table, **values):
    """Insert a row filling every other NOT NULL column with an empty value of its type."""
    import json as _json

    from sqlalchemy import JSON, Boolean, DateTime, Integer, MetaData, Numeric
    from sqlalchemy import Table as _Table

    reflected = _Table(table, MetaData(), autoload_with=connection)
    row = {}
    for column in reflected.columns:
        if column.name in values or column.nullable or column.primary_key or column.server_default is not None:
            continue
        kind = column.type
        row[column.name] = (False if isinstance(kind, Boolean) else 0 if isinstance(kind, (Integer, Numeric))
                            else DISCOVERED_AT if isinstance(kind, DateTime) else _json.dumps([]) if isinstance(kind, JSON)
                            else "")
    return connection.execute(reflected.insert().values(**row, **values)).inserted_primary_key[0]


def test_0014_turns_existing_resumes_into_unverified_versions(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'resumes.db'}")
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0013")
        user = _insert(connection, "users", email="legacy@example.com", password_hash="!")
        _insert(connection, "candidate_profiles", user_id=user, master_resume="Hand edited resume text")
        old = _insert(connection, "resume_documents", user_id=user, original_filename="old.pdf", media_type="application/pdf",
                      storage_path="/files/old", checksum="a" * 64, size=1, extracted_text="Old resume", active=False)
        _insert(connection, "resume_documents", user_id=user, original_filename="new.pdf", media_type="application/pdf",
                storage_path="/files/new", checksum="b" * 64, size=1, extracted_text="New resume", active=True)
        evidence = _insert(connection, "evidence", user_id=user, claim="Verified by hand", verified=True)
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0014")
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT version, source, resume_document_id, source_file_hash, raw_text, is_active, is_default,"
            " verification_status, structured_data FROM resumes ORDER BY version")).all()
        kept = connection.execute(text("SELECT source, verified FROM evidence WHERE id = :id"), {"id": evidence}).one()
        master = connection.scalar(text("SELECT master_resume FROM candidate_profiles"))
    assert [(r.version, r.source, r.raw_text, bool(r.is_active)) for r in rows] == [
        (1, "migration", "Old resume", False), (2, "migration", "New resume", False),
        (3, "manual_text", "Hand edited resume text", True)]
    assert rows[0].resume_document_id == old and rows[0].source_file_hash == "a" * 64
    assert {r.verification_status for r in rows} == {"UNVERIFIED"} and all(r.structured_data is None for r in rows)
    assert [bool(r.is_default) for r in rows] == [False, False, True]
    assert (kept.source, bool(kept.verified)) == ("manual", True) and master == "Hand edited resume text"
    with engine.begin() as connection:
        command.downgrade(alembic_config(connection), "0013")
    assert not inspect(engine).has_table("resumes")
    assert "fact_key" not in {c["name"] for c in inspect(engine).get_columns("evidence")}
    engine.dispose()


def test_0036_reconciles_the_resume_selection_without_losing_text(tmp_path):
    """The active version wins; the drifted master text is kept as an inactive version; the mirrors follow."""
    engine = create_engine(f"sqlite:///{tmp_path / 'selection.db'}")
    now = datetime(2026, 10, 1, 9, 0)  # noqa: DTZ001  stored naive, like every timestamp column
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0035")
        user = _insert(connection, "users", email="drift@example.com", password_hash="!")
        profile = _insert(connection, "candidate_profiles", user_id=user, master_resume="Text typed later")
        a = _insert(connection, "resume_documents", user_id=user, original_filename="a.pdf", media_type="application/pdf",
                    storage_path="/files/a", checksum="a" * 64, size=1, extracted_text="A text", active=False)
        b = _insert(connection, "resume_documents", user_id=user, original_filename="b.pdf", media_type="application/pdf",
                    storage_path="/files/b", checksum="b" * 64, size=1, extracted_text="B text", active=True)
        for version, document, raw, active, default in ((1, a, "A text", True, False), (2, b, "B text", False, True)):
            _insert(connection, "resumes", user_id=user, candidate_profile_id=profile, resume_document_id=document,
                    name=f"v{version}", version=version, source="upload", raw_text_hash=str(version) * 64,
                    raw_text=raw, revision=0, is_active=active, is_default=default, verification_status="UNVERIFIED",
                    created_at=now, updated_at=now)
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0036")
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT version, name, source, raw_text, is_active, is_default FROM resumes ORDER BY version")).all()
        master = connection.scalar(text("SELECT master_resume FROM candidate_profiles"))
        files = dict(connection.execute(text("SELECT id, active FROM resume_documents")).all())
    assert [(r.version, r.raw_text, bool(r.is_active)) for r in rows] == [
        (1, "A text", True), (2, "B text", False), (3, "Text typed later", False)], "the chosen version stays active"
    assert (rows[2].name, rows[2].source) == ("Recovered edited text", "manual_text")
    assert not any(r.is_default for r in rows), "one selection: no default"
    assert master == "A text", "the master text mirrors the active version"
    assert {k: bool(v) for k, v in files.items()} == {a: True, b: False}, "the library marks the active version's file"
    engine.dispose()


def test_0028_keeps_one_active_tailoring_task_per_job(tmp_path):
    """The unique index needs at most one queued or running task per job: the running one (else the oldest) stays."""
    engine = create_engine(f"sqlite:///{tmp_path / 'tailor.db'}")
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0027")
        user = _insert(connection, "users", email="tailor@example.com", password_hash="!")
        both = _insert(connection, "jobs", user_id=user, title="A", company="Acme", source="test", source_ref="a")
        queued_only = _insert(connection, "jobs", user_id=user, title="B", company="Acme", source="test", source_ref="b")
        tasks = {name: _insert(connection, "tailor_tasks", user_id=user, job_id=job, status=status, mode="tailor")
                 for name, job, status in [("old_queued", both, "queued"), ("running", both, "running"),
                                           ("done", both, "succeeded"), ("first", queued_only, "queued"),
                                           ("second", queued_only, "queued")]}
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0028")
    with engine.connect() as connection:
        status = dict(connection.execute(text("SELECT id, status FROM tailor_tasks")).all())
        assert "auto_tailor_status" in {c["name"] for c in inspect(connection).get_columns("jobs")}
    assert {name: status[task_id] for name, task_id in tasks.items()} == {
        "old_queued": "cancelled", "running": "running", "done": "succeeded", "first": "queued", "second": "cancelled"}
    with engine.begin() as connection, pytest.raises(IntegrityError):
        _insert(connection, "tailor_tasks", user_id=user, job_id=queued_only, status="queued", mode="tailor")
    with engine.begin() as connection:
        command.downgrade(alembic_config(connection), "0027")
    assert "auto_tailor_status" not in {c["name"] for c in inspect(engine).get_columns("jobs")}
    engine.dispose()


def test_0039_repairs_what_the_renumbering_let_an_install_skip(tmp_path):
    """An install that stood at the old '0035' never ran the Job Insights 0035; 0039 puts back what it adds, and is a
    no-op where everything is already there."""
    import sqlalchemy as sa
    from alembic.operations import Operations
    from alembic.runtime.migration import MigrationContext

    engine = create_engine(f"sqlite:///{tmp_path / 'skipped.db'}")
    old_stages = ", ".join(f"'{s}'" for s in ("RANKER", "TAILOR", "REVIEWER", "RESUME_PARSER", "JD_PARSER",
                                               "JD_RECOVERY", "APPLICATION", "FOLLOW_UP", "INBOX", "COMPANY_INSIGHTS",
                                               "ADVISOR", "OTHER"))
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0038")
        op = Operations(MigrationContext.configure(connection))
        with op.batch_alter_table("insight_observations") as batch:
            batch.drop_column("superseded_at")
        with op.batch_alter_table("llm_request_logs") as batch:
            batch.drop_constraint("ck_llm_request_logs_stage", type_="check")
            batch.create_check_constraint("ck_llm_request_logs_stage", f"stage IN ({old_stages})")
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0039")
    inspector = sa.inspect(engine)
    assert "superseded_at" in {c["name"] for c in inspector.get_columns("insight_observations")}
    stage = next(c for c in inspector.get_check_constraints("llm_request_logs") if c["name"] == "ck_llm_request_logs_stage")
    assert "INTERVIEW_INSIGHTS" in stage["sqltext"]
    with engine.begin() as connection:  # already repaired: running it again changes nothing
        command.downgrade(alembic_config(connection), "0038")
        command.upgrade(alembic_config(connection), "0039")
    engine.dispose()


def _schema(engine) -> set[str]:
    import sqlalchemy as sa

    inspector = sa.inspect(engine)
    found = {table for table in ("job_preparation_tasks", "approved_packets") if inspector.has_table(table)}
    for table, names in (("jobs", ("starred", "posting_closed_at", "posting_closed_reason")),
                         ("job_insight_tasks", ("agent_thread_id", "staged", "scope")),
                         ("job_insights", ("application_questions", "application_form_input"))):
        columns = {c["name"] for c in inspector.get_columns(table)}
        found |= {f"{table}.{name}" for name in names if name in columns}
    return found


@pytest.mark.parametrize("old_pair", [("0051_job_starred", "0052_job_posting_closed"),
                                      ("0049_preparation_and_approval", "0050_application_form_questions")])
def test_0053_repairs_either_side_of_the_duplicate_0049_0050(tmp_path, old_pair):
    """Two pairs of migrations were both numbered 0049 / 0050, so an install standing at '0050' ran one pair or the other.
    Whichever it ran, upgrading to head gives the full schema, and running the repair again changes nothing."""
    from alembic.operations import Operations

    engine = create_engine(f"sqlite:///{tmp_path / 'duplicate.db'}")
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0048")
        with Operations.context(MigrationContext.configure(connection)):
            for name in old_pair:
                _migration_module(name).upgrade()
        connection.execute(text("UPDATE alembic_version SET version_num = '0050'"))
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "head")
    expected = {"job_preparation_tasks", "approved_packets", "jobs.starred", "jobs.posting_closed_at",
                "jobs.posting_closed_reason", "job_insight_tasks.agent_thread_id", "job_insight_tasks.staged",
                "job_insight_tasks.scope", "job_insights.application_questions", "job_insights.application_form_input"}
    assert _schema(engine) == expected
    with engine.begin() as connection:  # already repaired: running it again changes nothing
        command.downgrade(alembic_config(connection), "0052")
        command.upgrade(alembic_config(connection), "head")
    assert _schema(engine) == expected
    engine.dispose()


@pytest.mark.parametrize(("before", "ran_as"), [("0070", "0071"), ("0071", "0072")])
def test_an_install_that_ran_outreach_under_an_earlier_number_is_repaired(tmp_path, before, ran_as):
    """Recruiter outreach was numbered 0071, then 0072, and became 0073 as main took those numbers (the BEFORE_APPROVAL
    reason, resume families). An install that ran it earlier has the outreach tables and is stamped past main's change:
    upgrading must keep its outreach rows, create nothing twice, and apply what it skipped."""
    from alembic.operations import Operations

    engine = create_engine(f"sqlite:///{tmp_path / 'renumbered.db'}")
    outreach = _migration_module("0073_recruiter_outreach")
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), before)
        with Operations.context(MigrationContext.configure(connection)):
            for table in outreach.TABLES:
                getattr(outreach, f"_create_{table}")()
        connection.execute(text("UPDATE alembic_version SET version_num = :ran_as"), {"ran_as": ran_as})
        user = _insert(connection, "users", email="kept@example.test", password_hash="!")
        _insert(connection, "outreach_rounds", user_id=user, name="Kept round")
        profile = _insert(connection, "candidate_profiles", user_id=user)
        first, second = (_insert(connection, "resumes", user_id=user, candidate_profile_id=profile, version=version,
                                 name=f"v{version}", source="upload", source_filename="cv.pdf", raw_text_hash=str(version) * 64,
                                 verification_status="UNVERIFIED") for version in (1, 2))

    run_migrations(engine)

    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == head_revision()
        assert connection.scalar(text("SELECT name FROM outreach_rounds")) == "Kept round"
        reason = next(c for c in inspect(connection).get_check_constraints("job_insight_tasks")
                      if c["name"] == "ck_job_insight_tasks_reason")
        assert "BEFORE_APPROVAL" in reason["sqltext"]
        assert "archived_at" in {c["name"] for c in inspect(connection).get_columns("resumes")}
        families = dict(connection.execute(text("SELECT id, family_id FROM resumes")).all())
    assert families == {first: None, second: first}
    engine.dispose()


# ───────────── migration 0074 ─────────────

@pytest.mark.parametrize(("config", "model_fallbacks", "path"), [
    ({"fallback_model": "big", "secondary_models": ["auto"]}, [], "workers.W.secondary_models"),
    ({"escalation": {"model": "auto"}}, [], "workers.W.escalation"),
    ({}, ["auto"], "models.fast.fallback_models"),
    ({}, [], None)])  # nothing a request would notice: no version
def test_0074_records_every_change_a_request_would_notice(config, model_fallbacks, path):
    migration = _migration_module("0074_remove_litellm_administration")
    snapshot = old({"W": worker(**config)})
    snapshot["tiers"]["AUTO"]["model"] = None
    snapshot["models"]["fast"]["fallback_models"] = model_fallbacks
    changes = migration.changes_between(snapshot, migration.upgrade_snapshot(snapshot))
    assert [c["path"] for c in changes] == ([path] if path else [])


def _seed_0074(connection, email, *, on):
    user = _insert(connection, "users", email=email)
    snapshot = old({"INBOX_CLASSIFIER": worker(mode="AUTO_ROUTER"), "RANKER": worker(tier="PRIMARY_REASONING")}, on=on)
    for name, entry in snapshot["models"].items():
        _insert(connection, "ai_models", user_id=user, litellm_model_name=name, display_name=name,
                model_type=entry["model_type"], enabled=entry["enabled"], managed=name == "fast", source="DISCOVERED",
                fallback_models=entry["fallback_models"])
    for name, tier in snapshot["tiers"].items():
        _insert(connection, "model_tiers", user_id=user, name=name, litellm_model_name=tier["model"], enabled=True)
    for name, w in snapshot["workers"].items():
        _insert(connection, "worker_model_configs", user_id=user, worker_type=name, model_mode=w["mode"],
                tier_name=w["tier"], enabled=True)
    _insert(connection, "ai_routing_configs", user_id=user, auto_router_enabled=on, auto_router_model_name="auto",
            classifier="HEURISTIC", tier_models={"MEDIUM": "mid"}, send_metadata=False)
    _insert(connection, "ai_config_versions", user_id=user, version_number=1, configuration_snapshot=snapshot,
            changed_by="system", source="MIGRATION", change_summary="seed", changes=[])
    return user


def _check_0074(engine):
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0073")
        users = [_seed_0074(connection, "on@example.com", on=True), _seed_0074(connection, "off@example.com", on=False)]
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0074")
    with engine.connect() as connection:
        def rows(sql, **kw):
            return connection.execute(text(sql), kw).all()
        for user in users:
            versions = rows("SELECT version_number, configuration_snapshot, source FROM ai_config_versions "
                            "WHERE user_id = :u ORDER BY version_number", u=user)
            assert [(v[0], v[2]) for v in versions] == [(1, "MIGRATION"), (2, "MIGRATION")]
            first, second = (v[1] if isinstance(v[1], dict) else json.loads(v[1]) for v in versions)
            assert first["schema"] == 1 and first["workers"]["INBOX_CLASSIFIER"]["mode"] == "AUTO_ROUTER"
            assert second["schema"] == 2 and second["workers"]["INBOX_CLASSIFIER"]["mode"] == "TIER"
            assert resolve_model(second, "INBOX_CLASSIFIER")[0] == "fast"
            assert resolve_model(second, "RANKER")[0] == "mid"  # never on the router: unchanged
            assert dict(rows("SELECT worker_type, model_mode FROM worker_model_configs WHERE user_id = :u", u=user)) \
                == {"INBOX_CLASSIFIER": "TIER", "RANKER": "TIER"}
            models = {r[0]: (r[1], bool(r[2])) for r in rows(
                "SELECT litellm_model_name, model_type, managed FROM ai_models WHERE user_id = :u", u=user)}
            assert models["fast"] == ("CUSTOM", False) and models["Mine"] == ("CUSTOM", False)
        tiers = {(r[0], r[1]): r[2] for r in rows("SELECT user_id, name, litellm_model_name FROM model_tiers")}
        assert tiers[(users[0], "AUTO")] == "mid" and (users[1], "AUTO") not in tiers
    with engine.begin() as connection:
        command.downgrade(alembic_config(connection), "0073")
        command.upgrade(alembic_config(connection), "0074")  # nothing left to change: no third version
        assert connection.scalar(text("SELECT count(*) FROM ai_config_versions")) == 4


def test_0074_moves_accounts_off_the_auto_router(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'local.db'}")
    _check_0074(engine)
    engine.dispose()


def test_0074_on_postgresql(migration_engine):
    _check_0074(migration_engine)


def test_an_install_that_ran_0074_as_0073_gets_the_outreach_tables(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'renumbered.db'}")
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0072")
        connection.execute(text("UPDATE alembic_version SET version_num = '0073'"))
    run_migrations(engine)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == head_revision()
        assert set(_migration_module("0073_recruiter_outreach").TABLES) <= set(inspect(connection).get_table_names())
    engine.dispose()


# ───────────── migration 0075 ─────────────

def _check_0075(engine):
    """Every model keeps going where it went, and rests recorded under the old key are still found."""
    long = "x" * 222  # with its prefix, as long as the column allows
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0074")
        user = _insert(connection, "users", email="connections@example.com")
        _insert(connection, "ai_models", user_id=user, litellm_model_name="fast", display_name="fast",
                model_type="CUSTOM", enabled=True, source="DISCOVERED")
        for name in ("LITELLM:FAST", "OPENROUTER", f"LITELLM:{long}"):
            _insert(connection, "provider_cooldowns", user_id=user, provider=name)
        _insert(connection, "provider_rate_windows", user_id=user, provider="LITELLM:fast")

    def keys(connection, table="provider_cooldowns"):
        return {r[0] for r in connection.execute(text(f"SELECT provider FROM {table}"))}

    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0075")
        assert connection.execute(text("SELECT connection_id, upstream_model, enabled FROM ai_models")).all() == [
            (None, None, True)]
        assert keys(connection) == {"MODEL:FAST", "OPENROUTER", f"MODEL:{long}"}
        assert keys(connection, "provider_rate_windows") == {"MODEL:fast"}
        saved = _insert(connection, "ai_connections", user_id=user, name="OpenRouter", preset="openrouter",
                        status="UNKNOWN")
        connection.execute(text("UPDATE ai_models SET connection_id = :c, upstream_model = 'v/m'"), {"c": saved})
    with engine.begin() as connection:
        command.downgrade(alembic_config(connection), "0074")
        assert "ai_connections" not in inspect(connection).get_table_names()
        assert keys(connection) == {"LITELLM:FAST", "OPENROUTER", f"LITELLM:{long}"}
        assert connection.execute(text("SELECT litellm_model_name FROM ai_models")).scalar() == "fast"
        command.upgrade(alembic_config(connection), "0075")


def test_0075_leaves_every_model_where_it_was(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'local.db'}")
    _check_0075(engine)
    engine.dispose()


def test_0075_on_postgresql(migration_engine):
    _check_0075(migration_engine)


# ───────────── migration 0076 ─────────────

def _check_0076(engine):
    """What was there is the LiteLLM setup; a second one fits beside it, and a downgrade removes only that."""
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0075")
        user = _insert(connection, "users", email="routes@example.com")
        _insert(connection, "model_tiers", user_id=user, name="FAST", litellm_model_name="fast", enabled=True)
        _insert(connection, "worker_model_configs", user_id=user, worker_type="RANKER", model_mode="TIER",
                tier_name="FAST", enabled=True)
        _insert(connection, "ai_config_versions", user_id=user, version_number=1, configuration_snapshot="{}",
                source="USER", changed_by="test")
    tables = _migration_module("0076_ai_routes").TABLES

    def routes(connection):
        return [[r[0] for r in connection.execute(text(f"SELECT route FROM {t} ORDER BY route"))] for t in tables]

    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0076")
        assert routes(connection) == [["litellm"]] * 3
        _insert(connection, "model_tiers", user_id=user, name="FAST", enabled=True, route="openrouter")
        _insert(connection, "worker_model_configs", user_id=user, worker_type="RANKER", model_mode="FIXED",
                enabled=True, route="openrouter")
        _insert(connection, "ai_config_versions", user_id=user, version_number=2, configuration_snapshot="{}",
                source="USER", changed_by="test", route="openrouter")
        assert routes(connection) == [["litellm", "openrouter"]] * 3
    with pytest.raises(IntegrityError), engine.begin() as connection:
        _insert(connection, "worker_model_configs", user_id=user, worker_type="RANKER", model_mode="FIXED",
                enabled=True, route="openrouter")
    with engine.begin() as connection:
        command.downgrade(alembic_config(connection), "0075")
        assert connection.execute(text("SELECT tier_name FROM worker_model_configs")).scalars().all() == ["FAST"]
        assert connection.execute(text("SELECT version_number FROM ai_config_versions")).scalars().all() == [1]
        command.upgrade(alembic_config(connection), "0076")
        assert routes(connection) == [["litellm"]] * 3


def test_0076_gives_each_route_its_own_setup(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'local.db'}")
    _check_0076(engine)
    engine.dispose()


def test_0076_on_postgresql(migration_engine):
    _check_0076(migration_engine)


# ───────────── migration 0077 ─────────────

def _model_0077(connection, user, name, **values):
    _insert(connection, "ai_models", user_id=user, litellm_model_name=name, display_name=name,
            **{"model_type": "CUSTOM", "enabled": True, "source": "DISCOVERED", **values})


def _entry(**values):
    return {"display_name": "x", "enabled": True, "model_type": "CUSTOM", "fallback_models": [], **values}


def _account_0077(connection, email, *, route, provider, models, tiers, workers, saved=None, key=None, versions=1):
    """One account on schema 0076: `models` maps a name to its columns."""
    user = _insert(connection, "users", email=email)
    for name, values in models.items():
        _model_0077(connection, user, name, **values)
    for name, model in tiers.items():
        _insert(connection, "model_tiers", user_id=user, name=name, litellm_model_name=model, enabled=True, route=route)
    for name, w in workers.items():
        _insert(connection, "worker_model_configs", user_id=user, worker_type=name, model_mode=w["mode"],
                primary_model=w["primary_model"], tier_name=w["tier"], fallback_model=w["fallback_model"],
                secondary_models=w["secondary_models"], escalation=w["escalation"], enabled=w["enabled"],
                temperature=w.get("temperature"), route=route)
    snapshot = {"schema": 2, "route": route, "routing": {"send_metadata": True},
                "models": {n: _entry(**v) for n, v in models.items()},
                "tiers": {n: {"model": m, "enabled": True} for n, m in tiers.items()}, "workers": workers}
    for number in range(1, versions + 1):
        _insert(connection, "ai_config_versions", user_id=user, version_number=number, source="USER", changed_by="me",
                configuration_snapshot=snapshot, change_summary="seed", changes=[], route=route)
    _insert(connection, "app_settings", user_id=user, llm_provider=provider, model="x", openrouter_api_key_enc=key,
            preferences={"ai": {"llm_provider": provider, **(saved or {})}, "theme": "dark"})
    _insert(connection, "litellm_connections", user_id=user, base_url="http://x", status="UNKNOWN", draft_revision=7)
    return user


OR_MID = {"provider": "openrouter", "underlying_model": "vendor/mid", "source": "OPENROUTER"}
OR_FREE = {"provider": "openrouter", "underlying_model": "openrouter/free", "source": "OPENROUTER"}
LOCAL = {"provider": "ollama_chat", "underlying_model": "llama3"}


def _check_0077(engine):
    """Every assignment OpenRouter served carries over under its OpenRouter id; the rest follow the default model."""
    fixed = {"mode": "FIXED", "tier": None}
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0076")
        own = _account_0077(
            connection, "own@example.com", route="openrouter", provider="openrouter", versions=2,
            models={"openrouter/vendor/mid": OR_MID, "openrouter/openrouter/free": OR_FREE, "local": LOCAL},
            tiers={"FAST": None}, saved={"model": "vendor/default", "previous_provider": "", "stage_models": {
                "tailor": "vendor/tailor:free", "rank": "vendor/ignored"}},
            workers={"RANKER": worker(**fixed, primary_model="openrouter/vendor/mid",
                                      fallback_model="openrouter/openrouter/free", temperature=0.3),
                     "TAILOR": worker(**fixed)})
        for table, values in (("model_tiers", {"name": "FAST", "litellm_model_name": "local", "enabled": True}),
                              ("worker_model_configs", {"worker_type": "RANKER", "model_mode": "TIER",
                                                        "tier_name": "FAST", "enabled": True}),
                              ("ai_config_versions", {"version_number": 9, "configuration_snapshot": {}, "source": "USER",
                                                      "changed_by": "me"})):
            _insert(connection, table, user_id=own, route="litellm", **values)

        lite = _account_0077(
            connection, "lite@example.com", route="litellm", provider="litellm", versions=3,
            models={"smart": OR_MID, "local": LOCAL, "openrouter/vendor/mid": OR_MID}, saved={"model": "smart"},
            tiers={"FAST": "local", "PRIMARY_REASONING": "smart"},
            workers={"RANKER": worker(tier="PRIMARY_REASONING", fallback_model="local", temperature=0.3,
                                      escalation={"model": "local", "tier": None, "conditions": ["LOW_CONFIDENCE"]}),
                     "TAILOR": worker(tier="FAST", temperature=0.9), "EMBEDDER": worker(**fixed, primary_model="local"),
                     "REVIEWER": worker(**fixed, primary_model="local", fallback_model="smart")})
        for name, preset, secret in (("Groq", "groq", "groq-secret"), ("OR", "openrouter", "or-secret")):
            saved = _insert(connection, "ai_connections", user_id=lite, name=name, preset=preset, status="UNKNOWN",
                            api_key_enc=secret)
            _model_0077(connection, lite, f"via-{name}", connection_id=saved, upstream_model="vendor/conn")

        # On OpenRouter directly, with the one setup of before 0076: the LiteLLM parts of it had no effect.
        direct = _account_0077(
            connection, "direct@example.com", route="litellm", provider="openrouter",
            models={"openrouter/vendor/mid": OR_MID, "alias": OR_FREE}, key="kept-key",
            tiers={"FAST": "alias", "DEEP_REVIEW": "openrouter/vendor/mid"},
            workers={"RANKER": worker(**fixed, primary_model="openrouter/vendor/mid", fallback_model="alias",
                                      temperature=0.7), "TAILOR": worker(tier="FAST"),
                     "REVIEWER": worker(tier="DEEP_REVIEW", temperature=0.7)})
        # Saved stage models in Settings and never opened the AI screens: no catalog, tiers, workers or versions.
        unseeded = _insert(connection, "users", email="unseeded@example.com")
        _insert(connection, "app_settings", user_id=unseeded, llm_provider="openrouter", model="x", preferences={"ai": {
            "llm_provider": "openrouter", "model": "vendor/default",
            "stage_models": {"rank": "vendor/rank", "tailor": "openrouter/vendor/tailor", "review": "vendor/default"}}})
        _insert(connection, "llm_request_logs", user_id=own, provider="litellm", status="SUCCEEDED", stage="RANKER",
                model="m", fallback_used=True)
        for name in ("MODEL:LOCAL", "GROQ", "OPENROUTER"):
            _insert(connection, "provider_cooldowns", user_id=own, provider=name)
    with engine.begin() as connection:
        command.upgrade(alembic_config(connection), "0077")

    def load(value):
        return json.loads(value) if isinstance(value, str) else value

    with engine.connect() as connection:
        def rows(sql, user):
            return connection.execute(text(sql), {"u": user}).all()

        def models(user):
            return {r[0] for r in rows("SELECT model_name FROM ai_models WHERE user_id = :u", user)}

        def workers(user):
            return {r[0]: (r[1], r[2], r[3], r[4], load(r[5]) or [], load(r[6]), r[7], bool(r[8])) for r in rows(
                "SELECT worker_type, model_mode, primary_model, tier_name, fallback_model, secondary_models, escalation, "
                "temperature, enabled FROM worker_model_configs WHERE user_id = :u", user)}

        def versions(user):
            return [(r[0], load(r[1])) for r in rows("SELECT version_number, configuration_snapshot FROM "
                                                     "ai_config_versions WHERE user_id = :u ORDER BY version_number", user)]

        def settings(user):
            row = rows("SELECT llm_provider, preferences, openrouter_api_key_enc FROM app_settings WHERE user_id = :u",
                       user)[0]
            return row[0], load(row[1])["ai"], row[2]

        blank = ("FIXED", None, None, None, [], None, None, True)
        assert models(own) == {"vendor/mid", "openrouter/free", "vendor/tailor:free"}
        assert workers(own) == {"RANKER": ("FIXED", "vendor/mid", None, "openrouter/free", [], None, 0.3, True),
                                **{name: ("FIXED", "vendor/tailor:free", None, None, [], None, None, True)
                                   for name in ("TAILOR", "EVIDENCE_EXTRACTION")}}
        kept = versions(own)
        assert [v[0] for v in kept] == [1, 2, 10], "its own history, and the stage model it took over"
        assert resolve_model(kept[0][1], "RANKER")[0] == "vendor/mid" and "route" not in kept[0][1]
        assert resolve_model(kept[-1][1], "TAILOR")[0] == "vendor/tailor:free"
        assert settings(own) == ("openrouter", {"llm_provider": "openrouter", "model": "vendor/default"}, None)

        assert models(lite) == {"vendor/mid", "vendor/conn"}
        assert workers(lite) == {
            "RANKER": ("TIER", None, "PRIMARY_REASONING", None, [], None, 0.3, True), "TAILOR": blank,
            "REVIEWER": blank, "EMBEDDER": (*blank[:-1], False)}
        assert dict(rows("SELECT name, model_name FROM model_tiers WHERE user_id = :u", lite)) == {
            "FAST": None, "PRIMARY_REASONING": "vendor/mid"}
        (number, snapshot), = versions(lite)
        assert number == 4 and resolve_model(snapshot, "RANKER")[0] == "vendor/mid"
        assert settings(lite) == ("openrouter", {"llm_provider": "", "model": ""}, "or-secret")

        assert workers(direct) == {"RANKER": ("FIXED", "vendor/mid", None, None, [], None, None, True), "TAILOR": blank,
                                   "REVIEWER": ("TIER", None, "DEEP_REVIEW", None, [], None, None, True)}
        assert settings(direct)[2] == "kept-key"

        assert models(unseeded) == {"vendor/rank", "vendor/tailor"} and versions(unseeded) == []
        assert workers(unseeded) == {name: ("FIXED", model, None, None, [], None, None, True) for name, model in (
            ("RANKER", "vendor/rank"), ("TAILOR", "vendor/tailor"), ("EVIDENCE_EXTRACTION", "vendor/tailor"))}

        assert connection.scalar(text("SELECT routing_cause FROM llm_request_logs")) == "FALLBACK"
        assert connection.execute(text("SELECT provider FROM provider_cooldowns")).scalars().all() == ["OPENROUTER"]
        assert connection.execute(text("SELECT draft_revision FROM ai_config_states")).scalars().all() == [7, 7, 7]
        differences = [d for d in compare_metadata(MigrationContext.configure(connection), Base.metadata)
                       if not isinstance(d, list)]
        assert differences == []
    with Session(engine) as db:  # the app's first use completes the setup around the carried-over models
        assert ensure_seeded(db, unseeded)
        snapshot = active_version(db, unseeded).configuration_snapshot
        assert {w: resolve_model(snapshot, w)[0] for w in ("RANKER", "TAILOR", "REVIEWER")} == {
            "RANKER": "vendor/rank", "TAILOR": "vendor/tailor", "REVIEWER": None}
    with engine.begin() as connection:
        command.downgrade(alembic_config(connection), "0076")
        assert connection.scalar(text("SELECT count(*) FROM ai_config_versions")) == 0
        command.upgrade(alembic_config(connection), "0077")


def test_0077_carries_the_openrouter_setup_over(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'local.db'}")
    _check_0077(engine)
    engine.dispose()


def test_0077_on_postgresql(migration_engine):
    _check_0077(migration_engine)
