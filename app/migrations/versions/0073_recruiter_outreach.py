"""recruiter_outreach: LinkedIn recruiter outreach that Claude carries out and Job Hunt OS plans and remembers

Countries and their visa wording, companies and their sponsor evidence, a local copy of official sponsor registers,
recruiters (one row per LinkedIn slug), outreach rounds, connection invites (leased while Claude sends one), follow-up
messages and replies, counted people searches, limit pauses, and an append-only history of every status change.
Nothing here is a LinkedIn credential, cookie or session.

Additive: new owned tables only. Downgrade drops them. An install that ran this step while it was numbered 0071 or 0072
keeps its tables (only missing ones are created) and gets main's 0071 and 0072 applied where they were skipped.

Revision ID: 0073
Revises: 0072
Create Date: 2026-12-02 12:00:00
"""
import importlib.util
from collections.abc import Sequence
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision: str = '0073'
down_revision: str | None = '0072'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


TABLES = ('outreach_companies', 'outreach_countries', 'outreach_events', 'outreach_pauses', 'outreach_rounds', 'outreach_sponsor_register_entries', 'outreach_searches', 'outreach_sponsor_evidence', 'outreach_recruiters', 'outreach_invites', 'outreach_messages')


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())
    # An install that ran this migration while it was numbered 0071 or 0072 (before main took those numbers) already has
    # these tables and is stamped past main's changes: create only what is missing, and apply the changes it skipped.
    for table in TABLES:
        if table not in existing:
            globals()[f"_create_{table}"]()
    _repair_insight_before_approval(inspector, existing)
    _repair_resume_families(inspector, existing)


def _repair_insight_before_approval(inspector, existing: set[str]) -> None:
    checks = inspector.get_check_constraints('job_insight_tasks') if 'job_insight_tasks' in existing else []
    reason = next((c for c in checks if c.get('name') == 'ck_job_insight_tasks_reason'), None)
    if reason is not None and 'BEFORE_APPROVAL' not in str(reason.get('sqltext', '')):
        _run_skipped('0071_insight_before_approval')


def _repair_resume_families(inspector, existing: set[str]) -> None:
    if 'resumes' in existing and 'family_id' not in {c['name'] for c in inspector.get_columns('resumes')}:
        _run_skipped('0072_resume_families')


def _run_skipped(name: str) -> None:
    spec = importlib.util.spec_from_file_location(f"_skipped_{name}", Path(__file__).parent / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.upgrade()


def _create_outreach_companies() -> None:
    op.create_table('outreach_companies',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=200), nullable=False),
    sa.Column('name_key', sa.String(length=200), nullable=False),
    sa.Column('aliases', sa.JSON(), nullable=False),
    sa.Column('country', sa.String(length=8), nullable=False),
    sa.Column('city', sa.String(length=120), nullable=False),
    sa.Column('linkedin_company_url', sa.String(length=500), nullable=True),
    sa.Column('careers_url', sa.String(length=500), nullable=True),
    sa.Column('large', sa.Boolean(), nullable=True),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('drop_reason', sa.String(length=300), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("status IN ('candidate', 'active', 'dropped')", name='ck_outreach_companies_status'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_companies_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', 'name_key', 'country', name='uq_outreach_companies_user_name_country')
    )
    op.create_index('ix_outreach_companies_user_id', 'outreach_companies', ['user_id'], unique=False)


def _create_outreach_countries() -> None:
    op.create_table('outreach_countries',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('code', sa.String(length=8), nullable=False),
    sa.Column('name', sa.String(length=80), nullable=False),
    sa.Column('visa_label', sa.String(length=120), nullable=False),
    sa.Column('visa_short', sa.String(length=60), nullable=False),
    sa.Column('linkedin_geo_urn', sa.String(length=40), nullable=True),
    sa.Column('register_kind', sa.String(length=40), nullable=True),
    sa.Column('sponsor_source', sa.String(length=300), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_countries_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', 'code', name='uq_outreach_countries_user_code')
    )
    op.create_index('ix_outreach_countries_user_id', 'outreach_countries', ['user_id'], unique=False)


def _create_outreach_events() -> None:
    op.create_table('outreach_events',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('entity', sa.String(length=20), nullable=False),
    sa.Column('entity_id', sa.Integer(), nullable=False),
    sa.Column('from_status', sa.String(length=30), nullable=True),
    sa.Column('to_status', sa.String(length=30), nullable=False),
    sa.Column('actor', sa.String(length=20), nullable=False),
    sa.Column('at', sa.DateTime(), nullable=False),
    sa.Column('detail', sa.JSON(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("actor IN ('claude', 'user', 'scheduler', 'import')", name='ck_outreach_events_actor'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_events_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_outreach_events_entity', 'outreach_events', ['user_id', 'entity', 'entity_id'], unique=False)
    op.create_index('ix_outreach_events_user_id', 'outreach_events', ['user_id'], unique=False)


def _create_outreach_pauses() -> None:
    op.create_table('outreach_pauses',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('until', sa.DateTime(), nullable=False),
    sa.Column('reason', sa.String(length=300), nullable=False),
    sa.Column('cleared_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_pauses_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_outreach_pauses_user_id', 'outreach_pauses', ['user_id'], unique=False)


def _create_outreach_rounds() -> None:
    op.create_table('outreach_rounds',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('name', sa.String(length=160), nullable=False),
    sa.Column('countries', sa.JSON(), nullable=False),
    sa.Column('role_focus', sa.String(length=300), nullable=False),
    sa.Column('summary', sa.Text(), nullable=False),
    sa.Column('approved_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_rounds_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', 'name', name='uq_outreach_rounds_user_name')
    )
    op.create_index('ix_outreach_rounds_user_id', 'outreach_rounds', ['user_id'], unique=False)


def _create_outreach_sponsor_register_entries() -> None:
    op.create_table('outreach_sponsor_register_entries',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('country', sa.String(length=8), nullable=False),
    sa.Column('registered_name', sa.String(length=300), nullable=False),
    sa.Column('name_key', sa.String(length=300), nullable=False),
    sa.Column('registration_number', sa.String(length=60), nullable=True),
    sa.Column('fetched_at', sa.DateTime(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_sponsor_register_entries_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('user_id', 'country', 'name_key', name='uq_outreach_sponsor_register_entries_name')
    )
    op.create_index('ix_outreach_sponsor_register_entries_user_id', 'outreach_sponsor_register_entries', ['user_id'], unique=False)


def _create_outreach_searches() -> None:
    op.create_table('outreach_searches',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=True),
    sa.Column('query', sa.String(length=300), nullable=False),
    sa.Column('page_hash', sa.String(length=64), nullable=False),
    sa.Column('result_count', sa.Integer(), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('searched_at', sa.DateTime(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("source IN ('claude_browser', 'apify')", name='ck_outreach_searches_source'),
    sa.ForeignKeyConstraint(['company_id'], ['outreach_companies.id'], name='fk_outreach_searches_company_id', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_searches_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_outreach_searches_company_id', 'outreach_searches', ['company_id'], unique=False)
    op.create_index('ix_outreach_searches_user_at', 'outreach_searches', ['user_id', 'searched_at'], unique=False)
    op.create_index('ix_outreach_searches_user_id', 'outreach_searches', ['user_id'], unique=False)


def _create_outreach_sponsor_evidence() -> None:
    op.create_table('outreach_sponsor_evidence',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('detail', sa.String(length=1000), nullable=False),
    sa.Column('source_url', sa.String(length=500), nullable=False),
    sa.Column('registered_name', sa.String(length=300), nullable=True),
    sa.Column('confidence', sa.String(length=10), nullable=False),
    sa.Column('checked_at', sa.DateTime(), nullable=False),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("confidence IN ('high', 'medium', 'low')", name='ck_outreach_sponsor_evidence_confidence'),
    sa.CheckConstraint("kind IN ('register', 'job_listing', 'curated_list', 'careers_page', 'other')", name='ck_outreach_sponsor_evidence_kind'),
    sa.ForeignKeyConstraint(['company_id'], ['outreach_companies.id'], name='fk_outreach_sponsor_evidence_company_id', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_sponsor_evidence_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('company_id', 'kind', 'source_url', name='uq_outreach_sponsor_evidence_source')
    )
    op.create_index('ix_outreach_sponsor_evidence_company_id', 'outreach_sponsor_evidence', ['company_id'], unique=False)
    op.create_index('ix_outreach_sponsor_evidence_user_id', 'outreach_sponsor_evidence', ['user_id'], unique=False)


def _create_outreach_recruiters() -> None:
    op.create_table('outreach_recruiters',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('company_id', sa.Integer(), nullable=True),
    sa.Column('full_name', sa.String(length=200), nullable=False),
    sa.Column('first_name', sa.String(length=100), nullable=False),
    sa.Column('name_key', sa.String(length=200), nullable=False),
    sa.Column('linkedin_slug', sa.String(length=200), nullable=True),
    sa.Column('needs_slug', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('profile_url', sa.String(length=500), nullable=True),
    sa.Column('headline', sa.String(length=500), nullable=False),
    sa.Column('current_line', sa.String(length=500), nullable=False),
    sa.Column('location', sa.String(length=200), nullable=False),
    sa.Column('region', sa.String(length=80), nullable=False),
    sa.Column('connection_degree', sa.String(length=8), nullable=True),
    sa.Column('relevance_score', sa.Integer(), nullable=True),
    sa.Column('relevance_reasons', sa.JSON(), nullable=False),
    sa.Column('selected', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('stage', sa.String(length=20), nullable=False),
    sa.Column('skip_reason', sa.String(length=300), nullable=True),
    sa.Column('outcome', sa.String(length=20), nullable=True),
    sa.Column('job_id', sa.Integer(), nullable=True),
    sa.Column('notes', sa.Text(), nullable=False),
    sa.Column('source', sa.String(length=20), nullable=False),
    sa.Column('import_keys', sa.JSON(), nullable=False),
    sa.Column('accepted_at', sa.DateTime(), nullable=True),
    sa.Column('replied_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("outcome IS NULL OR outcome IN ('replied', 'interview', 'not_hiring', 'no_sponsorship', 'withdrawn', 'ignored', 'other')", name='ck_outreach_recruiters_outcome'),
    sa.CheckConstraint("source IN ('claude_browser', 'apify', 'import')", name='ck_outreach_recruiters_source'),
    sa.CheckConstraint("stage IN ('not_contacted', 'invited', 'accepted', 'messaged', 'replied', 'skip')", name='ck_outreach_recruiters_stage'),
    sa.ForeignKeyConstraint(['company_id'], ['outreach_companies.id'], name='fk_outreach_recruiters_company_id', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['job_id'], ['jobs.id'], name='fk_outreach_recruiters_job_id', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_recruiters_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_outreach_recruiters_company_id', 'outreach_recruiters', ['company_id'], unique=False)
    op.create_index('ix_outreach_recruiters_user_id', 'outreach_recruiters', ['user_id'], unique=False)
    op.create_index('ix_outreach_recruiters_user_name', 'outreach_recruiters', ['user_id', 'name_key'], unique=False)
    op.create_index('uq_outreach_recruiters_user_slug', 'outreach_recruiters', ['user_id', 'linkedin_slug'], unique=True, postgresql_where=sa.text('linkedin_slug IS NOT NULL'), sqlite_where=sa.text('linkedin_slug IS NOT NULL'))


def _create_outreach_invites() -> None:
    op.create_table('outreach_invites',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('recruiter_id', sa.Integer(), nullable=False),
    sa.Column('round_id', sa.Integer(), nullable=True),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.Column('note_text', sa.String(length=300), nullable=True),
    sa.Column('with_note', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('approved', sa.Boolean(), server_default=sa.false(), nullable=False),
    sa.Column('status', sa.String(length=30), nullable=False),
    sa.Column('lease_token', sa.String(length=64), nullable=True),
    sa.Column('lease_expires_at', sa.DateTime(), nullable=True),
    sa.Column('target_confirmed_at', sa.DateTime(), nullable=True),
    sa.Column('sent_at', sa.DateTime(), nullable=True),
    sa.Column('error', sa.String(length=300), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("status IN ('queued', 'in_progress', 'sent', 'skipped_email_required', 'skipped_already_pending', 'skipped_name_mismatch', 'failed', 'limit_hit', 'uncertain', 'cancelled')", name='ck_outreach_invites_status'),
    sa.ForeignKeyConstraint(['recruiter_id'], ['outreach_recruiters.id'], name='fk_outreach_invites_recruiter_id', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['round_id'], ['outreach_rounds.id'], name='fk_outreach_invites_round_id', ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_invites_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_outreach_invites_recruiter_id', 'outreach_invites', ['recruiter_id'], unique=False)
    op.create_index('ix_outreach_invites_round_id', 'outreach_invites', ['round_id'], unique=False)
    op.create_index('ix_outreach_invites_user_id', 'outreach_invites', ['user_id'], unique=False)
    op.create_index('ix_outreach_invites_user_status', 'outreach_invites', ['user_id', 'status'], unique=False)
    op.create_index('uq_outreach_invites_live', 'outreach_invites', ['user_id', 'recruiter_id'], unique=True, postgresql_where=sa.text("status IN ('queued', 'in_progress', 'sent', 'uncertain')"), sqlite_where=sa.text("status IN ('queued', 'in_progress', 'sent', 'uncertain')"))


def _create_outreach_messages() -> None:
    op.create_table('outreach_messages',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('user_id', sa.Integer(), nullable=False),
    sa.Column('recruiter_id', sa.Integer(), nullable=False),
    sa.Column('kind', sa.String(length=20), nullable=False),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('job_ids', sa.JSON(), nullable=False),
    sa.Column('status', sa.String(length=20), nullable=False),
    sa.Column('approved_at', sa.DateTime(), nullable=True),
    sa.Column('sent_at', sa.DateTime(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=False),
    sa.Column('updated_at', sa.DateTime(), nullable=False),
    sa.CheckConstraint("kind IN ('followup', 'reply_in', 'reply_out')", name='ck_outreach_messages_kind'),
    sa.CheckConstraint("status IN ('draft', 'approved', 'sent', 'skipped', 'received')", name='ck_outreach_messages_status'),
    sa.ForeignKeyConstraint(['recruiter_id'], ['outreach_recruiters.id'], name='fk_outreach_messages_recruiter_id', ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], name='fk_outreach_messages_user_id', ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_outreach_messages_recruiter_id', 'outreach_messages', ['recruiter_id'], unique=False)
    op.create_index('ix_outreach_messages_user_id', 'outreach_messages', ['user_id'], unique=False)
    op.create_index('ix_outreach_messages_user_status', 'outreach_messages', ['user_id', 'status'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_outreach_messages_user_status', table_name='outreach_messages')
    op.drop_index('ix_outreach_messages_user_id', table_name='outreach_messages')
    op.drop_index('ix_outreach_messages_recruiter_id', table_name='outreach_messages')
    op.drop_index('uq_outreach_invites_live', table_name='outreach_invites')
    op.drop_index('ix_outreach_invites_user_status', table_name='outreach_invites')
    op.drop_index('ix_outreach_invites_user_id', table_name='outreach_invites')
    op.drop_index('ix_outreach_invites_round_id', table_name='outreach_invites')
    op.drop_index('ix_outreach_invites_recruiter_id', table_name='outreach_invites')
    op.drop_index('uq_outreach_recruiters_user_slug', table_name='outreach_recruiters')
    op.drop_index('ix_outreach_recruiters_user_name', table_name='outreach_recruiters')
    op.drop_index('ix_outreach_recruiters_user_id', table_name='outreach_recruiters')
    op.drop_index('ix_outreach_recruiters_company_id', table_name='outreach_recruiters')
    op.drop_index('ix_outreach_sponsor_evidence_user_id', table_name='outreach_sponsor_evidence')
    op.drop_index('ix_outreach_sponsor_evidence_company_id', table_name='outreach_sponsor_evidence')
    op.drop_index('ix_outreach_searches_user_id', table_name='outreach_searches')
    op.drop_index('ix_outreach_searches_user_at', table_name='outreach_searches')
    op.drop_index('ix_outreach_searches_company_id', table_name='outreach_searches')
    op.drop_index('ix_outreach_sponsor_register_entries_user_id', table_name='outreach_sponsor_register_entries')
    op.drop_index('ix_outreach_rounds_user_id', table_name='outreach_rounds')
    op.drop_index('ix_outreach_pauses_user_id', table_name='outreach_pauses')
    op.drop_index('ix_outreach_events_user_id', table_name='outreach_events')
    op.drop_index('ix_outreach_events_entity', table_name='outreach_events')
    op.drop_index('ix_outreach_countries_user_id', table_name='outreach_countries')
    op.drop_index('ix_outreach_companies_user_id', table_name='outreach_companies')
    op.drop_table('outreach_messages')
    op.drop_table('outreach_invites')
    op.drop_table('outreach_recruiters')
    op.drop_table('outreach_sponsor_evidence')
    op.drop_table('outreach_searches')
    op.drop_table('outreach_sponsor_register_entries')
    op.drop_table('outreach_rounds')
    op.drop_table('outreach_pauses')
    op.drop_table('outreach_events')
    op.drop_table('outreach_countries')
    op.drop_table('outreach_companies')
