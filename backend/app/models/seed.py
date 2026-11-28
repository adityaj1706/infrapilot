"""Create the single demo user that every P0 request acts as.

Run after migrating: `python -m app.models.seed`. Safe to run again: it
inserts only when no demo user exists. It is a one-off developer command,
so two copies racing each other is not handled.
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.tables import User

DEMO_USER_NAME = "Demo user"


def seed_demo_user(session: Session) -> User:
    user = session.scalar(
        select(User).where(User.name == DEMO_USER_NAME, User.github_login.is_(None))
    )
    if user is None:
        user = User(name=DEMO_USER_NAME, github_login=None)
        session.add(user)
        session.flush()
    return user


def main() -> None:
    from app.core.db import make_engine

    engine = make_engine()
    with Session(engine) as session, session.begin():
        user = seed_demo_user(session)
        print(f"demo user id={user.id}")
    engine.dispose()


if __name__ == "__main__":
    main()
