"""Plugins: outside services that keep a type of item for a workspace's rooms.

Switch keeps no item's content. It keeps a pointer to each item placed in a
room (`room_items`): which plugin, the item's type, the plugin's own id for
it, a title, a small summary, the revision the plugin last reported and who
placed it. The plugin keeps the rest, and has no accounts of its own: Switch
vouches for whoever asks, with a short-lived pass signed with the secret the
two share (`passes.py`). The plugin tells Switch when an item changed
(`notices.py`), and Switch tells the room's clients (`items.py`).

Who may have a pass for an item: whoever is in its room, a person who is a
member or an agent assigned to it, for an access its type lists.
"""
