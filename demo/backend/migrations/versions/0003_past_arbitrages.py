"""Past arbitrages: the venues' price history and an archive of Polymarket's order books.

- archive_hours, archive_quotes: Polymarket's real YES book, minute by minute, replayed from the
  hours read from the order-book archive.
- history_points: both venues over one interval of the past - Kalshi's worst best bid and ask,
  and Polymarket's real worst quotes with the size at its best prices where the archive covers
  the interval, or its midpoint with a half spread measured from fills where it does not.
- history_episodes: consecutive intervals with a positive net profit, derived from the points.
- history_coverage: what each pair's result currently rests on, and how it compares with the
  scanner's own order books where the two overlap.

These are kept apart from evaluations and arb_episodes on purpose: they rest on top-of-book
prices and, on Kalshi's side, an assumed size - not on stored order books of both venues.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-01
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('archive_hours',
    sa.Column('hour', sa.DateTime(timezone=True), nullable=False),
    sa.Column('generation', sa.Text(), nullable=False),
    sa.Column('files', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('events', sa.Integer(), nullable=False),
    sa.Column('quotes', sa.Integer(), nullable=False),
    sa.Column('ingested_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('hour', name=op.f('pk_archive_hours'))
    )
    op.create_table('archive_quotes',
    sa.Column('market_id', sa.Uuid(), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('yes_bid', sa.Numeric(), nullable=True),
    sa.Column('yes_ask', sa.Numeric(), nullable=True),
    sa.Column('yes_bid_close', sa.Numeric(), nullable=True),
    sa.Column('yes_ask_close', sa.Numeric(), nullable=True),
    sa.Column('yes_bid_size', sa.Numeric(), nullable=True),
    sa.Column('yes_ask_size', sa.Numeric(), nullable=True),
    sa.ForeignKeyConstraint(['market_id'], ['markets.id'], name=op.f('fk_archive_quotes_market_id')),
    sa.PrimaryKeyConstraint('market_id', 'at', name=op.f('pk_archive_quotes'))
    )
    op.create_table('history_coverage',
    sa.Column('pair_id', sa.Uuid(), nullable=False),
    sa.Column('requested_from', sa.DateTime(timezone=True), nullable=False),
    sa.Column('covered_from', sa.DateTime(timezone=True), nullable=True),
    sa.Column('covered_to', sa.DateTime(timezone=True), nullable=True),
    sa.Column('fine_from', sa.DateTime(timezone=True), nullable=True),
    sa.Column('points', sa.Integer(), nullable=False),
    sa.Column('real_points', sa.Integer(), nullable=False),
    sa.Column('real_from', sa.DateTime(timezone=True), nullable=True),
    sa.Column('real_to', sa.DateTime(timezone=True), nullable=True),
    sa.Column('fill_intervals', sa.Integer(), nullable=False),
    sa.Column('notional_qty', sa.Numeric(), nullable=False),
    sa.Column('spread_fallback', sa.Numeric(), nullable=True),
    sa.Column('spread_basis', sa.Text(), nullable=False),
    sa.Column('version', sa.Text(), nullable=False),
    sa.Column('computed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('calibration', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.ForeignKeyConstraint(['pair_id'], ['candidate_pairs.id'], name=op.f('fk_history_coverage_pair_id')),
    sa.PrimaryKeyConstraint('pair_id', name=op.f('pk_history_coverage'))
    )
    op.create_table('history_episodes',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('pair_id', sa.Uuid(), nullable=False),
    sa.Column('direction', sa.Text(), nullable=False),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('seen_until', sa.DateTime(timezone=True), nullable=False),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('end_reason', sa.Text(), nullable=True),
    sa.Column('intervals', sa.Integer(), nullable=False),
    sa.Column('resolution_seconds', sa.Integer(), nullable=False),
    sa.Column('notional_qty', sa.Numeric(), nullable=False),
    sa.Column('first_net_profit', sa.Numeric(), nullable=False),
    sa.Column('peak_net_profit', sa.Numeric(), nullable=False),
    sa.Column('peak_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('peak_kalshi_ask', sa.Numeric(), nullable=False),
    sa.Column('peak_polymarket_ask', sa.Numeric(), nullable=False),
    sa.Column('peak_qty', sa.Numeric(), nullable=False),
    sa.Column('real_intervals', sa.Integer(), nullable=False),
    sa.Column('fill_intervals', sa.Integer(), nullable=False),
    sa.Column('fill_size', sa.Numeric(), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("direction IN ('KALSHI_YES_POLYMARKET_NO', 'KALSHI_NO_POLYMARKET_YES')", name=op.f('ck_history_episodes_direction')),
    sa.ForeignKeyConstraint(['pair_id'], ['candidate_pairs.id'], name=op.f('fk_history_episodes_pair_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_history_episodes')),
    sa.UniqueConstraint('pair_id', 'direction', 'started_at', name=op.f('uq_history_episodes_pair_id_direction_started_at'))
    )
    op.create_index(op.f('ix_history_episodes_started_at'), 'history_episodes', ['started_at'], unique=False)
    op.create_table('history_points',
    sa.Column('pair_id', sa.Uuid(), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('seconds', sa.Integer(), nullable=False),
    sa.Column('kalshi_yes_bid', sa.Numeric(), nullable=True),
    sa.Column('kalshi_yes_ask', sa.Numeric(), nullable=True),
    sa.Column('polymarket_real', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('polymarket_yes_bid', sa.Numeric(), nullable=True),
    sa.Column('polymarket_yes_ask', sa.Numeric(), nullable=True),
    sa.Column('polymarket_yes_bid_size', sa.Numeric(), nullable=True),
    sa.Column('polymarket_yes_ask_size', sa.Numeric(), nullable=True),
    sa.Column('polymarket_yes_mid', sa.Numeric(), nullable=True),
    sa.Column('polymarket_half_spread', sa.Numeric(), nullable=True),
    sa.Column('fill_distance', sa.Numeric(), nullable=True),
    sa.Column('fill_yes_ask', sa.Numeric(), nullable=True),
    sa.Column('fill_yes_ask_size', sa.Numeric(), nullable=True),
    sa.Column('fill_yes_bid', sa.Numeric(), nullable=True),
    sa.Column('fill_yes_bid_size', sa.Numeric(), nullable=True),
    sa.ForeignKeyConstraint(['pair_id'], ['candidate_pairs.id'], name=op.f('fk_history_points_pair_id')),
    sa.PrimaryKeyConstraint('pair_id', 'at', name=op.f('pk_history_points'))
    )


def downgrade() -> None:
    op.drop_table('history_points')
    op.drop_index(op.f('ix_history_episodes_started_at'), table_name='history_episodes')
    op.drop_table('history_episodes')
    op.drop_table('history_coverage')
    op.drop_table('archive_quotes')
    op.drop_table('archive_hours')
