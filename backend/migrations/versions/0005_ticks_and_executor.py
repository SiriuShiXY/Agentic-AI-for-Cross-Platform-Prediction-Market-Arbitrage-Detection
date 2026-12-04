"""The trading side: order books tick by tick, and what the executor did with them.

- tick_streams: one recorded order book - a venue's YES book of one market, from one source.
- tick_updates: every change to such a book in the venue's own time: a restart, a level's new
  size, and where the recording has a hole. Replaying a stream from any restart gives the book.
- tick_quotes: the best bid and ask after each update that changed them, for analysis in SQL.
- executor_runs, executor_trades: a run of the executor over a span of ticks, and every pair it
  decided to buy with what its two simulated orders got. Nothing is ever sent to a venue.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0005'
down_revision: Union[str, None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('executor_runs',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('mode', sa.Text(), nullable=False),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('span_start', sa.DateTime(timezone=True), nullable=False),
    sa.Column('span_end', sa.DateTime(timezone=True), nullable=False),
    sa.Column('config', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('summary', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('PENDING', 'RUNNING', 'COMPLETED', 'FAILED')", name=op.f('ck_executor_runs_status')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_executor_runs'))
    )
    op.create_index(op.f('ix_executor_runs_started_at'), 'executor_runs', ['started_at'], unique=False)
    op.create_table('tick_streams',
    sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
    sa.Column('venue', sa.Text(), nullable=False),
    sa.Column('instrument', sa.Text(), nullable=False),
    sa.Column('market_ref', sa.Text(), nullable=True),
    sa.Column('label', sa.Text(), nullable=True),
    sa.Column('pair_key', sa.Text(), nullable=True),
    sa.Column('settles_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('price_tick', sa.Numeric(), nullable=True),
    sa.Column('min_order', sa.Numeric(), nullable=True),
    sa.Column('fee_schedule', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('first_ts', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_ts', sa.DateTime(timezone=True), nullable=True),
    sa.Column('updates', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('quotes', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
    sa.Column('quality', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('loaded_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("venue IN ('KALSHI', 'POLYMARKET')", name=op.f('ck_tick_streams_venue')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_tick_streams')),
    sa.UniqueConstraint('venue', 'instrument', 'source', name=op.f('uq_tick_streams_venue_instrument_source'))
    )
    op.create_table('executor_trades',
    sa.Column('id', sa.Uuid(), nullable=False),
    sa.Column('run_id', sa.Uuid(), nullable=False),
    sa.Column('seq', sa.Integer(), nullable=False),
    sa.Column('pair_key', sa.Text(), nullable=False),
    sa.Column('pair_label', sa.Text(), nullable=False),
    sa.Column('direction', sa.Text(), nullable=False),
    sa.Column('decided_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('kalshi_arrived_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('polymarket_arrived_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('want_qty', sa.Numeric(), nullable=False),
    sa.Column('expected_net', sa.Numeric(), nullable=False),
    sa.Column('kalshi_best', sa.Numeric(), nullable=False),
    sa.Column('polymarket_best', sa.Numeric(), nullable=False),
    sa.Column('kalshi_limit', sa.Numeric(), nullable=False),
    sa.Column('polymarket_limit', sa.Numeric(), nullable=False),
    sa.Column('kalshi_filled', sa.Numeric(), nullable=False),
    sa.Column('kalshi_cost', sa.Numeric(), nullable=False),
    sa.Column('kalshi_fees', sa.Numeric(), nullable=False),
    sa.Column('polymarket_filled', sa.Numeric(), nullable=False),
    sa.Column('polymarket_cost', sa.Numeric(), nullable=False),
    sa.Column('polymarket_fees', sa.Numeric(), nullable=False),
    sa.Column('paired_qty', sa.Numeric(), nullable=False),
    sa.Column('locked_profit', sa.Numeric(), nullable=False),
    sa.Column('residual_qty', sa.Numeric(), nullable=False),
    sa.Column('residual_venue', sa.Text(), nullable=True),
    sa.Column('residual_pnl', sa.Numeric(), nullable=False),
    sa.Column('net_profit', sa.Numeric(), nullable=False),
    sa.Column('capital', sa.Numeric(), nullable=False),
    sa.Column('settles_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.CheckConstraint("direction IN ('KALSHI_YES_POLYMARKET_NO', 'KALSHI_NO_POLYMARKET_YES')", name=op.f('ck_executor_trades_direction')),
    sa.ForeignKeyConstraint(['run_id'], ['executor_runs.id'], name=op.f('fk_executor_trades_run_id'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_executor_trades')),
    sa.UniqueConstraint('run_id', 'seq', name=op.f('uq_executor_trades_run_id_seq'))
    )
    op.create_index(op.f('ix_executor_trades_run_id_decided_at'), 'executor_trades', ['run_id', 'decided_at'], unique=False)
    op.create_table('tick_quotes',
    sa.Column('stream_id', sa.Integer(), nullable=False),
    sa.Column('seq', sa.BigInteger(), nullable=False),
    sa.Column('ts', sa.DateTime(timezone=True), nullable=False),
    sa.Column('bid', sa.Numeric(), nullable=True),
    sa.Column('bid_size', sa.Numeric(), nullable=True),
    sa.Column('ask', sa.Numeric(), nullable=True),
    sa.Column('ask_size', sa.Numeric(), nullable=True),
    sa.Column('usable', sa.Boolean(), nullable=False),
    sa.ForeignKeyConstraint(['stream_id'], ['tick_streams.id'], name=op.f('fk_tick_quotes_stream_id')),
    sa.PrimaryKeyConstraint('stream_id', 'seq', name=op.f('pk_tick_quotes'))
    )
    op.create_index(op.f('ix_tick_quotes_stream_id_ts'), 'tick_quotes', ['stream_id', 'ts'], unique=False)
    op.create_table('tick_updates',
    sa.Column('stream_id', sa.Integer(), nullable=False),
    sa.Column('seq', sa.BigInteger(), nullable=False),
    sa.Column('ts', sa.DateTime(timezone=True), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('side', sa.Text(), nullable=True),
    sa.Column('price', sa.Numeric(), nullable=True),
    sa.Column('size', sa.Numeric(), nullable=True),
    sa.CheckConstraint("kind IN ('R', 'L', 'U', 'K')", name=op.f('ck_tick_updates_kind')),
    sa.CheckConstraint("side IS NULL OR side IN ('B', 'A')", name=op.f('ck_tick_updates_side')),
    sa.ForeignKeyConstraint(['stream_id'], ['tick_streams.id'], name=op.f('fk_tick_updates_stream_id')),
    sa.PrimaryKeyConstraint('stream_id', 'seq', name=op.f('pk_tick_updates'))
    )
    op.create_index(op.f('ix_tick_updates_ts'), 'tick_updates', ['ts'], unique=False)


def downgrade() -> None:
    op.drop_index(op.f('ix_tick_updates_ts'), table_name='tick_updates')
    op.drop_table('tick_updates')
    op.drop_index(op.f('ix_tick_quotes_stream_id_ts'), table_name='tick_quotes')
    op.drop_table('tick_quotes')
    op.drop_index(op.f('ix_executor_trades_run_id_decided_at'), table_name='executor_trades')
    op.drop_table('executor_trades')
    op.drop_table('tick_streams')
    op.drop_index(op.f('ix_executor_runs_started_at'), table_name='executor_runs')
    op.drop_table('executor_runs')
