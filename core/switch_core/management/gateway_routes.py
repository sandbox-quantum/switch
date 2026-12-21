"""The owner's management routes, mounted on the gateway at `/management`.

Cookie-authenticated through `get_current_user`, which binds the caller's
tenant; every route then acts only on the caller's own controllers and
agents, except that an admin of the workspace, or of its organization, sees
every device and managed agent in it (`GET /workspace`), and removes any of
them (`authz.can_oversee`). Changing one, or what it runs, stays its owner's.
Someone else's is otherwise answered exactly like one that does not exist, so
these routes disclose nothing about another person's machines. The agent
list (`gateway/agents.py`) names the device each agent is placed on to its
owner and to workspace admins too.

Failures use the same error envelope as the controller routes.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from switch_core.bridges.agent.protocol.agent_core import AgentCore
from switch_core.config import DeploymentKind, SwitchConfig
from switch_core.connections.broker import ServiceBroker, get_service_broker
from switch_core.db.models import (
    AgentController,
    AgentDefinition,
    ServiceTokenIssuance,
    User,
    require_tenant_id,
)
from switch_core.db.stores.user_store import UserStore
from switch_core.deeplinks import gateway_url_is_loopback, url_host_address
from switch_core.feature_flags import CONSOLE_STANDARD_HOST_INSTALL
from switch_core.gateway.auth import (
    caller_principal,
    get_current_user,
    get_tenant_is_admin,
)
from switch_core.gateway.dependencies import (
    current_telemetry,
    get_config,
    get_protocol,
    get_session,
    get_user_store,
)
from switch_core.management.dependencies import get_management
from switch_core.management.errors import ManagementRoute
from switch_core.management.schemas import (
    ConsoleControllerRequest,
    ControllerDescription,
    CreateManagedAgentRequest,
    CreateOperationRequest,
    PatchManagedAgentRequest,
    PutManagedAgentRequest,
    SignInCodeRequest,
    StartBrowserLoginRequest,
    UpdateControllerRequest,
    wire_time,
)
from switch_core.management.sealed_logins import PutSealedLoginRequest
from switch_core.management.service import ManagementService, placement_from
from switch_core.management.workspace_devices import workspace_devices
from switch_core.providers.box_model_logins import model_provider_of
from switch_core.telemetry import emit_safely
from switch_core.telemetry.agents import placement_of
from switch_core.telemetry.ages import age_days
from switch_core.telemetry.people import provider_of

router = APIRouter(route_class=ManagementRoute, tags=["agent management"])
# The routes only a box serves. `mount_gateway_routes` puts the box cluster
# gate ahead of everything else on them, authentication included, so without a
# box cluster they answer as routes that don't exist.
box_router = APIRouter(route_class=ManagementRoute, tags=["agent management"])

Management = Annotated[ManagementService, Depends(get_management)]
Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]
IsAdmin = Annotated[bool, Depends(get_tenant_is_admin)]
Protocol = Annotated[AgentCore, Depends(get_protocol)]
Broker = Annotated[ServiceBroker, Depends(get_service_broker)]
Config = Annotated[SwitchConfig, Depends(get_config)]


def _controller(view: dict[str, Any]) -> dict[str, Any]:
    """`view` with what the caller may do with the machine. Every machine
    these routes return is the caller's own, to rename and remove, but for a
    cloud device, which Switch names and removes (`service.refuse_cloud`);
    removing a revoked one again changes nothing, which `revoked_at` says."""
    yours = view["kind"] != "ec2"
    return {**view, "can_edit": yours, "can_remove": yours}


def _managed_agent(view: dict[str, Any]) -> dict[str, Any]:
    """`view` with what the caller may do with the managed agent: every one
    these routes return is the caller's own, to change or stop managing."""
    return {**view, "can_edit": True, "can_delete": True}


async def revoke_controller_tokens(
    session: AsyncSession, broker: ServiceBroker, *conditions: Any
) -> None:
    """Revoke, now, the service tokens a controller change left orphaned.

    The periodic pass would find them too; this saves the wait. A failure is
    logged by the broker and left queued for that pass.
    """
    await session.commit()
    await broker.revoke_pending(
        session, (ServiceTokenIssuance.principal == "controller", *conditions)
    )


def remote_devices(
    deployment_kind: DeploymentKind, server_url: str | None
) -> dict[str, bool | str | None]:
    """Whether a device other than the one Switch runs on could enroll here,
    and if not, why, in words the person adding one can act on.

    A server Switch Console runs listens where only its own computer reaches
    it, and Console writes its configuration on every start, so there is no
    setting to point anyone at. A public address on the loopback interface
    resolves only on the computer serving it. With no public address there is
    nothing to judge: the caller knows the address it reached Switch at.
    """
    if deployment_kind == "managed_by_console":
        return {
            "supported": False,
            "reason": (
                "This Switch is run by Switch Console, and only the computer it "
                "runs on can reach it, so other devices can't be added. To run "
                "agents on other devices, use Switch Cloud or a Switch they can "
                "reach."
            ),
        }
    if server_url and _names_no_one_address(server_url):
        return {
            "supported": False,
            "reason": (
                f"This Switch's public address is {server_url}, which names no "
                "address another device can connect to. Set GATEWAY_PUBLIC_URL "
                "to an address other devices reach, such as the network IP or "
                "name of the computer it runs on."
            ),
        }
    if server_url and gateway_url_is_loopback(server_url):
        return {
            "supported": False,
            "reason": (
                f"This Switch's public address is {server_url}, which only the "
                "computer it runs on can reach. Set GATEWAY_PUBLIC_URL to an "
                "address other devices reach, such as that computer's network "
                "IP or name."
            ),
        }
    return {"supported": True, "reason": None}


def _names_no_one_address(url: str) -> bool:
    """Whether `url`'s host is the unspecified address (`0.0.0.0`, `::`, or
    another way of writing one, as `url_host_address` reads it): one a server
    binds to listen everywhere, which no device can connect to."""
    address = url_host_address(url)
    return address is not None and address.is_unspecified


@router.post("/enrollment-codes", status_code=201)
async def create_enrollment_code(
    session: Session, user: CurrentUser, management: Management, config: Config
) -> dict[str, Any]:
    """A one-time code, and the agent bridge's public origin a controller
    enrolls against with it (`server_url`, null when `GATEWAY_PUBLIC_URL` is
    not set: the page the owner is on is the gateway, which need not serve the
    agent bridge, so it is no stand-in).

    `remote_devices` says whether another device could enroll here at all.
    The code is issued either way: Switch Console enrolls the SSH hosts it
    sets up with one, whatever that says."""
    code, expires_at = await management.issue_enrollment_code(session, owner_id=user.id)
    server_url = management.settings.server_url
    return {
        "code": code,
        "expires_at": wire_time(expires_at),
        "server_url": server_url,
        "remote_devices": remote_devices(config.deployment_kind, server_url),
    }


@router.get("/controller-release")
async def controller_release(
    user: CurrentUser, management: Management
) -> dict[str, Any]:
    """The release Switch Console installs on an SSH host it sets up the
    standard way, for whoever may ask for an enrollment code. Null with
    `console_standard_host_install` off, or with no release configured:
    Console then installs as it always has."""
    del user  # Signed in, as for an enrollment code; the release names no one.
    settings = management.settings
    release = settings.controller_release
    if release is None or not settings.feature_flags.get(CONSOLE_STANDARD_HOST_INSTALL):
        return {"controller_release": None}
    return {
        "controller_release": {
            "version": release.version,
            "url": release.url,
            "sha256": release.sha256,
        }
    }


@router.post("/controllers", status_code=201)
async def enroll_console(
    body: ConsoleControllerRequest,
    session: Session,
    user: CurrentUser,
    management: Management,
    broker: Broker,
) -> dict[str, str | bool]:
    """Enroll the caller's Switch Console as a controller. `adopted`: it took
    over the caller's device on the same machine, account and data folder, which keeps its
    id and agents, rather than adding another (`Management.create_controller`)."""
    enrolled = await management.create_controller(
        session,
        owner_id=user.id,
        description=ControllerDescription(
            kind=body.kind,
            name=body.name,
            description=body.description,
            platform=body.platform,
            version=body.version,
            device_id=body.device_id,
        ),
        public_key=body.public_key,
    )
    if enrolled.adopted:
        await revoke_controller_tokens(
            session,
            broker,
            ServiceTokenIssuance.controller_id == enrolled.controller.id,
        )
    emit_safely(
        current_telemetry(),
        "device_enrolled",
        {"kind": enrolled.controller.kind, "adopted": enrolled.adopted},
    )
    return {
        "controller_id": enrolled.controller.id,
        "credential": enrolled.credential,
        "adopted": enrolled.adopted,
    }


@router.get("/workspace")
async def list_workspace_devices(
    session: Session,
    user: CurrentUser,
    is_admin: IsAdmin,
    management: Management,
    user_store: Annotated[UserStore, Depends(get_user_store)],
) -> dict[str, list[dict[str, Any]]]:
    """The caller's own devices and the operations sent to them, and the
    workspace's managed agents as the caller may see them: everyone's to an
    admin, their own to anyone else, each naming its owner and what the
    caller may do with it. Console reads the caller's own from the lists
    below."""
    return await workspace_devices(
        session,
        management,
        user_store,
        require_tenant_id(),
        caller_principal(user, is_admin),
        everyones_devices=False,
    )


@router.get("/controllers")
async def list_controllers(
    session: Session, user: CurrentUser, management: Management
) -> list[dict[str, Any]]:
    return [
        _controller(view)
        for view in await management.list_controllers(
            session, require_tenant_id(), user.id
        )
    ]


@router.patch("/controllers/{controller_id}")
async def update_controller(
    controller_id: str,
    body: UpdateControllerRequest,
    session: Session,
    user: CurrentUser,
    management: Management,
) -> dict[str, Any]:
    """Rename the machine and/or change its description."""
    return _controller(
        await management.update_controller(
            session,
            require_tenant_id(),
            user.id,
            controller_id,
            {key: getattr(body, key) for key in body.model_fields_set},
        )
    )


@router.delete("/controllers/{controller_id}")
async def revoke_controller(
    controller_id: str,
    session: Session,
    user: CurrentUser,
    is_admin: IsAdmin,
    management: Management,
    broker: Broker,
) -> dict[str, bool]:
    """Remove the device: its owner's, or anyone's to an admin."""
    removing = await session.get(AgentController, controller_id)
    kind, age = (
        (None, None)
        if removing is None
        else (removing.kind, age_days(removing.created_at))
    )
    await management.remove_controller(
        session,
        require_tenant_id(),
        controller_id,
        owner_id=None if is_admin else user.id,
    )
    if kind is not None:
        emit_safely(
            current_telemetry(), "device_removed", {"kind": kind, "age_days": age}
        )
    await revoke_controller_tokens(
        session, broker, ServiceTokenIssuance.controller_id == controller_id
    )
    return {"ok": True}


@router.get("/controllers/{controller_id}/provider-logins")
async def list_sealed_logins(
    controller_id: str, session: Session, user: CurrentUser, management: Management
) -> list[dict[str, Any]]:
    """The provider logins given to this machine: which, and which revision;
    never what they hold."""
    return await management.list_sealed_logins(
        session, require_tenant_id(), user.id, controller_id
    )


@router.put("/controllers/{controller_id}/provider-logins/{provider}")
async def give_sealed_login(
    controller_id: str,
    provider: str,
    body: PutSealedLoginRequest,
    session: Session,
    user: CurrentUser,
    management: Management,
) -> dict[str, Any]:
    """Give this machine a provider login, sealed to its `public_key` by the
    caller's client. Returns the login and the `provider.login` operation
    whose result says whether the provider signs in with it."""
    given = await management.give_sealed_login(
        session, require_tenant_id(), user.id, controller_id, provider, body.sealed
    )
    model_provider = model_provider_of(provider)
    if model_provider is not None:
        emit_safely(
            current_telemetry(),
            "box_model_login_given",
            {
                "model_provider": model_provider,
                "replaced": given["login"]["revision"] > 1,
            },
        )
        return given
    device = await session.get(AgentController, controller_id)
    emit_safely(
        current_telemetry(),
        "provider_login_given",
        {
            "provider": provider_of(provider),
            "placement": "unknown" if device is None else device.kind,
        },
    )
    return given


@box_router.post("/controllers/{controller_id}/provider-logins/{provider}/check")
async def check_sealed_login(
    controller_id: str,
    provider: str,
    body: PutSealedLoginRequest,
    session: Session,
    user: CurrentUser,
    management: Management,
) -> dict[str, Any]:
    """Have this machine check a provider login sealed to it, without giving it
    the login. Returns the `provider.check_login` operation, whose result is
    the machine's verdict: succeeded when the provider accepts the login,
    failed with `login_rejected` when it refuses it."""
    return await management.check_sealed_login(
        session, require_tenant_id(), user.id, controller_id, provider, body.sealed
    )


@router.post("/controllers/{controller_id}/provider-logins/{provider}/browser")
async def start_browser_login(
    controller_id: str,
    provider: str,
    session: Session,
    user: CurrentUser,
    management: Management,
    body: StartBrowserLoginRequest | None = None,
) -> dict[str, Any]:
    """Have this machine sign the provider in through a browser. Returns the
    `provider.login` operation (`method: "browser"`), whose `progress` names
    the page to open, and whose result says whether the provider signs in.
    For Kiro the body may name the account to sign in with (`kiro`)."""
    return await management.start_browser_login(
        session,
        require_tenant_id(),
        user.id,
        controller_id,
        provider,
        kiro=body.kiro if body is not None else None,
    )


@router.post("/operations/{operation_id}/sign-in-code")
async def give_sign_in_code(
    operation_id: str,
    body: SignInCodeRequest,
    session: Session,
    user: CurrentUser,
    management: Management,
) -> dict[str, bool]:
    """Send a browser sign-in on the caller's machine the code its page showed."""
    await management.give_sign_in_code(
        session, require_tenant_id(), user.id, operation_id, body.code
    )
    return {"ok": True}


@router.delete("/controllers/{controller_id}/provider-logins/{provider}")
async def withdraw_sealed_login(
    controller_id: str,
    provider: str,
    session: Session,
    user: CurrentUser,
    management: Management,
) -> dict[str, bool]:
    await management.withdraw_sealed_login(
        session, require_tenant_id(), user.id, controller_id, provider
    )
    model_provider = model_provider_of(provider)
    if model_provider is not None:
        emit_safely(
            current_telemetry(),
            "box_model_login_removed",
            {"model_provider": model_provider},
        )
    return {"ok": True}


@router.get("/agents")
async def list_managed_agents(
    session: Session, user: CurrentUser, management: Management
) -> list[dict[str, Any]]:
    return [
        _managed_agent(view)
        for view in await management.list_managed_agents(
            session, require_tenant_id(), user.id
        )
    ]


@router.get("/agents/{agent_id}")
async def get_managed_agent(
    agent_id: str, session: Session, user: CurrentUser, management: Management
) -> dict[str, Any]:
    return _managed_agent(
        await management.get_managed_agent(
            session, require_tenant_id(), user.id, agent_id
        )
    )


@router.post("/agents", status_code=201)
async def create_managed_agent(
    body: CreateManagedAgentRequest,
    session: Session,
    user: CurrentUser,
    management: Management,
    protocol: Protocol,
) -> dict[str, Any]:
    from switch_core.management.agent_operations import emit_create_refused
    from switch_core.management.errors import ManagementError

    try:
        created = await management.create_managed_agent(
            session, require_tenant_id(), user.id, body, protocol
        )
    except ManagementError as exc:
        emit_create_refused(exc.code, from_template=False, by_buddy=False)
        raise
    return _managed_agent(created)


@router.put("/agents/{agent_id}")
async def put_managed_agent(
    agent_id: str,
    body: PutManagedAgentRequest,
    session: Session,
    user: CurrentUser,
    management: Management,
    protocol: Protocol,
    broker: Broker,
) -> dict[str, Any]:
    view = await management.put_managed_agent(
        session,
        require_tenant_id(),
        user.id,
        agent_id,
        placement_from(body.controller_id, body.desired_state, body.definition),
        protocol,
    )
    await revoke_controller_tokens(
        session, broker, ServiceTokenIssuance.agent_id == agent_id
    )
    return _managed_agent(view)


@router.patch("/agents/{agent_id}")
async def patch_managed_agent(
    agent_id: str,
    body: PatchManagedAgentRequest,
    session: Session,
    user: CurrentUser,
    management: Management,
    protocol: Protocol,
    broker: Broker,
) -> dict[str, Any]:
    was = await session.scalar(
        select(AgentDefinition.desired_state).where(
            AgentDefinition.agent_id == agent_id
        )
    )
    view = await management.patch_managed_agent(
        session,
        require_tenant_id(),
        user.id,
        agent_id,
        definition=body.definition,
        desired_state=body.desired_state,
        controller_id=body.controller_id,
        controller_id_given="controller_id" in body.model_fields_set,
        protocol=protocol,
        expected_revision=None,
    )
    if body.desired_state is not None and body.desired_state != was:
        emit_safely(
            current_telemetry(),
            "managed_agent_state_changed",
            {
                "desired_state": body.desired_state,
                "placement": await placement_of(session, require_tenant_id(), agent_id),
            },
        )
    await revoke_controller_tokens(
        session, broker, ServiceTokenIssuance.agent_id == agent_id
    )
    return _managed_agent(view)


@router.delete("/agents/{agent_id}")
async def delete_managed_agent(
    agent_id: str,
    session: Session,
    user: CurrentUser,
    is_admin: IsAdmin,
    management: Management,
    broker: Broker,
) -> dict[str, bool]:
    """Stop managing the agent: its owner's, or anyone's to an admin."""
    await management.delete_managed_agent(
        session,
        require_tenant_id(),
        agent_id,
        owner_id=None if is_admin else user.id,
    )
    await revoke_controller_tokens(
        session, broker, ServiceTokenIssuance.agent_id == agent_id
    )
    return {"ok": True}


@router.post("/operations", status_code=201)
async def create_operation(
    body: CreateOperationRequest,
    session: Session,
    user: CurrentUser,
    management: Management,
) -> dict[str, Any]:
    return await management.create_operation(
        session,
        require_tenant_id(),
        user.id,
        controller_id=body.controller_id,
        agent_id=body.agent_id,
        kind=body.kind,
        params=body.params,
    )


@router.get("/operations")
async def list_operations(
    session: Session,
    user: CurrentUser,
    management: Management,
    controller_id: str | None = None,
    full: bool = False,
) -> list[dict[str, Any]]:
    """The caller's operations, newest first. Each result carries its outcome
    and error; `full=true` adds what each operation output."""
    return await management.list_operations(
        session, require_tenant_id(), user.id, controller_id, with_output=full
    )
