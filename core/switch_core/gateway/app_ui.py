"""A client app's web pages, served by switch-core under a path of its own.

A server that serves the dashboard on its own origin (`gateway/ui.py`) is
where people's sign-in cookie lives, so an app built on Switch that people
sign in to with the same cookie (single sign-on lands back on it, under
one of the `urls` of the app installed for it) has to be served there too.
This serves one such app's built files under `GATEWAY_APP_UI_PATH` (`/<name>/`): its files by
name, and its `index.html` for any other navigation under the path, since
the app's own router draws its pages.

The pages carry the dashboard's Content-Security-Policy and refuse to be
framed, but may frame the origins `GATEWAY_APP_UI_FRAME_SRC` names: an app
that shows content kept by a plug-in shows it in a frame from the plug-in's
own origin. `config.json` under the path is answered from
`GATEWAY_APP_UI_CONFIG`, what the app reads at run time, and with a 404 when
that is unset.

It answers ahead of the bearer middleware for the same reason the dashboard
does, and only GETs and HEADs under its path; an API route never lives there.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from starlette.responses import FileResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from switch_core.observability.http import GATEWAY_UI_SCOPE_KEY

logger = logging.getLogger(__name__)

_HASHED_DIR = "assets/"
_IMMUTABLE = "public, max-age=31536000, immutable"
_REVALIDATE = "no-cache"
CONFIG_FILE = "config.json"


def content_security_policy(frame_src: tuple[str, ...]) -> str:
    """The dashboard's policy, letting the page frame `frame_src` and nothing else."""
    return "; ".join(
        (
            "default-src 'self'",
            "script-src 'self'",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: blob: https:",
            "font-src 'self' data:",
            "connect-src 'self'",
            f"frame-src {' '.join(frame_src)}" if frame_src else "frame-src 'none'",
            "object-src 'none'",
            "base-uri 'self'",
            "frame-ancestors 'none'",
        )
    )


class AppUiNotBuiltError(RuntimeError):
    """The configured directory holds no built app."""


@dataclass(frozen=True)
class AppUi:
    """A built app under `prefix` (`/name/`): its files by path below it, and its run-time config."""

    prefix: str
    index: Path
    files: dict[str, Path]
    headers: dict[str, str]
    config: bytes | None

    @classmethod
    def load(
        cls,
        *,
        directory: Path,
        prefix: str,
        frame_src: tuple[str, ...],
        config: dict[str, object] | None,
    ) -> AppUi:
        """Read the build in `directory`; raises rather than serving nothing."""
        index = directory / "index.html"
        if not index.is_file():
            raise AppUiNotBuiltError(
                f"GATEWAY_APP_UI_DIR is {directory}, which has no index.html. Point it "
                "at the app's build output, or unset it to serve no app."
            )
        files = {
            path.relative_to(directory).as_posix(): path
            for path in sorted(directory.rglob("*"))
            if path.is_file() and path.relative_to(directory).as_posix() != CONFIG_FILE
        }
        logger.info(
            "serving the app at %s from %s (%d files)", prefix, directory, len(files)
        )
        return cls(
            prefix=prefix,
            index=index,
            files=files,
            headers={
                "Content-Security-Policy": content_security_policy(frame_src),
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
            },
            config=json.dumps(config).encode() if config is not None else None,
        )


class AppUiMiddleware:
    """Answers a GET or HEAD under the app's path; passes on everything else."""

    def __init__(self, app: ASGIApp, ui: AppUi) -> None:
        self.app = app
        self.ui = ui

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return
        path: str = scope["path"]
        bare = self.ui.prefix.rstrip("/")
        if path == bare:
            await Response(status_code=308, headers={"Location": self.ui.prefix})(
                scope, receive, send
            )
            return
        if not path.startswith(self.ui.prefix):
            await self.app(scope, receive, send)
            return
        scope[GATEWAY_UI_SCOPE_KEY] = True
        below = path[len(self.ui.prefix) :]
        if below == CONFIG_FILE:
            response: Response = (
                Response(
                    self.ui.config,
                    media_type="application/json",
                    headers={
                        "Cache-Control": _REVALIDATE,
                        "X-Content-Type-Options": "nosniff",
                    },
                )
                if self.ui.config is not None
                else Response(status_code=404)
            )
            await response(scope, receive, send)
            return
        file = self.ui.files.get(below)
        cache = (
            _IMMUTABLE
            if file is not None and below.startswith(_HASHED_DIR)
            else _REVALIDATE
        )
        if file is None:
            # A file the build does not have, asked for by name, is missing;
            # any other path under the app is one of its pages.
            if "." in below.rsplit("/", 1)[-1]:
                await Response(status_code=404)(scope, receive, send)
                return
            file = self.ui.index
        await FileResponse(file, headers={"Cache-Control": cache, **self.ui.headers})(
            scope, receive, send
        )
