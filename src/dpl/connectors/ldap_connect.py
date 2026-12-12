# dpl/connectors/ldap_connect.py (moved from stg/lib/ldap_connect.py, T-002 B-006b)
"""LDAP connection layer for Active Directory extraction.

Contract mirrors oracle_connect.py at the connection level:
    - NTLM bind; password fetched from the pass_mgr vault via the user's
      credential_ref (vault method per default_method in pass_mgr.<env>.yaml)
    - one shared connection per folder; lifecycle owned by the extractor
    - paged-search generator streams entries page by page (memory-bounded,
      same discipline as oracle_connect.iter_batches)

"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Literal

from ldap3 import ALL, NTLM, SIMPLE, SUBTREE, Connection, Server
from schema import And, Forbidden, Optional, Schema

from dpl import secrets as pass_mgr
from dpl.common.pause import pause_block_ok
from dpl.logging import get_run_logger

__func_msg__ = {
    "name": "ldap connection",
    "invocation": "",
    "category": "extraction",
    "purpose": (
        "LDAP connection layer for Active Directory extraction:\n"
        "   1. NTLM/Plain bind with vault-sourced credentials,\n"
        "   2. paged search streaming entries page by page (memory-bounded)"
    ),
}

log = get_run_logger("dpl.ldap")

# PT-040 4b: manual-CLI hint path - values live in the ACTIVE env
# folder (config/<env>/extractors/).
CONFIG_FILE = "<env-folder>/stg/ad_to_stg.yaml"
PAGE_SIZE_DEFAULT = 500
# PT-046 C3: Literal-typed so static checkers can verify the mapping
# covers the ldap3 SDK's accepted authentication literals exactly.
LdapAuthName = Literal["ntlm", "simple"]
AUTH_MAP: dict[LdapAuthName, Literal["NTLM", "SIMPLE"]] = {
    "ntlm": NTLM,
    "simple": SIMPLE,
}

# The LDAP config contract. Sole owner: this module (the AD connector).
LDAP_CONFIG_SCHEMA = Schema(
    {
        "connections": {
            str: {
                "type": And(str, len, lambda t: t.lower() == "ldap"),
                "schema": And(str, len, lambda v: v in ("auto", "manual")),
                # PT-034: operator-declared schema ownership, required.
                # AD is hand-curated by design -> these connections carry
                # 'manual' in the yaml.
                "uri": And(str, len),
                Forbidden("username"): object,  # legacy keys refused - the
                Forbidden("secret"): object,  # users-map is the contract now
                "users": {
                    str: {  # NTLM login string 'DOMAIN\user' - the map key
                        "credential_ref": And(str, len),
                        Optional(str): object,
                    }
                },
                # PT-046 C3: closed vocabulary - must match AUTH_MAP keys
                # exactly (LdapAuthName). Bad word -> loud schema refusal at
                # config load, not a KeyError deep in the connection layer.
                Optional("auth", default="ntlm"): And(
                    str, len, lambda v: v.lower() in ("ntlm", "simple")
                ),
                Optional("page_size", default=500): And(int, lambda n: n > 0),
                "folder": And(str, len),
                Optional("pause"): pause_block_ok,  # PT-014 folder-level
                Optional(str): object,
            }
        },
        Optional("transforms"): {Optional(str): object},
        "tables": [
            {
                "connection": And(str, len),
                "schema": And(str, len),
                "name": And(str, len),
                "search_base": And(str, len),
                "filter": And(str, len),
                Optional("pause"): pause_block_ok,  # PT-014 table-level
                Optional(str): object,
            }
        ],
        Optional(str): object,
    }
)


@contextmanager
def connect(cfg: dict, conn_name: str):
    """Open one LDAP connection (context-managed) and yield it bound.

    cfg: full extractor config dict (connections keyed by name).
    conn_name: entry in connections (e.g. ad_main).
    """
    conn_cfg = cfg["connections"][conn_name]
    uri = conn_cfg["uri"]
    auth_name = conn_cfg.get("auth", "ntlm").lower()

    users = conn_cfg.get("users") or {}
    if not users:
        raise ValueError(
            f"Connection '{conn_name}' declares no users: section. Add a "
            f"user (NTLM login, 'DOMAIN\\user') with a credential_ref "
            f"pointing into the vault."
        )
    # one connection = one login: first declared user binds
    username, user_cfg = next(iter(users.items()))
    password = pass_mgr.get_secret(user_cfg["credential_ref"])
    log.info("connecting to %s as %s (auth=%s)", uri, username, auth_name)

    server = Server(uri, get_info=ALL, connect_timeout=10)
    conn = Connection(
        server,
        user=username,
        password=password,
        authentication=AUTH_MAP[auth_name],
        auto_bind=True,
        receive_timeout=60,
    )
    try:
        if not conn.bound:
            raise ConnectionError(f"ldap bind failed: {conn_name}")
        log.info("connected: %s", conn.extend.standard.who_am_i())
        yield conn
    finally:
        conn.unbind()
        log.info("connection closed: %s", uri)


def iter_paged(
    conn: Connection,
    search_base: str,
    search_filter: str,
    attributes: list[str],
    page_size: int | None = None,
):
    """Yield entry attribute dicts from a paged subtree search.

    Generator - one page at a time, so memory stays bounded regardless of
    result-set size. Entry attribute values are lists for multi-valued
    attributes and scalars for single-valued ones (caller normalizes).
    """
    page_size = page_size or PAGE_SIZE_DEFAULT
    entries = conn.extend.standard.paged_search(
        search_base,
        search_filter,
        search_scope=SUBTREE,
        attributes=attributes,
        paged_size=page_size,
        generator=True,
    )
    for entry in entries:
        if entry.get("type") != "searchResEntry":
            continue  # skip searchResRef referrals
        yield entry["attributes"]
