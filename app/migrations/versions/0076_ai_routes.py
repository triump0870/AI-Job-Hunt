"""One AI setup per route

An account sends its AI requests one way at a time: through LiteLLM, or straight to OpenRouter. Each route now has its
own workers, tiers and versions (`route`), so a model of one can never be assigned, or stand in as a backup, on the
other. Existing rows are the LiteLLM setup. The OpenRouter setup is created by the app the first time the account uses
that route, from what its workers really use there (app.services.ai_model_config.ensure_seeded).

Downgrade deletes the OpenRouter setups: that release reads one setup for both routes.

Revision ID: 0076
Revises: 0075
Create Date: 2026-12-26 10:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0076'
down_revision: str | None = '0075'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("model_tiers", "worker_model_configs", "ai_config_versions")
UNIQUE = (("model_tiers", "uq_model_tiers_user_name", "name"),
          ("worker_model_configs", "uq_worker_model_configs_user_worker", "worker_type"))


def upgrade() -> None:
    for table in TABLES:
        op.add_column(table, sa.Column('route', sa.String(20), nullable=False, server_default='litellm'))
    for table, name, column in UNIQUE:
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(name, type_='unique')
            batch.create_unique_constraint(name, ['user_id', 'route', column])


def downgrade() -> None:
    for table in TABLES:
        op.execute(f"DELETE FROM {table} WHERE route <> 'litellm'")
    for table, name, column in UNIQUE:
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(name, type_='unique')
            batch.create_unique_constraint(name, ['user_id', column])
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_column('route')
