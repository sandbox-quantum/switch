"""The design store, the design playground's plug-in.

- `POST /items/{ref}/versions`: a new version of a design, as a zip of the
  built page, with a write pass from Switch (`Authorization: Bearer <pass>`).
  Stored, then Switch is told the item changed.
- `GET /view/{pass}/{path}`: a holder of a pass for the item is sent to a view
  address of the store's own, `/v/{token}/{path}`, which serves the version
  that was latest then. The token lasts about an hour, longer than a pass, so
  a page that loads files later keeps working; it reads that one item only.
- `GET /health`.

The store has no accounts: Switch decides who may have a pass, the store
checks it. Pages are served on the store's own origin, framed only by the
playground's (`DESIGN_STORE_FRAME_ANCESTORS`), and never send their address
on as a referrer, since it carries a token.
"""

import asyncio
import logging
import mimetypes
from collections import defaultdict
from dataclasses import dataclass

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)

from design_store.config import Settings, load_settings
from design_store.notify import Notifier, SwitchNotifier, SwitchNotTold
from design_store.passes import (
    PassRefused,
    ViewGrant,
    issue_view_token,
    verify_pass,
    verify_view_token,
)
from design_store.storage import Storage, UploadRefused, require_ref

logger = logging.getLogger("design_store")

ITEM_TYPE = "design"

mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("application/wasm", ".wasm")

NOTHING_YET = """<!doctype html><html><head><meta charset="utf-8"><title>No design yet</title>
<style>body{font-family:system-ui,sans-serif;color:#6b6b73;display:flex;align-items:center;justify-content:center;height:100vh;margin:0}</style>
</head><body><p>Nothing is published yet. Ask the designer for a first version.</p></body></html>"""


@dataclass
class Store:
    settings: Settings
    storage: Storage
    notifier: Notifier
    locks: defaultdict[str, asyncio.Lock]


def create_app(settings: Settings, notifier: Notifier) -> FastAPI:
    store = Store(
        settings=settings,
        storage=Storage(settings.data_dir),
        notifier=notifier,
        locks=defaultdict(asyncio.Lock),
    )
    app = FastAPI(title="Design store")

    def page_headers() -> dict[str, str]:
        return {
            "Content-Security-Policy": f"frame-ancestors {' '.join(settings.frame_ancestors)}",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=300",
        }

    def check_pass(token: str):
        try:
            granted = verify_pass(
                token,
                secret=settings.plugin_secret,
                plugin_id=settings.plugin_id,
                plugin_slug=settings.plugin_slug,
            )
        except PassRefused as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        if granted.type != ITEM_TYPE:
            raise HTTPException(
                status_code=403,
                detail=f"This store keeps designs, not {granted.type} items.",
            )
        return granted

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/items/{ref}/versions", status_code=201)
    async def upload(ref: str, request: Request) -> JSONResponse:
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            raise HTTPException(
                status_code=401,
                detail="Send a write pass from Switch as `Authorization: Bearer <pass>`.",
            )
        granted = check_pass(header.removeprefix("Bearer ").strip())
        if granted.access != "write":
            raise HTTPException(
                status_code=403,
                detail="This pass is for reading. Ask Switch for a write pass.",
            )
        if granted.ref != ref:
            raise HTTPException(
                status_code=403, detail="This pass is for another item."
            )
        try:
            require_ref(ref)
        except UploadRefused as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        declared = request.headers.get("content-length")
        if declared is not None and int(declared) > settings.max_upload_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"The upload is larger than {settings.max_upload_bytes} bytes.",
            )
        archive = await request.body()
        if len(archive) > settings.max_upload_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"The upload is larger than {settings.max_upload_bytes} bytes.",
            )
        async with store.locks[ref]:
            try:
                stored = await asyncio.to_thread(
                    store.storage.store,
                    ref=ref,
                    item=granted.item,
                    room=granted.room,
                    archive=archive,
                )
            except UploadRefused as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        summary = {
            "version": stored.version,
            "files": stored.files,
            "bytes": stored.bytes,
        }
        try:
            await store.notifier.changed(
                item=granted.item, revision=stored.version, summary=summary
            )
        except SwitchNotTold as exc:
            logger.error(
                "Stored version %s of %s but Switch was not told: %s",
                stored.version,
                ref,
                exc,
            )
            return JSONResponse(
                status_code=502,
                content={
                    "detail": f"Version {stored.version} is stored, but Switch was not told, so the room will not see it: {exc}",
                    "version": stored.version,
                },
            )
        logger.info(
            "Stored version %s of %s for %s %s",
            stored.version,
            ref,
            granted.sub_kind,
            granted.sub,
        )
        return JSONResponse(status_code=201, content=summary)

    @app.get("/view/{token}")
    async def view_root(token: str) -> Response:
        return await view(token, "")

    @app.get("/view/{token}/{path:path}")
    async def view(token: str, path: str) -> Response:
        granted = check_pass(token)
        version = store.storage.latest(granted.ref)
        if version is None:
            return HTMLResponse(NOTHING_YET, headers=page_headers())
        view_token = issue_view_token(
            settings.plugin_secret,
            ViewGrant(ref=granted.ref, version=version),
            settings.view_ttl_s,
        )
        return RedirectResponse(
            f"/v/{view_token}/{path}", status_code=303, headers=page_headers()
        )

    @app.get("/v/{token}")
    async def served_root(token: str) -> Response:
        return RedirectResponse(f"/v/{token}/", status_code=308, headers=page_headers())

    @app.get("/v/{token}/{path:path}")
    async def served(token: str, path: str) -> Response:
        try:
            grant = verify_view_token(token, settings.plugin_secret)
        except PassRefused as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        target = store.storage.file(grant.ref, grant.version, path)
        if target is None:
            raise HTTPException(status_code=404, detail="No such file in this design.")
        media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        # The frame is sandboxed without its own origin, so the page's module
        # scripts and fetches are cross-origin requests; the address itself is
        # the credential, so anyone holding it may read it.
        headers = {**page_headers(), "Access-Control-Allow-Origin": "*"}
        return FileResponse(target, media_type=media_type, headers=headers)

    return app


def default_app() -> FastAPI:
    settings = load_settings()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    return create_app(
        settings,
        SwitchNotifier(
            switch_url=settings.switch_url,
            plugin=settings.identity,
            secret=settings.plugin_secret,
        ),
    )
