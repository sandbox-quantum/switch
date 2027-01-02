"""Apps: outside services that keep a type of item for a workspace's rooms.

Switch keeps no item's content. It keeps a pointer to each item placed in a
room (`room_items`): which app, the item's type, the app's own id for
it, a title, a small summary, the revision the app last reported and who
placed it. The app keeps the rest, and has no accounts of its own: Switch
vouches for whoever asks, with a short-lived pass signed with the secret the
two share (`passes.py`). The app tells Switch when an item changed
(`notices.py`), and Switch tells the room's clients (`items.py`).

A app may leave both to Switch instead: its items' content kept by Switch
itself (`kept_store.py`) and its screens served by Switch from an uploaded
package (`packages.py`, `hosted.py`), on the apps address
(`apps_address.py`). Passes and room items are the same either way. An item
Switch keeps is a page, or, for a type of kind `files`, any files
(`item_files.py`), whose bytes are in an object store where the server has
one (`object_storage.py`).

Who may have a pass for an item: whoever is in its room, a person who is a
member or an agent assigned to it, for an access its type lists.
"""
