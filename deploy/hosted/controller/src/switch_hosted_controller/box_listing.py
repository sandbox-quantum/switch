"""Every box's StatefulSet in one paged LIST, for the passes that look at every box.

The scaler's full round and the operator's update pass each used to read each box's `box` StatefulSet by name: one
call per box, 10,000 calls a pass at that many boxes. With the cluster's `list` on StatefulSets (label
`app=switch-box`), a pass reads them all in a few pages instead.

Until the cluster grants that `list`, the read is refused (403) and the passes go on reading box by box, as before;
the LIST is asked again every `RETRY_REFUSED_S`, so a grant made later is picked up without a restart. Any other
failure of the LIST falls back to box by box for that pass too. So the services work against the cluster's rules
before and after the grant.

The LIST is only ever a read for deciding what to look at. Every write still re-reads its one box by name just
before it (the scaler's scale, the update pass's image patch at the version read), as before.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote

from .box_names import KNOWN_BOX_NAMESPACE_RE

logger = logging.getLogger(__name__)

BOX = "box"
BOX_SELECTOR = "app=switch-box"
#: Objects per page: a box StatefulSet is a few KB, so a page is about a megabyte.
PAGE = 250
#: How long one page may take, where the client takes a timeout (the scaler's calls are otherwise capped at 5 s).
PAGE_TIMEOUT_S = 30.0
#: The most pages one LIST follows: 400 pages of 250 is 100,000 boxes, twice the highest box ceiling (50,000), so a
#: server that never stops paging can't hold a pass for ever. More than that falls back to reading box by box.
MAX_PAGES = 400
#: How long after a refused LIST (no `list` grant yet) it is asked again.
RETRY_REFUSED_S = 600.0

LIST_PATH = f"/apis/apps/v1/statefulsets?labelSelector={quote(BOX_SELECTOR)}&limit={PAGE}"


class BoxLister:
    """Reads every box's StatefulSet in one paged LIST (`read`), or says it can't (`None`)."""

    def __init__(
        self,
        call: Callable[..., Any],
        clock: Callable[[], float] = time.monotonic,
        timeout: float | None = None,
    ):
        self._call = call
        self._clock = clock
        self._timeout = {} if timeout is None else {"timeout": timeout}
        self._refused_at: float | None = None

    def read(self) -> dict[str, dict[str, Any]] | None:
        """Every box namespace's `box` StatefulSet, by namespace; None when it can't be read in one LIST (not
        granted yet, or a failure), for the caller to read box by box this pass. Objects that aren't a box's (another
        name, or a namespace that isn't a box's) are left out."""
        now = self._clock()
        if self._refused_at is not None and now - self._refused_at < RETRY_REFUSED_S:
            return None
        try:
            items = self._all_pages()
        except HTTPError as error:
            if error.code in (401, 403):
                if self._refused_at is None:
                    logger.info(
                        "Box StatefulSets can't be listed (%s): reading them box by box.",
                        error.code,
                    )
                self._refused_at = now
                return None
            logger.warning(
                "Box StatefulSets list failed (%s): reading them box by box.", error.code
            )
            return None
        except Exception as error:  # a timeout, a dropped connection, or a reply out of shape
            logger.warning(
                "Box StatefulSets list failed (%s): reading them box by box.",
                type(error).__name__,
            )
            return None
        if self._refused_at is not None:
            logger.info("Box StatefulSets are listed again in one read.")
        self._refused_at = None
        found: dict[str, dict[str, Any]] = {}
        for item in items:
            meta = item.get("metadata") if isinstance(item, dict) else None
            if not isinstance(meta, dict) or meta.get("name") != BOX:
                continue
            namespace = meta.get("namespace")
            if isinstance(namespace, str) and KNOWN_BOX_NAMESPACE_RE.fullmatch(namespace):
                found[namespace] = item
        return found

    def _all_pages(self) -> list[Any]:
        """Every page, from the first. A page token that expired mid-read (410) starts the LIST again, once."""
        for attempt in (1, 2):
            items: list[Any] = []
            token = ""
            try:
                for _ in range(MAX_PAGES):
                    path = LIST_PATH + (f"&continue={quote(token)}" if token else "")
                    page = self._call("GET", path, **self._timeout)
                    if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                        raise ValueError("not a list")
                    items.extend(page["items"])
                    token = (page.get("metadata") or {}).get("continue") or ""
                    if not token:
                        return items
                raise ValueError("too many pages")
            except HTTPError as error:
                if error.code != 410 or attempt == 2 or not token:
                    raise
        raise AssertionError("unreachable")
