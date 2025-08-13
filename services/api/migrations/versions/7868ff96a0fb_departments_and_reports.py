"""departments and reports

Revision ID: 7868ff96a0fb
Revises: 64fecd9614e6
Create Date: 2025-08-12 10:36:37.417738
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as psql

# revision identifiers, used by Alembic.
revision = "7868ff96a0fb"
down_revision = "64fecd9614e6"
branch_labels = None
depends_on = None

def upgrade() -> None:
    # departments
    op.create_table(
        "departments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("slug", sa.String(length=50), nullable=False, unique=True),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("tg_channel_id", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), server_default=sa.text("now()"), nullable=False),
    )

    # users: updated_at, default для created_at, role, department_id + FK
    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at timestamp without time zone NOT NULL DEFAULT now();")
    op.execute("ALTER TABLE users ALTER COLUMN created_at SET DEFAULT now();")

    # создаём тип role, если его ещё нет
    op.execute("""
    DO $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'role') THEN
            CREATE TYPE role AS ENUM ('user','viewer_admin','full_admin');
        END IF;
    END$$;
    """)

    op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS role role NOT NULL DEFAULT 'user';")

    op.add_column("users", sa.Column("department_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "users_department_id_fkey", "users", "departments",
        ["department_id"], ["id"], ondelete="SET NULL"
    )

    # reports
    op.create_table(
        "reports",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("department_id", sa.Integer(), sa.ForeignKey("departments.id", ondelete="CASCADE"), nullable=False),
        sa.Column("type", sa.String(length=20), nullable=False),
        sa.Column("payload", psql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("source_message_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=False), server_default=sa.text("now()"), nullable=False),
    )

    # seed департаментов
    depts = [
        ("spir", "СПИР"),
        ("technics", "Техники"),
        ("nac", "Нац."),
        ("kusto", "Кусто"),
        ("security", "Охрана"),
        ("housekeeping", "Горничные"),
        ("accounting", "Бухгалтерия"),
        ("pool", "Бассейн"),
    ]
    for slug, name in depts:
        op.execute(
            sa.text("INSERT INTO departments (slug, name) VALUES (:slug, :name) ON CONFLICT (slug) DO NOTHING")
            .bindparams(slug=slug, name=name)
        )

def downgrade() -> None:
    op.drop_table("reports")
    op.drop_constraint("users_department_id_fkey", "users", type_="foreignkey")
    op.drop_column("users", "department_id")
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS role;")
    op.execute("DROP TYPE IF EXISTS role;")
    op.execute("ALTER TABLE users ALTER COLUMN created_at DROP DEFAULT;")
    # updated_at можно оставить
    op.drop_table("departments")