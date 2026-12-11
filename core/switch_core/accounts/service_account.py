"""What the agent-registration service account may never be or do.

The account (`registration_bootstrap.is_bootstrap_owner`) owns every agent
added with the shared registration token, and its metadata is the only record
of the token values that were revoked. It is not a person. Every rule Switch
keeps about it is here, with the words it is refused in, so each place that
enforces one asks this module instead of deciding for itself:

- it is never an admin: of a workspace, an organization or the server
  (`admin_refusal`);
- it is never deleted (`deletion_refusal`);
- it is never removed from the default workspace (`removal_refusal`);
- nobody ever signs in as it (`sign_in_refusal`).

Lists of people leave it out by asking `is_bootstrap_owner` directly: that
is who it is, not a rule about it.
"""

from __future__ import annotations

from switch_core.bridges.agent.registration_bootstrap import is_bootstrap_owner
from switch_core.db.models import TENANT_ZERO_ID, User

SERVICE_ACCOUNT_ADMIN_REFUSAL = (
    "Agents added with the shared registration token act with this account's "
    "role, so it can't be made an admin."
)
"""The agents it owns act for nobody (`acting_owner_id`), so its role reaches
none of them through the acting identity; it stays a non-admin so that no
path reading an agent's owner of record, the gateway's included, finds an
admin behind every agent added with the shared token."""

SERVICE_ACCOUNT_DELETION_REFUSAL = (
    "This is the agent-registration service account, which can't be deleted. "
    "Agents added with the shared registration token belong to it, and it "
    "keeps the record of revoked registration tokens: without it, a revoked "
    "token would work again after the next restart."
)

SERVICE_ACCOUNT_REMOVAL_REFUSAL = (
    "This is the agent-registration service account, which agents added with "
    "the shared registration token belong to. It stays in the default "
    "workspace, so it can't be removed from there."
)

SERVICE_ACCOUNT_SIGN_IN_REFUSAL = (
    "This is the agent-registration service account, which nobody signs in as."
)


def admin_refusal(user: User) -> str | None:
    """Why `user` can't be made an admin of anything, or None."""
    return SERVICE_ACCOUNT_ADMIN_REFUSAL if is_bootstrap_owner(user) else None


def deletion_refusal(user: User) -> str | None:
    """Why `user`'s account can't be deleted, or None. An account at the
    service account's address that is not the genuine one is deleted like
    any other: that is how an operator clears the way for the real one."""
    return SERVICE_ACCOUNT_DELETION_REFUSAL if is_bootstrap_owner(user) else None


def removal_refusal(user: User, tenant_id: str) -> str | None:
    """Why `user` can't be removed from `tenant_id`, or None. It stays in the
    default workspace, which startup seeding makes it a member of and which
    can't be deleted, so keeping it there never stops anyone deleting their
    account or their workspace. In any other workspace it is removed like any
    member who owns what it owns."""
    if is_bootstrap_owner(user) and tenant_id == TENANT_ZERO_ID:
        return SERVICE_ACCOUNT_REMOVAL_REFUSAL
    return None


def sign_in_refusal(user: User) -> str | None:
    """Why nobody may sign in as `user`, or None. It has no password, but an
    identity provider asserting its address as verified would otherwise be
    linked to it (`UserStore.get_or_create_oidc_user`), and whoever signed
    in would hold every agent added with the shared token."""
    return SERVICE_ACCOUNT_SIGN_IN_REFUSAL if is_bootstrap_owner(user) else None
