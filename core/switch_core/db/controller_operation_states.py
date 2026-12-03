"""The states in which a controller operation is still open.

Its own module, importing nothing, so both the operation store and the
tenant lookup that names workspaces with stale open operations
(`db/tenant_lookup.py`, which `db/models.py` imports) can share it.
"""

OPEN_STATES = ("pending", "claimed")
