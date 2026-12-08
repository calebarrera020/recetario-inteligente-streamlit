from __future__ import annotations

import os
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

from sqlalchemy import create_engine, event, text

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "recipes.db"
IMAGES_DIR = DATA_DIR / "images"


def ensure_storage() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    IMAGES_DIR.mkdir(parents=True, exist_ok=True)


def _normalize_database_url(url: str) -> str:
    """Acepta los formatos que suelen dar Neon y otros proveedores."""
    url = url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def resolve_database_url() -> str:
    database_url = os.getenv("DATABASE_URL", "").strip()
    if database_url:
        return _normalize_database_url(database_url)

    try:
        import streamlit as st

        if "DATABASE_URL" in st.secrets:
            return _normalize_database_url(str(st.secrets["DATABASE_URL"]))
        if "database_url" in st.secrets:
            return _normalize_database_url(str(st.secrets["database_url"]))
        if "database" in st.secrets and "url" in st.secrets["database"]:
            return _normalize_database_url(str(st.secrets["database"]["url"]))
    except Exception:
        pass

    ensure_storage()
    return f"sqlite:///{DB_PATH.as_posix()}"


@lru_cache(maxsize=1)
def get_engine():
    database_url = resolve_database_url()
    connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
    engine = create_engine(database_url, future=True, pool_pre_ping=True, connect_args=connect_args)
    if database_url.startswith("sqlite"):
        # Sin esto, SQLite ignora ON DELETE CASCADE y las recetas borradas dejan filas huerfanas.
        event.listen(engine, "connect", _enable_sqlite_foreign_keys)
    return engine


def _enable_sqlite_foreign_keys(dbapi_connection, _connection_record) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys = ON")
    finally:
        cursor.close()


def is_postgres() -> bool:
    return resolve_database_url().startswith("postgresql")


@contextmanager
def get_connection():
    engine = get_engine()
    with engine.begin() as connection:
        yield connection


def get_table_columns(connection, table_name: str) -> set[str]:
    if is_postgres():
        rows = connection.execute(
            text(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = :table_name
                """
            ),
            {"table_name": table_name},
        ).fetchall()
    else:
        rows = connection.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
    return {row._mapping["column_name"] if is_postgres() else row._mapping["name"] for row in rows}


def ensure_recipe_image_columns(connection) -> None:
    columns = get_table_columns(connection, "recipe_images")
    if "mime_type" not in columns:
        connection.execute(text("ALTER TABLE recipe_images ADD COLUMN mime_type TEXT DEFAULT ''"))
    if "image_data_base64" not in columns:
        connection.execute(text("ALTER TABLE recipe_images ADD COLUMN image_data_base64 TEXT DEFAULT ''"))
    if "thumb_data_base64" not in columns:
        # Columna nueva y opcional: las fotos viejas siguen intactas y solo se
        # agrega una miniatura para que los listados sean mucho mas livianos.
        connection.execute(text("ALTER TABLE recipe_images ADD COLUMN thumb_data_base64 TEXT DEFAULT ''"))


def init_db() -> None:
    if is_postgres():
        schema_sql = """
        CREATE TABLE IF NOT EXISTS recipes (
            id BIGSERIAL PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            description TEXT DEFAULT '',
            category TEXT DEFAULT '',
            prep_time_minutes INTEGER DEFAULT 0,
            servings INTEGER DEFAULT 0,
            difficulty TEXT DEFAULT 'Media',
            notes TEXT DEFAULT '',
            favorite BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS recipe_ingredients (
            id BIGSERIAL PRIMARY KEY,
            recipe_id BIGINT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            ingredient_name TEXT NOT NULL,
            ingredient_key TEXT NOT NULL,
            quantity TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS recipe_steps (
            id BIGSERIAL PRIMARY KEY,
            recipe_id BIGINT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            step_number INTEGER NOT NULL,
            instruction TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS recipe_images (
            id BIGSERIAL PRIMARY KEY,
            recipe_id BIGINT NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            file_path TEXT DEFAULT '',
            original_name TEXT NOT NULL,
            mime_type TEXT DEFAULT '',
            image_data_base64 TEXT DEFAULT '',
            thumb_data_base64 TEXT DEFAULT '',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_recipes_name ON recipes(name);
        CREATE INDEX IF NOT EXISTS idx_recipe_ingredients_key ON recipe_ingredients(ingredient_key);
        """
    else:
        schema_sql = """
        CREATE TABLE IF NOT EXISTS recipes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            description TEXT DEFAULT '',
            category TEXT DEFAULT '',
            prep_time_minutes INTEGER DEFAULT 0,
            servings INTEGER DEFAULT 0,
            difficulty TEXT DEFAULT 'Media',
            notes TEXT DEFAULT '',
            favorite INTEGER DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS recipe_ingredients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            ingredient_name TEXT NOT NULL,
            ingredient_key TEXT NOT NULL,
            quantity TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS recipe_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            step_number INTEGER NOT NULL,
            instruction TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS recipe_images (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
            file_path TEXT DEFAULT '',
            original_name TEXT NOT NULL,
            mime_type TEXT DEFAULT '',
            image_data_base64 TEXT DEFAULT '',
            thumb_data_base64 TEXT DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_recipes_name ON recipes(name);
        CREATE INDEX IF NOT EXISTS idx_recipe_ingredients_key ON recipe_ingredients(ingredient_key);
        """

    statements = [statement.strip() for statement in schema_sql.split(";") if statement.strip()]
    with get_connection() as connection:
        if not is_postgres():
            connection.execute(text("PRAGMA foreign_keys = ON"))
        for statement in statements:
            connection.execute(text(statement))
        ensure_recipe_image_columns(connection)
