import base64
import hashlib
import hmac
import io
import json
import time
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from design_store import passes
from design_store.app import create_app
from design_store.config import Settings, load_settings
from design_store.notify import SwitchNotTold, sign
from design_store.storage import Storage

SECRET = b"s3cret"
PLUGIN = "plugin-1"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def make_pass(
    *,
    ref: str = "ref1",
    item: str = "item-1",
    access: str = "write",
    type_: str = "design",
    exp_in: int = 300,
    plugin: str = PLUGIN,
    secret: bytes = SECRET,
) -> str:
    now = int(time.time())
    payload = {
        "v": 1,
        "plugin": plugin,
        "tenant": "t1",
        "room": "room-1",
        "item": item,
        "ref": ref,
        "type": type_,
        "access": access,
        "sub": "agent-1",
        "sub_kind": "agent",
        "iat": now,
        "exp": now + exp_in,
    }
    body = "v1." + b64(json.dumps(payload, separators=(",", ":")).encode())
    return body + "." + b64(hmac.new(secret, body.encode(), hashlib.sha256).digest())


def page(files: dict[str, str]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zipped:
        for name, text in files.items():
            zipped.writestr(name, text)
    return out.getvalue()


class FakeNotifier:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = False

    async def changed(
        self, *, item: str, revision: int, summary: dict[str, Any]
    ) -> None:
        if self.fail:
            raise SwitchNotTold("Switch answered 503")
        self.calls.append({"item": item, "revision": revision, "summary": summary})


@pytest.fixture
def notifier() -> FakeNotifier:
    return FakeNotifier()


@pytest.fixture
def client(tmp_path: Path, notifier: FakeNotifier) -> TestClient:
    settings = Settings(
        plugin_id=PLUGIN,
        plugin_slug=None,
        plugin_secret=SECRET,
        switch_url="http://switch",
        data_dir=tmp_path,
        frame_ancestors=("http://localhost:5174",),
        view_ttl_s=3600,
        max_upload_bytes=1_000_000,
    )
    return TestClient(create_app(settings, notifier), follow_redirects=False)


def upload(client: TestClient, archive: bytes, token: str, ref: str = "ref1"):
    return client.post(
        f"/items/{ref}/versions",
        content=archive,
        headers={"Authorization": f"Bearer {token}"},
    )


def test_upload_stores_a_version_and_tells_switch(
    client: TestClient, notifier: FakeNotifier
) -> None:
    answer = upload(
        client, page({"index.html": "<h1>v1</h1>", "app.js": "1"}), make_pass()
    )
    assert answer.status_code == 201, answer.text
    assert answer.json() == {"version": 1, "files": 2, "bytes": 12}
    assert notifier.calls == [
        {
            "item": "item-1",
            "revision": 1,
            "summary": {"version": 1, "files": 2, "bytes": 12},
        }
    ]
    assert (
        upload(client, page({"index.html": "<h1>v2</h1>"}), make_pass()).json()[
            "version"
        ]
        == 2
    )


def test_view_serves_the_latest_page_and_its_relative_files(client: TestClient) -> None:
    upload(
        client,
        page(
            {
                "site/index.html": "<script src='js/app.js'></script>",
                "site/js/app.js": "go()",
            }
        ),
        make_pass(),
    )
    redirect = client.get(f"/view/{make_pass(access='read')}/")
    assert redirect.status_code == 303
    location = redirect.headers["location"]
    assert location.startswith("/v/vt1.") and location.endswith("/")
    index = client.get(location)
    assert index.status_code == 200
    assert "app.js" in index.text
    assert (
        index.headers["content-security-policy"]
        == "frame-ancestors http://localhost:5174"
    )
    assert index.headers["referrer-policy"] == "no-referrer"
    script = client.get(location + "js/app.js")
    assert script.text == "go()"
    assert script.headers["content-type"].startswith("text/javascript")
    assert script.headers["access-control-allow-origin"] == "*"


def test_a_page_keeps_loading_files_after_its_pass_expired(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload(client, page({"index.html": "x", "late.json": "{}"}), make_pass())
    read_pass = make_pass(access="read", exp_in=300)
    location = client.get(f"/view/{read_pass}/").headers["location"]
    real = time.time
    monkeypatch.setattr(passes.time, "time", lambda: real() + 600)
    assert client.get(f"/view/{read_pass}/").status_code == 401
    assert client.get(location + "late.json").status_code == 200


def test_a_view_address_expires_after_its_hour(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    upload(client, page({"index.html": "x"}), make_pass())
    location = client.get(f"/view/{make_pass(access='read')}/").headers["location"]
    real = time.time
    monkeypatch.setattr(passes.time, "time", lambda: real() + 3601)
    assert client.get(location).status_code == 401


def test_a_view_address_stays_on_its_version(client: TestClient) -> None:
    upload(client, page({"index.html": "one"}), make_pass())
    location = client.get(f"/view/{make_pass(access='read')}/").headers["location"]
    upload(client, page({"index.html": "two"}), make_pass())
    assert client.get(location).text == "one"
    assert (
        client.get(
            client.get(f"/view/{make_pass(access='read')}/").headers["location"]
        ).text
        == "two"
    )


def test_a_view_address_cannot_upload(client: TestClient) -> None:
    upload(client, page({"index.html": "x"}), make_pass())
    view_token = (
        client.get(f"/view/{make_pass(access='read')}/")
        .headers["location"]
        .split("/")[2]
    )
    answer = upload(client, page({"index.html": "evil"}), view_token)
    assert answer.status_code == 401


def test_a_read_pass_cannot_upload(client: TestClient) -> None:
    assert (
        upload(client, page({"index.html": "x"}), make_pass(access="read")).status_code
        == 403
    )


def test_a_pass_for_another_item_is_refused(client: TestClient) -> None:
    assert (
        upload(client, page({"index.html": "x"}), make_pass(ref="other")).status_code
        == 403
    )
    upload(client, page({"index.html": "mine"}), make_pass())
    upload(
        client,
        page({"index.html": "theirs"}),
        make_pass(ref="ref2", item="item-2"),
        ref="ref2",
    )
    location = client.get(f"/view/{make_pass(access='read')}/").headers["location"]
    assert client.get(location).text == "mine"


def test_a_view_address_never_reaches_outside_its_item(
    client: TestClient, tmp_path: Path
) -> None:
    upload(client, page({"index.html": "mine"}), make_pass())
    upload(
        client,
        page({"index.html": "theirs"}),
        make_pass(ref="ref2", item="item-2"),
        ref="ref2",
    )
    location = client.get(f"/view/{make_pass(access='read')}/").headers["location"]
    for path in [
        "../../ref2/v1/index.html",
        "..%2F..%2Fref2%2Fv1%2Findex.html",
        "../item.json",
        "%2E%2E/item.json",
    ]:
        answer = client.get(location + path)
        assert answer.status_code != 200 or answer.text == "mine", path
    storage = Storage(tmp_path)
    for path in ["../../ref2/v1/index.html", "../item.json", "/etc/passwd"]:
        assert storage.file("ref1", 1, path) is None, path


def test_refuses_forged_expired_and_foreign_passes(client: TestClient) -> None:
    archive = page({"index.html": "x"})
    assert upload(client, archive, make_pass(secret=b"wrong")).status_code == 401
    assert upload(client, archive, make_pass(exp_in=-1)).status_code == 401
    assert upload(client, archive, make_pass(plugin="another")).status_code == 401
    assert upload(client, archive, make_pass(type_="molecule")).status_code == 403
    assert client.post("/items/ref1/versions", content=archive).status_code == 401


def test_refuses_unsafe_or_incomplete_archives(client: TestClient) -> None:
    assert (
        upload(
            client, page({"../evil.html": "x", "index.html": "x"}), make_pass()
        ).status_code
        == 400
    )
    assert upload(client, page({"about.html": "x"}), make_pass()).status_code == 400
    assert upload(client, b"not a zip", make_pass()).status_code == 400


def test_says_when_switch_was_not_told(
    client: TestClient, notifier: FakeNotifier
) -> None:
    notifier.fail = True
    answer = upload(client, page({"index.html": "x"}), make_pass())
    assert answer.status_code == 502
    assert "Switch was not told" in answer.json()["detail"]


def test_nothing_published_yet_shows_a_page(client: TestClient) -> None:
    answer = client.get(f"/view/{make_pass(access='read')}/")
    assert answer.status_code == 200
    assert "Nothing is published yet" in answer.text


def test_change_notice_signature_is_over_timestamp_and_body() -> None:
    body = b'{"item":"i","revision":1}'
    expected = hmac.new(SECRET, b"1700000000." + body, hashlib.sha256).hexdigest()
    assert sign(SECRET, "1700000000", body) == f"v1={expected}"


def make_slug_pass(*, slug: str, access: str = "read") -> str:
    now = int(time.time())
    payload = {
        "v": 1,
        "plugin": "id-in-some-workspace",
        "plugin_slug": slug,
        "tenant": "t2",
        "room": "room-9",
        "item": "item-9",
        "ref": "ref9",
        "type": "design",
        "access": access,
        "sub": "u",
        "sub_kind": "user",
        "iat": now,
        "exp": now + 300,
    }
    body = "v1." + b64(json.dumps(payload, separators=(",", ":")).encode())
    return body + "." + b64(hmac.new(SECRET, body.encode(), hashlib.sha256).digest())


def test_a_store_declared_by_slug_takes_passes_from_any_workspace(
    tmp_path: Path, notifier: FakeNotifier
) -> None:
    settings = Settings(
        plugin_id=None,
        plugin_slug="design-store",
        plugin_secret=SECRET,
        switch_url="http://switch",
        data_dir=tmp_path,
        frame_ancestors=("http://localhost:5174",),
        view_ttl_s=3600,
        max_upload_bytes=1_000_000,
    )
    client = TestClient(create_app(settings, notifier), follow_redirects=False)
    assert (
        upload(
            client,
            page({"index.html": "x"}),
            make_slug_pass(slug="design-store", access="write"),
            ref="ref9",
        ).status_code
        == 201
    )
    assert (
        upload(
            client,
            page({"index.html": "x"}),
            make_slug_pass(slug="other-store", access="write"),
            ref="ref9",
        ).status_code
        == 401
    )
    assert (
        upload(client, page({"index.html": "x"}), make_pass(), ref="ref1").status_code
        == 401
    )


def test_settings_need_exactly_one_identity() -> None:
    base = {
        "DESIGN_STORE_PLUGIN_SECRET": "s",
        "DESIGN_STORE_SWITCH_URL": "http://switch",
        "DESIGN_STORE_DATA_DIR": "/tmp/x",
        "DESIGN_STORE_FRAME_ANCESTORS": "http://localhost:5174",
    }
    with pytest.raises(RuntimeError, match="exactly one"):
        load_settings(base)
    with pytest.raises(RuntimeError, match="exactly one"):
        load_settings(
            {
                **base,
                "DESIGN_STORE_PLUGIN_ID": "p",
                "DESIGN_STORE_PLUGIN_SLUG": "design-store",
            }
        )
    assert (
        load_settings({**base, "DESIGN_STORE_PLUGIN_SLUG": "design-store"}).identity
        == "design-store"
    )
