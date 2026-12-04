"""Initial schema: the seven tables of section 04 of the design document.

markets, market_rule_versions, scan_runs, book_snapshots, candidate_pairs, match_verdicts,
evaluations. Generated from arbscan.db.models with `alembic revision --autogenerate` and reviewed.

Revision ID: 0001
Revises:
Create Date: 2026-12-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0001'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('markets',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('venue', sa.Text(), nullable=False),
    sa.Column('external_id', sa.Text(), nullable=False),
    sa.Column('title', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('close_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('observation_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('expected_payout_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('outcome_tokens', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('event_ref', sa.Text(), nullable=True),
    sa.Column('quote_currency', sa.Text(), nullable=False),
    sa.Column('payout_per_contract', sa.Numeric(), nullable=False),
    sa.Column('data_origin', sa.Text(), nullable=False),
    sa.Column('raw_payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("data_origin IN ('SYNTHETIC', 'LIVE')", name=op.f('ck_markets_data_origin')),
    sa.CheckConstraint("status IN ('OPEN', 'CLOSED', 'SETTLED')", name=op.f('ck_markets_status')),
    sa.CheckConstraint("venue IN ('KALSHI', 'POLYMARKET')", name=op.f('ck_markets_venue')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_markets')),
    sa.UniqueConstraint('venue', 'external_id', name=op.f('uq_markets_venue_external_id'))
    )
    op.create_table('scan_runs',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('mode', sa.Text(), nullable=False),
    sa.Column('as_of', sa.DateTime(timezone=True), nullable=False),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('input_revision', sa.Text(), nullable=False),
    sa.Column('config', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('data_origin', sa.Text(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("data_origin IN ('SYNTHETIC', 'LIVE')", name=op.f('ck_scan_runs_data_origin')),
    sa.CheckConstraint("mode IN ('LIVE', 'REPLAY')", name=op.f('ck_scan_runs_mode')),
    sa.CheckConstraint("status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED')", name=op.f('ck_scan_runs_status')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_scan_runs'))
    )
    op.create_table('book_snapshots',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('run_id', sa.Uuid(), nullable=False),
    sa.Column('market_id', sa.Uuid(), nullable=False),
    sa.Column('outcome', sa.Text(), nullable=False),
    sa.Column('source_ts', sa.DateTime(timezone=True), nullable=True),
    sa.Column('captured_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('bids', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('asks', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('tick_size', sa.Numeric(), nullable=False),
    sa.Column('min_size', sa.Numeric(), nullable=False),
    sa.Column('quote_currency', sa.Text(), nullable=False),
    sa.Column('data_origin', sa.Text(), nullable=False),
    sa.Column('raw_payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("data_origin IN ('SYNTHETIC', 'LIVE')", name=op.f('ck_book_snapshots_data_origin')),
    sa.CheckConstraint("outcome IN ('YES', 'NO')", name=op.f('ck_book_snapshots_outcome')),
    sa.ForeignKeyConstraint(['market_id'], ['markets.id'], name=op.f('fk_book_snapshots_market_id')),
    sa.ForeignKeyConstraint(['run_id'], ['scan_runs.id'], name=op.f('fk_book_snapshots_run_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_book_snapshots'))
    )
    op.create_index(op.f('ix_book_snapshots_market_id_outcome_captured_at'), 'book_snapshots', ['market_id', 'outcome', 'captured_at'], unique=False)
    op.create_index(op.f('ix_book_snapshots_run_id'), 'book_snapshots', ['run_id'], unique=False)
    op.create_table('candidate_pairs',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('kalshi_market_id', sa.Uuid(), nullable=False),
    sa.Column('polymarket_market_id', sa.Uuid(), nullable=False),
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['kalshi_market_id'], ['markets.id'], name=op.f('fk_candidate_pairs_kalshi_market_id')),
    sa.ForeignKeyConstraint(['polymarket_market_id'], ['markets.id'], name=op.f('fk_candidate_pairs_polymarket_market_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_candidate_pairs')),
    sa.UniqueConstraint('kalshi_market_id', 'polymarket_market_id', name=op.f('uq_candidate_pairs_kalshi_market_id_polymarket_market_id'))
    )
    op.create_table('market_rule_versions',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('market_id', sa.Uuid(), nullable=False),
    sa.Column('rule_hash', sa.Text(), nullable=False),
    sa.Column('captured_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('raw_rules', sa.Text(), nullable=False),
    sa.Column('resolution_source', sa.Text(), nullable=True),
    sa.Column('source_links', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('data_origin', sa.Text(), nullable=False),
    sa.Column('raw_payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("data_origin IN ('SYNTHETIC', 'LIVE')", name=op.f('ck_market_rule_versions_data_origin')),
    sa.ForeignKeyConstraint(['market_id'], ['markets.id'], name=op.f('fk_market_rule_versions_market_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_market_rule_versions')),
    sa.UniqueConstraint('market_id', 'rule_hash', name=op.f('uq_market_rule_versions_market_id_rule_hash'))
    )
    op.create_index(op.f('ix_market_rule_versions_market_id_captured_at'), 'market_rule_versions', ['market_id', 'captured_at'], unique=False)
    op.create_table('match_verdicts',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('pair_id', sa.Uuid(), nullable=False),
    sa.Column('kalshi_rule_version_id', sa.Uuid(), nullable=False),
    sa.Column('polymarket_rule_version_id', sa.Uuid(), nullable=False),
    sa.Column('verdict', sa.Text(), nullable=False),
    sa.Column('reasons', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('evidence', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('counterexample', sa.Text(), nullable=True),
    sa.Column('unresolved_fields', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('decided_by', sa.Text(), nullable=False),
    sa.Column('model', sa.Text(), nullable=True),
    sa.Column('policy_version', sa.Text(), nullable=False),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("(source = 'MANUAL') = (model IS NULL)", name=op.f('ck_match_verdicts_manual_has_no_model')),
    sa.CheckConstraint("source IN ('MANUAL', 'AGENT')", name=op.f('ck_match_verdicts_source')),
    sa.CheckConstraint("verdict IN ('EQUIVALENT', 'NON_EQUIVALENT', 'NEEDS_REVIEW')", name=op.f('ck_match_verdicts_verdict')),
    sa.ForeignKeyConstraint(['kalshi_rule_version_id'], ['market_rule_versions.id'], name=op.f('fk_match_verdicts_kalshi_rule_version_id')),
    sa.ForeignKeyConstraint(['pair_id'], ['candidate_pairs.id'], name=op.f('fk_match_verdicts_pair_id')),
    sa.ForeignKeyConstraint(['polymarket_rule_version_id'], ['market_rule_versions.id'], name=op.f('fk_match_verdicts_polymarket_rule_version_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_match_verdicts')),
    sa.UniqueConstraint('pair_id', 'kalshi_rule_version_id', 'polymarket_rule_version_id', 'policy_version', 'model', name='uq_match_verdicts_cache_key', postgresql_nulls_not_distinct=True)
    )
    op.create_table('evaluations',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('run_id', sa.Uuid(), nullable=False),
    sa.Column('pair_id', sa.Uuid(), nullable=False),
    sa.Column('direction', sa.Text(), nullable=False),
    sa.Column('method', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('reason_codes', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('verdict_id', sa.Uuid(), nullable=True),
    sa.Column('kalshi_book_snapshot_id', sa.Uuid(), nullable=True),
    sa.Column('polymarket_book_snapshot_id', sa.Uuid(), nullable=True),
    sa.Column('gross_spread', sa.Numeric(), nullable=True),
    sa.Column('target_qty', sa.Numeric(), nullable=False),
    sa.Column('position_qty', sa.Numeric(), nullable=True),
    sa.Column('kalshi_cost', sa.Numeric(), nullable=True),
    sa.Column('polymarket_cost', sa.Numeric(), nullable=True),
    sa.Column('kalshi_fee', sa.Numeric(), nullable=True),
    sa.Column('polymarket_fee', sa.Numeric(), nullable=True),
    sa.Column('total_fees', sa.Numeric(), nullable=True),
    sa.Column('net_profit', sa.Numeric(), nullable=True),
    sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("direction IN ('KALSHI_YES_POLYMARKET_NO', 'KALSHI_NO_POLYMARKET_YES')", name=op.f('ck_evaluations_direction')),
    sa.CheckConstraint("status IN ('INSUFFICIENT_DATA', 'NO_POSITIVE_GROSS_SPREAD', 'NOT_EQUIVALENT', 'NEEDS_REVIEW', 'INSUFFICIENT_DEPTH', 'NO_NET_PROFIT_AFTER_FEES', 'PASS')", name=op.f('ck_evaluations_status')),
    sa.ForeignKeyConstraint(['kalshi_book_snapshot_id'], ['book_snapshots.id'], name=op.f('fk_evaluations_kalshi_book_snapshot_id')),
    sa.ForeignKeyConstraint(['pair_id'], ['candidate_pairs.id'], name=op.f('fk_evaluations_pair_id')),
    sa.ForeignKeyConstraint(['polymarket_book_snapshot_id'], ['book_snapshots.id'], name=op.f('fk_evaluations_polymarket_book_snapshot_id')),
    sa.ForeignKeyConstraint(['run_id'], ['scan_runs.id'], name=op.f('fk_evaluations_run_id')),
    sa.ForeignKeyConstraint(['verdict_id'], ['match_verdicts.id'], name=op.f('fk_evaluations_verdict_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_evaluations')),
    sa.UniqueConstraint('run_id', 'pair_id', 'direction', 'method', name=op.f('uq_evaluations_run_id_pair_id_direction_method'))
    )


def downgrade() -> None:
    op.drop_table('evaluations')
    op.drop_table('match_verdicts')
    op.drop_index(op.f('ix_market_rule_versions_market_id_captured_at'), table_name='market_rule_versions')
    op.drop_table('market_rule_versions')
    op.drop_table('candidate_pairs')
    op.drop_index(op.f('ix_book_snapshots_run_id'), table_name='book_snapshots')
    op.drop_index(op.f('ix_book_snapshots_market_id_outcome_captured_at'), table_name='book_snapshots')
    op.drop_table('book_snapshots')
    op.drop_table('scan_runs')
    op.drop_table('markets')
