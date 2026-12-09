"""Validation for an agent's icon URL (CHOO-2171).

Switch stores a link to an agent's icon, never the image bytes. The picture may
come from an operator's own host or anywhere else the client chooses; an agent
created without one gets a generated icon (`generated_icon_url`), the same set
every client offers, so it looks alike in the gateway, Console and every
platform. An agent with no icon stored at all is drawn with the one its name
generates, so it looks the same as one that was given it. A sender that is not
an agent at all keeps a lettered badge (`initials_icon_url`), so a person never
wears an agent's face.

Both are drawn by outside services that see the name in the URL. An operator
who sets `THIRD_PARTY_AVATARS_ENABLED=false` gets neither: the bridges send no
icon where one would be (`is_third_party_avatar`), and nothing new is generated.

That makes the URL attacker-controlled input with two distinct consumers, and
the rules below exist for the second one:

  - **Rendered** in the gateway and relayed to collaboration bridges, which
    hand the link to Slack / Discord / Teams for *them* to fetch. Harmless.
  - **Fetched by Switch itself.** The Mattermost adapter downloads an agent's
    avatar and re-uploads it as the bot's icon. A URL naming an internal
    address would make that a probe into the network Switch runs in, so the
    scheme and host are constrained here, at the point of storage.

Host checks here cover literal IP addresses only. A DNS name resolving to a
private address (or re-resolving after this check) can only be caught when the
fetch happens, so a caller that actually retrieves the URL must guard there too
rather than treating storage validation as sufficient.
"""

import hashlib
import ipaddress
import re
import socket
from typing import NoReturn
from urllib.parse import quote, unquote_plus, urlencode, urlsplit

# Long enough for a generated-avatar link carrying a full set of style options,
# short enough that the column cannot be used to smuggle a payload.
MAX_ICON_URL_LENGTH = 2048

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
    }
)

# A host made only of what an IPv4 address can be written with, in any of the
# forms `inet_aton` reads: decimal, octal or hex parts, one to four of them.
_NUMERIC_HOST = re.compile(r"^[0-9a-fx.]+$", re.IGNORECASE)


# A host part that clients and `urlsplit` read differently.
_AMBIGUOUS_HOST = re.compile(r"[\\%]|[^\x00-\x7f]")


class InvalidIconUrl(ValueError):
    """Raised when an icon URL is missing, malformed, or points somewhere unsafe."""


def _reject(reason: str) -> NoReturn:
    raise InvalidIconUrl(f"Invalid agent icon URL: {reason}")


def _check_host(hostname: str) -> None:
    normalized = hostname.lower().rstrip(".")
    if normalized in _BLOCKED_HOSTNAMES or normalized.endswith(".localhost"):
        _reject("must not point at the local machine")

    try:
        address: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(
            normalized
        )
    except ValueError:
        if not _NUMERIC_HOST.fullmatch(normalized):
            return
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(normalized))
        except (OSError, ValueError):
            return

    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped

    if (
        not address.is_global
        or address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    ):
        _reject("must not point at a private, loopback, or link-local address")


def validate_icon_url(url: str) -> str:
    """Return `url` stripped, or raise `InvalidIconUrl`.

    Accepts only an absolute `https://` URL with a plain hostname. Rejects
    other schemes (`data:`, `javascript:`, `file:`, plaintext `http:`),
    embedded credentials, and hosts that name the local machine or a private
    network.
    """
    if not isinstance(url, str):
        _reject("must be a string")

    candidate = url.strip()
    if not candidate:
        _reject("must not be empty")

    if len(candidate) > MAX_ICON_URL_LENGTH:
        _reject(f"must be at most {MAX_ICON_URL_LENGTH} characters")

    if any(character.isspace() or ord(character) < 0x20 for character in candidate):
        _reject("must not contain whitespace or control characters")

    # Browsers and chat clients read `\` as `/`, so for them the host ends
    # where `urlsplit` sees it continue, and every host check here would be
    # made against a host nobody loads.
    if "\\" in candidate:
        _reject("must not contain a backslash")

    try:
        parts = urlsplit(candidate)
    except ValueError as exc:
        _reject(f"could not be parsed ({exc})")

    # Clients decode a percent-encoded host and map non-ASCII look-alikes
    # (`。` for `.`) before connecting; `urlsplit` does neither.
    if _AMBIGUOUS_HOST.search(parts.netloc):
        _reject(
            "must spell its host plainly, without percent-encoding or non-ASCII "
            "characters (an international name goes in its xn-- form)"
        )

    if parts.scheme != "https":
        _reject(f"must use https, got {parts.scheme or 'no scheme'!r}")

    if parts.username or parts.password:
        _reject("must not embed credentials")

    hostname = parts.hostname
    if not hostname:
        _reject("must include a hostname")

    _check_host(hostname)

    return candidate


# Generated icons. The URL is all Switch stores; the picture is DiceBear's
# "gaze", raster because Slack, Discord and Mattermost render no SVG, and pinned
# to a major version because the drawing changes between majors.
_GENERATED_ICON_SERVICE = "dicebear.com"
GENERATED_ICON_HOST = f"api.{_GENERATED_ICON_SERVICE}"
_GENERATED_ICON_BASE = f"https://{GENERATED_ICON_HOST}/10.x/gaze/png"
_GENERATED_ICON_PIXELS = 256
# A tenth larger than DiceBear draws it, which leaves the body small in its
# frame at chat-avatar size. At that scale a round crop (Discord, Mattermost,
# Teams) trims a sliver off the arch silhouette's bottom corners. That was
# chosen over listing the other shapes: the list made the URL too long for
# Slack's 255-character `icon_url`, and the only shorter form, a comma list,
# breaks wherever the query is re-encoded.
_GENERATED_ICON_SCALE = "1.1"
GENERATED_ICON_CHOICES = 10


def generated_icon_url(seed: str) -> str:
    """The generated icon for `seed`: the same seed always draws the same face.

    For an icon generated from now on, use `new_icon_url`, which keeps the name
    out of the URL. Seeding with a name directly is kept only for agents that
    already wear the face their name draws, so their icon does not change.
    """
    query = [
        ("seed", seed),
        ("size", str(_GENERATED_ICON_PIXELS)),
        ("scale", _GENERATED_ICON_SCALE),
    ]
    return f"{_GENERATED_ICON_BASE}?{urlencode(query, quote_via=quote)}"


# Hex digits of a name's SHA-256 used as a new icon's seed: enough that two
# names never share a face in practice, short enough for Slack's URL limit.
_NAME_SEED_LENGTH = 32


def name_seed(name: str) -> str:
    """The seed a new icon for `name` is drawn from: a digest, not the name.

    DiceBear receives the seed in the URL, as does every platform and client
    that loads it, so the name itself never goes there. Switch Console builds
    the same digest (`agentNameSeed` in `agent-avatar.ts`).
    """
    return hashlib.sha256(name.encode("utf-8")).hexdigest()[:_NAME_SEED_LENGTH]


def new_icon_url(name: str) -> str:
    """The icon generated for an agent called `name` from now on, drawn from a
    digest of the name (`name_seed`) so the name is not in the URL."""
    return generated_icon_url(name_seed(name))


# The robot every client generated before gaze, in exactly the shape they built
# it: a seed and this size, nothing else. A robot URL with anything more on it,
# or in any other order, was put together by hand and is someone's choice, so it
# is left alone. The migration that replaced stored robots (`2f6919dcdead`)
# matches the same pattern, so a URL it left as a robot stays one when saved.
_LEGACY_ICON = re.compile(
    r"^https://api\.dicebear\.com/9\.x/bottts/png\?seed=([^&#]+)&size=256$"
)


def upgrade_legacy_icon_url(url: str) -> str:
    """`url`, or the gaze icon for its seed when it is a generated robot.

    Switch Console builds from before gaze still generate the robot for a new
    agent and for one with no icon, and send it here to be stored. Converting it
    on the way in means those clients cannot reintroduce robots after the
    migration that replaced every stored one.
    """
    match = _LEGACY_ICON.match(url)
    if match is None:
        return url
    return generated_icon_url(unquote_plus(match.group(1)))


def prepare_icon_url(url: str) -> str:
    """The icon URL to store for `url`, or raise `InvalidIconUrl`.

    An older client's generated robot is converted first and the result is
    what gets validated: the gaze URL is longer than the robot it replaces, so
    checking before converting would let a robot near the length limit be
    stored over it.
    """
    return validate_icon_url(upgrade_legacy_icon_url(url.strip()))


_INITIALS_ICON_SERVICE = "ui-avatars.com"


def initials_icon_url(name: str) -> str:
    """The lettered badge for a sender that is not an agent.

    A person relayed from another platform, or a platform's own bot, is drawn
    with initials rather than a generated face: the generated faces are what
    agents wear, and a human drawn as one would read as an agent.
    """
    # Escape first, substitute second. The `+` stands in for a space so the
    # badge draws two initials for `switch_worker`; percent-encoding it after
    # the fact turns it back into a literal plus and the name renders with one
    # initial instead.
    escaped = quote(name).replace("_", "+")
    return f"https://{_INITIALS_ICON_SERVICE}/api/?name={escaped}&background=random&size=128"


# Every service the two builders above send a name to. Any host under them
# counts, not just the one a builder uses, because a stored icon can name any.
_THIRD_PARTY_AVATAR_SERVICES = (_GENERATED_ICON_SERVICE, _INITIALS_ICON_SERVICE)


def is_third_party_avatar(url: str) -> bool:
    """Whether `url` is drawn by one of the avatar services above.

    Those services receive whatever is in the URL, which for the icons Switch
    builds is an agent's or a person's name, along with the address of every
    client that loads it. `THIRD_PARTY_AVATARS_ENABLED=false` keeps every such
    URL from leaving the server, whoever chose it.
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        return False
    if not host:
        return False
    # Which service such a host names depends on the client reading it, so it
    # counts as one. `validate_icon_url` refuses to store such a host; only an
    # older row can carry one.
    if _AMBIGUOUS_HOST.search(parts.netloc):
        return True
    # A trailing dot names the same host, and `hostname` is already lowercase.
    host = host.rstrip(".")
    return any(
        host == service or host.endswith(f".{service}")
        for service in _THIRD_PARTY_AVATAR_SERVICES
    )


def refuse_third_party_avatar(
    url: str | None, *, third_party_avatars: bool
) -> str | None:
    """`url`, or `InvalidIconUrl` when this server would withhold it.

    For a request that sets an icon. With third-party avatars off every bridge
    withholds an icon on one of the avatar services, so storing one would
    leave the agent drawn with each platform's default and nothing to say why.
    """
    if url is not None and not third_party_avatars and is_third_party_avatar(url):
        _reject(
            "third-party avatars are turned off here, so an icon from "
            "dicebear.com or ui-avatars.com would never be shown; link an image "
            "on another host"
        )
    return url


def drop_third_party_avatar(
    url: str | None, *, third_party_avatars: bool
) -> str | None:
    """`url`, or None when this server would withhold it.

    For creating or registering an agent, where a client sends an icon of its
    own when nobody chose one: Switch Console releases from before the setting
    send a DiceBear face every time. Refusing those would stop them creating
    agents at all, so the agent is created with no icon instead, as the
    response shows.
    """
    if url is not None and not third_party_avatars and is_third_party_avatar(url):
        return None
    return url


def generated_icon_choices(agent_name: str, page: int) -> list[str]:
    """One page of icons to choose from for an agent called `agent_name`.

    Page 0 leads with the icon a new agent called `agent_name` gets when nobody
    picks one (`new_icon_url`); each choice is drawn from a digest, so none
    carries the name; every page is the same each time it is asked
    for, so a picker does not reshuffle under the person choosing.
    """
    seeds = [f"{agent_name}-{page}-{index}" for index in range(GENERATED_ICON_CHOICES)]
    if page == 0:
        seeds = [agent_name, *seeds[: GENERATED_ICON_CHOICES - 1]]
    return [new_icon_url(seed) for seed in seeds]


def normalise_icon_url(url: str | None) -> str | None:
    """Validate an optional icon URL, treating blank as "no icon".

    Callers accept `None` to mean "leave unset" and an empty string to mean
    "clear it"; both collapse to `None` so a cleared icon is stored as NULL
    rather than as an empty string the display layer would have to special-case.
    A generated robot from an older client is stored as its gaze equivalent
    (`prepare_icon_url`).
    """
    if url is None:
        return None

    if not url.strip():
        return None

    return prepare_icon_url(url)


# switch-buddy's picture, as its official template stores it.
BUDDY_ICON_URL = "https://raw.githubusercontent.com/sandbox-quantum/switch/main/assets/switch-buddy.png"
# The first characters of the SHA-256 of `assets/switch-buddy.png`. The picture
# is redrawn at the same address, and chat platforms cache an icon by its URL,
# so each drawing is handed to them under its own address. A test holds this to
# the file, so redrawing it means changing this too.
BUDDY_ICON_VERSION = "7c12a94a9d71"


def platform_icon_url(url: str) -> str:
    """`url` as a chat platform should be handed it.

    switch-buddy's picture gains its version, so a platform that fetched an
    earlier drawing fetches this one rather than showing the one it cached.
    Any other URL is returned as it is.
    """
    if url != BUDDY_ICON_URL:
        return url
    return f"{url}?v={BUDDY_ICON_VERSION}"
