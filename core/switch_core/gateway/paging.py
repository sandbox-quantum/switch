"""Paging for the gateway's lists: rooms, agents, chats and API keys.

Each list takes `limit`, at most `LIST_PAGE_MAX` and that by default, and a
`cursor` from the page before. A page that stops short of the end says so:
`X-Next-Cursor` names where the next one starts (in a `nextCursor` field
where the response is an object). A caller that sends neither reads the first
`LIST_PAGE_MAX` rows, as the list read every row before it had a limit; one
that may have more rows than that pages on. Ordering and filtering are done
in the query, so a page costs what it returns.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any

from fastapi import HTTPException, Query, Response

logger = logging.getLogger(__name__)

# No client pages yet: Switch Console and the web gateway read each list in one
# request, as do the Consoles already installed. So a page is large enough
# that a workspace within the default quotas reads every row in one, as it
# did before lists had a limit, and what is bounded is the outlier. Lower it
# once the clients page.
LIST_PAGE_MAX = 10_000
NEXT_CURSOR_HEADER = "X-Next-Cursor"

Limit = Annotated[
    int,
    Query(
        ge=1,
        le=LIST_PAGE_MAX,
        description=f"How many to return, at most {LIST_PAGE_MAX}.",
    ),
]
Cursor = Annotated[
    str | None,
    Query(description=f"Where to start: the last page's {NEXT_CURSOR_HEADER}."),
]


def encode_cursor(sort_value: datetime | str, row_id: str) -> str:
    value = sort_value.isoformat() if isinstance(sort_value, datetime) else sort_value
    raw = json.dumps([value, row_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(cursor: str, *, by_time: bool) -> tuple[Any, str]:
    """The sort value and id a cursor names, or 400 for one this list did not
    hand out."""
    try:
        value, row_id = json.loads(base64.urlsafe_b64decode(cursor.encode()))
        if not isinstance(value, str) or not isinstance(row_id, str):
            raise ValueError(cursor)
        return (datetime.fromisoformat(value) if by_time else value), row_id
    except (ValueError, TypeError, binascii.Error) as e:
        raise HTTPException(
            status_code=400,
            detail="This cursor is not one this list handed out. Start again "
            "without one.",
        ) from e


def next_cursor[T](
    rows: Sequence[T],
    limit: int,
    key: Any,
    *,
    what: str,
    cursor: str | None,
) -> tuple[list[T], str | None]:
    """The page of `rows` (read with one row more than `limit`, past the
    decoded cursor, by sort value then id) and the cursor to the next, or
    None at the end. `key` gives a row's sort value and id. A first page cut
    short is logged, for a caller that does not page."""
    page = list(rows[:limit])
    if len(rows) <= limit:
        return page, None
    if cursor is None:
        logger.warning(
            "A list of %s ran past one page of %d; a client that reads it "
            "without paging sees only the first",
            what,
            limit,
        )
    return page, encode_cursor(*key(page[-1]))


def say_next(response: Response, cursor: str | None) -> None:
    if cursor is not None:
        response.headers[NEXT_CURSOR_HEADER] = cursor
