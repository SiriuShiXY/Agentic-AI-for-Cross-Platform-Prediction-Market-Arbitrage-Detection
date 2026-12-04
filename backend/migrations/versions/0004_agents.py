"""The agents: what the Verifier read, concluded and handed on.

- agent_runs: one row per run of an agent, with its whole report.
- fee_source_versions: what each fee source of a venue said, appended whenever it says something
  new. The newest row of a source is the version in force.
- topic_contracts: every contract of a topic as its venue lists it, wider than ``markets``.
- seeker_tasks: the hand-off queue - contracts the Seeker should look for a counterpart of.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0004'
down_revision: Union[str, None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('agent_runs',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('agent', sa.Text(), nullable=False),
    sa.Column('topic', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('headline', sa.Text(), nullable=True),
    sa.Column('report', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('llm_model', sa.Text(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('RUNNING', 'OK', 'ATTENTION', 'FAILED')", name=op.f('ck_agent_runs_status')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_agent_runs'))
    )
    op.create_index(op.f('ix_agent_runs_agent_topic_started_at'), 'agent_runs', ['agent', 'topic', 'started_at'], unique=False)
    op.create_table('fee_source_versions',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('source_key', sa.Text(), nullable=False),
    sa.Column('venue', sa.Text(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('url', sa.Text(), nullable=False),
    sa.Column('content_hash', sa.Text(), nullable=False),
    sa.Column('content', sa.Text(), nullable=True),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('first_seen_run_id', sa.Uuid(), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_seen_run_id', sa.Uuid(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("venue IN ('KALSHI', 'POLYMARKET')", name=op.f('ck_fee_source_versions_venue')),
    sa.ForeignKeyConstraint(['first_seen_run_id'], ['agent_runs.id'], name=op.f('fk_fee_source_versions_first_seen_run_id')),
    sa.ForeignKeyConstraint(['last_seen_run_id'], ['agent_runs.id'], name=op.f('fk_fee_source_versions_last_seen_run_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_fee_source_versions'))
    )
    op.create_index(op.f('ix_fee_source_versions_source_key_first_seen_at'), 'fee_source_versions', ['source_key', 'first_seen_at'], unique=False)
    op.create_table('topic_contracts',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('topic', sa.Text(), nullable=False),
    sa.Column('venue', sa.Text(), nullable=False),
    sa.Column('external_id', sa.Text(), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('event_ref', sa.Text(), nullable=True),
    sa.Column('event_title', sa.Text(), nullable=True),
    sa.Column('series_ref', sa.Text(), nullable=True),
    sa.Column('family', sa.Text(), nullable=True),
    sa.Column('outcome_label', sa.Text(), nullable=True),
    sa.Column('url', sa.Text(), nullable=True),
    sa.Column('listed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('close_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('rules', sa.Text(), nullable=False),
    sa.Column('rules_hash', sa.Text(), nullable=False),
    sa.Column('fee', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('baseline', sa.Boolean(), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('first_seen_run_id', sa.Uuid(), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_seen_run_id', sa.Uuid(), nullable=False),
    sa.Column('gone_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("venue IN ('KALSHI', 'POLYMARKET')", name=op.f('ck_topic_contracts_venue')),
    sa.ForeignKeyConstraint(['first_seen_run_id'], ['agent_runs.id'], name=op.f('fk_topic_contracts_first_seen_run_id')),
    sa.ForeignKeyConstraint(['last_seen_run_id'], ['agent_runs.id'], name=op.f('fk_topic_contracts_last_seen_run_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_topic_contracts')),
    sa.UniqueConstraint('topic', 'venue', 'external_id', name=op.f('uq_topic_contracts_topic_venue_external_id'))
    )
    op.create_index(op.f('ix_topic_contracts_topic_venue_gone_at'), 'topic_contracts', ['topic', 'venue', 'gone_at'], unique=False)
    op.create_table('seeker_tasks',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('contract_id', sa.Uuid(), nullable=False),
    sa.Column('topic', sa.Text(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('created_run_id', sa.Uuid(), nullable=False),
    sa.Column('handled_run_id', sa.Uuid(), nullable=True),
    sa.Column('handled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("reason IN ('BASELINE', 'NEW_CONTRACT', 'RULES_CHANGED')", name=op.f('ck_seeker_tasks_reason')),
    sa.CheckConstraint("status IN ('PENDING', 'DONE', 'DISMISSED')", name=op.f('ck_seeker_tasks_status')),
    sa.ForeignKeyConstraint(['contract_id'], ['topic_contracts.id'], name=op.f('fk_seeker_tasks_contract_id')),
    sa.ForeignKeyConstraint(['created_run_id'], ['agent_runs.id'], name=op.f('fk_seeker_tasks_created_run_id')),
    sa.ForeignKeyConstraint(['handled_run_id'], ['agent_runs.id'], name=op.f('fk_seeker_tasks_handled_run_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_seeker_tasks'))
    )
    op.create_index(op.f('ix_seeker_tasks_status_created_at'), 'seeker_tasks', ['status', 'created_at'], unique=False)
    op.create_index('uq_seeker_tasks_pending', 'seeker_tasks', ['contract_id'], unique=True, postgresql_where=sa.text("status = 'PENDING'"))


def downgrade() -> None:
    op.drop_index('uq_seeker_tasks_pending', table_name='seeker_tasks', postgresql_where=sa.text("status = 'PENDING'"))
    op.drop_index(op.f('ix_seeker_tasks_status_created_at'), table_name='seeker_tasks')
    op.drop_table('seeker_tasks')
    op.drop_index(op.f('ix_topic_contracts_topic_venue_gone_at'), table_name='topic_contracts')
    op.drop_table('topic_contracts')
    op.drop_index(op.f('ix_fee_source_versions_source_key_first_seen_at'), table_name='fee_source_versions')
    op.drop_table('fee_source_versions')
    op.drop_index(op.f('ix_agent_runs_agent_topic_started_at'), table_name='agent_runs')
    op.drop_table('agent_runs')
