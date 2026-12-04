"""Request-scoped dependencies shared by the API modules."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from arbscan.db.session import session_scope


def get_session() -> Iterator[Session]:
    with session_scope() as session:
        yield session


Db = Annotated[Session, Depends(get_session)]
