"""The ids a person is reported under: never their account, always the same
for them on this deployment.

Amplitude counts a subject per id, and until these existed every server event
came from the deployment's id, so "unique users" on a server event counted
servers. A person now gets two ids, both derived from their account id with
the deployment's own random key (`deployment_identity.pseudonym_key`):

- `user_id`, Amplitude's user id. The same for the person on every event this
  deployment sends, and on the events Switch Console sends for them once it has
  asked this server for it (`GET /gateway/auth/session`).
- `device_id`, a UUID the relay sends as Amplitude's device id for that event
  in place of the deployment's. Without it Amplitude would see the
  deployment's id and a user id together and merge the deployment's whole
  history, every background event included, onto the first person to appear.

A keyed hash, so it can be worked out only where the key is: it cannot be
turned back into an account, and the same person on two deployments gets two
unrelated ids. The key is the deployment's own and nothing else's, so
rotating the server's other secrets (`SECRET_KEYS`) leaves every id as it was.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass

# The relay's names for them on a record (hoot `amplitudeexporter`):
# `switch_trust.client_id` is read as `flint.client_id` and, on a record,
# replaces the resource's device id for that event; `user_id` is taken as the
# Amplitude user id when it is at least five characters long.
USER_ID_ATTRIBUTE = "user_id"
DEVICE_ID_ATTRIBUTE = "switch_trust.client_id"


@dataclass(frozen=True)
class PersonIds:
    user_id: str
    device_id: str


class Pseudonyms:
    def __init__(self, key: bytes) -> None:
        if len(key) < 16:
            raise ValueError(
                "The telemetry pseudonym key is shorter than 16 bytes; it is "
                "made by the migration that added it and should be 32."
            )
        self._key = key

    def _digest(self, purpose: str, person: str) -> bytes:
        return hmac.new(
            self._key, f"{purpose}:{person}".encode(), hashlib.sha256
        ).digest()

    def of(self, person: str) -> PersonIds:
        return PersonIds(
            user_id=self._digest("user", person)[:16].hex(),
            device_id=str(
                uuid.UUID(bytes=self._digest("device", person)[:16], version=4)
            ),
        )

    def attributes(self, person: str) -> dict[str, str]:
        """The record attributes that report an event as `person`'s."""
        ids = self.of(person)
        return {USER_ID_ATTRIBUTE: ids.user_id, DEVICE_ID_ATTRIBUTE: ids.device_id}
