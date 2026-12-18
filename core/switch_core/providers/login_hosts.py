"""Hosts a login given to a Switch Cloud box needs its agents to reach, beyond
its provider's own egress part: today a Copilot token made in a GitHub
Enterprise Cloud with data residency (GHE.com) tenant, whose CLI calls the
tenant's API and Copilot API (`api.<tenant>.ghe.com`,
`copilot-api.<tenant>.ghe.com`).

The box's controller reports them (`machine.login_hosts`) while it holds such
a login; Core keeps them with the machine and lists them for the hosted
egress lists, which let that box's agents through to them. Only these two
shapes are taken, anywhere along the way: a box can't widen its egress to any
other host by reporting one.
"""

from __future__ import annotations

import re

# `api.` or `copilot-api.` and one GHE.com tenant label.
LOGIN_HOST_RE = re.compile(
    r"(?:api|copilot-api)\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.ghe\.com"
)
# Two hosts per tenant; room for a few, never a list.
MAX_LOGIN_HOSTS = 8


def valid_login_hosts(value: object) -> list[str]:
    """The login hosts in `value` that have a shape a box may report, each
    once, in order, at most `MAX_LOGIN_HOSTS`; anything else is dropped."""
    if not isinstance(value, list):
        return []
    hosts: list[str] = []
    for host in value:
        if (
            isinstance(host, str)
            and LOGIN_HOST_RE.fullmatch(host)
            and host not in hosts
        ):
            hosts.append(host)
    return hosts[:MAX_LOGIN_HOSTS]
