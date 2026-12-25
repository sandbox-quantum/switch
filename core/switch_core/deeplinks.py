from __future__ import annotations

import logging
import re
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from ipaddress import IPv4Address, IPv6Address, ip_address
from urllib.parse import parse_qs, quote, urlencode, urlsplit

logger = logging.getLogger(__name__)

# Scheme + host of the Switch Console session deeplink Switch Console reports with its
# runtime state, e.g. `switchdash://session?server=…&agent=…&room=…&session=…`.
# urlsplit maps the part after `://` and before `?` to `netloc`, so a session
# deeplink is `scheme == "switchdash"` and `netloc == "session"`.
_DEEPLINK_SCHEME = "switchdash"
_DEEPLINK_HOST = "session"

# Gateway path that hands the browser off to the reconstructed `switchdash://`
# deeplink.
# Kept here so the route and the rewrite agree on a single source of truth.
DEEPLINK_REDIRECT_PATH = "/deeplink/session"


def _quote_query(query: str) -> str:
    return quote(query, safe="=&%+")


def switchdash_to_gateway(deeplink_url: str, gateway_public_url: str) -> str | None:
    """Rewrite a `switchdash://session?…` deeplink into a gateway HTTP redirect.

    Platforms like Discord only linkify http(s), so the raw custom-scheme
    deeplink renders as plain text. The gateway serves an HTTP endpoint
    (`DEEPLINK_REDIRECT_PATH`) that hands off to the deeplink; posting that
    https URL makes the "Open in Switch Console" link clickable everywhere.

    The query string is carried across verbatim (server/agent/room/session and
    any future params). Returns None when `deeplink_url` is not a switchdash
    session deeplink, so callers leave unrecognised links untouched.
    """
    parts = urlsplit(deeplink_url)
    if parts.scheme.casefold() != _DEEPLINK_SCHEME or parts.netloc.casefold() != _DEEPLINK_HOST:
        return None
    # Only the query is carried across — Switch Console session deeplinks never carry
    # a fragment, so there is nothing to preserve there.
    base = gateway_public_url.rstrip("/")
    query = f"?{_quote_query(parts.query)}" if parts.query else ""
    return f"{base}{DEEPLINK_REDIRECT_PATH}{query}"


def deeplink_for_platform(
    deeplink_url: str | None,
    gateway_public_url: str | None,
    platform_renders_custom_schemes: bool,
) -> str | None:
    """Which form of the deeplink to post on a given platform.

    The redirect lands where the deeplink already points, so it buys nothing
    except a trip through the browser. It is worth that only where the raw
    scheme would not be a link at all. Three things have to be true to rewrite:
    there is a deeplink, the gateway has a public URL to redirect from, and the
    platform will not render the scheme itself.

    Returns the link to post — unchanged when any of those does not hold, and
    unchanged too if it is not a session deeplink this can rewrite.
    """
    if deeplink_url is None or not gateway_public_url:
        return deeplink_url
    if platform_renders_custom_schemes:
        return deeplink_url
    return switchdash_to_gateway(deeplink_url, gateway_public_url) or deeplink_url


# A host made only of what an IPv4 address can be written with, in any of the
# forms `inet_aton` reads: decimal, octal or hex parts, one to four of them.
_NUMERIC_HOST = re.compile(r"[0-9a-fx.]+", re.IGNORECASE)


def url_host_address(url: str) -> IPv4Address | IPv6Address | None:
    """The IP address `url`'s host is written as, read as the operating
    system reads it; None for a name.

    `ipaddress` alone misses spellings a resolver accepts: a trailing root
    dot (`0.0.0.0.`), and the shorthand IPv4 forms `inet_aton` reads (`127.1`,
    `0`, `0x7f.1`). An IPv4-mapped IPv6 address (`[::ffff:127.0.0.1]`) is
    returned as the IPv4 address it maps, since it is one: earlier Python
    3.12 releases, which `requires-python` allows, call it neither loopback
    nor unspecified.
    """
    host = urlsplit(url).hostname
    if host is None:
        return None
    host = host.rstrip(".")
    try:
        address = ip_address(host)
    except ValueError:
        if not _NUMERIC_HOST.fullmatch(host):
            return None
        try:
            return IPv4Address(socket.inet_aton(host))
        except OSError:
            return None
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def gateway_url_is_loopback(gateway_public_url: str) -> bool:
    """Whether a gateway origin only resolves on the machine that serves it.

    Names are judged as well as literals: RFC 6761 reserves `localhost`, and
    every name under it, for the loopback interface. Literals are read as
    `url_host_address` reads them.
    """
    host = urlsplit(gateway_public_url).hostname
    if host is None:
        return False
    host = host.rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return True
    address = url_host_address(gateway_public_url)
    return address is not None and address.is_loopback


def gateway_url_warning(
    gateway_public_url: str | None, platform_renders_custom_schemes: bool
) -> str | None:
    """What is wrong with the gateway origin a bridge is about to post links from.

    Two ways a reader ends up unable to open a session from a message, both
    silent at click time and neither worth refusing to start a bridge over.
    Returns the sentence to log, or None when the origin will serve.
    """
    if not gateway_public_url:
        if platform_renders_custom_schemes:
            return None
        return (
            "GATEWAY_PUBLIC_URL is not set and this platform only renders http(s) "
            "links, so the 'Open in Switch Console' deeplink cannot be clickable — "
            "it is posted as copyable text instead. Set GATEWAY_PUBLIC_URL to the "
            "Switch API's public origin (scheme + host, no path) to turn it into a "
            "real link"
        )
    if gateway_url_is_loopback(gateway_public_url):
        return (
            f"GATEWAY_PUBLIC_URL is {gateway_public_url!r}, a loopback address, so "
            "every link built from it — the deeplink redirect, and the server the "
            "'Open in Switch Console' deeplink tells Switch Console to reach — "
            "resolves only on the machine running Switch. A reader on any other "
            "device gets a link that goes nowhere, with nothing to say so. Set "
            "GATEWAY_PUBLIC_URL to an origin reachable from where people read"
        )
    return None


def gateway_query_to_switchdash(query: str) -> str:
    """Reconstruct the `switchdash://session?…` deeplink the redirect targets.

    The inverse of `switchdash_to_gateway`: the handoff endpoint hands the
    incoming query string here to build the link it sends the browser to. Scheme
    and host are fixed constants, so the endpoint can never be coerced into
    pointing at an arbitrary target.
    """
    suffix = f"?{query}" if query else ""
    return f"{_DEEPLINK_SCHEME}://{_DEEPLINK_HOST}{suffix}"


# Gateway path that hands the browser off to a `switchdash://open/<page>` link,
# the https form a chat platform can make clickable.
CONSOLE_LINK_REDIRECT_PATH = "/deeplink/open"

# The web dashboard's page for a Console link, `/open/<page>?…`, which opens
# the page on the web that does the same job (`gateway/src/routes/
# OpenConsoleLink.tsx`). `CONSOLE_LINK_REDIRECT_PATH` sends a browser there on
# a server with a dashboard.
DASHBOARD_CONSOLE_LINK_PATH = "/open"

# Where someone without Switch Console is sent to get it.
GET_SWITCH_CONSOLE_URL = (
    "https://docs.switchagents.ai/flintai/switch/getting-started/install-switch-console"
)

_CONSOLE_LINK_HOST = "open"

# The same rule Switch Console applies to the id a page names.
_CONSOLE_LINK_ID = re.compile(r"[A-Za-z0-9_.:-]{1,200}")

# What an `agent-rule` link may suggest letting talk to the agent, and where:
# chat accounts by id or by username and agents by id, or anyone at all
# (`allow_anyone=1`), in the rooms or the room groups the rule is for (neither
# for every room). Switch Console reads them by the same rules
# (`parseRuleSuggestion`).
_RULE_SUBJECTS = ("allow_user", "allow_username", "allow_agent")
_RULE_ROOM = "in_room"
_RULE_GROUP = "in_group"
_RULE_ANYONE = "allow_anyone"
_RULE_MAX_PER_KEY = 20
_RULE_USERNAME_MAX = 200


@dataclass(frozen=True)
class ConsolePage:
    """A page a `switchdash://open/…` link can name, as a person reads it.

    `name` is how the page is named in words, for a reader who cannot click
    through; `tabs` maps each tab the page has to its own name.
    `former_tabs` maps tabs the page had before to the tab each became, so a
    link an agent wrote from older instructions still reads (`formerTabs` in
    Switch Console's catalogue). `suggests_rule` marks the page whose query
    carries a suggested addressing rule (`_RULE_SUBJECTS`).
    """

    name: str
    has_id: bool = False
    tabs: Mapping[str, str] = field(default_factory=dict)
    former_tabs: Mapping[str, str] = field(default_factory=dict)
    suggests_rule: bool = False


# Switch Console's link catalogue (`CONSOLE_PAGES` in
# console/packages/chat-ui/src/model/console-links.ts),
# with the names a person reads. A test holds the two together.
CONSOLE_PAGES: Mapping[str, ConsolePage] = {
    "home": ConsolePage("the server's home"),
    "server": ConsolePage("this server's own settings"),
    "agents": ConsolePage("the list of agents"),
    "agents/new": ConsolePage("the page to add a new agent"),
    "agent": ConsolePage(
        "your agent's page",
        has_id=True,
        tabs={
            "chats": "your agent's chats",
            "connections": "your agent's connectors",
            "settings": "your agent's settings",
        },
    ),
    "agent-rule": ConsolePage(
        "your agent's settings, with a suggested change to who can talk to it",
        has_id=True,
        suggests_rule=True,
    ),
    "rooms": ConsolePage("the list of rooms"),
    "room": ConsolePage("the room's page", has_id=True),
    "chat": ConsolePage("the direct chat", has_id=True),
    "buddy": ConsolePage(
        "switch-buddy's page",
        tabs={
            "chats": "switch-buddy's chats",
            "connections": "switch-buddy's connectors",
            "settings": "switch-buddy's settings",
        },
    ),
    "templates": ConsolePage(
        "the templates",
        tabs={
            "agent": "the agent templates",
            "room": "the room templates",
            "group": "the group templates",
        },
    ),
    "template": ConsolePage("the template's page", has_id=True),
    "messaging-apps/connect": ConsolePage("the page to connect a messaging app"),
    "connections": ConsolePage("your connectors"),
    "connector": ConsolePage("the connector's page", has_id=True),
    "invite": ConsolePage("the page to invite people to the workspace"),
    "admin": ConsolePage(
        "the admin pages in Switch Console's settings",
        tabs={
            "messaging-apps": "the workspace's messaging apps",
            "connectors": "the connectors the workspace offers",
            "switch-trust": "the server's Switch Trust guardrails",
            "apps": "the apps connectors sign in through",
        },
    ),
    "settings": ConsolePage(
        "Switch Console's settings",
        tabs={
            "preferences": "Switch Console's preferences",
            "messaging-apps": "your messaging app accounts",
            "clis-models": "Switch Console's agent providers",
            "connectors": "the connectors the workspace offers",
            "decision-routing": "the workspace's decision routing",
            "guardrails": "the server's Switch Trust guardrails",
            "connector-apps": "the apps connectors sign in through",
            "api-keys": "your API keys",
            "devices": "your devices",
            "remote-hosts": "the SSH hosts Switch Console reaches",
            "managed-agents": "Switch Console's managed agents settings",
            "status": "the system status",
            "account": "your account",
        },
        former_tabs={
            "general": "preferences",
            "interface": "preferences",
        },
    ),
}


@dataclass(frozen=True)
class ConsoleLink:
    """A `switchdash://open/…` link that names a page Switch Console opens."""

    page: str
    id: str | None
    tab: str | None
    # The query as written, carried across verbatim (`tab`, `server`, …).
    query: str

    @property
    def path(self) -> str:
        return f"{self.page}/{self.id}" if self.id else self.page

    @property
    def page_name(self) -> str:
        spec = CONSOLE_PAGES[self.page]
        if self.tab is not None:
            return spec.tabs[spec.former_tabs.get(self.tab, self.tab)]
        return spec.name

    @property
    def switchdash_url(self) -> str:
        query = _quote_query(self.query)
        suffix = f"?{query}" if query else ""
        return f"{_DEEPLINK_SCHEME}://{_CONSOLE_LINK_HOST}/{self.path}{suffix}"

    def gateway_url(self, gateway_public_url: str) -> str:
        query = _quote_query(self.query)
        suffix = f"?{query}" if query else ""
        base = gateway_public_url.rstrip("/")
        return f"{base}{CONSOLE_LINK_REDIRECT_PATH}/{self.path}{suffix}"

    def dashboard_url(self, dashboard_base_url: str) -> str:
        query = _quote_query(self.query)
        suffix = f"?{query}" if query else ""
        base = dashboard_base_url.rstrip("/")
        return f"{base}{DASHBOARD_CONSOLE_LINK_PATH}/{self.path}{suffix}"


def rule_suggestion_problem(params: Mapping[str, list[str]]) -> str | None:
    """Why an `agent-rule` query is not a rule Switch reads, in a sentence a
    person can act on; None when it says who to let in, in well-formed terms."""
    named = any(params.get(key) for key in _RULE_SUBJECTS)
    anyone = params.get(_RULE_ANYONE, [])
    rooms, groups = params.get(_RULE_ROOM, []), params.get(_RULE_GROUP, [])
    if anyone:
        if anyone != ["1"]:
            return f"{_RULE_ANYONE} is 1 or left out."
        if named:
            return "The rule lets anyone in, so it cannot also name people or agents."
        if not rooms and not groups:
            return (
                "A rule for anyone needs the rooms or room groups it is for: "
                "anyone in every room is the agent's Anyone setting, not a rule."
            )
    elif not named:
        return (
            "The rule names nobody: name at least one person or agent to let "
            "in, or say anyone and the rooms or room groups it is for."
        )
    if rooms and groups:
        return "The rule is for rooms or for room groups, not both: make one link for each."
    for key in (*_RULE_SUBJECTS, _RULE_ROOM, _RULE_GROUP):
        values = params.get(key, [])
        if len(values) > _RULE_MAX_PER_KEY:
            return f"The rule names more than {_RULE_MAX_PER_KEY} under {key}."
        for value in values:
            if key == "allow_username":
                if not value.strip() or len(value) > _RULE_USERNAME_MAX:
                    return f"{value!r} is not a chat username."
            elif not _CONSOLE_LINK_ID.fullmatch(value):
                return f"{value!r} is not an id Switch gives out."
    return None


def agent_rule_link(
    agent_id: str,
    *,
    users: Sequence[str],
    usernames: Sequence[str],
    agents: Sequence[str],
    anyone: bool,
    rooms: Sequence[str],
    room_groups: Sequence[str],
) -> ConsoleLink:
    """The `agent-rule` link suggesting that these people and agents, or
    `anyone`, may talk to `agent_id` in `rooms` or in the rooms of
    `room_groups` (neither for every room).

    Raises ValueError, with the reason, for a rule Switch would not read.
    """
    if not _CONSOLE_LINK_ID.fullmatch(agent_id):
        raise ValueError(f"{agent_id!r} is not an agent's id.")
    pairs = [
        *(("allow_user", value) for value in users),
        *(("allow_username", value) for value in usernames),
        *(("allow_agent", value) for value in agents),
        *([(_RULE_ANYONE, "1")] if anyone else []),
        *((_RULE_ROOM, value) for value in rooms),
        *((_RULE_GROUP, value) for value in room_groups),
    ]
    params: dict[str, list[str]] = {}
    for key, value in pairs:
        params.setdefault(key, []).append(value)
    problem = rule_suggestion_problem(params)
    if problem is not None:
        raise ValueError(problem)
    return ConsoleLink(
        page="agent-rule",
        id=agent_id,
        tab=None,
        query=urlencode(pairs, quote_via=quote),
    )


def parse_console_link_path(path: str, query: str) -> ConsoleLink | None:
    """The Console page `path` and `query` name, or None when Switch Console
    has no such page, the page's id is missing or malformed, it has no such
    tab, or the rule it suggests names nobody or is malformed — the same
    rules Switch Console reads a link by."""
    segments = [segment for segment in path.split("/") if segment]
    joined = "/".join(segments)
    page: str | None = None
    page_id: str | None = None
    if joined in CONSOLE_PAGES and not CONSOLE_PAGES[joined].has_id:
        page = joined
    elif len(segments) >= 2:
        parent = "/".join(segments[:-1])
        if parent in CONSOLE_PAGES and CONSOLE_PAGES[parent].has_id:
            page, page_id = parent, segments[-1]
    if page is None:
        return None
    if page_id is not None and not _CONSOLE_LINK_ID.fullmatch(page_id):
        return None
    params = parse_qs(query, keep_blank_values=True)
    tabs = params.get("tab")
    tab = tabs[0] if tabs else None
    spec = CONSOLE_PAGES[page]
    if tab is not None and tab not in spec.tabs and tab not in spec.former_tabs:
        return None
    if spec.suggests_rule and rule_suggestion_problem(params) is not None:
        return None
    return ConsoleLink(page=page, id=page_id, tab=tab, query=_quote_query(query))


def parse_console_link(url: str) -> ConsoleLink | None:
    """Read a `switchdash://open/…` URL; None when it is not one that names a
    page Switch Console opens."""
    parts = urlsplit(url)
    if parts.scheme.casefold() != _DEEPLINK_SCHEME or parts.netloc.casefold() != _CONSOLE_LINK_HOST:
        return None
    return parse_console_link_path(parts.path, parts.query)


# A link to a Console page, and the code spans no link is read inside: a
# Markdown link, an autolink (`<switchdash://open/…>`) or a bare URL. A bare
# URL is not read inside another URL (`?next=switchdash://…`), and stops at
# whitespace and at the brackets and quotes text puts around a link.
_CONSOLE_LINK_IN_TEXT = re.compile(
    r"```.*?```|~~~.*?~~~|`[^`\n]*`"
    r"|\[(?P<label>[^\[\]\n]*)\]\((?P<url>switchdash://open/[^)\s]*)\)"
    r"|<(?P<auto>switchdash://open/[^>\s]*)>"
    r"|(?<![\w/=?&%.:#+-])(?P<bare>switchdash://open/[^\s<>()\[\]{}`'\"]*)",
    re.DOTALL,
)

# What ends a sentence after a bare URL rather than belonging to it, as GFM
# reads an autolink's end.
_TRAILING_PUNCTUATION = ".,:;!?*_~"

# How a link is named in words when it is to a page this server's Console
# catalogue lacks.
_UNKNOWN_PAGE = "a Switch Console page"
_NOT_AVAILABLE = "(link not available here)"


_CONSOLE_LINK_MARKER = f"{_DEEPLINK_SCHEME}://{_CONSOLE_LINK_HOST}/"


def rewrite_console_links(text: str, gateway_public_url: str | None) -> str:
    """Rewrite links to Console pages for a platform that cannot open the
    `switchdash://` scheme: Markdown links, autolinks and bare URLs alike,
    outside code.

    With a public address each becomes a Markdown link to the https handoff
    route for the same page: a Markdown link keeps its label, and a bare one
    is labelled with the page's name. Without one there is nothing to link
    to, so the page is named in words: a reader can still find it, and no
    link that goes nowhere is posted. A link to a page this server's Switch
    Console does not have (an agent's instructions newer than the server, or
    a mistake) is never posted raw, where it would read as a dead link: its
    label, or "a Switch Console page", is followed by "(link not available
    here)", and the link is logged.
    """

    def _replace(match: re.Match[str]) -> str:
        if match.group("url") is not None:
            label: str | None = match.group("label")
            url = match.group("url")
            trailing = ""
        elif match.group("auto") is not None:
            label, url, trailing = None, match.group("auto"), ""
        elif match.group("bare") is not None:
            label = None
            whole = match.group("bare")
            url = whole.rstrip(_TRAILING_PUNCTUATION)
            trailing = whole[len(url) :]
        else:
            return match.group(0)
        link = parse_console_link(url)
        if link is None:
            logger.warning("Naming a link to an unknown Console page in words: %s", url)
            return f"{label or _UNKNOWN_PAGE} {_NOT_AVAILABLE}{trailing}"
        if gateway_public_url:
            shown = label if label is not None else link.page_name
            return f"[{shown}]({link.gateway_url(gateway_public_url)}){trailing}"
        if label is None:
            return f"{link.page_name} in Switch Console{trailing}"
        where = f"in Switch Console: {link.page_name}"
        return f"{label} ({where})" if label else f"({where})"

    if _CONSOLE_LINK_MARKER not in text:
        return text
    return _CONSOLE_LINK_IN_TEXT.sub(_replace, text)
