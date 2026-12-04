"""Live collection, pair review and arbitrage episodes.

- run_snapshots: the input list of a run. An unchanged book is now stored once and linked to
  every round that read it, so a run no longer owns its snapshots. Existing runs are backfilled.
- arb_episodes: consecutive passing rounds of a pair direction, kept by the worker.
- markets: event title, outcome label, the venue's fee schedule and the last refresh time.
- match_verdicts: the cache key now constrains agent verdicts only, so a person can decide again
  (approve, reject, reset) on the same rule versions.
- book_snapshots.content_hash, candidate_pairs.suggestion, scan_runs.error.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('run_snapshots',
    sa.Column('run_id', sa.Uuid(), nullable=False),
    sa.Column('snapshot_id', sa.Uuid(), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['run_id'], ['scan_runs.id'], name=op.f('fk_run_snapshots_run_id')),
    sa.ForeignKeyConstraint(['snapshot_id'], ['book_snapshots.id'], name=op.f('fk_run_snapshots_snapshot_id')),
    sa.PrimaryKeyConstraint('run_id', 'snapshot_id', name=op.f('pk_run_snapshots'))
    )
    # Runs that exist already priced exactly the snapshots captured under them.
    op.execute("INSERT INTO run_snapshots (run_id, snapshot_id, observed_at) SELECT run_id, id, captured_at FROM book_snapshots")
    op.create_table('arb_episodes',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('pair_id', sa.Uuid(), nullable=False),
    sa.Column('direction', sa.Text(), nullable=False),
    sa.Column('method', sa.Text(), nullable=False),
    sa.Column('data_origin', sa.Text(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('end_reason', sa.Text(), nullable=True),
    sa.Column('rounds', sa.Integer(), nullable=False),
    sa.Column('first_evaluation_id', sa.Uuid(), nullable=False),
    sa.Column('first_net_profit', sa.Numeric(), nullable=False),
    sa.Column('first_position_qty', sa.Numeric(), nullable=False),
    sa.Column('peak_evaluation_id', sa.Uuid(), nullable=False),
    sa.Column('peak_net_profit', sa.Numeric(), nullable=False),
    sa.Column('peak_position_qty', sa.Numeric(), nullable=False),
    sa.Column('peak_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_evaluation_id', sa.Uuid(), nullable=False),
    sa.Column('last_net_profit', sa.Numeric(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("data_origin IN ('SYNTHETIC', 'LIVE')", name=op.f('ck_arb_episodes_data_origin')),
    sa.CheckConstraint("direction IN ('KALSHI_YES_POLYMARKET_NO', 'KALSHI_NO_POLYMARKET_YES')", name=op.f('ck_arb_episodes_direction')),
    sa.ForeignKeyConstraint(['first_evaluation_id'], ['evaluations.id'], name=op.f('fk_arb_episodes_first_evaluation_id')),
    sa.ForeignKeyConstraint(['last_evaluation_id'], ['evaluations.id'], name=op.f('fk_arb_episodes_last_evaluation_id')),
    sa.ForeignKeyConstraint(['pair_id'], ['candidate_pairs.id'], name=op.f('fk_arb_episodes_pair_id')),
    sa.ForeignKeyConstraint(['peak_evaluation_id'], ['evaluations.id'], name=op.f('fk_arb_episodes_peak_evaluation_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_arb_episodes')),
    sa.UniqueConstraint('pair_id', 'direction', 'method', 'started_at', name=op.f('uq_arb_episodes_pair_id_direction_method_started_at'))
    )
    op.create_index(op.f('ix_arb_episodes_started_at'), 'arb_episodes', ['started_at'], unique=False)
    op.create_index('uq_arb_episodes_open', 'arb_episodes', ['pair_id', 'direction', 'method'], unique=True, postgresql_where=sa.text('ended_at IS NULL'))
    op.add_column('book_snapshots', sa.Column('content_hash', sa.Text(), nullable=True))
    op.add_column('candidate_pairs', sa.Column('suggestion', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column('markets', sa.Column('event_title', sa.Text(), nullable=True))
    op.add_column('markets', sa.Column('outcome_label', sa.Text(), nullable=True))
    op.add_column('markets', sa.Column('fee_schedule', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column('markets', sa.Column('refreshed_at', sa.DateTime(timezone=True), nullable=True))
    op.drop_constraint(op.f('uq_match_verdicts_cache_key'), 'match_verdicts', type_='unique')
    op.create_index(op.f('ix_match_verdicts_pair_id_decided_at'), 'match_verdicts', ['pair_id', 'decided_at'], unique=False)
    op.create_index('uq_match_verdicts_agent_cache_key', 'match_verdicts', ['pair_id', 'kalshi_rule_version_id', 'polymarket_rule_version_id', 'policy_version', 'model'], unique=True, postgresql_where=sa.text("source = 'AGENT'"))
    op.add_column('scan_runs', sa.Column('error', sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column('scan_runs', 'error')
    op.drop_index('uq_match_verdicts_agent_cache_key', table_name='match_verdicts', postgresql_where=sa.text("source = 'AGENT'"))
    op.drop_index(op.f('ix_match_verdicts_pair_id_decided_at'), table_name='match_verdicts')
    op.create_unique_constraint(op.f('uq_match_verdicts_cache_key'), 'match_verdicts', ['pair_id', 'kalshi_rule_version_id', 'polymarket_rule_version_id', 'policy_version', 'model'], postgresql_nulls_not_distinct=True)
    op.drop_column('markets', 'refreshed_at')
    op.drop_column('markets', 'fee_schedule')
    op.drop_column('markets', 'outcome_label')
    op.drop_column('markets', 'event_title')
    op.drop_column('candidate_pairs', 'suggestion')
    op.drop_column('book_snapshots', 'content_hash')
    op.drop_index('uq_arb_episodes_open', table_name='arb_episodes', postgresql_where=sa.text('ended_at IS NULL'))
    op.drop_index(op.f('ix_arb_episodes_started_at'), table_name='arb_episodes')
    op.drop_table('arb_episodes')
    op.drop_table('run_snapshots')
