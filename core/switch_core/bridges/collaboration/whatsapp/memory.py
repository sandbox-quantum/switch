"""What the WhatsApp bridge keeps in memory, each kind bounded: anyone may
write to a business number, and a ref nobody asks about again is never
taken."""

from __future__ import annotations

from collections import OrderedDict


def remember[K, V](store: OrderedDict[K, V], key: K, value: V, kept: int) -> None:
    """Set `key` in `store`, which keeps only the `kept` entries set most
    recently."""
    store[key] = value
    store.move_to_end(key)
    while len(store) > kept:
        store.popitem(last=False)


class PhoneBook:
    """Each person's phone number by business-scoped user id, and back, for
    the `kept` people whose numbers were noted most recently.

    A number belongs to one person at a time. When WhatsApp gives it for
    another user id, the number has moved to a new account, and replies to
    the old one must stop going to it."""

    def __init__(self, kept: int) -> None:
        self._kept = kept
        self._numbers: OrderedDict[str, str] = OrderedDict()
        self._user_ids: dict[str, str] = {}

    def note(self, user_id: str, number: str) -> None:
        previous_number = self._numbers.pop(user_id, None)
        if previous_number is not None:
            del self._user_ids[previous_number]
        previous_owner = self._user_ids.pop(number, None)
        if previous_owner is not None:
            del self._numbers[previous_owner]
        self._numbers[user_id] = number
        self._user_ids[number] = user_id
        while len(self._numbers) > self._kept:
            _, forgotten = self._numbers.popitem(last=False)
            del self._user_ids[forgotten]

    def number_of(self, user_id: str) -> str | None:
        return self._numbers.get(user_id)

    def user_id_of(self, number: str) -> str | None:
        return self._user_ids.get(number)
