"""Connexion PostgreSQL (SQLAlchemy 2)."""

import os
from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

DATABASE_URL = os.environ["DATABASE_URL"]

# Pool par processus : (répliques de l'API + exécutions de worker) x (DB_POOL_SIZE + DB_MAX_OVERFLOW) doit rester
# sous max_connections de PostgreSQL (50 sur B1ms, moins les connexions réservées). Un worker n'utilise que 1 à 2
# connexions à la fois : DB_POOL_SIZE=2 pour les jobs (containerapps.tf).
_pool = {} if DATABASE_URL.startswith("sqlite") else {
    "pool_size": int(os.environ.get("DB_POOL_SIZE", "5")),
    "max_overflow": int(os.environ.get("DB_MAX_OVERFLOW", "5")),
    "pool_recycle": 1800,
}
engine = create_engine(DATABASE_URL, pool_pre_ping=True, **_pool)
SessionLocal = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Iterator[Session]:
    with SessionLocal() as db:
        yield db
