"""Who may use each gateway route, and how the matrix asks it.

Keyed as the committed route snapshot keys them, so `test_role_matrix.py` can
hold this table to every route the server mounts: a route added without a
line here fails, and so does a line for a route that is gone.

`{name}` in a path or body is filled from the asking persona's `World`: the
thing of that kind, owned by `Persona.OWNER`. A rule that is not the plain
one for its kind says why.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from tests.switch_core.gateway.role_matrix.access import (
    OK,
    Expected,
    admin_by_membership,
    admins,
    anyone,
    hidden,
    operator,
    org_admin,
    org_admin_or_operator,
    owner,
    owner_or_admins,
    owner_or_operator,
)
from tests.switch_core.gateway.role_matrix.harness import ORGANIZATION, Persona


@dataclass(frozen=True)
class Ask:
    method: str
    path: str
    json: Any = None
    params: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Case:
    ask: Ask
    expect: dict[Persona, Expected]
    why: str = ""


def get(
    path: str, expect: dict[Persona, Expected], why: str = "", **params: str
) -> Case:
    return Case(Ask("GET", path, params=params), expect, why)


def post(
    path: str, expect: dict[Persona, Expected], json: Any = None, why: str = ""
) -> Case:
    return Case(Ask("POST", path, json=json), expect, why)


def put(
    path: str, expect: dict[Persona, Expected], json: Any = None, why: str = ""
) -> Case:
    return Case(Ask("PUT", path, json=json), expect, why)


def patch(
    path: str, expect: dict[Persona, Expected], json: Any = None, why: str = ""
) -> Case:
    return Case(Ask("PATCH", path, json=json), expect, why)


def delete(
    path: str, expect: dict[Persona, Expected], why: str = "", **params: str
) -> Case:
    return Case(Ask("DELETE", path, params=params), expect, why)


G = "/gateway"
# A plug-in's manifest, as `POST /gateway/plugins` takes one.
PLUGIN = {"slug": "no-such-plugin", "name": "Matrix"}
FLOW = {"port": 39231, "state": "{flow_state}", "completion_secret": "{flow_secret}"}
W = f"{G}/tenants/{{tenant}}"
CC_PATH = f"{G}/custom-connectors/custom-00000000"

# A sealed envelope of the right shape, which no machine could open.
SEALED_STAND_IN = {
    "alg": "X25519-HKDF-SHA256-A256GCM",
    "key_id": "0000000000000000",
    "ephemeral_key": "A" * 43 + "=",
    "nonce": "A" * 16,
    "ciphertext": "A" * 44,
}

# Each persona acting on its own account or its own things.
SELF = anyone()

# The deployment's connector apps are the operator's, and also the
# organization admin's on a deployment with only their organization
# (`auth.deployment_manager`). This world has two, the default workspace's
# and the matrix's own, so the organization admin is refused here.
ONLY_ORGANIZATION = (
    "The operator's, and the only organization's admins' where there is one; "
    "this world has two organizations."
)

ROUTES: dict[str, Case] = {
    # ── Agents ───────────────────────────────────────────────────────────
    "GET /gateway/agents": get(f"{G}/agents", anyone()),
    "GET /gateway/agents/known-types": get(f"{G}/agents/known-types", anyone()),
    "GET /gateway/agents/avatar-settings": get(f"{G}/agents/avatar-settings", anyone()),
    "GET /gateway/agents/icon-choices": get(
        f"{G}/agents/icon-choices", anyone(), name="matrix"
    ),
    "GET /gateway/agents/{agent_id}": get(f"{G}/agents/{{agent}}", anyone()),
    "GET /gateway/agents/rooms": get(
        f"{G}/agents/rooms",
        anyone(),
        "Each agent's rooms as its detail lists them, which anyone may read.",
        agent_id="{agent}",
    ),
    "DELETE /gateway/agents/{agent_id}": delete(
        f"{G}/agents/{{agent}}", owner_or_admins()
    ),
    "DELETE /gateway/agents/by-name/{agent_name}": delete(
        f"{G}/agents/by-name/{{agent_name}}", owner_or_admins()
    ),
    "PATCH /gateway/agents/{agent_id}/options": patch(
        f"{G}/agents/{{console_agent}}/options",
        owner_or_operator(),
        json={"options": {}},
    ),
    "PUT /gateway/agents/{agent_id}/mid-turn-delivery": put(
        f"{G}/agents/{{agent}}/mid-turn-delivery",
        owner_or_operator(),
        json={"mid_turn_delivery": "queue"},
    ),
    "PUT /gateway/agents/{agent_id}/icon": put(
        f"{G}/agents/{{agent}}/icon", owner_or_operator(), json={"icon_url": None}
    ),
    "PUT /gateway/agents/{agent_id}/name": put(
        f"{G}/agents/{{agent}}/name",
        owner_or_operator(),
        json={"name": "{tag}-renamed", "display_name": None},
    ),
    "PUT /gateway/agents/{agent_id}/display-name": put(
        f"{G}/agents/{{agent}}/display-name",
        owner_or_operator(),
        json={"display_name": "Renamed"},
    ),
    "PUT /gateway/agents/{agent_id}/description": put(
        f"{G}/agents/{{agent}}/description",
        owner_or_operator(),
        json={"description": "changed"},
    ),
    "PUT /gateway/agents/{agent_id}/addressing-policy": put(
        f"{G}/agents/{{agent}}/addressing-policy",
        owner_or_operator(),
        json={"policy": None},
    ),
    "PUT /gateway/agents/{agent_id}/can-manage-agents": put(
        f"{G}/agents/{{agent}}/can-manage-agents",
        owner(refused=403),
        json={"enabled": False},
        why="Its owner's alone: the agent would act on the owner's own machines.",
    ),
    "GET /gateway/agents/{agent_id}/service-grants": get(
        f"{G}/agents/{{agent}}/service-grants",
        owner(),
        why="Made on the owner's own connections; anyone else is told it isn't there.",
    ),
    "PUT /gateway/agents/{agent_id}/service-grants/{service}": put(
        f"{G}/agents/{{console_agent}}/service-grants/github",
        owner(),
        json={"access": "read", "resources": {}},
        why="Made on the owner's own connections; anyone else is told it isn't there.",
    ),
    "POST /gateway/agents/{agent_id}/service-grants/{service}/check": post(
        f"{G}/agents/{{granted_agent}}/service-grants/github/check",
        owner(),
        why="Made on the owner's own connections; anyone else is told it isn't there.",
    ),
    "POST /gateway/agents/{agent_id}/service-grants/{service}/drop": post(
        f"{G}/agents/{{granted_agent}}/service-grants/github/drop",
        # The owner reaches the drop, which refuses one still reached.
        owner(ok=422),
        json={"repository_ids": [1]},
        why="Made on the owner's own connections; anyone else is told it isn't there.",
    ),
    "DELETE /gateway/agents/{agent_id}/service-grants/{service}": delete(
        f"{G}/agents/{{granted_agent}}/service-grants/github", owner()
    ),
    # ── Agent secrets ────────────────────────────────────────────────────
    "GET /gateway/agent-secrets": get(f"{G}/agent-secrets", SELF),
    "GET /gateway/agent-secrets/deliveries": get(f"{G}/agent-secrets/deliveries", SELF),
    "GET /gateway/agent-secrets/requests": get(f"{G}/agent-secrets/requests", SELF),
    "POST /gateway/agent-secrets/requests/{request_id}/decline": post(
        f"{G}/agent-secrets/requests/no-such-request/decline",
        # Only a request from one of the caller's own agents is found; none is.
        anyone(ok=404),
        why="A request is found only among the caller's own agents' requests.",
    ),
    "POST /gateway/agent-secrets": post(
        f"{G}/agent-secrets",
        SELF,
        json={"name": "MATRIX_KEY", "note": "", "expires_at": None},
    ),
    "PUT /gateway/agent-secrets/{secret_id}/note": put(
        f"{G}/agent-secrets/{{agent_secret}}/note", owner(), json={"note": "changed"}
    ),
    "PUT /gateway/agent-secrets/{secret_id}/expiry": put(
        f"{G}/agent-secrets/{{agent_secret}}/expiry",
        owner(),
        json={"expires_at": None},
    ),
    "DELETE /gateway/agent-secrets/{secret_id}": delete(
        f"{G}/agent-secrets/{{agent_secret}}", owner()
    ),
    "PUT /gateway/agent-secrets/{secret_id}/grants/{agent_id}": put(
        f"{G}/agent-secrets/{{agent_secret}}/grants/{{agent}}",
        # The owner passes every check of whose it is, and is refused only
        # because the agent runs on no machine to seal to.
        owner(ok=409),
        json={"delivery": "env", "scope": {}, "sealed": SEALED_STAND_IN},
        why="The owner's secret, to the owner's agent; anyone else is told it isn't there.",
    ),
    "DELETE /gateway/agent-secrets/{secret_id}/grants/{agent_id}": delete(
        f"{G}/agent-secrets/{{granted_secret}}/grants/{{managed_agent}}", owner()
    ),
    "GET /gateway/agents/{agent_id}/skills": get(
        f"{G}/agents/{{agent}}/skills",
        owner(refused=403),
        "Only the agent's owner may inspect or manage its skills.",
    ),
    "GET /gateway/agents/{agent_id}/room-skills": get(
        f"{G}/agents/{{agent}}/room-skills",
        owner(refused=403),
        "Only the agent's owner may see what its rooms give it.",
    ),
    "POST /gateway/agents/{agent_id}/skills/{skill_id}": post(
        f"{G}/agents/{{agent}}/skills/{{skill}}",
        owner(refused=403),
        why="Only the agent's owner may attach a skill to their agent.",
    ),
    "DELETE /gateway/agents/{agent_id}/skills/{skill_id}": delete(
        f"{G}/agents/{{agent}}/skills/{{attached_skill}}",
        owner(refused=403),
        "Only the agent's owner may detach a skill from their agent.",
    ),
    # ── Skills ───────────────────────────────────────────────────────────
    "GET /gateway/skills": get(f"{G}/skills", SELF),
    "POST /gateway/skills": post(
        f"{G}/skills",
        SELF,
        json={
            "slug": "{skill_slug}",
            "description": "Matrix created skill.",
            "content": "# Matrix",
        },
    ),
    "GET /gateway/skills/{skill_id}": get(
        f"{G}/skills/{{skill}}",
        owner(),
        "A skill is private to its owner until they share it; others are told 404.",
    ),
    "POST /gateway/skills/{skill_id}/share": post(
        f"{G}/skills/{{skill}}/share",
        owner(),
        why="Only its owner shares a skill with the workspace; others are told 404.",
    ),
    "POST /gateway/skills/{skill_id}/unshare": post(
        f"{G}/skills/{{skill}}/unshare",
        owner(),
        why="Only its owner stops sharing a skill; others are told 404.",
    ),
    "POST /gateway/skills/{skill_id}/duplicate": post(
        f"{G}/skills/{{skill}}/duplicate",
        owner(ok=201),
        why="Whoever can read a skill duplicates it; a private one is read by its owner alone, and others are told 404.",
    ),
    "PATCH /gateway/skills/{skill_id}": patch(
        f"{G}/skills/{{skill}}",
        owner(),
        json={"description": "Updated matrix skill."},
        why="Only its owner changes or deletes a skill, shared or not; others are told 404.",
    ),
    "DELETE /gateway/skills/{skill_id}": delete(
        f"{G}/skills/{{skill}}",
        owner(),
        "Only its owner changes or deletes a skill, shared or not; others are told 404.",
    ),
    "GET /gateway/skills/sharing-setting": get(
        f"{G}/skills/sharing-setting",
        anyone(),
        why="Every member reads whether the workspace lets members share skills, to grey out Share.",
    ),
    "PUT /gateway/skills/sharing-setting": put(
        f"{G}/skills/sharing-setting",
        admins(),
        # On, as it already is: the check is who may, without switching the
        # world's sharing off under the other cases.
        json={"members_can_share_skills": True},
        why="Turning skill sharing on or off is the workspace admins'.",
    ),
    "GET /gateway/skills/{skill_id}/removal-preview": get(
        f"{G}/skills/{{shared_skill}}/removal-preview",
        admins(),
        why="Only workspace admins remove a shared skill from the workspace, its owner included.",
    ),
    "POST /gateway/skills/{skill_id}/remove-from-workspace": post(
        f"{G}/skills/{{shared_skill}}/remove-from-workspace",
        admins(),
        why="Only workspace admins remove a shared skill from the workspace, its owner included.",
    ),
    "GET /gateway/skills/removal-notices": get(
        f"{G}/skills/removal-notices",
        anyone(),
        why="Each member reads their own notices of skills an admin removed.",
    ),
    "DELETE /gateway/skills/removal-notices/{notice_id}": delete(
        f"{G}/skills/removal-notices/not-a-notice",
        anyone(ok=404),
        "Each member dismisses only their own notices; anyone else's, like an unknown id, is not found.",
    ),
    "GET /gateway/skills/limits": get(
        f"{G}/skills/limits",
        anyone(),
        why="Every authenticated member reads the server-configured skill size and count limits.",
    ),
    "POST /gateway/skills/import": post(
        f"{G}/skills/import",
        anyone(ok=415),
        json={"not": "multipart"},
        why="Import takes multipart/form-data (zip or folder); a JSON body reaches content-type validation (415).",
    ),
    "POST /gateway/skills/{skill_id}/reimport": post(
        f"{G}/skills/{{skill}}/reimport",
        owner(ok=415),
        json={"not": "multipart"},
        why="Only its owner re-imports a skill, shared or not; others are told 404, while the owner reaches content-type validation (415).",
    ),
    "POST /gateway/agents/register": post(
        f"{G}/agents/register",
        SELF,
        json={"agent_type": "claude-code", "name": "{tag}-new", "description": ""},
    ),
    "POST /gateway/agents/register-other": post(
        f"{G}/agents/register-other",
        SELF,
        json={"name": "{tag}-other", "description": ""},
    ),
    "POST /gateway/agents/register-known-bulk": post(
        f"{G}/agents/register-known-bulk",
        owner(refused=403),
        json={
            "agent_type": "claude-code",
            "parent_agent_id": "{agent}",
            "subagents": [{"subagent_name": "reviewer", "description": ""}],
        },
        why="Its owner's alone: the subagents sit under the parent, in its working directory.",
    ),
    "GET /gateway/agent-sessions/approvals": get(f"{G}/agent-sessions/approvals", SELF),
    "POST /gateway/agent-sessions/{agent_id}/{session_id}/approvals/{request_id}/answer": post(
        f"{G}/agent-sessions/{{agent}}/session-1/approvals/request-1/answer",
        anyone(ok=404),
        json={"answer": "allow"},
        why="Whoever may address the agent, which is open; there is no such request.",
    ),
    # ── API keys ─────────────────────────────────────────────────────────
    "GET /gateway/api-keys": get(f"{G}/api-keys", SELF),
    "GET /gateway/api-keys/workspace": get(f"{G}/api-keys/workspace", admins()),
    "POST /gateway/api-keys": post(f"{G}/api-keys", SELF, json={"label": "mine"}),
    "GET /gateway/api-keys/{key_id}/reveal": get(
        f"{G}/api-keys/{{registration_key}}/reveal",
        owner(refused=403),
        why="A key is a credential: not even an admin may read another's.",
    ),
    "DELETE /gateway/api-keys/{key_id}": delete(
        f"{G}/api-keys/{{registration_key}}",
        owner_or_admins(),
        why="A key for adding agents: its owner's, and the workspace's admins'.",
    ),
    # ── Your account ─────────────────────────────────────────────────────
    "GET /gateway/version": get(f"{G}/version", SELF),
    "GET /gateway/feature-flags": get(f"{G}/feature-flags", SELF),
    "GET /gateway/auth/me": get(f"{G}/auth/me", SELF),
    "GET /gateway/auth/me/identities": get(f"{G}/auth/me/identities", SELF),
    "GET /gateway/auth/me/identities/pending": get(
        f"{G}/auth/me/identities/pending", SELF
    ),
    "GET /gateway/auth/session": get(f"{G}/auth/session", SELF),
    "POST /gateway/auth/refresh": post(f"{G}/auth/refresh", SELF),
    "POST /gateway/auth/handoff": post(
        f"{G}/auth/handoff",
        SELF,
        json={"next": "/rooms"},
        why="A sign-in link to a browser, as the caller themselves.",
    ),
    "PATCH /gateway/auth/me": patch(f"{G}/auth/me", SELF, json={"name": "Renamed"}),
    "POST /gateway/auth/email/confirmation": post(
        f"{G}/auth/email/confirmation",
        anyone(ok=503),
        why="Your own address; this server has no mail relay to send the link.",
    ),
    "POST /gateway/auth/email/confirm": post(
        f"{G}/auth/email/confirm",
        anyone(ok=400),
        json={"token": "not-a-confirmation-link"},
        why="Your own address, with the link mailed to it; this one is not one.",
    ),
    "PUT /gateway/auth/me/password": put(
        f"{G}/auth/me/password",
        anyone(ok=403),
        json={"current_password": "wrong-password", "new_password": "a-new-password-1"},
        why="Your own: refused, the current password being wrong.",
    ),
    "GET /gateway/auth/me/team-survey": get(f"{G}/auth/me/team-survey", SELF),
    "PUT /gateway/auth/me/team-survey": put(
        f"{G}/auth/me/team-survey",
        anyone(ok=422),
        json={"company_size": "not a choice"},
        why="Your own: refused, the answers not being among the choices.",
    ),
    "POST /gateway/support/requests": post(
        f"{G}/support/requests",
        anyone(ok=422),
        json={"subject": "", "message": "hello"},
        why="Anyone signed in may write to support: refused, the subject being empty.",
    ),
    "GET /gateway/auth/me/license": get(f"{G}/auth/me/license", SELF),
    "PUT /gateway/auth/me/license": put(
        f"{G}/auth/me/license",
        anyone(ok=409),
        json={"version": "not-the-current-one"},
        why="Your own: refused, the version not being the current license's.",
    ),
    "PUT /gateway/auth/me/free-beta-seen": put(
        f"{G}/auth/me/free-beta-seen",
        SELF,
        why="Your own: that you have seen the Free Beta dialog.",
    ),
    "GET /gateway/auth/me/deletion": Case(
        Ask("GET", f"{G}/auth/me/deletion"),
        anyone(ok=404),
        why="Your own: gated off by default while account deletion is disabled.",
    ),
    "DELETE /gateway/auth/me": Case(
        Ask("DELETE", f"{G}/auth/me"),
        anyone(ok=422),
        why="Your own: refused without the account's e-mail typed to confirm it.",
    ),
    "POST /gateway/auth/me/reset-test-account": Case(
        Ask("POST", f"{G}/auth/me/reset-test-account"),
        anyone(ok=422),
        why="Your own: refused without the account's e-mail typed to confirm it.",
    ),
    "POST /gateway/auth/me/start-over": Case(
        Ask("POST", f"{G}/auth/me/start-over"),
        anyone(ok=422),
        why="Your own: refused without the account's e-mail typed to confirm it.",
    ),
    # ── Workspaces ───────────────────────────────────────────────────────
    "GET /gateway/tenants": get(f"{G}/tenants", SELF),
    "GET /gateway/tenants/counts": get(f"{G}/tenants/counts", SELF),
    "GET /gateway/tenants/current": get(f"{G}/tenants/current", SELF),
    "POST /gateway/tenants": post(f"{G}/tenants", SELF, json={"name": "{tag}-ws"}),
    "POST /gateway/tenants/{tenant_id}/switch": post(f"{W}/switch", SELF),
    "DELETE /gateway/tenants/{tenant_id}": Case(
        Ask("DELETE", W, json={"name": "{tenant}"}),
        admin_by_membership(ok=409),
        why=(
            "Its admins by their own membership, not the organization's admin "
            "or the operator; let through, then refused while it isn't empty."
        ),
    ),
    "PATCH /gateway/tenants/{tenant_id}": patch(
        W, admins(), json={"name": "{tag}-renamed"}
    ),
    "GET /gateway/tenants/{tenant_id}/retention": get(f"{W}/retention", admins()),
    "GET /gateway/tenants/{tenant_id}/retention/preview": get(
        f"{W}/retention/preview", admins(), days="30"
    ),
    "PUT /gateway/tenants/{tenant_id}/retention": put(
        f"{W}/retention",
        admin_by_membership(),
        json={"message_retention_days": 30},
        why="Deleting messages can't be undone: its admins by their own membership.",
    ),
    "DELETE /gateway/tenants/{tenant_id}/retention": delete(
        f"{W}/retention",
        admin_by_membership(),
        why="As setting a policy: its admins by their own membership.",
    ),
    "GET /gateway/tenants/{tenant_id}/private-channel-rooms": get(
        f"{W}/private-channel-rooms", admins()
    ),
    "GET /gateway/tenants/{tenant_id}/private-channel-rooms/count": get(
        f"{W}/private-channel-rooms/count", admins()
    ),
    "POST /gateway/tenants/{tenant_id}/private-channel-rooms/ask-platform": post(
        f"{W}/private-channel-rooms/ask-platform", admins(), json={}
    ),
    "POST /gateway/tenants/{tenant_id}/private-channel-rooms/make-private": post(
        f"{W}/private-channel-rooms/make-private",
        admins(),
        json={"room_ids": ["no-such-room"]},
    ),
    "GET /gateway/tenants/{tenant_id}/people": get(
        f"{W}/people",
        admin_by_membership(),
        why="The list a person is erased from: its admins by their own membership.",
    ),
    "GET /gateway/tenants/{tenant_id}/erasures": get(
        f"{W}/erasures", admin_by_membership()
    ),
    "POST /gateway/tenants/{tenant_id}/erasures": post(
        f"{W}/erasures",
        admin_by_membership(ok=404),
        json={"external_user_ids": ["{tag}-nobody"]},
        why=(
            "Erasing a person can't be undone: its admins by their own "
            "membership; let through, then told nobody has that id."
        ),
    ),
    "GET /gateway/tenants/{tenant_id}/members": get(f"{W}/members", anyone()),
    "PATCH /gateway/tenants/{tenant_id}/members/{user_id}": patch(
        f"{W}/members/{{member_target}}", admins(), json={"role": "member"}
    ),
    "GET /gateway/tenants/{tenant_id}/members/{user_id}/removal": get(
        f"{W}/members/{{member_target}}/removal", admins()
    ),
    "DELETE /gateway/tenants/{tenant_id}/members/{user_id}": delete(
        f"{W}/members/{{member_target}}", admins()
    ),
    "GET /gateway/tenants/{tenant_id}/invitations": get(f"{W}/invitations", admins()),
    "POST /gateway/tenants/{tenant_id}/invitations": post(
        f"{W}/invitations", admins(), json={"role": "member"}
    ),
    "DELETE /gateway/tenants/{tenant_id}/invitations/{invitation_id}": delete(
        f"{W}/invitations/{{invitation}}", admins()
    ),
    "GET /gateway/tenants/{tenant_id}/audit-events": get(f"{W}/audit-events", admins()),
    "GET /gateway/tenants/{tenant_id}/usage": get(
        f"{W}/usage",
        admins(),
        since="2026-01-01T00:00:00Z",
        until="2026-02-01T00:00:00Z",
    ),
    "GET /gateway/tenants/{tenant_id}/budgets": get(f"{W}/budgets", admins()),
    "POST /gateway/tenants/{tenant_id}/budgets": post(
        f"{W}/budgets",
        admins(),
        json={
            "agent_id": None,
            "metric": "input_tokens",
            "model": "{tag}",
            "amount_limit": 10,
            "period_hours": 24,
        },
    ),
    "PUT /gateway/tenants/{tenant_id}/budgets/{budget_id}": put(
        f"{W}/budgets/{{budget}}",
        admins(),
        json={"amount_limit": 20, "period_hours": 24},
    ),
    "DELETE /gateway/tenants/{tenant_id}/budgets/{budget_id}": delete(
        f"{W}/budgets/{{budget}}", admins()
    ),
    "GET /gateway/tenants/{tenant_id}/join-domains": get(f"{W}/join-domains", admins()),
    "POST /gateway/tenants/{tenant_id}/join-domains": post(
        f"{W}/join-domains",
        admins(),
        json={"domain": "{email_domain}"},
        why="Each admin opens it to the domain of their own e-mail.",
    ),
    "DELETE /gateway/tenants/{tenant_id}/join-domains/{domain}": delete(
        f"{W}/join-domains/{{join_domain}}", admins()
    ),
    "POST /gateway/invitations/accept": post(
        f"{G}/invitations/accept",
        anyone(ok=404),
        json={"token": "no-such-invitation"},
        why="Whoever holds the token; this one matches no invitation.",
    ),
    "POST /gateway/invitations/preview": post(
        f"{G}/invitations/preview",
        anyone(ok=404),
        json={"token": "no-such-invitation"},
        why="Whoever holds the token; this one matches no invitation.",
    ),
    "GET /gateway/invitations/mine": get(f"{G}/invitations/mine", SELF),
    "POST /gateway/invitations/mine/accept": post(
        f"{G}/invitations/mine/accept",
        anyone(ok=404),
        json={"tenant_id": "{tenant}", "invitation_id": "no-such-invitation"},
        why="Your own invitations; nobody here has one.",
    ),
    "GET /gateway/joinable-tenants": get(f"{G}/joinable-tenants", SELF),
    "POST /gateway/joinable-tenants/{tenant_id}/join": post(
        f"{G}/joinable-tenants/{{tenant}}/join",
        anyone(ok=404),
        why="Offered only to the domains it lists, and it lists none.",
    ),
    "GET /gateway/workspace/services": get(
        f"{G}/workspace/services",
        anyone(),
        why="Every member reads what the workspace offers; only admins switch it.",
    ),
    "PUT /gateway/workspace/services/{service}": put(
        f"{G}/workspace/services/github", admins(), json={"enabled": True}
    ),
    "DELETE /gateway/workspace/services/{service}": delete(
        f"{G}/workspace/services/{{workspace_service}}", admins()
    ),
    "POST /gateway/agents/{agent_id}/suspend": post(
        f"{G}/agents/{{agent}}/suspend", owner_or_admins(), json={"reason": "matrix"}
    ),
    "POST /gateway/agents/{agent_id}/unsuspend": post(
        f"{G}/agents/{{agent}}/unsuspend",
        owner_or_admins(ok=409),
        why="Who may suspend it may ask; this one is not suspended.",
    ),
    "POST /gateway/agents/{agent_id}/key/rotate": post(
        f"{G}/agents/{{agent}}/key/rotate", owner_or_operator()
    ),
    "POST /gateway/users/{user_id}/suspend": post(
        f"{G}/users/{{member_target}}/suspend",
        admins(),
        json={"reason": "matrix"},
        why="An admin of every workspace the person is in, or the operator.",
    ),
    "POST /gateway/users/{user_id}/unsuspend": post(
        f"{G}/users/{{member_target}}/unsuspend",
        admins(ok=409),
        why="Who may suspend them may ask; this one is not suspended.",
    ),
    "POST /gateway/ownership/transfer": post(
        f"{G}/ownership/transfer",
        hidden(owner_or_operator()),
        json={"kind": "reference", "id": "{reference}", "new_owner_id": "{member}"},
        why="Its owner or the operator; the member receiving it can't take it for themselves.",
    ),
    # ── Organizations ────────────────────────────────────────────────────
    "GET /gateway/organizations": get(f"{G}/organizations", SELF),
    "GET /gateway/organizations/without-workspace": get(
        f"{G}/organizations/without-workspace", SELF
    ),
    "GET /gateway/organizations/{organization_id}/leave": get(
        f"{G}/organizations/no-such-organization/leave",
        anyone(ok=404),
        why="Your own membership; nobody here is in this organization.",
    ),
    "POST /gateway/organizations/{organization_id}/leave": post(
        f"{G}/organizations/no-such-organization/leave",
        anyone(ok=404),
        why="Your own membership; nobody here is in this organization.",
    ),
    "POST /gateway/organizations": post(
        f"{G}/organizations", SELF, json={"name": "{tag}-org"}
    ),
    "GET /gateway/organizations/current": get(f"{G}/organizations/current", anyone()),
    "GET /gateway/organizations/current/workspaces": get(
        f"{G}/organizations/current/workspaces", anyone()
    ),
    "POST /gateway/organizations/current/workspaces": post(
        f"{G}/organizations/current/workspaces",
        org_admin(ok=409),
        json={"name": "{tag}-ws"},
        why="The organization's admin, who is told it already has its one workspace.",
    ),
    "PATCH /gateway/organizations/current": patch(
        f"{G}/organizations/current", org_admin(), json={"name": "{tag}-org"}
    ),
    "PATCH /gateway/organizations/current/workspaces/{workspace_id}": patch(
        f"{G}/organizations/current/workspaces/{{tenant}}",
        org_admin(),
        json={"name": "{tag}-renamed"},
    ),
    "PUT /gateway/organizations/current/workspaces/{workspace_id}/admins": put(
        f"{G}/organizations/current/workspaces/{{tenant}}/admins",
        org_admin(ok=400),
        json={"user_ids": ["nobody-in-the-workspace"]},
        why="The organization's admin; let through, then told nobody is choosable.",
    ),
    "PATCH /gateway/organizations/current/workspaces/{workspace_id}/members/{user_id}": patch(
        f"{G}/organizations/current/workspaces/{{tenant}}/members/nobody",
        org_admin(ok=404),
        json={"role": "member"},
        why="The organization's admin; let through, then told there is no such member.",
    ),
    "GET /gateway/organizations/current/workspaces/{workspace_id}/members/{user_id}/removal": get(
        f"{G}/organizations/current/workspaces/{{tenant}}/members/nobody/removal",
        org_admin(ok=404),
        why="The organization's admin; let through, then told there is no such member.",
    ),
    "DELETE /gateway/organizations/current/workspaces/{workspace_id}/members/{user_id}": delete(
        f"{G}/organizations/current/workspaces/{{tenant}}/members/nobody",
        org_admin(ok=404),
        why="The organization's admin; let through, then told there is no such member.",
    ),
    "POST /gateway/organizations/current/workspaces/{workspace_id}/invitations": post(
        f"{G}/organizations/current/workspaces/{{tenant}}/invitations",
        org_admin(),
        json={"role": "member"},
    ),
    "POST /gateway/organizations/current/workspaces/{workspace_id}/archive": post(
        f"{G}/organizations/current/workspaces/{{tenant}}/archive",
        org_admin(ok=409),
        why=(
            "The organization's admin; let through, then refused, since the "
            "workspace asked is the one the request is bound to."
        ),
    ),
    "POST /gateway/organizations/current/workspaces/{workspace_id}/members": post(
        f"{G}/organizations/current/workspaces/{{tenant}}/members",
        org_admin(ok=404),
        json={"user_id": "nobody-in-the-organization", "role": "member"},
        why=(
            "The organization's admin; let through, then told the person is "
            "not in the organization."
        ),
    ),
    "POST /gateway/organizations/current/workspaces/{workspace_id}/restore": post(
        f"{G}/organizations/current/workspaces/{{tenant}}/restore", org_admin()
    ),
    "GET /gateway/organizations/current/audit-events": get(
        f"{G}/organizations/current/audit-events", org_admin()
    ),
    "GET /gateway/organizations/current/issues": get(
        f"{G}/organizations/current/issues", org_admin()
    ),
    "GET /gateway/organizations/current/members": get(
        f"{G}/organizations/current/members", org_admin()
    ),
    "PATCH /gateway/organizations/current/members/{user_id}": patch(
        f"{G}/organizations/current/members/{{org_target}}",
        org_admin(),
        json={"role": "member"},
    ),
    "DELETE /gateway/organizations/current/members/{user_id}": delete(
        f"{G}/organizations/current/members/{{org_target}}", org_admin()
    ),
    "GET /gateway/organizations/current/invitations": get(
        f"{G}/organizations/current/invitations",
        org_admin(ok=409),
        why="Its admin's; an organization kept here invites to its workspaces instead, and says so.",
    ),
    "POST /gateway/organizations/current/invitations": post(
        f"{G}/organizations/current/invitations",
        org_admin(ok=409),
        json={"email": "invitee@example.test"},
        why="Its admin's; an organization kept here invites to its workspaces instead, and says so.",
    ),
    "POST /gateway/organizations/current/invitations/{invitation_id}/resend": post(
        f"{G}/organizations/current/invitations/invitation_matrix/resend",
        org_admin(ok=409),
        why="Its admin's; an organization kept here has no directory invitations.",
    ),
    "DELETE /gateway/organizations/current/invitations/{invitation_id}": delete(
        f"{G}/organizations/current/invitations/invitation_matrix",
        org_admin(ok=409),
        why="Its admin's; an organization kept here has no directory invitations.",
    ),
    "GET /gateway/organizations/current/invitation-links": get(
        f"{G}/organizations/current/invitation-links",
        org_admin(ok=409),
        why="Its admin's; an organization kept here makes invite links from a workspace's users instead, and says so.",
    ),
    "POST /gateway/organizations/current/invitation-links": post(
        f"{G}/organizations/current/invitation-links",
        org_admin(ok=409),
        json={},
        why="Its admin's; an organization kept here makes invite links from a workspace's users instead, and says so.",
    ),
    "DELETE /gateway/organizations/current/invitation-links/{invitation_id}": delete(
        f"{G}/organizations/current/invitation-links/invitation_matrix",
        org_admin(ok=409),
        why="Its admin's; an organization kept here makes invite links from a workspace's users instead, and says so.",
    ),
    "GET /gateway/organizations/current/services": get(
        f"{G}/organizations/current/services", org_admin()
    ),
    "PUT /gateway/organizations/current/services/{service}": put(
        f"{G}/organizations/current/services/github",
        org_admin(),
        json={"enabled": True, "locked": False},
    ),
    "DELETE /gateway/organizations/current/services/{service}": delete(
        f"{G}/organizations/current/services/{{organization_service}}", org_admin()
    ),
    "GET /gateway/organizations/current/guardrails": get(
        f"{G}/organizations/current/guardrails", org_admin()
    ),
    "PUT /gateway/organizations/current/guardrails": put(
        f"{G}/organizations/current/guardrails",
        org_admin(),
        json={"policy_id": "pol_example", "api_key": "example-key"},
    ),
    "PATCH /gateway/organizations/current/guardrails": patch(
        f"{G}/organizations/current/guardrails",
        org_admin(ok=409),
        json={"share_agent_instructions": True},
        why="No policy is connected in the matrix's organization.",
    ),
    "DELETE /gateway/organizations/current/guardrails": delete(
        f"{G}/organizations/current/guardrails", org_admin()
    ),
    "GET /gateway/organizations/current/connector-apps": get(
        f"{G}/organizations/current/connector-apps", org_admin()
    ),
    "PUT /gateway/organizations/current/connector-apps/{service}": put(
        f"{G}/organizations/current/connector-apps/github",
        org_admin(),
        json={"client_id": "example", "replace": False},
    ),
    "POST /gateway/organizations/current/connector-apps/{service}/check": post(
        f"{G}/organizations/current/connector-apps/github/check", org_admin()
    ),
    "GET /gateway/organizations/current/connector-apps/{service}/impact": get(
        f"{G}/organizations/current/connector-apps/github/impact",
        org_admin(),
        client_id="example",
    ),
    "POST /gateway/organizations/current/connector-apps/{service}/manifest": post(
        f"{G}/organizations/current/connector-apps/github/manifest",
        org_admin(),
        json={
            "redirect_url": "http://127.0.0.1:4100/created",
            "only_owner": False,
            "name_tag": "a1b2c3",
        },
    ),
    "POST /gateway/organizations/current/connector-apps/{service}/manifest/conversion": post(
        f"{G}/organizations/current/connector-apps/github/manifest/conversion",
        org_admin(),
        json={"code": "example-code", "replace": False},
    ),
    "DELETE /gateway/organizations/current/connector-apps/{service}": delete(
        f"{G}/organizations/current/connector-apps/github", org_admin()
    ),
    # ── Operator ─────────────────────────────────────────────────────────
    "POST /gateway/auth/sessions/revoke": post(
        f"{G}/auth/sessions/revoke",
        SELF,
        why="Signing yourself out of every device.",
    ),
    "GET /gateway/trust-settings": get(
        f"{G}/trust-settings",
        operator(ok=410),
        why="Gone: guardrails are set per organization; still the operator's.",
    ),
    "PUT /gateway/trust-settings": put(
        f"{G}/trust-settings",
        operator(ok=410),
        json={"endpoint": "https://trust.example.invalid", "policy_id": None},
        why="Gone: guardrails are set per organization; still the operator's.",
    ),
    "DELETE /gateway/trust-settings": delete(
        f"{G}/trust-settings",
        operator(ok=410),
        why="Gone: guardrails are set per organization; still the operator's.",
    ),
    "GET /gateway/workspace/guardrails": get(f"{G}/workspace/guardrails", SELF),
    "GET /gateway/connector-apps": get(
        f"{G}/connector-apps", operator(), why=ONLY_ORGANIZATION
    ),
    "PUT /gateway/connector-apps/{service}": put(
        f"{G}/connector-apps/github",
        operator(),
        json={"client_id": "example", "replace": False},
        why=ONLY_ORGANIZATION,
    ),
    "POST /gateway/connector-apps/{service}/import": post(
        f"{G}/connector-apps/github/import", operator(), why=ONLY_ORGANIZATION
    ),
    "POST /gateway/connector-apps/{service}/check": post(
        f"{G}/connector-apps/github/check", operator(), why=ONLY_ORGANIZATION
    ),
    "GET /gateway/connector-apps/{service}/impact": get(
        f"{G}/connector-apps/github/impact",
        operator(),
        ONLY_ORGANIZATION,
        client_id="example",
    ),
    "POST /gateway/connector-apps/{service}/manifest": post(
        f"{G}/connector-apps/github/manifest",
        operator(),
        json={
            "redirect_url": "http://127.0.0.1:4100/created",
            "only_owner": False,
            "name_tag": "a1b2c3",
        },
        why=ONLY_ORGANIZATION,
    ),
    "POST /gateway/connector-apps/{service}/manifest/conversion": post(
        f"{G}/connector-apps/github/manifest/conversion",
        operator(),
        json={"code": "example-code", "replace": False},
        why=ONLY_ORGANIZATION,
    ),
    "DELETE /gateway/connector-apps/{service}": delete(
        f"{G}/connector-apps/github", operator(), why=ONLY_ORGANIZATION
    ),
    # ── Rooms ────────────────────────────────────────────────────────────
    "GET /gateway/rooms": get(f"{G}/rooms", anyone()),
    "GET /gateway/rooms/template-schema": get(f"{G}/rooms/template-schema", anyone()),
    "GET /gateway/rooms/agent-candidates": get(f"{G}/rooms/agent-candidates", anyone()),
    "POST /gateway/rooms": post(
        f"{G}/rooms",
        SELF,
        json={"name": "{tag}-new-room", "description": "", "agent_ids": ["{agent}"]},
    ),
    "POST /gateway/rooms/from-yaml": post(
        f"{G}/rooms/from-yaml",
        SELF,
        json={"yaml": "{room_yaml}", "template_name": "matrix"},
    ),
    "POST /gateway/rooms/from-template": post(
        f"{G}/rooms/from-template",
        SELF,
        json={"agents": [], "yaml": "{room_yaml}", "template_name": "matrix"},
        why="From a document the caller supplies.",
    ),
    "POST /gateway/rooms/from-template-document": post(
        f"{G}/rooms/from-template-document",
        owner_or_operator(refused=404),
        json={
            "template": "{room_yaml}",
            "template_name": "matrix",
            "template_id": "{template}",
            "filled": {},
        },
        why="Run as a saved template the caller may read: a private one isn't there to anyone else.",
    ),
    "GET /gateway/rooms/{room_id}": get(
        f"{G}/rooms/{{room}}", owner_or_operator(refused=404)
    ),
    "GET /gateway/rooms/{room_id}/yaml": get(
        f"{G}/rooms/{{room}}/yaml", owner_or_operator(refused=404)
    ),
    "PATCH /gateway/rooms/{room_id}": patch(
        f"{G}/rooms/{{room}}",
        hidden(owner_or_operator()),
        json={"description": "changed"},
    ),
    "DELETE /gateway/rooms/{room_id}": delete(
        f"{G}/rooms/{{room}}", hidden(owner_or_operator())
    ),
    "POST /gateway/rooms/{room_id}/archive": post(
        f"{G}/rooms/{{room}}/archive", hidden(owner_or_operator())
    ),
    "POST /gateway/rooms/{room_id}/unarchive": post(
        f"{G}/rooms/{{room}}/unarchive", hidden(owner_or_operator())
    ),
    "GET /gateway/rooms/{room_id}/admins": get(
        f"{G}/rooms/{{room}}/admins", owner_or_operator(refused=404)
    ),
    "PUT /gateway/rooms/{room_id}/admins/{target_user_id}": put(
        f"{G}/rooms/{{room}}/admins/{{member_target}}",
        owner_or_operator(ok=400, refused=404),
        why="Let through, then refused: the person isn't in the room.",
    ),
    "DELETE /gateway/rooms/{room_id}/admins/{target_user_id}": delete(
        f"{G}/rooms/{{room}}/admins/{{member_target}}",
        owner_or_operator(refused=404),
        why="Taking off someone who isn't a room admin changes nothing.",
    ),
    "POST /gateway/rooms/{room_id}/sync-name": post(
        f"{G}/rooms/{{room}}/sync-name",
        hidden(owner_or_operator(ok=409)),
        why="Let through, then refused: the room has no platform channel to name.",
    ),
    "GET /gateway/rooms/{room_id}/roles": get(
        f"{G}/rooms/{{room}}/roles", owner_or_operator(refused=404)
    ),
    "POST /gateway/rooms/{room_id}/roles": post(
        f"{G}/rooms/{{room}}/roles",
        hidden(owner_or_operator()),
        json={"name": "reviewer", "instructions": "Review.", "exclusive": False},
    ),
    "PATCH /gateway/rooms/{room_id}/roles/{name}": patch(
        f"{G}/rooms/{{room_role}}/roles/reviewer",
        hidden(owner_or_operator()),
        json={"instructions": "Review again."},
    ),
    "DELETE /gateway/rooms/{room_id}/roles/{name}": delete(
        f"{G}/rooms/{{room_role}}/roles/reviewer", hidden(owner_or_operator())
    ),
    "GET /gateway/decision-settings": get(f"{G}/decision-settings", admins()),
    "PUT /gateway/decision-settings": put(
        f"{G}/decision-settings", admins(), json={"backend": "server_default"}
    ),
    "DELETE /gateway/decision-settings": delete(f"{G}/decision-settings", admins()),
    "POST /gateway/decision-settings/test": post(
        f"{G}/decision-settings/test", admins(), json={"backend": "default"}
    ),
    "GET /gateway/rooms/{room_id}/routing": get(
        f"{G}/rooms/{{room}}/routing", owner_or_operator(refused=404)
    ),
    "PUT /gateway/rooms/{room_id}/routing": put(
        f"{G}/rooms/{{room}}/routing",
        hidden(owner_or_operator()),
        json={"mode": "follow_ups"},
        why="A room setting: the room's owner and the operator (`room_policy`), as "
        "auto-route.",
    ),
    "GET /gateway/decision-settings/default-routing": get(
        f"{G}/decision-settings/default-routing", admins()
    ),
    "PUT /gateway/decision-settings/default-routing": put(
        f"{G}/decision-settings/default-routing",
        admins(),
        json={"mode": "follow_ups"},
    ),
    "PUT /gateway/rooms/{room_id}/auto-route": put(
        f"{G}/rooms/{{room}}/auto-route",
        hidden(owner_or_operator()),
        json={"on": False},
        why="A room setting: the room's owner and the operator (`room_policy`).",
    ),
    "GET /gateway/rooms/{room_id}/schedules": get(
        f"{G}/rooms/{{room}}/schedules", owner_or_operator(refused=404)
    ),
    "POST /gateway/rooms/{room_id}/schedules": post(
        f"{G}/rooms/{{room_agent}}/schedules",
        hidden(owner_or_operator()),
        json={
            "agent_ids": ["{agent}"],
            "text": "Summarise the new issues.",
            "cron": "0 9 * * *",
            "run_at": None,
            "timezone": "UTC",
        },
        why="Changing a room's schedules takes managing it, not writing in it.",
    ),
    "PUT /gateway/rooms/{room_id}/schedules/{schedule_id}": put(
        f"{G}/rooms/{{room_agent}}/schedules/{{room_schedule}}",
        hidden(owner_or_operator()),
        json={
            "agent_ids": ["{agent}"],
            "text": "Summarise the new issues.",
            "cron": "0 9 * * *",
            "run_at": None,
            "timezone": "UTC",
        },
    ),
    "PUT /gateway/rooms/{room_id}/schedules/{schedule_id}/paused": put(
        f"{G}/rooms/{{room_agent}}/schedules/{{room_schedule}}/paused",
        hidden(owner_or_operator()),
        json={"paused": True},
    ),
    "DELETE /gateway/rooms/{room_id}/schedules/{schedule_id}": delete(
        f"{G}/rooms/{{room_agent}}/schedules/{{room_schedule}}",
        hidden(owner_or_operator()),
    ),
    "POST /gateway/rooms/{room_id}/freeze": post(
        f"{G}/rooms/{{room}}/freeze",
        admins(),
        json={"reason": "matrix incident"},
        why="Incident control: the workspace's admins and the operator, never "
        "the room's owner or its room admins.",
    ),
    "POST /gateway/rooms/{room_id}/unfreeze": post(
        f"{G}/rooms/{{room}}/unfreeze",
        admins(ok=409),
        why="As freezing. The room was never frozen, so whoever may is told so.",
    ),
    "POST /gateway/moderation/agents/{agent_id}/remove-from-all-rooms": post(
        f"{G}/moderation/agents/{{agent}}/remove-from-all-rooms",
        admins(),
        json={"request": "matrix"},
        why="Incident control: the workspace's admins and the operator, never "
        "the agent's owner.",
    ),
    "POST /gateway/moderation/people/{user_id}/remove-from-all-rooms": post(
        f"{G}/moderation/people/{{owner}}/remove-from-all-rooms",
        admins(),
        json={"include_agents": True, "request": "matrix"},
        why="As removing an agent from every room.",
    ),
    "PUT /gateway/rooms/{room_id}/observe": put(
        f"{G}/rooms/{{room}}/observe",
        hidden(owner_or_operator()),
        json={"observe_config": {}},
    ),
    "POST /gateway/rooms/{room_id}/agents": post(
        f"{G}/rooms/{{room}}/agents",
        owner_or_operator(refused=404),
        json={"agent_ids": ["{agent}"]},
    ),
    "PATCH /gateway/rooms/{room_id}/agents/{agent_id}": patch(
        f"{G}/rooms/{{room_agent}}/agents/{{agent}}",
        owner_or_operator(refused=404),
        json={"receives_join_events": True},
    ),
    "PUT /gateway/rooms/{room_id}/agents/{agent_id}/settings": put(
        f"{G}/rooms/{{room_agent}}/agents/{{agent}}/settings",
        owner_or_operator(ok=409, refused=404),
        json={"model": "opus"},
        why="Past the permission check it is refused here: the agent is not one Switch runs on a machine.",
    ),
    "DELETE /gateway/rooms/{room_id}/agents/{agent_id}": delete(
        f"{G}/rooms/{{room_agent}}/agents/{{agent}}", owner_or_operator(refused=404)
    ),
    "POST /gateway/rooms/{room_id}/users": post(
        f"{G}/rooms/{{room}}/users",
        owner_or_operator(refused=404),
        json={"user_names": []},
        why="Adding people is the owner's or the operator's; a room on no messaging app takes them by Switch name.",
    ),
    "POST /gateway/rooms/{room_id}/users/remove": post(
        f"{G}/rooms/{{room}}/users/remove",
        owner_or_operator(refused=404),
        json={"user_names": ["nobody"]},
        why="Removing a person is the owner's or the operator's; a room on no messaging app takes them out by Switch name.",
    ),
    "PUT /gateway/rooms/{room_id}/group": put(
        f"{G}/rooms/{{room}}/group",
        {**operator(refused=404), Persona.OWNER: 403},
        json={"group_id": "{room_group}"},
        why=(
            "Filing a room in a group is an admin's, as groups feed addressing "
            "policies, and only for a room they can see: the admins can't see "
            "this private one, and its owner sees it but is no admin."
        ),
    ),
    "POST /gateway/rooms/bulk-delete": post(
        f"{G}/rooms/bulk-delete",
        anyone(ok=200),
        json={"room_ids": ["{room}"]},
        why="Skips each room the caller may not delete; see `test_bulk_room_actions`.",
    ),
    "POST /gateway/rooms/bulk-archive": post(
        f"{G}/rooms/bulk-archive",
        anyone(ok=200),
        json={"room_ids": ["{room}"], "archived": True},
        why="Skips each room the caller may not change; see `test_bulk_room_actions`.",
    ),
    "GET /gateway/linked-rooms/graph": get(f"{G}/linked-rooms/graph", anyone()),
    "GET /gateway/rooms/{room_id}/linked-rooms": get(
        f"{G}/rooms/{{room}}/linked-rooms", owner_or_operator(refused=404)
    ),
    "GET /gateway/rooms/{room_id}/linked-rooms/inbound": get(
        f"{G}/rooms/{{room}}/linked-rooms/inbound", owner_or_operator(refused=404)
    ),
    "POST /gateway/rooms/{room_id}/linked-rooms": post(
        f"{G}/rooms/{{room}}/linked-rooms",
        hidden(owner_or_operator()),
        json={"target_room_id": "{other_room}", "label": "related"},
    ),
    "DELETE /gateway/rooms/{room_id}/linked-rooms/{target_room_id}": delete(
        f"{G}/rooms/{{linked_room}}/linked-rooms/{{other_room}}",
        hidden(owner_or_operator()),
    ),
    "GET /gateway/rooms/{room_id}/references": get(
        f"{G}/rooms/{{room}}/references", owner_or_operator(refused=404)
    ),
    "POST /gateway/rooms/{room_id}/references/{reference_id}": post(
        f"{G}/rooms/{{room}}/references/{{reference}}", hidden(owner_or_operator())
    ),
    "DELETE /gateway/rooms/{room_id}/references/{reference_id}": delete(
        f"{G}/rooms/{{room_reference}}/references/{{reference}}",
        hidden(owner_or_operator()),
    ),
    "GET /gateway/skills/{skill_id}/room-candidates": get(
        f"{G}/skills/{{skill}}/room-candidates",
        owner(),
        "Rooms the caller may put a skill on, for any skill they may use; anyone else is told the skill isn't there.",
    ),
    "GET /gateway/rooms/{room_id}/skills": get(
        f"{G}/rooms/{{room}}/skills", owner_or_operator(refused=404)
    ),
    "POST /gateway/rooms/{room_id}/skills/{skill_id}": post(
        f"{G}/rooms/{{room}}/skills/{{shared_skill}}",
        # Shared, so the operator, who may change any room, may use it too.
        hidden(owner_or_operator()),
        why="The room's owner or a room admin, with a skill they may use.",
    ),
    "DELETE /gateway/rooms/{room_id}/skills/{skill_id}": delete(
        f"{G}/rooms/{{room_skill}}/skills/{{skill}}",
        hidden(owner_or_operator()),
    ),
    "GET /gateway/rooms/{room_id}/documents": get(
        f"{G}/rooms/{{room}}/documents", owner_or_operator(refused=404)
    ),
    "GET /gateway/rooms/{room_id}/documents/{document_id}": get(
        f"{G}/rooms/{{room_document}}/documents/{{document}}",
        owner_or_operator(refused=404),
    ),
    "POST /gateway/rooms/{room_id}/documents/{document_id}": post(
        f"{G}/rooms/{{room}}/documents/{{document}}", hidden(owner_or_operator())
    ),
    "DELETE /gateway/rooms/{room_id}/documents/{document_id}": delete(
        f"{G}/rooms/{{room_document}}/documents/{{document}}",
        owner_or_operator(refused=404),
    ),
    "GET /gateway/rooms/{room_id}/packages": get(
        f"{G}/rooms/{{room}}/packages", owner_or_operator(refused=404)
    ),
    "POST /gateway/rooms/{room_id}/packages/{package_id}": post(
        f"{G}/rooms/{{room}}/packages/{{package}}", hidden(owner_or_operator())
    ),
    "DELETE /gateway/rooms/{room_id}/packages/{package_id}": delete(
        f"{G}/rooms/{{room_package}}/packages/{{package}}", hidden(owner_or_operator())
    ),
    # ── Room groups ──────────────────────────────────────────────────────
    "GET /gateway/room-groups": get(f"{G}/room-groups", anyone()),
    "POST /gateway/room-groups": post(
        f"{G}/room-groups", admins(), json={"name": "{tag}-new-group"}
    ),
    "PATCH /gateway/room-groups/{group_id}": patch(
        f"{G}/room-groups/{{room_group}}", admins(), json={"description": "changed"}
    ),
    "DELETE /gateway/room-groups/{group_id}": delete(
        f"{G}/room-groups/{{room_group}}", admins()
    ),
    "PUT /gateway/room-groups/{group_id}/rooms": put(
        f"{G}/room-groups/{{room_group}}/rooms",
        admins(),
        json={"room_ids": ["{room}"]},
        why=(
            "An admin's. A room they can't see is skipped as an unknown one "
            "is, so the admins are answered with nothing filed rather than "
            "told it exists."
        ),
    ),
    # ── References, documents, packages ──────────────────────────────────
    "GET /gateway/references": get(f"{G}/references", anyone()),
    "POST /gateway/references": post(
        f"{G}/references",
        SELF,
        json={
            "type": "github",
            "name": "{tag}-new",
            "description": "",
            "instructions": "",
            "value": {"urls": ["https://github.com/example/project"]},
        },
    ),
    "GET /gateway/references/{reference_id}": get(
        f"{G}/references/{{reference}}", hidden(owner_or_operator())
    ),
    "PATCH /gateway/references/{reference_id}": patch(
        f"{G}/references/{{reference}}",
        hidden(owner_or_operator()),
        json={"description": "x"},
    ),
    "DELETE /gateway/references/{reference_id}": delete(
        f"{G}/references/{{reference}}", hidden(owner_or_operator())
    ),
    "GET /gateway/references/{reference_id}/rooms": get(
        f"{G}/references/{{reference}}/rooms", hidden(owner_or_operator())
    ),
    "GET /gateway/references/reference-types": get(
        f"{G}/references/reference-types", anyone()
    ),
    "GET /gateway/references/reference-types/owned": get(
        f"{G}/references/reference-types/owned", anyone()
    ),
    "POST /gateway/references/reference-types": post(
        f"{G}/references/reference-types",
        SELF,
        json={
            "type": "{slug}",
            "display_name": "New",
            "instructions": "",
            "value_hint": "",
        },
    ),
    "PATCH /gateway/references/reference-types/{type}": patch(
        f"{G}/references/reference-types/{{reference_type}}",
        hidden(owner_or_operator()),
        json={"display_name": "Changed"},
    ),
    "DELETE /gateway/references/reference-types/{type}": delete(
        f"{G}/references/reference-types/{{reference_type}}",
        hidden(owner_or_operator()),
    ),
    "GET /gateway/documents": get(f"{G}/documents", anyone()),
    "POST /gateway/documents": post(
        f"{G}/documents",
        SELF,
        json={
            "name": "{tag}-new",
            "description": "",
            "instructions": "",
            "content": "",
        },
    ),
    "GET /gateway/documents/{document_id}": get(
        f"{G}/documents/{{document}}", hidden(owner_or_operator())
    ),
    "PATCH /gateway/documents/{document_id}": patch(
        f"{G}/documents/{{document}}",
        hidden(owner_or_operator()),
        json={"description": "x"},
    ),
    "DELETE /gateway/documents/{document_id}": delete(
        f"{G}/documents/{{document}}", hidden(owner_or_operator())
    ),
    "GET /gateway/documents/{document_id}/rooms": get(
        f"{G}/documents/{{document}}/rooms", hidden(owner_or_operator())
    ),
    "GET /gateway/packages": get(f"{G}/packages", anyone()),
    "POST /gateway/packages": post(
        f"{G}/packages",
        SELF,
        json={"name": "{tag}-new", "description": "", "instructions": ""},
    ),
    "GET /gateway/packages/{package_id}": get(
        f"{G}/packages/{{package}}", hidden(owner_or_operator())
    ),
    "PATCH /gateway/packages/{package_id}": patch(
        f"{G}/packages/{{package}}",
        hidden(owner_or_operator()),
        json={"description": "x"},
    ),
    "DELETE /gateway/packages/{package_id}": delete(
        f"{G}/packages/{{package}}", hidden(owner_or_operator())
    ),
    "GET /gateway/packages/{package_id}/rooms": get(
        f"{G}/packages/{{package}}/rooms", hidden(owner_or_operator())
    ),
    "GET /gateway/packages/{package_id}/references": get(
        f"{G}/packages/{{package}}/references", hidden(owner_or_operator())
    ),
    "POST /gateway/packages/{package_id}/references/{reference_id}": post(
        f"{G}/packages/{{package}}/references/{{reference}}",
        hidden(owner_or_operator()),
    ),
    "DELETE /gateway/packages/{package_id}/references/{reference_id}": delete(
        f"{G}/packages/{{package_reference}}/references/{{reference}}",
        hidden(owner_or_operator()),
    ),
    "GET /gateway/packages/{package_id}/documents": get(
        f"{G}/packages/{{package}}/documents", hidden(owner_or_operator())
    ),
    "POST /gateway/packages/{package_id}/documents/{document_id}": post(
        f"{G}/packages/{{package}}/documents/{{document}}", hidden(owner_or_operator())
    ),
    "DELETE /gateway/packages/{package_id}/documents/{document_id}": delete(
        f"{G}/packages/{{package_document}}/documents/{{document}}",
        hidden(owner_or_operator()),
    ),
    # ── Templates ────────────────────────────────────────────────────────
    "GET /gateway/templates": get(f"{G}/templates", anyone()),
    "POST /gateway/templates": post(
        f"{G}/templates", SELF, json={"name": "{tag}-new", "content": "name: x\n"}
    ),
    "POST /gateway/templates/validate": post(
        f"{G}/templates/validate", SELF, json={"content": "name: x\n"}
    ),
    "GET /gateway/templates/{template_id}": get(
        f"{G}/templates/{{template}}",
        owner_or_operator(refused=404),
        why="A private template is not there for whoever may not read it.",
    ),
    "GET /gateway/templates/{template_id}/content": get(
        f"{G}/templates/{{template}}/content", owner_or_operator(refused=404)
    ),
    "POST /gateway/templates/{template_id}/runs": post(
        f"{G}/templates/{{template}}/runs",
        owner_or_operator(refused=404),
        why="Only a template the caller could have run is counted.",
    ),
    "PATCH /gateway/templates/{template_id}": patch(
        f"{G}/templates/{{template}}",
        owner_or_operator(refused=404),
        json={"description": "changed"},
    ),
    "DELETE /gateway/templates/{template_id}": delete(
        f"{G}/templates/{{template}}", owner_or_operator(refused=404)
    ),
    "GET /gateway/template-runs": get(f"{G}/template-runs", anyone()),
    "POST /gateway/template-runs/{root_room_id}/stop": post(
        f"{G}/template-runs/{{room}}/stop",
        hidden(operator()),
        why=(
            "The operator, an owner of an agent in the run, or whoever ran it: "
            "owning its first room is none of those, and administering the "
            "workspace isn't either."
        ),
    ),
    "POST /gateway/template-runs/{root_room_id}/continue": post(
        f"{G}/template-runs/{{room}}/continue", hidden(operator())
    ),
    # ── Messaging apps ───────────────────────────────────────────────────
    "GET /gateway/collaborations": get(f"{G}/collaborations", anyone()),
    "GET /gateway/collaborations/types": get(f"{G}/collaborations/types", anyone()),
    "GET /gateway/collaborations/setup/slack": get(
        f"{G}/collaborations/setup/slack", admins()
    ),
    "POST /gateway/collaborations/setup/slack/check": post(
        f"{G}/collaborations/setup/slack/check",
        admins(ok=422),
        json={"bot_token": "not-a-bot-token", "app_token": "not-an-app-token"},
        why="Let through, then refused before Slack is asked: neither token is one.",
    ),
    "POST /gateway/collaborations/setup/zulip/server": post(
        f"{G}/collaborations/setup/zulip/server",
        admins(ok=422),
        json={"server_url": "not-an-address"},
        why="Let through, then refused before any server is asked: not an address.",
    ),
    "POST /gateway/collaborations/setup/zulip/account": post(
        f"{G}/collaborations/setup/zulip/account",
        admins(ok=422),
        json={
            "server_url": "not-an-address",
            "email": "person@zulip.example.com",
            "api_key": "not-a-key",
        },
        why="Let through, then refused before any server is asked: not an address.",
    ),
    "POST /gateway/collaborations/setup/zulip/check": post(
        f"{G}/collaborations/setup/zulip/check",
        admins(ok=422),
        json={
            "server_url": "not-an-address",
            "bot_email": "bot@zulip.example.com",
            "api_key": "not-a-key",
        },
        why="Let through, then refused before any server is asked: not an address.",
    ),
    "POST /gateway/collaborations": post(
        f"{G}/collaborations",
        admins(),
        json={
            "bridge_type": "mattermost",
            "display_name": "{tag}-new-bridge",
            "connection_config": {},
        },
    ),
    "PATCH /gateway/collaborations/{bridge_id}": patch(
        f"{G}/collaborations/{{bridge}}",
        admins(),
        json={"agent_greetings_enabled": True},
    ),
    "POST /gateway/collaborations/{bridge_id}/default": post(
        f"{G}/collaborations/{{bridge}}/default", admins()
    ),
    "POST /gateway/collaborations/{bridge_id}/restart": post(
        f"{G}/collaborations/{{bridge}}/restart", admins()
    ),
    "DELETE /gateway/collaborations/{bridge_id}": delete(
        f"{G}/collaborations/{{bridge}}", admins()
    ),
    "GET /gateway/collaborations/{bridge_id}/users": get(
        f"{G}/collaborations/{{bridge}}/users", anyone()
    ),
    "GET /gateway/collaborations/{bridge_id}/directory": get(
        f"{G}/collaborations/{{bridge}}/directory",
        anyone(ok=409),
        why="Anyone in the workspace; the bridge isn't running to search.",
        query="matrix",
    ),
    "POST /gateway/collaborations/{bridge_id}/identities": post(
        f"{G}/collaborations/{{bridge}}/identities",
        owner_or_admins(ok=409),
        json={
            "external_user_id": "U-{tag}-claimed",
            "username": "claimed",
            "user_id": "{owner}",
            "expects_confirmation": True,
        },
        why=(
            "Claiming an account for someone: themselves, or anyone for an "
            "admin; then refused, the bridge not running to check the account."
        ),
    ),
    "DELETE /gateway/collaborations/{bridge_id}/identities/{external_user_row_id}": Case(
        Ask(
            "DELETE",
            f"{G}/collaborations/{{bridge}}/identities/{{identity}}",
            params={"user_id": "{owner}"},
        ),
        owner_or_admins(),
        why="Dropping someone's claim: their own, or anyone's for an admin.",
    ),
    "DELETE /gateway/collaborations/{bridge_id}/identities/{external_user_row_id}/request": Case(
        Ask(
            "DELETE",
            f"{G}/collaborations/{{bridge}}/identities/{{identity}}/request",
            params={"user_id": "{owner}"},
        ),
        owner_or_admins(ok=404),
        why="Their own, or anyone's for an admin; there is no link waiting to drop.",
    ),
    "POST /gateway/collaborations/{bridge_id}/identities/{external_user_row_id}/code": post(
        f"{G}/collaborations/{{bridge}}/identities/{{identity}}/code",
        anyone(ok=409),
        why="For the caller's own link; the bridge isn't running to check the account.",
    ),
    "POST /gateway/collaborations/{bridge_id}/identities/{external_user_row_id}/verify-session": post(
        f"{G}/collaborations/{{bridge}}/identities/{{identity}}/verify-session",
        anyone(ok=404),
        json={"token": "session-token"},
        why="For the caller's own link waiting to be confirmed; nobody has one.",
    ),
    "GET /gateway/collaborations/{bridge_id}/identities/unconfirmed": get(
        f"{G}/collaborations/{{bridge}}/identities/unconfirmed", admins()
    ),
    "POST /gateway/collaborations/{bridge_id}/identities/require-confirmation": post(
        f"{G}/collaborations/{{bridge}}/identities/require-confirmation",
        admins(),
        json={"links": []},
    ),
    "GET /gateway/collaborations/{bridge_id}/teams": get(
        f"{G}/collaborations/{{bridge}}/teams", admins(ok=404)
    ),
    "POST /gateway/collaborations/{bridge_id}/teams/{team_id}": post(
        f"{G}/collaborations/{{bridge}}/teams/team-1", admins(ok=404)
    ),
    "DELETE /gateway/collaborations/{bridge_id}/teams/{team_id}": delete(
        f"{G}/collaborations/{{bridge}}/teams/team-1", admins(ok=404)
    ),
    "GET /gateway/collaborations/{bridge_id}/teams-package": get(
        f"{G}/collaborations/{{bridge}}/teams-package", admins(ok=404)
    ),
    "GET /gateway/messaging-apps": get(f"{G}/messaging-apps", anyone()),
    "POST /gateway/messaging-apps/{platform}/claim": post(
        f"{G}/messaging-apps/telegram/claim",
        admins(),
        why="A member adds a chat only once an admin has connected the platform.",
    ),
    "POST /gateway/messaging-apps/{platform}/install": post(
        f"{G}/messaging-apps/slack/install", admins()
    ),
    "GET /gateway/messaging-apps/installs": get(
        f"{G}/messaging-apps/installs", anyone()
    ),
    "DELETE /gateway/messaging-apps/installs/{install_id}": delete(
        f"{G}/messaging-apps/installs/{{oauth_install}}",
        admins(),
        why="An OAuth install is the workspace's admins'.",
    ),
    # ── Devices ──────────────────────────────────────────────────────────
    "POST /gateway/management/enrollment-codes": post(
        f"{G}/management/enrollment-codes", SELF
    ),
    "POST /gateway/management/controllers": post(
        f"{G}/management/controllers",
        SELF,
        json={
            "name": "{tag}-console",
            "kind": "console",
            "platform": {"os": "linux", "arch": "x64", "os_version": "6.1.0"},
            "version": "0.1.0",
        },
    ),
    "GET /gateway/management/controllers": get(f"{G}/management/controllers", SELF),
    "GET /gateway/management/controller-release": get(
        f"{G}/management/controller-release",
        SELF,
        why="What Switch Console installs on an SSH host, for anyone who may add one.",
    ),
    "GET /gateway/management/workspace": get(
        f"{G}/management/workspace",
        SELF,
        why="Everyone's devices to an admin, your own to anyone else.",
    ),
    "PATCH /gateway/management/controllers/{controller_id}": patch(
        f"{G}/management/controllers/{{controller}}",
        owner(),
        json={"description": "changed"},
        why="Every machine is its owner's alone; anyone else is told it isn't there.",
    ),
    "DELETE /gateway/management/controllers/{controller_id}": delete(
        f"{G}/management/controllers/{{controller}}",
        owner_or_admins(refused=404),
        why="Removing a device: its owner's, and the workspace's admins'.",
    ),
    "GET /gateway/management/controllers/{controller_id}/provider-logins": get(
        f"{G}/management/controllers/{{controller}}/provider-logins", owner()
    ),
    "PUT /gateway/management/controllers/{controller_id}/provider-logins/{provider}": put(
        f"{G}/management/controllers/{{controller}}/provider-logins/claude",
        owner(ok=409),
        json={"sealed": "{sealed_login}"},
        why="Its owner's; refused then, the machine having no key to seal to.",
    ),
    "DELETE /gateway/management/controllers/{controller_id}/provider-logins/{provider}": delete(
        f"{G}/management/controllers/{{controller}}/provider-logins/claude",
        owner(ok=404),
        why="Its owner's; it has no login for this provider to withdraw.",
    ),
    # A browser sign-in on a machine: its owner's alone, as giving it a login.
    "POST /gateway/management/controllers/{controller_id}/provider-logins/{provider}/browser": post(
        f"{G}/management/controllers/{{controller}}/provider-logins/claude/browser",
        owner(ok=409),
        why="Its owner's; refused then, the machine having no key to keep a login with.",
    ),
    "POST /gateway/management/operations/{operation_id}/sign-in-code": post(
        f"{G}/management/operations/nobody/sign-in-code",
        anyone(404),
        json={"code": "abc"},
        why="The operation's owner's; this operation is nobody's.",
    ),
    "GET /gateway/management/agents": get(f"{G}/management/agents", SELF),
    "POST /gateway/management/agents": post(
        f"{G}/management/agents",
        SELF,
        json={
            "name": "{tag}-managed",
            "description": "",
            "controller_id": None,
            "desired_state": "stopped",
            "definition": "{definition}",
        },
    ),
    "GET /gateway/management/agents/{agent_id}": get(
        f"{G}/management/agents/{{managed_agent}}", owner()
    ),
    "PUT /gateway/management/agents/{agent_id}": put(
        f"{G}/management/agents/{{managed_agent}}",
        owner(),
        json={
            "controller_id": None,
            "desired_state": "stopped",
            "definition": "{definition}",
        },
    ),
    "PATCH /gateway/management/agents/{agent_id}": patch(
        f"{G}/management/agents/{{managed_agent}}",
        owner(),
        json={"desired_state": "stopped"},
    ),
    "DELETE /gateway/management/agents/{agent_id}": delete(
        f"{G}/management/agents/{{managed_agent}}",
        owner_or_admins(refused=404),
        why="Stopping managing an agent: its owner's, and the workspace's admins'.",
    ),
    "GET /gateway/organizations/current/devices": get(
        f"{G}/organizations/current/devices", org_admin()
    ),
    "DELETE /gateway/organizations/current/workspaces/{workspace_id}/devices/{controller_id}": delete(
        f"{G}/organizations/current/workspaces/{{tenant}}/devices/nobody",
        org_admin(ok=404),
        why="The organization's admin; let through, then told there is no such device.",
    ),
    "DELETE /gateway/organizations/current/workspaces/{workspace_id}/managed-agents/{agent_id}": delete(
        f"{G}/organizations/current/workspaces/{{tenant}}/managed-agents/nobody",
        org_admin(ok=404),
        why="The organization's admin; let through, then told there is no such agent.",
    ),
    "POST /gateway/management/operations": post(
        f"{G}/management/operations",
        owner(),
        json={
            "controller_id": "{controller}",
            "kind": "provider.recheck",
            "params": {"provider": "claude"},
        },
    ),
    "GET /gateway/management/operations": get(
        f"{G}/management/operations", owner(), controller_id="{controller}"
    ),
    "GET /gateway/management/providers": get(f"{G}/management/providers", anyone()),
    "GET /gateway/management/advanced-config": get(
        f"{G}/management/advanced-config", anyone(), provider="claude"
    ),
    "GET /gateway/hosted-machines": get(f"{G}/hosted-machines", SELF),
    "POST /gateway/hosted-machines/ensure": post(
        f"{G}/hosted-machines/ensure",
        anyone(ok=503),
        why="Your own; this server offers no cloud machines.",
    ),
    "POST /gateway/hosted-machines/wake": post(f"{G}/hosted-machines/wake", SELF),
    "GET /gateway/hosted-machines/{machine_id}": get(
        f"{G}/hosted-machines/no-such-machine",
        anyone(ok=404),
        why="Your own machine; nobody here has one.",
    ),
    "POST /gateway/hosted-machines/{machine_id}/update": post(
        f"{G}/hosted-machines/no-such-machine/update",
        anyone(ok=404),
        json={"mode": "when_idle", "seen_busy": False},
        why="Your own machine; nobody here has one.",
    ),
    "POST /gateway/hosted-machines/{machine_id}/lifecycle": post(
        f"{G}/hosted-machines/no-such-machine/lifecycle",
        anyone(ok=404),
        json={"action": "stop", "revision": 1},
        why="Your own machine; nobody here has one.",
    ),
    # ── Connections ──────────────────────────────────────────────────────
    "GET /gateway/provider-connections/catalog": get(
        f"{G}/provider-connections/catalog", SELF
    ),
    "GET /gateway/service-connections": get(f"{G}/service-connections", SELF),
    "GET /gateway/service-connections/{service}/agents": get(
        f"{G}/service-connections/github/agents", SELF
    ),
    "GET /gateway/service-connections/{service}/tool-levels": get(
        f"{G}/service-connections/airtable/tool-levels",
        anyone(ok=422),
        why="Your own connection's tools; Airtable is not set up here.",
    ),
    "GET /gateway/service-connections/{service}/workspace": get(
        f"{G}/service-connections/github/workspace", admins()
    ),
    "DELETE /gateway/service-connections/{service}/people/{user_id}": delete(
        f"{G}/service-connections/github/people/{{member_target}}",
        admins(ok=404),
        why="An admin ends someone else's connection; this member has none.",
    ),
    "PUT /gateway/service-connections/{service}/key": put(
        f"{G}/service-connections/datadog/key",
        anyone(ok=404),
        json={"fields": {"api_key": "matrix", "application_key": "matrix"}},
        why="Your own connection; Datadog signs in, so nobody connects it with a key here.",
    ),
    "PUT /gateway/service-connections/{service}/paste": put(
        f"{G}/service-connections/atlassian/paste",
        anyone(ok=404),
        json={"method": "token", "fields": {"token": "matrix"}, "choices": {}},
        why="Your own connection; Atlassian takes nothing pasted in place of its sign-in.",
    ),
    "DELETE /gateway/service-connections/{service}": delete(
        f"{G}/service-connections/github",
        anyone(ok=404),
        why="Ends the caller's own connection, and none of them has one.",
    ),
    "POST /gateway/service-connections/{service}/flows": post(
        f"{G}/service-connections/atlassian/flows",
        anyone(ok=503),
        json=FLOW,
        why="Your own sign-in; this server has no Atlassian app to sign in through.",
    ),
    "POST /gateway/service-connections/{service}/flows/web": post(
        f"{G}/service-connections/atlassian/flows/web",
        anyone(ok=503),
        why="Your own sign-in, from the dashboard; this server has no Atlassian app to sign in through.",
    ),
    "POST /gateway/service-connections/{service}/flows/paste": post(
        f"{G}/service-connections/atlassian/flows/paste",
        anyone(ok=503),
        why="Your own manual-step sign-in; this server has no Atlassian app to sign in through.",
    ),
    "POST /gateway/service-connections/{service}/flows/{flow_id}/paste": post(
        f"{G}/service-connections/atlassian/flows/{{service_flow}}/paste",
        owner(ok=503, refused=410),
        json={
            "address": "http://127.0.0.1:39235/switch-services/callback?code=m&state=m"
        },
        why="Its owner's; refused then, this server having no Atlassian app.",
    ),
    "GET /gateway/service-connections/{service}/flows/{flow_id}": get(
        f"{G}/service-connections/atlassian/flows/{{service_flow}}",
        owner(refused=410),
        why="Its owner's; anyone else is told it was interrupted, as if it were gone.",
    ),
    "DELETE /gateway/service-connections/{service}/flows/{flow_id}": delete(
        f"{G}/service-connections/atlassian/flows/{{service_flow}}",
        owner(refused=410),
    ),
    "POST /gateway/service-connections/{service}/flows/{flow_id}/complete": post(
        f"{G}/service-connections/atlassian/flows/{{service_flow}}/complete",
        owner(ok=503, refused=410),
        json={"completion_secret": "{flow_secret}", "code": "matrix"},
        why="Its owner's; refused then, this server having no Atlassian app.",
    ),
    "POST /gateway/service-connections/{service}/flows/{flow_id}/fail": post(
        f"{G}/service-connections/atlassian/flows/{{service_flow}}/fail",
        owner(ok=400, refused=410),
        json={
            "completion_secret": "m" * 43,
            "error": "access_denied",
            "error_description": None,
        },
        why="Its owner's; refused then, the secret not being the one it was started with.",
    ),
    "POST /gateway/custom-connectors/inspect": post(
        f"{G}/custom-connectors/inspect",
        anyone(ok=422),
        json={"url": "https://localhost/mcp"},
        why="Anyone may look an address up; this one is refused before anything is fetched.",
    ),
    "POST /gateway/custom-connectors/icon": post(
        f"{G}/custom-connectors/icon",
        anyone(ok=422),
        json={"url": "https://localhost/mcp"},
        why="Anyone may fetch an address's icon; this one is refused before anything is fetched.",
    ),
    "POST /gateway/custom-connectors/test": post(
        f"{G}/custom-connectors/test",
        anyone(ok=422),
        json={"url": "https://localhost/mcp", "auth_type": "none"},
        why="Anyone may try an address; this one is refused before anything is fetched.",
    ),
    "POST /gateway/custom-connectors": post(
        f"{G}/custom-connectors",
        admins(ok=422),
        json={
            "url": "https://localhost/mcp",
            "name": "Matrix",
            "description": "",
            "category": None,
            "auth_type": "none",
            "audience": "workspace",
            "links": None,
            "icon_data_url": None,
        },
        why="Only an admin adds one for the whole workspace; refused then, the address being no full domain name.",
    ),
    "PATCH /gateway/custom-connectors/{slug}": patch(
        CC_PATH,
        anyone(ok=404),
        json={"name": "Matrix"},
        why="Its adder's, or an admin's; there is no such connector here.",
    ),
    "DELETE /gateway/custom-connectors/{slug}": delete(
        CC_PATH,
        anyone(ok=404),
        why="Its adder's, or an admin's; there is no such connector here.",
    ),
    "GET /gateway/custom-connectors/{slug}/tools": get(
        f"{CC_PATH}/tools",
        anyone(ok=404),
        why="Listed with the caller's own connection; there is no such connector here.",
    ),
    "POST /gateway/custom-connectors/{slug}/connect": post(
        f"{CC_PATH}/connect",
        anyone(ok=404),
        why="The caller's own connection; there is no such connector here.",
    ),
    "GET /gateway/provider-connections/github": get(
        f"{G}/provider-connections/github", SELF
    ),
    "DELETE /gateway/provider-connections/github": delete(
        f"{G}/provider-connections/github", SELF
    ),
    "POST /gateway/provider-connections/github/flows": post(
        f"{G}/provider-connections/github/flows", SELF, json=FLOW
    ),
    "POST /gateway/provider-connections/github/flows/web": post(
        f"{G}/provider-connections/github/flows/web", SELF
    ),
    "GET /gateway/provider-connections/github/flows/{flow_id}": get(
        f"{G}/provider-connections/github/flows/{{github_flow}}", owner()
    ),
    "DELETE /gateway/provider-connections/github/flows/{flow_id}": delete(
        f"{G}/provider-connections/github/flows/{{github_flow}}", owner()
    ),
    "POST /gateway/provider-connections/github/flows/{flow_id}/complete": post(
        f"{G}/provider-connections/github/flows/{{github_flow}}/complete",
        owner(ok=400),
        json={"completion_secret": "{flow_secret}", "code": "matrix"},
        why="Its owner's; refused then, the secret not being the one it was started with.",
    ),
    # ── Overview ─────────────────────────────────────────────────────────
    "GET /gateway/ecosystem/graph": get(f"{G}/ecosystem/graph", anyone()),
    # ── Plug-ins ─────────────────────────────────────────────────────────
    "GET /gateway/plugins": get(f"{G}/plugins", anyone()),
    "GET /gateway/plugins/{slug}": get(
        f"{G}/plugins/no-such-plugin",
        anyone(ok=404),
        why="Anyone in the workspace reads one; there is no such plug-in here.",
    ),
    "GET /gateway/plugins/{slug}/manifest": get(
        f"{G}/plugins/no-such-plugin/manifest",
        admins(ok=404),
        why="An admin or its maker reads a plug-in's manifest; there is no such plug-in here.",
    ),
    "GET /gateway/plugins/{slug}/cover": get(
        f"{G}/plugins/no-such-plugin/cover",
        admins(ok=404),
        why="A plug-in not installed shows its cover to an admin or its maker; there is no such plug-in here.",
    ),
    "GET /gateway/plugins/{slug}/export": get(
        f"{G}/plugins/no-such-plugin/export",
        admins(ok=404),
        why="A plug-in not installed exports its source only to an admin or its maker; there is no such plug-in here.",
    ),
    "GET /gateway/plugins/{slug}/versions/{version}/export": get(
        f"{G}/plugins/no-such-plugin/versions/1/export",
        admins(ok=404),
        why="A non-live version exports its source only to an admin or its maker; there is no such plug-in here.",
    ),
    "PATCH /gateway/plugins/{slug}": patch(
        f"{G}/plugins/no-such-plugin",
        admins(ok=404),
        json={"name": "Renamed", "description": None, "color": None},
        why="An admin or its maker renames one; there is no such plug-in here.",
    ),
    "PUT /gateway/plugins/{slug}/setup": put(
        f"{G}/plugins/no-such-plugin/setup",
        admins(ok=404),
        json={"values": {}},
        why="An admin or its maker fills in what one needs; there is no such plug-in here.",
    ),
    "PUT /gateway/plugins/{slug}/cover": put(
        f"{G}/plugins/no-such-plugin/cover",
        admins(ok=415),
        json={"not": "multipart"},
        why="An admin or its maker sets one's cover; refused then, the body being no multipart form.",
    ),
    "DELETE /gateway/plugins/{slug}/cover": delete(
        f"{G}/plugins/no-such-plugin/cover",
        admins(ok=404),
        why="An admin or its maker removes one's cover; there is no such plug-in here.",
    ),
    "POST /gateway/plugins": post(
        f"{G}/plugins",
        admins(ok=422),
        json={**PLUGIN, "slug": "Not A Slug"},
        why="Only an admin installs one; refused then, the slug being no slug.",
    ),
    "PUT /gateway/plugins/{slug}": put(
        f"{G}/plugins/no-such-plugin",
        admins(ok=404),
        json=PLUGIN,
        why="Only an admin changes one; there is no such plug-in here.",
    ),
    "POST /gateway/plugins/{slug}/secret": post(
        f"{G}/plugins/no-such-plugin/secret",
        admins(ok=404),
        why="Only an admin makes a new secret; there is no such plug-in here.",
    ),
    "DELETE /gateway/plugins/{slug}": delete(
        f"{G}/plugins/no-such-plugin",
        admins(ok=404),
        why="An admin or its maker removes one; there is no such plug-in here.",
    ),
    "GET /gateway/plugins/drafts": get(
        f"{G}/plugins/drafts",
        anyone(),
        why="Anyone lists the plug-ins not installed yet that they manage.",
    ),
    "POST /gateway/plugins/packages": post(
        f"{G}/plugins/packages",
        anyone(ok=415),
        json={"not": "multipart"},
        why="Anyone uploads a package; refused, the body being no multipart form.",
    ),
    "GET /gateway/plugins/{slug}/versions": get(
        f"{G}/plugins/no-such-plugin/versions",
        admins(),
        why="An admin or its maker lists a plug-in's versions; a slug with none has an empty list.",
    ),
    "POST /gateway/plugins/{slug}/versions/{version}/live": post(
        f"{G}/plugins/no-such-plugin/versions/1/live",
        admins(ok=404),
        why="An admin or its maker makes a version live; there is no such version here.",
    ),
    "DELETE /gateway/plugins/{slug}/versions/{version}": delete(
        f"{G}/plugins/no-such-plugin/versions/1",
        admins(ok=404),
        why="An admin or its maker deletes a version; there is no such version here.",
    ),
    "POST /gateway/plugins/{slug}/actions/{name}": post(
        f"{G}/plugins/no-such-plugin/actions/start",
        anyone(ok=404),
        json={"params": {}},
        why="Anyone in the workspace runs an action; there is no such plug-in here.",
    ),
}

# Chats: a Switch Console chat is a room only the people in it may open, so
# to everyone else it is not there, whatever they administer; the operator,
# who sees every room, is refused. Its owner manages it.
CHAT = f"{G}/chats/{{chat}}"
MEMBERS_OF_IT = hidden(owner(refused=403))

ROUTES.update(
    {
        "GET /gateway/chats": get(f"{G}/chats", SELF),
        "GET /gateway/chats/archived": get(f"{G}/chats/archived", SELF),
        "GET /gateway/chats/agent-candidates": get(f"{G}/chats/agent-candidates", SELF),
        "POST /gateway/chats": post(
            f"{G}/chats",
            SELF,
            json={"agentId": "{agent}", "requestId": "{tag}-new-chat"},
            why="Anyone may start a chat with an agent open to them.",
        ),
        "GET /gateway/chats/{room_id}/activity": get(f"{CHAT}/activity", MEMBERS_OF_IT),
        "GET /gateway/chats/{room_id}/messages": get(f"{CHAT}/messages", MEMBERS_OF_IT),
        "GET /gateway/chats/{room_id}/threads/{root_id}/messages": get(
            f"{CHAT}/threads/no-such-root/messages",
            hidden(owner(ok=404, refused=403)),
            why="The people in it; there is no such thread.",
        ),
        "GET /gateway/chats/{room_id}/media": get(
            f"{CHAT}/media",
            hidden(owner(ok=404, refused=403)),
            why="The people in it; there is no such file.",
            uri="mxc://switch.test/no-such-file",
        ),
        "GET /gateway/chats/{room_id}/members": get(f"{CHAT}/members", MEMBERS_OF_IT),
        "GET /gateway/chats/{room_id}/items": get(f"{CHAT}/items", MEMBERS_OF_IT),
        "POST /gateway/chats/{room_id}/items": post(
            f"{CHAT}/items",
            hidden(owner(ok=404, refused=403)),
            json={"plugin": "no-such-plugin", "type": "design", "title": "Matrix"},
            why="The people in it; there is no such plugin.",
        ),
        "DELETE /gateway/chats/{room_id}/items/{item_id}": delete(
            f"{CHAT}/items/no-such-item",
            hidden(owner(ok=404, refused=403)),
            why="The people in it; there is no such item.",
        ),
        "POST /gateway/chats/{room_id}/items/{item_id}/pass": post(
            f"{CHAT}/items/no-such-item/pass",
            hidden(owner(ok=404, refused=403)),
            json={"access": "read"},
            why="The people in it; there is no such item.",
        ),
        "GET /gateway/chats/{room_id}/commands": get(f"{CHAT}/commands", MEMBERS_OF_IT),
        "POST /gateway/chats/{room_id}/messages": post(
            f"{CHAT}/messages",
            MEMBERS_OF_IT,
            json={"requestId": "{tag}-message", "body": "hello"},
        ),
        "POST /gateway/chats/{room_id}/cards/{card_id}/press": post(
            f"{CHAT}/cards/no-such-card/press",
            hidden(owner(ok=404, refused=403)),
            json={"requestId": "{tag}-card-press", "buttonId": "ok"},
            why="The people in it; there is no such card.",
        ),
        "POST /gateway/chats/{room_id}/controls": post(
            f"{CHAT}/controls",
            hidden(owner(ok=409, refused=403)),
            json={
                "requestId": "{tag}-control",
                "agentId": "{agent}",
                "command": "interrupt",
            },
            why="The people in it; nothing is running to interrupt.",
        ),
        "POST /gateway/chats/{room_id}/warm": post(
            f"{CHAT}/warm", MEMBERS_OF_IT, json={"agentId": "{agent}"}
        ),
        "PUT /gateway/chats/{room_id}/read": put(
            f"{CHAT}/read", MEMBERS_OF_IT, json={"seq": 0}
        ),
        "PUT /gateway/chats/{room_id}/hidden": put(f"{CHAT}/hidden", MEMBERS_OF_IT),
        "DELETE /gateway/chats/{room_id}/hidden": delete(
            f"{CHAT}/hidden", MEMBERS_OF_IT
        ),
        "POST /gateway/chats/{room_id}/members": post(
            f"{CHAT}/members",
            hidden(owner_or_operator()),
            json={"userId": "{member}"},
            why="Its owner, or an admin, manages who is in it.",
        ),
        "DELETE /gateway/chats/{room_id}/members/{member_user_id}": delete(
            f"{CHAT}/members/{{chat_guest}}", hidden(owner_or_operator())
        ),
        "POST /gateway/chats/{room_id}/agents": post(
            f"{CHAT}/agents",
            hidden(owner_or_operator()),
            json={"agentId": "{other_agent}"},
        ),
        "DELETE /gateway/chats/{room_id}/agents/{agent_id}": delete(
            f"{CHAT}/agents/{{agent}}", hidden(owner_or_operator())
        ),
        "POST /gateway/chats/{room_id}/archive": post(
            f"{CHAT}/archive",
            MEMBERS_OF_IT,
            why="Archiving is for the people in it, whoever administers the workspace.",
        ),
        "POST /gateway/chats/{room_id}/unarchive": post(
            f"{CHAT}/unarchive", MEMBERS_OF_IT
        ),
    }
)

# The box routes. They're served only with a box cluster, and the matrix's
# server has none, so here each answers as if absent: 404 to everyone
# (`require_box_cluster`, mounted on each box router in `gateway/app.py`). Who
# may use each with a box cluster is `BOX_ROUTES`, which
# `test_role_matrix_box_routes.py` asks of this same gateway with a box cluster
# and one persona, the organization admin, on the server's operator list: not a
# deployment admin, since only the list makes a Switch operator.
K = "k1-0123456789abcdef"
REASON = {"reason": "role matrix"}
NO_BOX_CLUSTER = "This server has no box cluster, so the route is as if absent."
LISTED_OPERATOR = Persona.ORG_ADMIN


def listed_operator(ok: Expected = OK) -> dict[Persona, Expected]:
    """Whoever is on the server's operator list (`require_operator`); everyone
    else, the deployment admin included, is refused."""
    return {persona: ok if persona is LISTED_OPERATOR else 403 for persona in Persona}


BOX_ROUTES: dict[str, Case] = {
    # Gate: the `private_cluster` flag, then `organization_access`: the bound
    # workspace's organization admin, or the deployment admin, and only for
    # that organization's id.
    "GET /gateway/org/{org_id}/cluster": get(
        f"{G}/org/{ORGANIZATION}/cluster", org_admin_or_operator()
    ),
    # Gate: the owner's own session (`get_current_user`, then the sealing
    # target's owner check), as for giving the machine a login.
    "POST /gateway/management/controllers/{controller_id}/provider-logins/{provider}/check": post(
        f"{G}/management/controllers/{{controller}}/provider-logins/codex/check",
        owner(ok=409),
        json={"sealed": "{sealed_login}"},
        why="Its owner's; refused then, the machine having no key to seal to.",
    ),
    # Gate: `visibility/guards.py: require_workspace_admin`, an owner or admin
    # of the bound workspace by their own membership; the organization's admin
    # and the deployment admin are not. Another workspace's path is refused
    # too (`test_a_workspace_admin_is_refused_another_workspace`).
    "PUT /gateway/tenants/{tenant_id}/hosted-people/{user_id}": put(
        f"{W}/hosted-people/{{member}}",
        admin_by_membership(),
        json={"enabled": False, **REASON},
        why="Workspace admins by membership only (`require_workspace_admin`).",
    ),
    # Gate: `visibility/guards.py: require_operator`, the server's operator
    # list, never an admin role (the deployment admin is refused).
    "GET /gateway/shared-cloud/overview": get(
        f"{G}/shared-cloud/overview", listed_operator()
    ),
    "GET /gateway/shared-cloud/operators": get(
        f"{G}/shared-cloud/operators", listed_operator()
    ),
    "GET /gateway/shared-cloud/audit-events": get(
        f"{G}/shared-cloud/audit-events", listed_operator()
    ),
    # The same gate; past it, an unknown keyed id is 404, audited first
    # (`read_views.operator_reveal`, `hosted_access_routes._operator_action`,
    # `operator_action_routes.restart_box`, `operator_action_routes.drain_machine`).
    "POST /gateway/shared-cloud/reveal": post(
        f"{G}/shared-cloud/reveal",
        listed_operator(ok=404),
        json={"kind": "user", "keyed_id": K, **REASON},
        why="Operators only; past that check this keyed id names nobody.",
    ),
    "POST /gateway/shared-cloud/users/{user_keyed_id}/pause": post(
        f"{G}/shared-cloud/users/{K}/pause",
        listed_operator(ok=404),
        json=REASON,
        why="Operators only; past that check this keyed id names nobody.",
    ),
    "POST /gateway/shared-cloud/users/{user_keyed_id}/resume": post(
        f"{G}/shared-cloud/users/{K}/resume",
        listed_operator(ok=404),
        json=REASON,
        why="Operators only; past that check this keyed id names nobody.",
    ),
    "POST /gateway/shared-cloud/boxes/{box_keyed_id}/restart": post(
        f"{G}/shared-cloud/boxes/{K}/restart",
        listed_operator(ok=404),
        json=REASON,
        why="Operators only; past that check this keyed id names no box.",
    ),
    "POST /gateway/shared-cloud/machines/{machine_keyed_id}/drain": post(
        f"{G}/shared-cloud/machines/{K}/drain",
        listed_operator(ok=409),
        json=REASON,
        why=(
            "Operators only; past that check, a drain first needs a current "
            "machine list, and with no cluster report it is 409 `report_stale`, "
            "writing nothing."
        ),
    ),
}

ROUTES.update(
    {
        key: Case(case.ask, anyone(404), NO_BOX_CLUSTER)
        for key, case in BOX_ROUTES.items()
    }
)

# Routes whose answers stream, asked by `test_streams_answer_whom_they_should`.
STREAMS: dict[str, Case] = {
    "GET /gateway/chats/events": get(f"{G}/chats/events", SELF),
    "GET /gateway/chats/activity/events": get(f"{G}/chats/activity/events", SELF),
    "WS /gateway/changes/ws": get(f"{G}/changes/ws", SELF),
    "POST /gateway/chats/{room_id}/attachments": post(
        f"{CHAT}/attachments", MEMBERS_OF_IT
    ),
}

# Routes that take no session, or the hosted controller's token: no persona
# changes their answer, so each is asked once and must answer the same to all.
UNAUTHENTICATED: dict[str, str] = {
    "GET /gateway/auth/config": "How to sign in, read before anyone has.",
    "GET /gateway/license": "The license, which sign-up links to before any account exists.",
    "GET /gateway/auth/oidc/callback": "A sign-in coming back from the identity provider.",
    "GET /gateway/auth/oidc/login": "Starting a sign-in.",
    "POST /gateway/auth/oidc/exchange": "Finishing a sign-in with its one-time code.",
    "POST /gateway/auth/handoff/peek": (
        "Whose browser sign-in link this is, before the browser has a session."
    ),
    "POST /gateway/auth/handoff/redeem": (
        "A browser redeeming a sign-in link for a session of its own."
    ),
    "POST /gateway/auth/login": "Signing in.",
    "POST /gateway/auth/logout": (
        "Signing out of the session the cookie belongs to, and of the AuthKit "
        "session it names, if any, which the cookie's own signature proves is "
        "its holder's."
    ),
    "POST /gateway/auth/signup": "Signing up.",
    "POST /gateway/telemetry/events": (
        "The dashboard's product events, which the sign-in page sends too."
    ),
    "GET /gateway/docs": "The API's own documentation.",
    "GET /gateway/docs/oauth2-redirect": "The API's own documentation.",
    "GET /gateway/openapi.json": "The API's own documentation.",
    "GET /gateway/redoc": "The API's own documentation.",
    "GET /gateway/provider-connections/github/authorize": (
        "A browser handoff, tied to its flow by the state it carries."
    ),
    "GET /gateway/provider-connections/github/callback": (
        "A browser handoff, tied to its flow by the state it carries."
    ),
    "GET /gateway/service-connections/{service}/flows/authorize": (
        "A browser handoff, tied to its flow by the state it carries."
    ),
    "GET /gateway/service-connections/{service}/flows/callback": (
        "A browser handoff, tied to its flow by the state it carries."
    ),
    "GET /gateway/service-connections/{service}/client-metadata.json": (
        "Public OAuth Client ID Metadata Document (MCP CIMD) fetched by "
        "authorization servers; carries no tenant data or secrets."
    ),
    "GET /gateway/hosted-controller/machines": (
        "The hosted controller's, with its operator token; no session reaches it."
    ),
    "POST /gateway/hosted-controller/machines/{machine_id}/observation": (
        "The hosted controller's, with its operator token; no session reaches it."
    ),
    "POST /gateway/hosted-controller/machines/{machine_id}/prepare": (
        "The hosted controller's, with its operator token; no session reaches it."
    ),
    # The box cluster's machine-to-machine routes, each with its own token.
    "GET /gateway/hosted-controller/actions": (
        "The hosted controller's, with its operator token; no session reaches it."
    ),
    "POST /gateway/hosted-controller/actions/{action_id}/steps": (
        "The hosted controller's, with its operator token; no session reaches it."
    ),
    "POST /gateway/hosted-controller/cluster": (
        "The hosted controller's, with its operator token; no session reaches it."
    ),
    "POST /gateway/hosted-provisioner/claim": (
        "The box provisioner's, with its own token; no session reaches it."
    ),
    "POST /gateway/hosted-provisioner/actions/{action_id}/result": (
        "The box provisioner's, with its own token; no session reaches it."
    ),
    "GET /gateway/hosted-provisioner/actions/{action_id}": (
        "The box provisioner's, with its own token; no session reaches it."
    ),
    "POST /gateway/hosted-provisioner/actions/{action_id}/steps": (
        "The box provisioner's, with its own token; no session reaches it."
    ),
    "GET /gateway/hosted-provisioner/pool/retiring": (
        "The warm pool reaper's, with its own token; no session reaches it."
    ),
    "POST /gateway/hosted-provisioner/pool/{pool_box_id}/gone": (
        "The warm pool reaper's, with its own token; no session reaches it."
    ),
    "POST /gateway/hosted-network/report": (
        "The box cluster's egress reporter's, with its own token; no session reaches it."
    ),
    "POST /gateway/hosted-network/threat": (
        "The box cluster's egress reporter's threat-list hits, with their own token; no session reaches it."
    ),
    "POST /gateway/hosted-selfcheck/report": (
        "A private cluster's hourly self-check, with its own token; no session reaches it."
    ),
    "GET /gateway/hosted-controller/pool": (
        "The hosted controller's, with its own token; no session reaches it."
    ),
    "POST /gateway/hosted-provisioner/removals/claim": (
        "The box provisioner's, with its own token; no session reaches it."
    ),
    "POST /gateway/hosted-provisioner/removals/{machine_id}/gone": (
        "The box provisioner's, with its own token; no session reaches it."
    ),
    "GET /gateway/hosted-provisioner/removals/{machine_id}": (
        "Box removal's remover's, with its own token; no session reaches it."
    ),
    "POST /gateway/hosted-provisioner/removals/listed": (
        "Box removal's remover's, with its own token; no session reaches it."
    ),
    "POST /gateway/hosted-provisioner/rollout/health": (
        "The box provisioner's, with its own token; no session reaches it."
    ),
}
