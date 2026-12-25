"""Saved AI connections, and which one serves each catalog model

`ai_connections` holds the providers an account reaches itself (address and encrypted key). `ai_models.connection_id`
and `upstream_model` say where a model's requests go; NULL is the account's LiteLLM, so every existing model keeps
going where it went. `llm_request_logs.connection_id` records which connection served a request.

A model's cooldown and token window are now kept under MODEL:<name>: the old LITELLM:<name> rows are renamed.

Nothing is copied: LiteLLM's address and key stay in litellm_connections, and provider keys stay in Settings, where a
connection without a key of its own finds them.

Downgrade drops saved connections and their keys. Models they served are then asked for in LiteLLM by their catalog
name, so move them back first.

Revision ID: 0075
Revises: 0074
Create Date: 2026-12-25 10:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0075'
down_revision: str | None = '0074'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = "'UNKNOWN', 'CONNECTED', 'DISCONNECTED', 'AUTH_FAILED', 'UNAVAILABLE'"
KEYED = ("provider_cooldowns", "provider_rate_windows")


def upgrade() -> None:
    op.create_table(
        'ai_connections',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', name='fk_ai_connections_user_id',
                                                         ondelete='CASCADE'), nullable=False),
        sa.Column('name', sa.String(100), nullable=False),
        sa.Column('preset', sa.String(30), nullable=False),
        sa.Column('base_url', sa.String(500), nullable=True),
        sa.Column('api_key_enc', sa.Text(), nullable=True),
        sa.Column('status', sa.String(20), nullable=False),
        sa.Column('last_checked_at', sa.DateTime(), nullable=True),
        sa.Column('last_latency_ms', sa.Integer(), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('removed_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint(f"status IN ({STATUSES})", name='ck_ai_connections_status'),
    )
    op.create_index('ix_ai_connections_user_id', 'ai_connections', ['user_id'])
    op.create_index('uq_ai_connections_user_name', 'ai_connections', ['user_id', 'name'], unique=True,
                    postgresql_where=sa.text('removed_at IS NULL'), sqlite_where=sa.text('removed_at IS NULL'))
    with op.batch_alter_table('ai_models') as batch:
        batch.add_column(sa.Column('connection_id', sa.Integer(), nullable=True))
        batch.add_column(sa.Column('upstream_model', sa.String(300), nullable=True))
        batch.create_foreign_key('fk_ai_models_connection_id', 'ai_connections', ['connection_id'], ['id'],
                                 ondelete='SET NULL')
    op.add_column('llm_request_logs', sa.Column('connection_id', sa.Integer(), nullable=True))
    for table in KEYED:
        op.execute(f"UPDATE {table} SET provider = 'MODEL:' || substr(provider, 9) WHERE provider LIKE 'LITELLM:%'")


def downgrade() -> None:
    for table in KEYED:  # 230 characters at most; the older prefix is two longer
        op.execute(f"UPDATE {table} SET provider = substr('LITELLM:' || substr(provider, 7), 1, 230) "
                   "WHERE provider LIKE 'MODEL:%'")
    op.drop_column('llm_request_logs', 'connection_id')
    with op.batch_alter_table('ai_models') as batch:
        batch.drop_constraint('fk_ai_models_connection_id', type_='foreignkey')
        batch.drop_column('upstream_model')
        batch.drop_column('connection_id')
    op.drop_table('ai_connections')
