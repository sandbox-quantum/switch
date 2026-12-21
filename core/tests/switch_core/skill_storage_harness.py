"""The fixture that runs a skills test over each place skill files are kept."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from switch_core.db.stores.skill_blob_store import DefaultSkillBlobStore
from switch_core.skill_object_client import InMemoryObjectClient
from switch_core.skill_storage import reset_skill_blob_store, set_skill_blob_store


@pytest.fixture(params=["database", "s3"])
def skill_storage_mode(request: pytest.FixtureRequest) -> Iterator[str]:
    """Runs a test twice: skill files kept in the database, then in S3.

    S3 is the store the server uses, over an object client that keeps the
    objects in memory, and without its delete worker. For a test that stores
    a skill's files: import this fixture into the test's module, and mark
    the test, its class or its module with
    `pytest.mark.usefixtures("skill_storage_mode")`. A test that stores none
    gains nothing from the second run.
    """
    if request.param == "s3":
        set_skill_blob_store(
            DefaultSkillBlobStore(
                write_mode="s3",
                object_client=InMemoryObjectClient(),
                key_prefix="test-skills",
                cache_max_bytes=4 * 1024 * 1024,
            )
        )
    else:
        reset_skill_blob_store()
    try:
        yield request.param
    finally:
        reset_skill_blob_store()
