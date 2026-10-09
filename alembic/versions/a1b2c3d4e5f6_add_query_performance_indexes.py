"""add query performance indexes

Revision ID: a1b2c3d4e5f6
Revises: f7a8b9c0d1e2
Create Date: 2026-10-15

Adds 14 missing indexes on frequently-queried columns identified in the
performance audit (B1). All operations are pure CREATE INDEX — no table or
column changes.
"""
from alembic import op


revision = 'a1b2c3d4e5f6'
down_revision = 'f7a8b9c0d1e2'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # User
    op.create_index(op.f('ix_users_role'), 'users', ['role'], unique=False)
    op.create_index(op.f('ix_users_department_id'), 'users', ['department_id'], unique=False)
    op.create_index(op.f('ix_users_status'), 'users', ['status'], unique=False)

    # Application
    op.create_index(op.f('ix_applications_department_id'), 'applications', ['department_id'], unique=False)
    op.create_index(op.f('ix_applications_status'), 'applications', ['status'], unique=False)

    # Project
    op.create_index(op.f('ix_projects_client_id'), 'projects', ['client_id'], unique=False)
    op.create_index(op.f('ix_projects_status'), 'projects', ['status'], unique=False)

    # Task
    op.create_index(op.f('ix_tasks_project_id'), 'tasks', ['project_id'], unique=False)
    op.create_index(op.f('ix_tasks_assigned_user'), 'tasks', ['assigned_user'], unique=False)
    op.create_index(op.f('ix_tasks_status'), 'tasks', ['status'], unique=False)

    # Transaction
    op.create_index(op.f('ix_transactions_wallet_id'), 'transactions', ['wallet_id'], unique=False)

    # Withdrawal
    op.create_index(op.f('ix_withdrawals_user_id'), 'withdrawals', ['user_id'], unique=False)
    op.create_index(op.f('ix_withdrawals_status'), 'withdrawals', ['status'], unique=False)

    # ClientInvoice
    op.create_index(op.f('ix_client_invoices_status'), 'client_invoices', ['status'], unique=False)


def downgrade() -> None:
    # ClientInvoice
    op.drop_index(op.f('ix_client_invoices_status'), table_name='client_invoices')

    # Withdrawal
    op.drop_index(op.f('ix_withdrawals_status'), table_name='withdrawals')
    op.drop_index(op.f('ix_withdrawals_user_id'), table_name='withdrawals')

    # Transaction
    op.drop_index(op.f('ix_transactions_wallet_id'), table_name='transactions')

    # Task
    op.drop_index(op.f('ix_tasks_status'), table_name='tasks')
    op.drop_index(op.f('ix_tasks_assigned_user'), table_name='tasks')
    op.drop_index(op.f('ix_tasks_project_id'), table_name='tasks')

    # Project
    op.drop_index(op.f('ix_projects_status'), table_name='projects')
    op.drop_index(op.f('ix_projects_client_id'), table_name='projects')

    # Application
    op.drop_index(op.f('ix_applications_status'), table_name='applications')
    op.drop_index(op.f('ix_applications_department_id'), table_name='applications')

    # User
    op.drop_index(op.f('ix_users_status'), table_name='users')
    op.drop_index(op.f('ix_users_department_id'), table_name='users')
    op.drop_index(op.f('ix_users_role'), table_name='users')
