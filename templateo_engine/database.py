from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from templateo_engine.config import DATABASE_URL

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    import templateo_engine.models  # noqa: F401  (register models)

    Base.metadata.create_all(bind=engine)
    _migrate()


def _migrate() -> None:
    """轻量列迁移：create_all 不会给已有表加新列，这里补齐。"""
    from sqlalchemy import text
    want = {"projects": ["cover_url"],
            "assets": ["origin_detail", "license", "attribution", "ai_meta"]}
    with engine.begin() as conn:
        for table, cols in want.items():
            try:
                existing = {r[1] for r in conn.execute(text(f"PRAGMA table_info({table})"))}
            except Exception:  # noqa: BLE001  (非 SQLite 走 ALTER 尝试)
                existing = set()
            for col in cols:
                if existing and col in existing:
                    continue
                # JSON 列（如 assets.ai_meta）用 TEXT 承载（SQLite/PG 均安全）
                col_type = "TEXT" if col == "ai_meta" else "VARCHAR(500)"
                try:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}"))
                except Exception:  # noqa: BLE001  列已存在 / 权限差异
                    pass
