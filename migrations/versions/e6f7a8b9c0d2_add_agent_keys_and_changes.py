"""add agent_keys and agent_changes

Revision ID: e6f7a8b9c0d2
Revises: d5e6f7a8b9c1
Create Date: 2026-12-28

"""
from alembic import op
import sqlalchemy as sa


revision = 'e6f7a8b9c0d2'
down_revision = 'd5e6f7a8b9c1'
branch_labels = None
depends_on = None


def upgrade():
    # Startup create_all() may already have made the tables, so check first.
    tables = sa.inspect(op.get_bind()).get_table_names()
    if 'agent_keys' not in tables:
        op.create_table(
            'agent_keys',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
            sa.Column('name', sa.String(length=60), nullable=False),
            sa.Column('key_hash', sa.String(length=64), nullable=False, unique=True),
            sa.Column('hint', sa.String(length=8), nullable=False),
            sa.Column('can_write', sa.Boolean(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=True),
            sa.Column('last_used_at', sa.DateTime(), nullable=True),
        )
        op.create_index('ix_agent_keys_user_id', 'agent_keys', ['user_id'])
    if 'agent_changes' not in tables:
        op.create_table(
            'agent_changes',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
            sa.Column('key_name', sa.String(length=60), nullable=False),
            sa.Column('action', sa.String(length=10), nullable=False),
            sa.Column('record_type', sa.String(length=50), nullable=False),
            sa.Column('record_id', sa.Integer(), nullable=True),
            sa.Column('vehicle_id', sa.Integer(), nullable=True),
            sa.Column('label', sa.String(length=200), nullable=True),
            sa.Column('changes', sa.Text(), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=True),
        )
        op.create_index('ix_agent_changes_user_id', 'agent_changes', ['user_id'])


def downgrade():
    tables = sa.inspect(op.get_bind()).get_table_names()
    for table in ('agent_changes', 'agent_keys'):
        if table in tables:
            op.drop_table(table)
