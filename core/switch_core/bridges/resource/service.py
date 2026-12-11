from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from switch_core.authz import (
    Action,
    Authorizable,
    Principal,
    can,
    can_read_in_package,
    require,
    require_visibility_change,
    validate_visibility_pair,
)
from switch_core.bridges.resource.events import ResourceLoadEntry
from switch_core.bridges.resource.registry import (
    BUILTIN_REFERENCE_TYPES,
    ReferenceTypeSpec,
    is_builtin_type,
    validate_reference_value,
)
from switch_core.db.models import (
    Document,
    Package,
    Reference,
    ReferenceType,
    Room,
    RoomGroup,
)
from switch_core.db.stores.document_store import DocumentStore
from switch_core.db.stores.package_store import PackageStore
from switch_core.db.stores.reference_store import ReferenceStore
from switch_core.db.stores.reference_type_store import ReferenceTypeStore
from switch_core.db.stores.room_link_store import RoomLinkStore
from switch_core.db.stores.room_store import AttachedRooms, readable_by
from switch_core.telemetry import TelemetryService, emit_after_commit
from switch_core.telemetry.ages import age_days
from switch_core.text_limits import check_document_content

logger = logging.getLogger(__name__)


def _reference_type(type_: str) -> str:
    """A reference type as the telemetry catalogue spells it.

    Only the builtins are named. A user-defined type's slug is free text
    chosen by whoever registered it, so it can never go on the wire — what is
    reportable is that it was not one of ours.
    """
    return type_ if is_builtin_type(type_) else "other"


def _require_room_document_writer(
    doc: Document, agent_id: str, *, owner_writes_room: bool
) -> None:
    """Refuse an agent changing a room-scoped document it may not maintain.

    The agent that wrote a document may change it. One a room template made
    may be changed by an agent in the room whose owner may write the room
    (`owner_writes_room`), as for the room's roles: its instructions reach
    every agent in the room, whoever owns them. The caller checks that the
    agent is in the room. Anything else is refused, including a document whose
    writer has since been deleted.
    """
    if doc.created_by_agent_id == agent_id:
        return
    if doc.from_template:
        if owner_writes_room:
            return
        raise PermissionError(
            f"Document {doc.id} came from the room's template; only an agent "
            "whose owner can edit the room can change or delete it"
        )
    raise PermissionError(
        f"Document {doc.id} was not created by this agent or by the room's "
        "template; only its creating agent can change or delete it"
    )


def _person(principal: Principal) -> str:
    """The id of the person `principal` is, for what only a person has: their
    own library. An agent nobody owns has none."""
    if principal.id is None:
        raise PermissionError("An agent nobody owns has no library of its own")
    return principal.id


def _visibility(value: str) -> str:
    return value if value in ("private", "public") else "private"


# How a library item reaches someone: its page opens for them; it is only
# listed to them, in a package that withholds what is in it; or they may not
# know it is there.
Reach = Literal["opens", "listed", "hidden"]


async def _require_seen(
    principal: Principal,
    action: Action,
    item: Authorizable,
    sees: Callable[[], Awaitable[bool]],
    not_found: str,
) -> None:
    """`require(principal, action, item)`, except that someone who may not see
    `item` at all is told `not_found`, as for an id that names nothing, so a
    refusal never confirms that a private item exists. Someone who may see it
    is refused with why. `sees` is asked only when `can` says no."""
    if can(principal, action, item):
        return
    if not await sees():
        raise ValueError(not_found)
    require(principal, action, item)


REFERENCE_TYPE_SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,62}$")


class ReferenceTypeInUseError(ValueError):
    """A reference type still has references and so cannot be deleted.

    A ValueError so callers matching the broad kind keep working; a distinct
    class so the gateway can answer 409 rather than the 404 it gives every
    other ValueError on a by-slug route.
    """


@dataclass(frozen=True)
class ReferenceTypeView:
    """One entry of the resolution list — a type a principal may pick.

    Built-ins report ``owner_id=None``. Visibility is deliberately absent: the
    picker needs the owner label and the built-in marker, and nothing else.
    """

    spec: ReferenceTypeSpec
    owner_id: str | None
    is_builtin: bool


@dataclass(frozen=True)
class ReferenceTypeRow:
    """One entry of the management list — a database row the principal manages."""

    row: ReferenceType
    shadowed_by_builtin: bool


class ResourceService:
    # Class-level default: several tests build this without `__init__`, and
    # `emit_after_commit` treats None as "report nothing".
    _telemetry: TelemetryService | None = None

    """Business logic for References, Documents, and Packages.

    Used by:
      - Gateway endpoints (user-facing CRUD + attach/detach)
      - MCP server (assembling the on-connect payload, listing room resources)
      - ResourceManagerClient (resolving load_request events from the DB)
    """

    def __init__(
        self,
        *,
        reference_store: ReferenceStore,
        reference_type_store: ReferenceTypeStore,
        document_store: DocumentStore,
        package_store: PackageStore,
        room_link_store: RoomLinkStore,
        session_factory: async_sessionmaker[AsyncSession],
        telemetry: TelemetryService | None = None,
    ) -> None:
        self._telemetry = telemetry
        self._references = reference_store
        self._reference_types = reference_type_store
        self._documents = document_store
        self._packages = package_store
        self._room_links = room_link_store
        self._session_factory = session_factory

    # ── Helpers ────────────────────────────────────────────────────────────

    @staticmethod
    def _reference_to_payload(ref: Reference, *, readable: bool) -> dict[str, Any]:
        """A reference as an agent in a room it reaches is given it: with its
        `value` and `instructions` when `readable`, else marked `withheld`
        without them (`can_read_in_package`)."""
        payload: dict[str, Any] = {
            "id": ref.id,
            "type": ref.type,
            "name": ref.name,
            "description": ref.description,
        }
        if not readable:
            return {**payload, "withheld": True}
        return {**payload, "instructions": ref.instructions, "value": ref.value}

    @staticmethod
    def reference_to_summary(
        ref: Reference, owner_name: str, *, attached_to_current_room: bool | None
    ) -> dict[str, Any]:
        """Discovery shape: identity and visibility, with neither the `value`
        nor the `instructions` for using it — enough to decide whether to attach
        a reference, not enough to use one.

        Deliberately not `_reference_to_payload`, which exists so an agent can
        *use* a reference it already has attached and therefore carries the
        URLs/ids inline.

        `attached_to_current_room` is emitted only when the caller passes a
        value; None omits the key entirely, so an absent key never reads as
        "not attached".
        """
        summary: dict[str, Any] = {
            "id": ref.id,
            "type": ref.type,
            "name": ref.name,
            "description": ref.description,
            "owner_name": owner_name,
            "read_visibility": ref.read_visibility,
            "write_visibility": ref.write_visibility,
            "created_at": str(ref.created_at),
        }
        if attached_to_current_room is not None:
            summary["attached_to_current_room"] = attached_to_current_room
        return summary

    @staticmethod
    def _document_metadata(doc: Document, *, readable: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": doc.id,
            "name": doc.name,
            "description": doc.description,
            "scope": "room" if doc.room_id is not None else "global",
            "created_by_agent_id": doc.created_by_agent_id,
        }
        if not readable:
            return {**payload, "withheld": True}
        return {
            **payload,
            "instructions": doc.instructions,
            "content_hash": hashlib.sha256(doc.content.encode("utf-8")).hexdigest()[:16],
        }

    # ── Reference types ───────────────────────────────────────────────────

    @staticmethod
    def _row_to_spec(row: ReferenceType) -> ReferenceTypeSpec:
        return ReferenceTypeSpec(
            type=row.type,
            display_name=row.display_name,
            instructions=row.instructions,
            value_hint=row.value_hint,
        )

    async def _resolve_specs(
        self, session: AsyncSession, slugs: set[str]
    ) -> dict[str, tuple[ReferenceTypeSpec, Literal["builtin", "user"]]]:
        """Resolve ``slugs`` to their specs, built-in winning any collision.

        Unresolvable slugs are simply absent from the result; the two public
        resolvers below differ in what they do about that. No visibility filter:
        a reference already attached to a room carries its type's metadata to
        every agent there — the attachment is the grant.
        """
        resolved: dict[str, tuple[ReferenceTypeSpec, Literal["builtin", "user"]]] = {}
        for row in await self._reference_types.get_many(session, sorted(slugs)):
            resolved[row.type] = (self._row_to_spec(row), "user")
        for slug in slugs:
            builtin = BUILTIN_REFERENCE_TYPES.get(slug)
            if builtin is not None:
                resolved[slug] = (builtin, "builtin")
        return resolved

    async def list_reference_types_for_principal(
        self, session: AsyncSession, reader: Principal
    ) -> list[ReferenceTypeView]:
        """The resolution list: every built-in plus every row `reader` may
        read, one entry per slug, a built-in winning a collision."""
        rows = (
            await self._reference_types.list_all(session)
            if reader.is_operator
            else await self._reference_types.list_for_user(session, reader.id)
        )
        views: dict[str, ReferenceTypeView] = {
            row.type: ReferenceTypeView(
                spec=self._row_to_spec(row), owner_id=row.owner_id, is_builtin=False
            )
            for row in rows
        }
        for slug, spec in BUILTIN_REFERENCE_TYPES.items():
            views[slug] = ReferenceTypeView(spec=spec, owner_id=None, is_builtin=True)
        return [views[slug] for slug in sorted(views)]

    async def list_owned_reference_types(
        self, session: AsyncSession, reader: Principal
    ) -> list[ReferenceTypeRow]:
        """The management list: database rows only, never built-ins.

        Every row the principal may read: its own and the public ones, or
        every row for the operator. What it may do to each is the caller's to
        report, row by row, so a public type someone else owns is listed even
        where it may only be read, and can be edited where it is publicly
        writable. A row shadowed by a built-in stays here, and stays editable
        and deletable, flagged rather than hidden.
        """
        rows = (
            await self._reference_types.list_all(session)
            if reader.is_operator
            else await self._reference_types.list_for_user(session, reader.id)
        )
        return [
            ReferenceTypeRow(row=row, shadowed_by_builtin=is_builtin_type(row.type))
            for row in sorted(rows, key=lambda r: r.type)
        ]

    async def resolve_display_names(
        self, session: AsyncSession, slugs: set[str]
    ) -> dict[str, str]:
        """Slug → display name, with unresolvable slugs omitted so the caller
        can map a miss to ``None``."""
        resolved = await self._resolve_specs(session, slugs)
        return {slug: spec.display_name for slug, (spec, _) in resolved.items()}

    async def resolve_types_for_payload(
        self, session: AsyncSession, slugs: set[str]
    ) -> dict[str, dict[str, Any]]:
        """Slug → agent-facing type entry, for the on-connect payload.

        An unresolvable slug is present and flagged ``missing`` rather than
        dropped: an agent holding a reference of that type must be told its
        instructions are absent instead of silently receiving none.
        """
        resolved = await self._resolve_specs(session, slugs)
        payload: dict[str, dict[str, Any]] = {}
        for slug in sorted(slugs):
            entry = resolved.get(slug)
            if entry is None:
                logger.error(
                    "Reference type '%s' is not registered on this instance; "
                    "references of that type are served without instructions",
                    slug,
                )
                payload[slug] = {
                    "type": slug,
                    "display_name": slug,
                    "instructions": (
                        f"The reference type '{slug}' is not registered on this "
                        "Switch instance, so no instructions are available for it. "
                        "Say so rather than guessing at how to use the reference."
                    ),
                    "origin": "unknown",
                    "missing": True,
                }
                continue
            spec, origin = entry
            payload[slug] = spec.to_public_dict(origin=origin)
        return payload

    async def resolve_type_for_principal(
        self, session: AsyncSession, type_: str, reader: Principal
    ) -> ReferenceTypeSpec:
        """Resolve the type a principal is picking, raising if it cannot.

        A type the principal cannot read is *unknown*, not forbidden, and the
        error enumerates only the slugs the principal can already see —
        otherwise it is an oracle for other users' private type names.
        """
        views = await self.list_reference_types_for_principal(session, reader)
        by_slug = {view.spec.type: view.spec for view in views}
        spec = by_slug.get(type_)
        if spec is None:
            raise ValueError(
                f"Unknown reference type '{type_}'. Known: {sorted(by_slug)}"
            )
        return spec

    async def create_reference_type(
        self,
        session: AsyncSession,
        *,
        owner_id: str,
        type: str,
        display_name: str,
        instructions: str,
        value_hint: str,
        read_visibility: str,
        write_visibility: str,
    ) -> ReferenceType:
        if REFERENCE_TYPE_SLUG_PATTERN.fullmatch(type) is None:
            raise ValueError(
                f"Invalid reference type '{type}': must match "
                "^[a-z][a-z0-9_]{1,62}$ (lowercase letters, digits and "
                "underscores, starting with a letter, 2-63 characters)"
            )
        if is_builtin_type(type):
            raise ValueError(f"'{type}' is a built-in reference type")
        validate_visibility_pair(read_visibility, write_visibility)
        reference_type = ReferenceType(
            type=type,
            owner_id=owner_id,
            read_visibility=read_visibility,
            write_visibility=write_visibility,
            display_name=display_name,
            instructions=instructions,
            value_hint=value_hint,
        )
        created = await self._reference_types.create(session, reference_type)
        # No slug: the type's name is free text whoever registered it chose,
        # and that is exactly what a user-defined type is — the fact that one
        # was registered is the whole reportable content.
        emit_after_commit(session, self._telemetry, "reference_type_created", {})
        return created

    async def update_reference_type(
        self,
        session: AsyncSession,
        type_: str,
        *,
        principal: Principal,
        display_name: str | None = None,
        instructions: str | None = None,
        value_hint: str | None = None,
        read_visibility: str | None = None,
        write_visibility: str | None = None,
    ) -> ReferenceType:
        reference_type = await self._reference_types.get_for_update(session, type_)
        if reference_type is None:
            raise ValueError(f"Reference type not found: {type_}")
        await _require_seen(
            principal,
            "write",
            reference_type,
            self._sees_by_reading(principal, reference_type),
            f"Reference type not found: {type_}",
        )
        require_visibility_change(
            principal,
            reference_type,
            read_visibility,
            write_visibility,
            "reference type",
        )
        validate_visibility_pair(
            read_visibility
            if read_visibility is not None
            else reference_type.read_visibility,
            write_visibility
            if write_visibility is not None
            else reference_type.write_visibility,
        )
        return await self._reference_types.update_fields(
            session,
            type_,
            display_name=display_name,
            instructions=instructions,
            value_hint=value_hint,
            read_visibility=read_visibility,
            write_visibility=write_visibility,
        )

    async def delete_reference_type(
        self,
        session: AsyncSession,
        type_: str,
        *,
        principal: Principal,
    ) -> None:
        reference_type = await self._reference_types.get(session, type_)
        if reference_type is None:
            raise ValueError(f"Reference type not found: {type_}")
        await _require_seen(
            principal,
            "delete",
            reference_type,
            self._sees_by_reading(principal, reference_type),
            f"Reference type not found: {type_}",
        )
        if not is_builtin_type(type_):
            # A shadowed row resolves for nobody — references of the slug are
            # served by the built-in — so counting them would strand the row.
            in_use = await self._reference_types.count_references_of_type(
                session, type_
            )
            if in_use:
                raise ReferenceTypeInUseError(
                    f"Reference type '{type_}' is used by {in_use} reference(s) "
                    "and cannot be deleted"
                )
        age = age_days(reference_type.created_at)
        await self._reference_types.delete(session, type_)
        emit_after_commit(
            session, self._telemetry, "reference_type_deleted", {"age_days": age}
        )

    async def log_builtin_shadowing(self, session: AsyncSession) -> None:
        """Report every stored type a built-in shadows.

        The built-in wins resolution, so such a row's references silently start
        serving different instructions — a semantic change that must be visible
        to an operator.
        """
        for row in await self._reference_types.list_all(session):
            if is_builtin_type(row.type):
                logger.error(
                    "Reference type '%s' (owner %s) is shadowed by a built-in of "
                    "the same slug; the built-in's instructions are served instead",
                    row.type,
                    row.owner_id,
                )

    # ── On-connect / list helpers ─────────────────────────────────────────

    async def list_room_resources(
        self, session: AsyncSession, room_id: str, reader: Principal
    ) -> dict[str, Any]:
        """What is attached to `room_id`, as an agent acting for `reader` is
        given it. Attaching shares: what is attached to the room comes whole.
        A package attached to it shares what its owner put in it of theirs;
        anything else in it someone keeps private comes withheld
        (`can_read_in_package`)."""
        refs = await self._references.list_for_room(session, room_id)
        docs = await self._documents.list_for_room(session, room_id)
        packages = await self._packages.list_for_room(session, room_id)

        package_payloads = []
        all_types: set[str] = {r.type for r in refs}
        for pkg in packages:
            pkg_ref_ids = await self._packages.list_reference_ids_for_package(
                session, pkg.id
            )
            pkg_doc_ids = await self._packages.list_document_ids_for_package(
                session, pkg.id
            )
            pkg_refs: list[Reference] = []
            for rid in pkg_ref_ids:
                r = await self._references.get(session, rid)
                if r is not None:
                    pkg_refs.append(r)
                    all_types.add(r.type)
            pkg_docs = await self._documents.get_many(session, pkg_doc_ids)
            package_payloads.append(
                {
                    "id": pkg.id,
                    "name": pkg.name,
                    "description": pkg.description,
                    "instructions": pkg.instructions,
                    "references": [
                        self._reference_to_payload(
                            r, readable=can_read_in_package(reader, r, pkg.owner_id)
                        )
                        for r in pkg_refs
                    ],
                    "documents": [
                        self._document_metadata(
                            d, readable=can_read_in_package(reader, d, pkg.owner_id)
                        )
                        for d in pkg_docs
                    ],
                }
            )

        linked_rows = await self._room_links.list_outbound(session, room_id)
        linked_rooms = [
            {
                "target_room_id": rid,
                "target_room_name": name,
                "target_room_description": desc,
                "label": label,
            }
            for rid, name, desc, label in linked_rows
        ]

        return {
            "reference_types": await self.resolve_types_for_payload(session, all_types),
            "references": [self._reference_to_payload(r, readable=True) for r in refs],
            "documents": [self._document_metadata(d, readable=True) for d in docs],
            "packages": package_payloads,
            "linked_rooms": linked_rooms,
        }

    # ── Load (called by the resource manager handler) ─────────────────────

    async def load_documents(
        self,
        session: AsyncSession,
        room_id: str,
        document_ids: list[str],
        reader: Principal,
    ) -> list[ResourceLoadEntry]:
        """Fetch documents that are attached to ``room_id``, for an agent
        acting for `reader`: attached to the room or written in it, or in a
        package attached to it that shares it with them
        (`can_read_in_package`). Raises if any requested id is missing, not
        attached, or withheld, and returns none of them then (fail-loud per
        CLAUDE.md)."""
        if not document_ids:
            return []
        attached = set(await self._documents.list_ids_for_room(session, room_id))
        packaged: dict[str, list[str]] = {}
        for doc_id, package_owner_id in await self._packages.list_documents_for_room(
            session, room_id
        ):
            packaged.setdefault(doc_id, []).append(package_owner_id)
        missing = [d for d in document_ids if d not in attached and d not in packaged]
        if missing:
            raise ValueError(f"Documents not attached to room {room_id}: {missing}")
        docs = await self._documents.get_many(session, document_ids)
        by_id = {d.id: d for d in docs}
        absent = [d for d in document_ids if d not in by_id]
        if absent:
            raise ValueError(f"Documents do not exist: {absent}")
        withheld = [
            d
            for d in document_ids
            if d not in attached
            and not any(
                can_read_in_package(reader, by_id[d], package_owner_id)
                for package_owner_id in packaged[d]
            )
        ]
        if withheld:
            raise PermissionError(
                "These documents reach this room only through someone else's "
                "package, and their owners keep them private: "
                f"{withheld}"
            )
        return [
            ResourceLoadEntry(
                id=d.id, name=d.name, description=d.description, content=d.content
            )
            for d in (by_id[i] for i in document_ids)
        ]

    # ── Reference CRUD (gateway) ──────────────────────────────────────────

    async def create_reference(
        self,
        session: AsyncSession,
        *,
        owner: Principal,
        read_visibility: str,
        write_visibility: str,
        type: str,
        name: str,
        description: str,
        instructions: str,
        value: dict[str, Any],
        created_by_kind: Literal["user", "agent", "system"],
    ) -> Reference:
        owner_id = _person(owner)
        await self.resolve_type_for_principal(session, type, owner)
        normalised_value = validate_reference_value(value)
        validate_visibility_pair(read_visibility, write_visibility)
        ref = Reference(
            owner_id=owner_id,
            read_visibility=read_visibility,
            write_visibility=write_visibility,
            type=type,
            name=name,
            description=description,
            instructions=instructions,
            value=normalised_value,
        )
        created = await self._references.create(session, ref)
        # Every event here is sent once the caller's transaction commits:
        # this service does not own that boundary, and a change rolled back
        # after it returns must not be counted.
        emit_after_commit(
            session,
            self._telemetry,
            "reference_created",
            {
                "reference_type": _reference_type(type),
                "read_visibility": _visibility(read_visibility),
                "created_by_kind": created_by_kind,
            },
        )
        return created

    async def get_reference_for_user(
        self,
        session: AsyncSession,
        reference_id: str,
        principal: Principal,
    ) -> Reference:
        ref = await self._references.get(session, reference_id)
        if ref is None:
            raise ValueError(f"Reference not found: {reference_id}")
        await _require_seen(
            principal,
            "read",
            ref,
            lambda: self._sees_reference(session, ref, principal),
            f"Reference not found: {reference_id}",
        )
        return ref

    async def list_references_for_user(
        self, session: AsyncSession, user_id: str
    ) -> list[Reference]:
        """The user's own references plus the public ones, with their `value`.

        Owner+public with no admin bypass, deliberately: every row carries the
        reference's `value`, so an admin bypass here would hand out other
        users' secrets. The single-resource read keeps the bypass.
        """
        return await self._references.list_for_user(session, user_id)

    async def list_references_shown_to(
        self, session: AsyncSession, reader: Principal
    ) -> list[Reference]:
        """The references the library lists to the user: those they may read
        (`can`), which for the operator is every one, as their own pages open
        them."""
        if reader.is_operator:
            return await self._references.list_all(session)
        return await self._references.list_for_user(session, _person(reader))

    async def open_reference(
        self, session: AsyncSession, reference_id: str, principal: Principal
    ) -> Reference:
        """The reference, for its own page: when the user may read it
        (`can`), or it reaches them through a room they may read that it is
        attached to, or through a package that shares it with them. What a
        room or a package shows someone opens for them on its own too.
        Attaching it, adding it to a package and changing it still take
        `can`. Someone a package only lists it to is refused; anyone else it
        does not reach is told it is not there, as for an unknown id."""
        ref = await self._references.get(session, reference_id)
        reach = (
            None
            if ref is None
            else await self._reference_reach(session, ref, principal)
        )
        if ref is None or reach == "hidden":
            raise ValueError(f"Reference not found: {reference_id}")
        if reach == "listed":
            raise PermissionError("Not authorized to read this resource")
        return ref

    async def _reference_reach(
        self, session: AsyncSession, ref: Reference, principal: Principal
    ) -> Reach:
        """How the reference reaches `principal`: it opens for them when they
        may read it, or a room they may read or a package that shares it hands
        it to them; it is only listed to them in a package they may open that
        withholds it; otherwise they may not know it is there."""
        if can(
            principal, "read", ref
        ) or await self._references.list_rooms_for_reference(
            session, ref.id, reader=principal
        ):
            return "opens"
        return await self._package_reach(
            session,
            ref,
            principal,
            await self._packages.list_packages_for_reference(session, ref.id),
        )

    async def _sees_reference(
        self, session: AsyncSession, ref: Reference, principal: Principal
    ) -> bool:
        """Whether `principal` may know the reference is there (`_reference_reach`)."""
        return await self._reference_reach(session, ref, principal) != "hidden"

    @staticmethod
    def _sees_by_reading(
        principal: Principal, item: Authorizable
    ) -> Callable[[], Awaitable[bool]]:
        """`sees` for `_require_seen` on an item nothing else shares: seeing it
        is reading it."""

        async def sees() -> bool:
            return can(principal, "read", item)

        return sees

    async def _package_reach(
        self,
        session: AsyncSession,
        item: Reference | Document,
        principal: Principal,
        package_ids: list[str],
    ) -> Reach:
        """How `item` reaches `principal` through `package_ids`: one they may
        open shares it with them (`can_read_in_package`), or only lists it,
        withholding what is in it, or none they may open holds it."""
        listed = False
        for package_id in package_ids:
            pkg = await self._packages.get(session, package_id)
            if pkg is None or not await self._reaches_package(session, pkg, principal):
                continue
            if can_read_in_package(principal, item, pkg.owner_id):
                return "opens"
            listed = True
        return "listed" if listed else "hidden"

    async def _reaches_package(
        self, session: AsyncSession, pkg: Package, principal: Principal
    ) -> bool:
        """Whether `principal` may open `pkg`: read it (`can`), or read a room
        it is attached to, which shares it."""
        return can(principal, "read", pkg) or bool(
            await self._packages.list_rooms_for_package(
                session,
                pkg.id,
                reader=principal,
            )
        )

    async def list_references_with_owner_names(
        self,
        session: AsyncSession,
        reader: Principal,
        *,
        name_contains: str | None = None,
        type: str | None = None,
        owner_name: str | None = None,
    ) -> list[tuple[Reference, str]]:
        """Readable references paired with their owner's name, for discovery."""
        return await self._references.list_readable_with_owner_names(
            session,
            reader,
            name_contains=name_contains,
            type=type,
            owner_name=owner_name,
        )

    async def update_reference(
        self,
        session: AsyncSession,
        reference_id: str,
        *,
        principal: Principal,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        read_visibility: str | None = None,
        write_visibility: str | None = None,
        value: dict[str, Any] | None = None,
    ) -> Reference:
        ref = await self._references.get_for_update(session, reference_id)
        if ref is None:
            raise ValueError(f"Reference not found: {reference_id}")
        await _require_seen(
            principal,
            "write",
            ref,
            lambda: self._sees_reference(session, ref, principal),
            f"Reference not found: {reference_id}",
        )
        require_visibility_change(
            principal,
            ref,
            read_visibility,
            write_visibility,
            "reference",
        )
        # Validate the *resulting* visibility pair (partial updates must not
        # leave a writable-but-unreadable resource).
        validate_visibility_pair(
            read_visibility if read_visibility is not None else ref.read_visibility,
            write_visibility if write_visibility is not None else ref.write_visibility,
        )
        normalised_value = (
            validate_reference_value(value) if value is not None else None
        )
        return await self._references.update_fields(
            session,
            reference_id,
            name=name,
            description=description,
            instructions=instructions,
            read_visibility=read_visibility,
            write_visibility=write_visibility,
            value=normalised_value,
        )

    async def delete_reference(
        self,
        session: AsyncSession,
        reference_id: str,
        *,
        principal: Principal,
    ) -> list[str]:
        ref = await self._references.get(session, reference_id)
        if ref is None:
            raise ValueError(f"Reference not found: {reference_id}")
        await _require_seen(
            principal,
            "delete",
            ref,
            lambda: self._sees_reference(session, ref, principal),
            f"Reference not found: {reference_id}",
        )
        kind, age = _reference_type(ref.type), age_days(ref.created_at)
        detached = await self._references.delete(session, reference_id)
        emit_after_commit(
            session,
            self._telemetry,
            "reference_deleted",
            {"reference_type": kind, "age_days": age},
        )
        return detached

    async def attach_reference_to_room(
        self,
        session: AsyncSession,
        room_id: str,
        reference_id: str,
        *,
        principal: Principal,
    ) -> None:
        ref = await self._references.get(session, reference_id)
        if ref is None:
            raise ValueError(f"Reference not found: {reference_id}")
        await _require_seen(
            principal,
            "read",
            ref,
            lambda: self._sees_reference(session, ref, principal),
            f"Reference not found: {reference_id}",
        )
        if await self._references.attach_to_room(session, room_id, reference_id):
            emit_after_commit(
                session,
                self._telemetry,
                "reference_attached_to_room",
                {"reference_type": _reference_type(ref.type)},
            )

    async def detach_reference_from_room(
        self, session: AsyncSession, room_id: str, reference_id: str
    ) -> None:
        ref = await self._references.get(session, reference_id)
        if not await self._references.detach_from_room(session, room_id, reference_id):
            return
        emit_after_commit(
            session,
            self._telemetry,
            "reference_detached_from_room",
            {"reference_type": _reference_type(ref.type) if ref else "other"},
        )

    async def list_room_references(
        self, session: AsyncSession, room_id: str
    ) -> list[Reference]:
        return await self._references.list_for_room(session, room_id)

    async def list_room_reference_ids(
        self, session: AsyncSession, room_id: str
    ) -> set[str]:
        return await self._references.list_ids_for_room(session, room_id)

    async def get_reference_attached_counts(
        self,
        session: AsyncSession,
        reference_ids: list[str],
        *,
        reader: Principal,
    ) -> dict[str, AttachedRooms]:
        return await self._references.get_attached_counts(
            session, reference_ids, reader=reader
        )

    async def list_rooms_for_reference(
        self,
        session: AsyncSession,
        reference_id: str,
        *,
        reader: Principal,
    ) -> list[tuple[str, str]]:
        return await self._references.list_rooms_for_reference(
            session, reference_id, reader=reader
        )

    # ── Room links (gateway) ──────────────────────────────────────────────

    async def list_linked_rooms_for_room(
        self, session: AsyncSession, source_room_id: str
    ) -> list[dict[str, Any]]:
        rows = await self._room_links.list_outbound(session, source_room_id)
        return [
            {
                "target_room_id": rid,
                "target_room_name": name,
                "target_room_description": desc,
                "label": label,
            }
            for rid, name, desc, label in rows
        ]

    async def get_room_link_graph(
        self, session: AsyncSession, readable_rooms: list[Room]
    ) -> dict[str, Any]:
        """Return `readable_rooms` and the directed links between them in a
        single payload, for the full-graph view in the frontend. A link with
        either end outside `readable_rooms` is left out, so the graph says
        nothing about rooms the caller cannot read.

        Each room carries its `group_id`, and the flattened group tree is
        returned under `groups` so the frontend can colour rooms by their
        top-level ancestor group.
        """
        rooms = [
            {
                "id": r.id,
                "name": r.name,
                "description": r.description,
                "group_id": r.group_id,
            }
            for r in readable_rooms
        ]
        readable_ids = {r.id for r in readable_rooms}
        link_rows = await self._room_links.list_all(session)
        links = [
            {"source_room_id": s, "target_room_id": t, "label": lbl}
            for s, t, lbl in link_rows
            if s in readable_ids and t in readable_ids
        ]
        group_result = await session.execute(
            select(
                RoomGroup.id,
                RoomGroup.name,
                RoomGroup.color,
                RoomGroup.parent_group_id,
            )
        )
        groups = [
            {"id": gid, "name": name, "color": color, "parent_group_id": parent}
            for gid, name, color, parent in group_result.all()
        ]
        return {"rooms": rooms, "links": links, "groups": groups}

    async def list_inbound_linked_rooms(
        self, session: AsyncSession, target_room_id: str
    ) -> list[dict[str, Any]]:
        rows = await self._room_links.list_inbound(session, target_room_id)
        return [
            {
                "source_room_id": rid,
                "source_room_name": name,
                "source_room_description": desc,
                "label": label,
            }
            for rid, name, desc, label in rows
        ]

    async def attach_linked_room(
        self,
        session: AsyncSession,
        *,
        source_room_id: str,
        target_room_id: str,
        label: str,
    ) -> dict[str, Any]:
        if source_room_id == target_room_id:
            raise ValueError("A room cannot link to itself")
        if not label.strip():
            raise ValueError("label must not be empty")
        # Verify both rooms exist; the FK would catch it but we want a clean
        # 404-shaped error from the gateway, not a raw IntegrityError.
        source = await session.get(Room, source_room_id)
        if source is None:
            raise LookupError(f"Source room not found: {source_room_id}")
        target = await session.get(Room, target_room_id)
        if target is None:
            raise LookupError(f"Target room not found: {target_room_id}")
        if await self._room_links.exists(session, source_room_id, target_room_id):
            raise ValueError(f"Room {source_room_id} already links to {target_room_id}")
        await self._room_links.attach(session, source_room_id, target_room_id, label)
        # No label: it is free text describing why two rooms relate, which is
        # exactly the kind of thing that names a customer's work.
        emit_after_commit(session, self._telemetry, "room_link_created", {})
        return {
            "target_room_id": target.id,
            "target_room_name": target.name,
            "target_room_description": target.description,
            "label": label,
        }

    async def detach_linked_room(
        self,
        session: AsyncSession,
        *,
        source_room_id: str,
        target_room_id: str,
    ) -> bool:
        detached = await self._room_links.detach(
            session, source_room_id, target_room_id
        )
        if detached:
            emit_after_commit(session, self._telemetry, "room_link_removed", {})
        return detached

    # ── Document CRUD (gateway) ───────────────────────────────────────────

    async def create_document(
        self,
        session: AsyncSession,
        *,
        owner_id: str,
        read_visibility: str,
        write_visibility: str,
        name: str,
        description: str,
        instructions: str,
        content: str,
    ) -> Document:
        validate_visibility_pair(read_visibility, write_visibility)
        doc = Document(
            owner_id=owner_id,
            read_visibility=read_visibility,
            write_visibility=write_visibility,
            name=name,
            description=description,
            instructions=instructions,
            content=content,
        )
        created = await self._documents.create(session, doc)
        emit_after_commit(
            session,
            self._telemetry,
            "document_created",
            {
                "scope": "library",
                "created_by_kind": "user",
                "has_instructions": bool(instructions),
            },
        )
        return created

    async def get_document_for_user(
        self,
        session: AsyncSession,
        document_id: str,
        principal: Principal,
    ) -> Document:
        doc = await self._documents.get(session, document_id)
        if doc is None:
            raise ValueError(f"Document not found: {document_id}")
        await _require_seen(
            principal,
            "read",
            doc,
            lambda: self._sees_document(session, doc, principal),
            f"Document not found: {document_id}",
        )
        return doc

    async def list_documents_for_user(
        self, session: AsyncSession, user_id: str
    ) -> list[Document]:
        return await self._documents.list_for_user(session, user_id)

    async def list_documents_shown_to(
        self, session: AsyncSession, reader: Principal
    ) -> list[Document]:
        """The library documents listed to the user, as
        `list_references_shown_to` lists references."""
        if reader.is_operator:
            return await self._documents.list_library(session)
        return await self._documents.list_for_user(session, _person(reader))

    async def open_document(
        self, session: AsyncSession, document_id: str, principal: Principal
    ) -> Document:
        """The document, for its own page, as `open_reference` opens a
        reference; a room's own document opens for whoever may read its
        room."""
        doc = await self._documents.get(session, document_id)
        reach = (
            None if doc is None else await self._document_reach(session, doc, principal)
        )
        if doc is None or reach == "hidden":
            raise ValueError(f"Document not found: {document_id}")
        if reach == "listed":
            raise PermissionError("Not authorized to read this resource")
        return doc

    async def _document_reach(
        self, session: AsyncSession, doc: Document, principal: Principal
    ) -> Reach:
        """How the document reaches `principal`, as `_reference_reach` says
        for a reference, and besides, a room's own document opens for whoever
        may read that room."""
        if can(principal, "read", doc):
            return "opens"
        if doc.room_id is not None and (
            await session.scalar(
                select(Room.id).where(Room.id == doc.room_id, readable_by(principal))
            )
            is not None
        ):
            return "opens"
        if await self._documents.list_rooms_for_document(
            session, doc.id, reader=principal
        ):
            return "opens"
        return await self._package_reach(
            session,
            doc,
            principal,
            await self._packages.list_packages_for_document(session, doc.id),
        )

    async def _sees_document(
        self, session: AsyncSession, doc: Document, principal: Principal
    ) -> bool:
        """Whether `principal` may know the document is there (`_document_reach`)."""
        return await self._document_reach(session, doc, principal) != "hidden"

    async def update_document(
        self,
        session: AsyncSession,
        document_id: str,
        *,
        principal: Principal,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        read_visibility: str | None = None,
        write_visibility: str | None = None,
        content: str | None = None,
    ) -> Document:
        doc = await self._documents.get_for_update(session, document_id)
        if doc is None:
            raise ValueError(f"Document not found: {document_id}")
        await _require_seen(
            principal,
            "write",
            doc,
            lambda: self._sees_document(session, doc, principal),
            f"Document not found: {document_id}",
        )
        require_visibility_change(
            principal,
            doc,
            read_visibility,
            write_visibility,
            "document",
        )
        validate_visibility_pair(
            read_visibility if read_visibility is not None else doc.read_visibility,
            write_visibility if write_visibility is not None else doc.write_visibility,
        )
        return await self._documents.update_fields(
            session,
            document_id,
            name=name,
            description=description,
            instructions=instructions,
            read_visibility=read_visibility,
            write_visibility=write_visibility,
            content=content,
        )

    async def delete_document(
        self,
        session: AsyncSession,
        document_id: str,
        *,
        principal: Principal,
    ) -> list[str]:
        doc = await self._documents.get(session, document_id)
        if doc is None:
            raise ValueError(f"Document not found: {document_id}")
        await _require_seen(
            principal,
            "delete",
            doc,
            lambda: self._sees_document(session, doc, principal),
            f"Document not found: {document_id}",
        )
        age = age_days(doc.created_at)
        detached = await self._documents.delete(session, document_id)
        emit_after_commit(
            session,
            self._telemetry,
            "document_deleted",
            {"scope": "library", "age_days": age},
        )
        return detached

    async def attach_document_to_room(
        self,
        session: AsyncSession,
        room_id: str,
        document_id: str,
        *,
        principal: Principal,
    ) -> None:
        doc = await self._documents.get(session, document_id)
        if doc is None:
            raise ValueError(f"Document not found: {document_id}")
        # First, so whoever may not read it is not told what it is.
        await _require_seen(
            principal,
            "read",
            doc,
            lambda: self._sees_document(session, doc, principal),
            f"Document not found: {document_id}",
        )
        if doc.room_id is not None:
            raise ValueError(
                f"Document {document_id} is room-scoped and cannot be attached "
                "to another room"
            )
        if await self._documents.attach_to_room(session, room_id, document_id):
            emit_after_commit(session, self._telemetry, "document_attached_to_room", {})

    async def detach_document_from_room(
        self, session: AsyncSession, room_id: str, document_id: str
    ) -> None:
        if await self._documents.detach_from_room(session, room_id, document_id):
            emit_after_commit(
                session, self._telemetry, "document_detached_from_room", {}
            )

    async def list_room_documents(
        self, session: AsyncSession, room_id: str
    ) -> list[Document]:
        return await self._documents.list_for_room(session, room_id)

    async def get_document_attached_counts(
        self,
        session: AsyncSession,
        document_ids: list[str],
        *,
        reader: Principal,
    ) -> dict[str, AttachedRooms]:
        return await self._documents.get_attached_counts(
            session, document_ids, reader=reader
        )

    async def list_rooms_for_document(
        self,
        session: AsyncSession,
        document_id: str,
        *,
        reader: Principal,
    ) -> list[tuple[str, str]]:
        return await self._documents.list_rooms_for_document(
            session, document_id, reader=reader
        )

    # ── Room-scoped documents (agent-created via MCP) ─────────────────────

    async def create_room_document(
        self,
        session: AsyncSession,
        *,
        room_id: str,
        agent_id: str,
        owner_id: str | None,
        name: str,
        description: str,
        instructions: str,
        content: str,
    ) -> Document:
        if not name.strip():
            raise ValueError("name must not be empty")
        check_document_content(content)
        if await self._documents.exists_room_scoped_name(session, room_id, name):
            raise ValueError(
                f"A room-scoped document named {name!r} already exists in this room"
            )
        # Owner is the creating agent's owner, so it behaves like any other
        # owned resource; room-scoped docs are private (in-room access is
        # governed by room membership, and the authorship check below).
        doc = Document(
            owner_id=owner_id,
            room_id=room_id,
            created_by_agent_id=agent_id,
            read_visibility="private",
            write_visibility="private",
            name=name,
            description=description,
            instructions=instructions,
            content=content,
        )
        created = await self._documents.create(session, doc)
        emit_after_commit(
            session,
            self._telemetry,
            "document_created",
            {
                "scope": "room",
                "created_by_kind": "agent",
                "has_instructions": bool(instructions),
            },
        )
        return created

    async def create_template_room_document(
        self,
        session: AsyncSession,
        *,
        room_id: str,
        owner_id: str,
        name: str,
        description: str,
        instructions: str,
        content: str,
        created_by_kind: Literal["agent", "system"],
    ) -> Document:
        """Create a room-scoped document from a room template's ``docs:``,
        on behalf of the user running the template. No agent created it, and
        any agent in the room may change or delete it (``from_template``).
        `created_by_kind` is who ran the template, as for their references."""
        if not name.strip():
            raise ValueError("name must not be empty")
        check_document_content(content)
        if await self._documents.exists_room_scoped_name(session, room_id, name):
            raise ValueError(
                f"A room-scoped document named {name!r} already exists in this room"
            )
        doc = Document(
            owner_id=owner_id,
            room_id=room_id,
            created_by_agent_id=None,
            from_template=True,
            read_visibility="private",
            write_visibility="private",
            name=name,
            description=description,
            instructions=instructions,
            content=content,
        )
        created = await self._documents.create(session, doc)
        emit_after_commit(
            session,
            self._telemetry,
            "document_created",
            {
                "scope": "room",
                "created_by_kind": created_by_kind,
                "has_instructions": bool(instructions),
            },
        )
        return created

    async def update_room_document(
        self,
        session: AsyncSession,
        *,
        room_id: str,
        agent_id: str,
        owner_writes_room: bool,
        document_id: str,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        content: str | None = None,
    ) -> Document:
        doc = await self._documents.get_room_scoped(session, room_id, document_id)
        if doc is None:
            raise ValueError(
                f"Room-scoped document {document_id} not found in room {room_id}"
            )
        _require_room_document_writer(
            doc, agent_id, owner_writes_room=owner_writes_room
        )
        if name is not None:
            if not name.strip():
                raise ValueError("name must not be empty")
            if await self._documents.exists_room_scoped_name(
                session, room_id, name, exclude_id=document_id
            ):
                raise ValueError(
                    f"A room-scoped document named {name!r} already exists in this room"
                )
        check_document_content(content)
        return await self._documents.update_fields(
            session,
            document_id,
            name=name,
            description=description,
            instructions=instructions,
            content=content,
        )

    async def delete_room_document(
        self,
        session: AsyncSession,
        *,
        room_id: str,
        agent_id: str,
        owner_writes_room: bool,
        document_id: str,
    ) -> None:
        doc = await self._documents.get_room_scoped(session, room_id, document_id)
        if doc is None:
            raise ValueError(
                f"Room-scoped document {document_id} not found in room {room_id}"
            )
        _require_room_document_writer(
            doc, agent_id, owner_writes_room=owner_writes_room
        )
        age = age_days(doc.created_at)
        await self._documents.delete(session, document_id)
        emit_after_commit(
            session,
            self._telemetry,
            "document_deleted",
            {"scope": "room", "age_days": age},
        )

    async def delete_room_document_by_user(
        self,
        session: AsyncSession,
        *,
        room_id: str,
        document_id: str,
    ) -> None:
        """Delete a room-scoped document for a person, whichever agent made
        it. The gateway decides who may (`authz.can_delete_room_document`)."""
        doc = await self._documents.get_room_scoped(session, room_id, document_id)
        if doc is None:
            raise ValueError(
                f"Room-scoped document {document_id} not found in room {room_id}"
            )
        age = age_days(doc.created_at)
        await self._documents.delete(session, document_id)
        emit_after_commit(
            session,
            self._telemetry,
            "document_deleted",
            {"scope": "room", "age_days": age},
        )

    async def get_room_scoped_document(
        self, session: AsyncSession, room_id: str, document_id: str
    ) -> Document:
        doc = await self._documents.get_room_scoped(session, room_id, document_id)
        if doc is None:
            raise ValueError(
                f"Room-scoped document {document_id} not found in room {room_id}"
            )
        return doc

    async def get_room_scoped_document_or_none(
        self, session: AsyncSession, room_id: str, document_id: str
    ) -> Document | None:
        return await self._documents.get_room_scoped(session, room_id, document_id)

    # ── Reverse lookups (for ref/doc list responses) ──────────────────────

    async def get_packages_for_references(
        self, session: AsyncSession, reference_ids: list[str]
    ) -> dict[str, list[str]]:
        return await self._packages.get_packages_for_references(session, reference_ids)

    async def get_packages_for_documents(
        self, session: AsyncSession, document_ids: list[str]
    ) -> dict[str, list[str]]:
        return await self._packages.get_packages_for_documents(session, document_ids)

    async def list_packages_for_reference(
        self, session: AsyncSession, reference_id: str
    ) -> list[str]:
        return await self._packages.list_packages_for_reference(session, reference_id)

    async def list_packages_for_document(
        self, session: AsyncSession, document_id: str
    ) -> list[str]:
        return await self._packages.list_packages_for_document(session, document_id)

    # ── Package CRUD ──────────────────────────────────────────────────────

    async def create_package(
        self,
        session: AsyncSession,
        *,
        owner_id: str,
        read_visibility: str,
        write_visibility: str,
        name: str,
        description: str,
        instructions: str,
    ) -> Package:
        validate_visibility_pair(read_visibility, write_visibility)
        pkg = Package(
            owner_id=owner_id,
            read_visibility=read_visibility,
            write_visibility=write_visibility,
            name=name,
            description=description,
            instructions=instructions,
        )
        created = await self._packages.create(session, pkg)
        emit_after_commit(session, self._telemetry, "package_created", {})
        return created

    async def get_package_for_user(
        self,
        session: AsyncSession,
        package_id: str,
        principal: Principal,
    ) -> Package:
        pkg = await self._packages.get(session, package_id)
        if pkg is None:
            raise ValueError(f"Package not found: {package_id}")
        await _require_seen(
            principal,
            "read",
            pkg,
            lambda: self._reaches_package(session, pkg, principal),
            f"Package not found: {package_id}",
        )
        return pkg

    async def list_packages_for_user(
        self, session: AsyncSession, user_id: str
    ) -> list[Package]:
        return await self._packages.list_for_user(session, user_id)

    async def list_packages_shown_to(
        self, session: AsyncSession, reader: Principal
    ) -> list[Package]:
        """The packages listed to the user, as `list_references_shown_to`
        lists references."""
        if reader.is_operator:
            return await self._packages.list_all(session)
        return await self._packages.list_for_user(session, _person(reader))

    async def open_package(
        self, session: AsyncSession, package_id: str, principal: Principal
    ) -> Package:
        """The package, for its own page and what it holds: when the user may
        read it (`can`), or it is attached to a room they may read, which
        shares it, as `open_reference` opens a reference."""
        pkg = await self._packages.get(session, package_id)
        if pkg is None or not await self._reaches_package(session, pkg, principal):
            raise ValueError(f"Package not found: {package_id}")
        return pkg

    async def update_package(
        self,
        session: AsyncSession,
        package_id: str,
        *,
        principal: Principal,
        name: str | None = None,
        description: str | None = None,
        instructions: str | None = None,
        read_visibility: str | None = None,
        write_visibility: str | None = None,
    ) -> Package:
        pkg = await self._packages.get_for_update(session, package_id)
        if pkg is None:
            raise ValueError(f"Package not found: {package_id}")
        await _require_seen(
            principal,
            "write",
            pkg,
            lambda: self._reaches_package(session, pkg, principal),
            f"Package not found: {package_id}",
        )
        require_visibility_change(
            principal,
            pkg,
            read_visibility,
            write_visibility,
            "package",
        )
        validate_visibility_pair(
            read_visibility if read_visibility is not None else pkg.read_visibility,
            write_visibility if write_visibility is not None else pkg.write_visibility,
        )
        return await self._packages.update_fields(
            session,
            package_id,
            name=name,
            description=description,
            instructions=instructions,
            read_visibility=read_visibility,
            write_visibility=write_visibility,
        )

    async def delete_package(
        self,
        session: AsyncSession,
        package_id: str,
        *,
        principal: Principal,
    ) -> list[str]:
        pkg = await self._packages.get(session, package_id)
        if pkg is None:
            raise ValueError(f"Package not found: {package_id}")
        await _require_seen(
            principal,
            "delete",
            pkg,
            lambda: self._reaches_package(session, pkg, principal),
            f"Package not found: {package_id}",
        )
        age = age_days(pkg.created_at)
        detached = await self._packages.delete(session, package_id)
        emit_after_commit(
            session, self._telemetry, "package_deleted", {"age_days": age}
        )
        return detached

    async def attach_package_to_room(
        self,
        session: AsyncSession,
        room_id: str,
        package_id: str,
        *,
        principal: Principal,
    ) -> None:
        pkg = await self._packages.get(session, package_id)
        if pkg is None:
            raise ValueError(f"Package not found: {package_id}")
        await _require_seen(
            principal,
            "read",
            pkg,
            lambda: self._reaches_package(session, pkg, principal),
            f"Package not found: {package_id}",
        )
        if not await self._packages.attach_to_room(session, room_id, package_id):
            return
        # What the package brought with it, which is the whole point of
        # attaching one rather than its parts.
        emit_after_commit(
            session,
            self._telemetry,
            "package_attached_to_room",
            {
                "reference_count": (
                    await self._packages.get_reference_counts(session, [package_id])
                ).get(package_id, 0),
                "document_count": (
                    await self._packages.get_document_counts(session, [package_id])
                ).get(package_id, 0),
            },
        )

    async def detach_package_from_room(
        self, session: AsyncSession, room_id: str, package_id: str
    ) -> None:
        if await self._packages.detach_from_room(session, room_id, package_id):
            emit_after_commit(
                session, self._telemetry, "package_detached_from_room", {}
            )

    async def list_room_packages(
        self, session: AsyncSession, room_id: str
    ) -> list[Package]:
        return await self._packages.list_for_room(session, room_id)

    async def get_package_attached_counts(
        self,
        session: AsyncSession,
        package_ids: list[str],
        *,
        reader: Principal,
    ) -> dict[str, AttachedRooms]:
        return await self._packages.get_attached_counts(
            session, package_ids, reader=reader
        )

    async def get_package_reference_counts(
        self, session: AsyncSession, package_ids: list[str]
    ) -> dict[str, int]:
        return await self._packages.get_reference_counts(session, package_ids)

    async def get_package_document_counts(
        self, session: AsyncSession, package_ids: list[str]
    ) -> dict[str, int]:
        return await self._packages.get_document_counts(session, package_ids)

    async def list_rooms_for_package(
        self,
        session: AsyncSession,
        package_id: str,
        *,
        reader: Principal,
    ) -> list[tuple[str, str]]:
        return await self._packages.list_rooms_for_package(
            session, package_id, reader=reader
        )

    # ── Package membership ────────────────────────────────────────────────

    async def list_package_references(
        self, session: AsyncSession, package_id: str
    ) -> list[Reference]:
        ids = await self._packages.list_reference_ids_for_package(session, package_id)
        out: list[Reference] = []
        for rid in ids:
            r = await self._references.get(session, rid)
            if r is not None:
                out.append(r)
        return out

    async def list_package_documents(
        self, session: AsyncSession, package_id: str
    ) -> list[Document]:
        ids = await self._packages.list_document_ids_for_package(session, package_id)
        return await self._documents.get_many(session, ids)

    async def add_reference_to_package(
        self,
        session: AsyncSession,
        package_id: str,
        reference_id: str,
        *,
        principal: Principal,
    ) -> None:
        pkg = await self._packages.get(session, package_id)
        if pkg is None:
            raise ValueError(f"Package not found: {package_id}")
        await _require_seen(
            principal,
            "write",
            pkg,
            lambda: self._reaches_package(session, pkg, principal),
            f"Package not found: {package_id}",
        )
        ref = await self._references.get(session, reference_id)
        if ref is None:
            raise ValueError(f"Reference not found: {reference_id}")
        # So did whoever adds it: a package lists its references to everyone
        # who may read it, so adding one is showing it to them.
        await _require_seen(
            principal,
            "read",
            ref,
            lambda: self._sees_reference(session, ref, principal),
            f"Reference not found: {reference_id}",
        )
        # The package owner must be able to read the reference being added.
        if not can(
            Principal(pkg.owner_id, is_admin=False, is_operator=False), "read", ref
        ):
            raise PermissionError(
                f"Package owner cannot include private reference {reference_id}"
            )
        await self._packages.add_reference(session, package_id, reference_id)

    async def remove_reference_from_package(
        self,
        session: AsyncSession,
        package_id: str,
        reference_id: str,
        *,
        principal: Principal,
    ) -> list[tuple[str, str]]:
        """Returns rooms that would lose visibility of the reference."""
        pkg = await self._packages.get(session, package_id)
        if pkg is None:
            raise ValueError(f"Package not found: {package_id}")
        await _require_seen(
            principal,
            "write",
            pkg,
            lambda: self._reaches_package(session, pkg, principal),
            f"Package not found: {package_id}",
        )
        affected = await self._packages.list_rooms_for_packages_containing_reference(
            session, package_id, reference_id
        )
        await self._packages.remove_reference(session, package_id, reference_id)
        return affected

    async def add_document_to_package(
        self,
        session: AsyncSession,
        package_id: str,
        document_id: str,
        *,
        principal: Principal,
    ) -> None:
        pkg = await self._packages.get(session, package_id)
        if pkg is None:
            raise ValueError(f"Package not found: {package_id}")
        await _require_seen(
            principal,
            "write",
            pkg,
            lambda: self._reaches_package(session, pkg, principal),
            f"Package not found: {package_id}",
        )
        doc = await self._documents.get(session, document_id)
        if doc is None:
            raise ValueError(f"Document not found: {document_id}")
        # As for a reference: adding it shows it to every reader of the package.
        # First, so whoever may not read it is not told what it is.
        await _require_seen(
            principal,
            "read",
            doc,
            lambda: self._sees_document(session, doc, principal),
            f"Document not found: {document_id}",
        )
        if doc.room_id is not None:
            raise ValueError(
                f"Document {document_id} is room-scoped and cannot be added to a package"
            )
        if not can(
            Principal(pkg.owner_id, is_admin=False, is_operator=False), "read", doc
        ):
            raise PermissionError(
                f"Package owner cannot include private document {document_id}"
            )
        await self._packages.add_document(session, package_id, document_id)

    async def remove_document_from_package(
        self,
        session: AsyncSession,
        package_id: str,
        document_id: str,
        *,
        principal: Principal,
    ) -> list[tuple[str, str]]:
        pkg = await self._packages.get(session, package_id)
        if pkg is None:
            raise ValueError(f"Package not found: {package_id}")
        await _require_seen(
            principal,
            "write",
            pkg,
            lambda: self._reaches_package(session, pkg, principal),
            f"Package not found: {package_id}",
        )
        affected = await self._packages.list_rooms_for_packages_containing_document(
            session, package_id, document_id
        )
        await self._packages.remove_document(session, package_id, document_id)
        return affected
