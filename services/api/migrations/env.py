import os
from logging.config import fileConfig
from sqlalchemy import engine_from_config, pool
from alembic import context

from app.db import Base
from app import models  # noqa

target_metadata = Base.metadata
config = context.config

# Берём URL синхронного подключения для Alembic
db_url = os.getenv("DATABASE_URL_SYNC") or os.getenv("DATABASE_URL")

# На всякий случай делаем автозамену async -> psycopg2
if db_url and db_url.startswith("postgresql+asyncpg"):
    db_url = db_url.replace("+asyncpg", "+psycopg2")

config.set_main_option("sqlalchemy.url", db_url)

# Логи Alembic
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

def run_migrations_offline():
    """Миграции без подключения к БД"""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()

def run_migrations_online():
    """Синхронные миграции"""
    connectable = engine_from_config(
        config.get_section(config.config_ini_section),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        future=True,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()

if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()