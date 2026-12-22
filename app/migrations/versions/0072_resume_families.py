"""resumes.family_id and resumes.archived_at

A resume (one name, one purpose: "AI Engineer resume") can have several versions, each a row of `resumes`. Versions of
one resume share `family_id`, the id of the resume's first version; NULL means a version that is its own resume.
`archived_at` puts a whole resume away: it leaves the library list and resume matching, and can be restored.

Backfill: versions of one profile uploaded under the same file name are taken as versions of one resume (the oldest
row is the family). Every other row stays its own resume, and nothing is archived.

Revision ID: 0072
Revises: 0071
Create Date: 2026-12-13 10:00:00
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0072'
down_revision: str | None = '0071'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table('resumes') as batch:
        batch.add_column(sa.Column('family_id', sa.Integer(), nullable=True))
        batch.add_column(sa.Column('archived_at', sa.DateTime(), nullable=True))
        batch.create_index('ix_resumes_family_id', ['family_id'])
    op.execute("""
        UPDATE resumes SET family_id = (
            SELECT MIN(r2.id) FROM resumes r2
            WHERE r2.candidate_profile_id = resumes.candidate_profile_id
              AND r2.source_filename = resumes.source_filename)
        WHERE source_filename IS NOT NULL
          AND (SELECT COUNT(*) FROM resumes r3
               WHERE r3.candidate_profile_id = resumes.candidate_profile_id
                 AND r3.source_filename = resumes.source_filename) > 1
    """)
    # The family's first row points at itself only implicitly: NULL keeps "its own resume" one spelling.
    op.execute("UPDATE resumes SET family_id = NULL WHERE family_id = id")


def downgrade() -> None:
    with op.batch_alter_table('resumes') as batch:
        batch.drop_index('ix_resumes_family_id')
        batch.drop_column('archived_at')
        batch.drop_column('family_id')
