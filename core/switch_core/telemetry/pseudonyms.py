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

Someone who uses agents only from a messaging app has no account, so no
`user_id`; their chat account gets a device id of its own instead
(`chat_device_id`), and Amplitude counts it as an anonymous person. Once they
link that chat account to a Switch account, what they do from it carries their
`user_id` beside that same device id, and Amplitude merges what the chat
account did before into the account: one person, counted once.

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

    def chat_device_id(self, chat_account: str) -> str:
        """The device id a chat account is counted under
        (`attribution.chat_account_key`), separate from every account's."""
        return str(
            uuid.UUID(bytes=self._digest("chat-device", chat_account)[:16], version=4)
        )

    def browser_device_id(self, browser: str) -> str:
        """The device id a dashboard visitor's browser is counted under: the
        random id the dashboard keeps, hashed so it never leaves as sent."""
        return str(
            uuid.UUID(bytes=self._digest("browser-device", browser)[:16], version=4)
        )

    def ref(self, kind: str, thing_id: str) -> str:
        """A room's, agent's or workspace's id as telemetry carries it
        (`room_ref`, `agent_ref`, `workspace_ref`): the same for it on every
        event this deployment sends, so Amplitude can count distinct ones, and
        meaningless anywhere else."""
        return self._digest(f"{kind}-ref", thing_id)[:16].hex()

    def attributes(
        self, person: str | None, chat_account: str | None, browser: str | None
    ) -> dict[str, str]:
        """The record attributes that report an event as a person's: their
        account's ids, with the device they acted from when Switch knows it (a
        chat account, or a dashboard visitor's browser), so Amplitude ties the
        two together; or that device id alone for someone with no account
        Switch can name. None for neither."""
        attributes: dict[str, str] = {}
        if person is not None:
            ids = self.of(person)
            attributes[USER_ID_ATTRIBUTE] = ids.user_id
            attributes[DEVICE_ID_ATTRIBUTE] = ids.device_id
        if chat_account is not None:
            attributes[DEVICE_ID_ATTRIBUTE] = self.chat_device_id(chat_account)
        elif browser is not None:
            attributes[DEVICE_ID_ATTRIBUTE] = self.browser_device_id(browser)
        return attributes
