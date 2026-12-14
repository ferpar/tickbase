"""Alembic environment.

Autogenerate compares against `tickbase.schema.metadata`. procrastinate's
tables come from its own revision branch and are excluded from autogenerate.

The URL comes from DATABASE_URL. A caller can instead hand over an open
connection in `config.attributes["connection"]` (the test suite does, to
migrate its own database).
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from tickbase.config import get_settings
from tickbase.schema import metadata

config = context.config

# The test suite migrates in-process and keeps its own logging setup.
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

if config.attributes.get("connection") is None:
    config.set_main_option("sqlalchemy.url", get_settings().sqlalchemy_url)

target_metadata = metadata


def include_name(name, type_, parent_names) -> bool:
    # Autogenerate would otherwise try to drop procrastinate's tables.
    if type_ == "table" and name and name.startswith("procrastinate_"):
        return False
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        include_name=include_name,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def _run(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_name=include_name,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    given = config.attributes.get("connection")
    if given is not None:
        _run(given)
        return
    connectable = engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        _run(connection)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
