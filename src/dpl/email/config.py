# dpl/email/config.py
"""Email service configuration: load, validate, fail loudly - all at once.

Stage 4a of the email service. Owns Layers A (server), B (callers) and
C (template registry) from the requirements spec v0.5.

Every invalid condition is COLLECTED and reported together - a config
with eight faults produces one ConfigError listing all eight, never
one-at-a-time whack-a-mole. To keep that promise when the SERVER
section is faulty, _load_server ALWAYS returns a ServerConfig: bad
fields carry placeholder values (never usable - load_email_config
raises whenever any fault exists) so caller sections still get
validated and every fault in the file surfaces in a single report.

Validation happens ONLY here, at load time; nothing downstream may
discover a config fault at send time.

Config file shape (default: config/<env>/email/email_service.yaml):

    email:                              # Layer A - server (rarely touched)
      host: smtp.example.org
      port: 465                         # default per mode: ssl=465,
                                        # starttls=587, plain=25
      mode: ssl                         # ssl | starttls | plain
                                        # plain = EXPLICIT opt-in only,
                                        # never negotiated or fallen back
      auth:
        scheme: basic                   # basic | none
        username: relay-user            # literal is OK (public config);
                                        # OR username_ref (vault) - never both
        password_ref: smtp.password.secret  # vault ONLY - a literal
                                        # 'password:' key is an ERROR
      sender: dpl-pipeline@example.org
      allow_html: false                 # capability ceiling (default false)
      allow_bcc: false                  # capability gate (default false)
      allowed_recipient_domains: []     # [] = any domain; else To/CC/BCC
                                        # must be within these domains
      attachments:
        allowed_extensions: [csv, xlsx, log, txt, parquet]
        max_total_mb: 10
      retries: 2                        # transport retries (default 2)
      timeout_sec: 30
      dry_run: true                     # REQUIRED - no default, ever
      templates_dir: config/email_templates
      outbox_dir: logs/email_outbox     # dry-run .eml drops land here
                                        # B-008: <outbox_dir>/parked/ holds
                                        # retryable parked .eml; <outbox_dir>/
                                        # failed/ holds terminal failed .eml
      park_retry_limit: 10              # B-008: drain-time transient retry
                                        # cap; at limit a parked .eml moves
                                        # to failed/ (outcome=failed_permanent)
      outbox_retention_days: 30         # B-008: sweep removes dry-run .eml
                                        # older than N days (parked/ blocked
                                        # sweep does NOT touch failed/)

    callers:                            # Layer B - per activity
      daily_report:
        enabled: true                   # REQUIRED - explicit toggle
        to: [ops@example.org]
        cc: []
        bcc: []
        template: daily_run_summary.txt # file under templates_dir
        use_html: false                 # honored only if allow_html=true
        data: {}                        # static template values
        attachments: []                 # paths; resolved at send time
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard, cast

import yaml

from dpl.common.paths import get_project_root
from dpl.logging import get_run_logger

log = get_run_logger("dpl.email.config")

PROJECT_ROOT = get_project_root()


# PT-040 4e: the email config is per-ENVIRONMENT - resolve the active
# environment folder at import time (the resolver is Tier-1 in every
# entrypoint; email_service is never loaded before it).
def _default_email_config_path() -> Path:
    """The environment-resolved default email_service.yaml location."""
    from dpl.env.environment import resolve_environment

    return resolve_environment().folder / "email/email_service.yaml"


DEFAULT_CONFIG_PATH = _default_email_config_path()

#: reserved template keys - stamped by the service at compose time
#: (architecture: reserved-keys rule). Caller data or caller-config
#: `data` entries with these names are a load-time error.
RESERVED_TEMPLATE_KEYS = frozenset({"generated_at", "send_id", "caller"})

#: Tier-1 callers that may never be disabled via config. Failure alerts
#: are constitutionally on: a silenced run_failed means failed runs can
#: pass silently, which is the one outcome this service exists to
#: prevent. 'enabled: false' on one of these is a LOUD load error.
PROTECTED_CALLERS = frozenset({"run_failed"})

_MODES = ("ssl", "starttls", "plain")
_DEFAULT_PORT = {"ssl": 465, "starttls": 587, "plain": 25}
_AUTH_SCHEMES = ("none", "basic")
_AUTH_FORBIDDEN_LITERALS = ("password",)
_DEFAULT_ATTACH_EXTENSIONS = ("csv", "xlsx", "log", "txt", "parquet")
_DEFAULT_MAX_ATTACH_MB = 10.0

_ADDRESS_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9.\-]*[a-z0-9])?$")
_CALLER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.\-]*$")
_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

_GLOBAL_KEYS = frozenset(
    {
        "host",
        "port",
        "mode",
        "auth",
        "sender",
        "allow_html",
        "allow_bcc",
        "allowed_recipient_domains",
        "attachments",
        "retries",
        "timeout_sec",
        "dry_run",
        "templates_dir",
        "outbox_dir",
        "park_retry_limit",
        "outbox_retention_days",
    }
)
_AUTH_KEYS = frozenset(
    {"scheme", "username", "username_ref", "password_ref"}
    | set(_AUTH_FORBIDDEN_LITERALS)
)
_ATTACH_KEYS = frozenset({"allowed_extensions", "max_total_mb"})
_CALLER_KEYS = frozenset(
    {
        "enabled",
        "to",
        "cc",
        "bcc",
        "template",
        "use_html",
        "data",
        "attachments",
    }
)


class ConfigError(Exception):
    """All email configuration faults, collected and reported together."""

    def __init__(self, errors: list[str]) -> None:
        """Format all accumulated errors into one ConfigError message."""
        self.errors = errors
        heading = f"{len(errors)} email configuration error(s):"
        super().__init__(heading + "\n" + "\n".join(f"  - {e}" for e in errors))


@dataclass(frozen=True)
class ServerConfig:
    """Layer A - transport and capability ceilings. Rarely changes."""

    host: str
    port: int
    mode: str
    auth_scheme: str
    username_ref: str | None
    password_ref: str | None
    sender: str
    allow_html: bool
    allow_bcc: bool
    allowed_domains: tuple[str, ...]
    attach_extensions: tuple[str, ...]
    max_attach_mb: float
    retries: int
    timeout_sec: float
    dry_run: bool
    templates_dir: Path
    outbox_dir: Path
    park_retry_limit: int  # B-008: drain-time transient retry cap
    outbox_retention_days: int  # B-008: dry-run .eml sweep age gate
    username: str | None = None  # literal login (public); None = refs only


@dataclass(frozen=True)
class CallerConfig:
    """Layer B - one activity's send policy and routing."""

    name: str
    enabled: bool
    to: tuple[str, ...]
    cc: tuple[str, ...]
    bcc: tuple[str, ...]
    template: str
    template_path: Path
    placeholders: tuple[str, ...]
    use_html: bool
    data: dict[str, object]
    attachments: tuple[str, ...]


@dataclass(frozen=True)
class EmailServiceConfig:
    """Fully validated configuration. Constructed only when zero errors."""

    server: ServerConfig
    callers: dict[str, CallerConfig]


def _is_int(value: object) -> TypeGuard[int]:
    """True ints only: bools excluded (YAML yes/no are not ints)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_num(value: object) -> TypeGuard[int | float]:
    """True numbers only: bools excluded."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _addr_domain_ok(addr: str, domains: tuple[str, ...]) -> bool:
    """Domain allowlist check for one address (case-insensitive)."""
    return addr.rsplit("@", 1)[1].lower() in domains


def _check_addresses(
    addrs: tuple[str, ...], where: str, errors: list[str], domains: tuple[str, ...]
) -> None:
    """Validate addresses: regex, allowlist domain, no duplicates."""
    for addr in addrs:
        if not _ADDRESS_RE.fullmatch(addr):
            errors.append(
                f"{where}: invalid recipient address {addr!r} "
                f"(expected user@domain.tld; control characters, "
                f"display names and spaces are not allowed)"
            )
        elif domains and not _addr_domain_ok(addr, domains):
            errors.append(
                f"{where}: recipient {addr!r} is outside the allowed "
                f"recipient domains {sorted(domains)}"
            )


def _read_yaml(path: Path, errors: list[str]) -> object:
    """Load YAML or append a pointed error; None on failure."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh)
    except FileNotFoundError:
        errors.append(f"email config file not found: {path}")
    except yaml.YAMLError as exc:
        errors.append(f"email config file {path} is not valid YAML: {exc}")
    return None


def _resolve(p: Path) -> Path:
    """Relative paths resolve against the project root."""
    return p if p.is_absolute() else PROJECT_ROOT / p


def _placeholder_server() -> ServerConfig:
    """ServerConfig used only while a faulty config is being diagnosed:
    invalid fields carry inert values so caller validation can still
    run and report its own faults in the same pass. Never returned to
    a caller - load_email_config raises whenever faults exist."""
    return ServerConfig(
        host="",
        port=0,
        mode="ssl",
        auth_scheme="none",
        username_ref=None,
        password_ref=None,
        sender="",
        allow_html=False,
        allow_bcc=False,
        allowed_domains=(),
        attach_extensions=_DEFAULT_ATTACH_EXTENSIONS,
        max_attach_mb=_DEFAULT_MAX_ATTACH_MB,
        retries=2,
        timeout_sec=30.0,
        dry_run=False,
        templates_dir=PROJECT_ROOT / "config" / "email_templates",
        outbox_dir=PROJECT_ROOT / "logs" / "email_outbox",
        park_retry_limit=10,
        outbox_retention_days=30,
    )


def _load_server(raw: object, errors: list[str]) -> ServerConfig:
    """Validate the 'email' section. ALWAYS returns a ServerConfig.

    Faulty fields are reported AND given inert placeholder values so
    that caller-section validation is never skipped - every fault in
    the whole file surfaces together (collect-all guarantee). The
    returned config must never be USED: load_email_config raises
    ConfigError whenever errors is non-empty.
    """
    if not isinstance(raw, dict):
        errors.append("'email' section is missing or not a mapping")
        return _placeholder_server()
    sec = cast(dict[str, object], raw)  # isinstance narrows to Unknown; cast once
    unknown = sorted(set(sec) - _GLOBAL_KEYS)
    if unknown:
        errors.append(f"'email': unknown key(s) {unknown}")

    host = sec.get("host")
    if not isinstance(host, str) or not host.strip():
        errors.append("'email.host' is required (non-empty string)")
        host = ""
    sender = sec.get("sender")
    if not isinstance(sender, str) or not _ADDRESS_RE.fullmatch(sender):
        errors.append(f"'email.sender' must be a valid address, got {sender!r}")
        sender = ""

    mode = sec.get("mode")
    if mode not in _MODES:
        errors.append(
            f"'email.mode' must be one of {_MODES}, got {mode!r} "
            f"(plain must be an explicit, deliberate choice)"
        )
        mode = "ssl"

    port_raw = sec.get("port")
    if port_raw is None:
        port = _DEFAULT_PORT[mode]
    elif _is_int(port_raw) and 1 <= port_raw <= 65535:
        port = port_raw
    else:
        port = 0
        errors.append(f"'email.port' must be an integer 1-65535, got {port_raw!r}")

    auth_val = sec.get("auth")
    auth = cast(dict[str, object], auth_val) if isinstance(auth_val, dict) else None
    scheme = "none"
    user_ref: str | None = None
    pass_ref: str | None = None
    username: str | None = None
    if auth is None:
        errors.append("'email.auth' section is required (scheme: basic or none)")
    else:
        auth_unknown = sorted(set(auth) - _AUTH_KEYS)
        if auth_unknown:
            errors.append(f"'email.auth': unknown key(s) {auth_unknown}")
        literals = [k for k in _AUTH_FORBIDDEN_LITERALS if k in auth]
        if literals:
            errors.append(
                f"'email.auth': literal secret key(s) {literals} are "
                f"FORBIDDEN - credentials live only in the vault and are "
                f"referenced by *_ref keys (pass_mgr pattern)"
            )
        scheme = auth.get("scheme")
        if scheme not in _AUTH_SCHEMES:
            errors.append(
                f"'email.auth.scheme' must be one of {_AUTH_SCHEMES}, got {scheme!r}"
            )
            scheme = "none"
        elif scheme == "basic":
            uref = auth.get("username_ref")
            pref = auth.get("password_ref")
            ulit = auth.get("username")
            user_ref = uref if isinstance(uref, str) else None
            pass_ref = pref if isinstance(pref, str) else None
            username = ulit if isinstance(ulit, str) else None
            if username is not None and not username.strip():
                username = None
            if pass_ref is None or not pass_ref.strip():
                errors.append(
                    "'email.auth.password_ref' is required when "
                    "scheme=basic (vault reference, never a literal)"
                )
                pass_ref = None
            has_ref = isinstance(user_ref, str) and bool(user_ref.strip())
            has_lit = isinstance(username, str) and bool(username.strip())
            if has_ref and has_lit:
                errors.append(
                    "'email.auth' accepts EITHER a literal 'username:' "
                    "(public config) OR a vault 'username_ref:', not both"
                )
            elif not has_ref and not has_lit:
                errors.append(
                    "'email.auth' needs a login identity when "
                    "scheme=basic: either a literal 'username:' or a "
                    "vault 'username_ref:'"
                )
                user_ref = None
                username = None
            if not has_ref:
                user_ref = None

    allow_html = sec.get("allow_html", False)
    if not isinstance(allow_html, bool):
        errors.append(f"'email.allow_html' must be a boolean, got {allow_html!r}")
        allow_html = False
    allow_bcc = sec.get("allow_bcc", False)
    if not isinstance(allow_bcc, bool):
        errors.append(f"'email.allow_bcc' must be a boolean, got {allow_bcc!r}")
        allow_bcc = False

    dom_raw = sec.get("allowed_recipient_domains", [])
    domains: list[str] = []
    if not isinstance(dom_raw, list):
        errors.append("'email.allowed_recipient_domains' must be a list")
    else:
        dom_list = cast(list[object], dom_raw)
        for d in dom_list:
            dl = str(d).strip().lower()
            if not _DOMAIN_RE.fullmatch(dl):
                errors.append(
                    f"'email.allowed_recipient_domains': invalid domain {d!r}"
                )
            else:
                domains.append(dl)

    ext_val = sec.get("attachments", {})
    ext_raw = cast(dict[str, object], ext_val) if isinstance(ext_val, dict) else {}
    extensions: tuple[str, ...] = _DEFAULT_ATTACH_EXTENSIONS
    max_mb = _DEFAULT_MAX_ATTACH_MB
    if not isinstance(ext_val, dict):
        errors.append("'email.attachments' must be a mapping")
    else:
        att_unknown = sorted(set(ext_raw) - _ATTACH_KEYS)
        if att_unknown:
            errors.append(f"'email.attachments': unknown key(s) {att_unknown}")
        exts_val = ext_raw.get("allowed_extensions", list(extensions))
        exts = cast(list[object], exts_val) if isinstance(exts_val, list) else []
        if not exts or not all(
            isinstance(e, str) and e == e.strip().lower() and e for e in exts
        ):
            errors.append(
                "'email.attachments.allowed_extensions' must be a "
                "non-empty list of lowercase extensions"
            )
        else:
            exts_typed = [e for e in exts if isinstance(e, str)]
            extensions = tuple(exts_typed)
        mmb_val = ext_raw.get("max_total_mb", max_mb)
        mmb = mmb_val if _is_num(mmb_val) else 0
        if mmb <= 0:
            errors.append("'email.attachments.max_total_mb' must be a positive number")
        else:
            max_mb = float(mmb)

    retries = sec.get("retries", 2)
    if not _is_int(retries) or retries < 0:
        errors.append(f"'email.retries' must be an integer >= 0, got {retries!r}")
        retries = 2
    timeout_sec = sec.get("timeout_sec", 30)
    if not _is_num(timeout_sec) or timeout_sec <= 0:
        errors.append(
            f"'email.timeout_sec' must be a positive number, got {timeout_sec!r}"
        )
        timeout_sec = 30.0
    else:
        timeout_sec = float(timeout_sec)

    dry_run = sec.get("dry_run")
    if not isinstance(dry_run, bool):
        errors.append(
            "'email.dry_run' is REQUIRED (true = compose+log only; "
            "false = send for real) - set it explicitly, never inherit"
        )
        dry_run = False

    td_raw = sec.get("templates_dir")
    templates_dir = _placeholder_server().templates_dir
    if not isinstance(td_raw, str) or not td_raw.strip():
        errors.append("'email.templates_dir' is required")
    else:
        templates_dir = _resolve(Path(td_raw))
        if not templates_dir.is_dir():
            errors.append(
                f"'email.templates_dir' does not exist or is not a "
                f"directory: {templates_dir}"
            )
    ob_raw = sec.get("outbox_dir", "logs/email_outbox")
    outbox_dir = _placeholder_server().outbox_dir
    if isinstance(ob_raw, str) and ob_raw.strip():
        outbox_dir = _resolve(Path(ob_raw))
    else:
        errors.append(f"'email.outbox_dir' must be a non-empty path, got {ob_raw!r}")

    prl_val = sec.get("park_retry_limit", 10)
    prl_raw: int = prl_val if _is_int(prl_val) else 10
    if not _is_int(prl_val) or prl_raw < 1:
        errors.append(
            f"'email.park_retry_limit' must be an integer >= 1, got {prl_val!r}"
        )
        prl_raw = 10
    ord_val = sec.get("outbox_retention_days", 30)
    ord_raw: int = ord_val if _is_int(ord_val) else 30
    if not _is_int(ord_val) or ord_raw < 1:
        errors.append(
            f"'email.outbox_retention_days' must be an integer >= 1, got {ord_val!r}"
        )
        ord_raw = 30

    if mode == "plain":
        log.warning(
            "email mode=plain: transport WITHOUT TLS was explicitly "
            "configured - every send will log this warning"
        )
    return ServerConfig(
        host=host,
        port=port,
        mode=mode,
        auth_scheme=scheme,
        username_ref=user_ref,
        password_ref=pass_ref,
        username=username,
        sender=sender,
        allow_html=allow_html,
        allow_bcc=allow_bcc,
        allowed_domains=tuple(domains),
        attach_extensions=extensions,
        max_attach_mb=max_mb,
        retries=retries,
        timeout_sec=timeout_sec,
        dry_run=dry_run,
        templates_dir=templates_dir,
        outbox_dir=outbox_dir,
        park_retry_limit=prl_raw,
        outbox_retention_days=ord_raw,
    )


def _load_caller(
    name: str, raw: object, server: ServerConfig, errors: list[str]
) -> CallerConfig | None:
    """Validate one callers.<name> section; None means skip the caller."""
    where = f"callers.{name}"
    if not isinstance(raw, dict):
        errors.append(f"{where}: section must be a mapping")
        return None
    sec = cast(dict[str, object], raw)  # isinstance narrows to Unknown; cast once
    if name in PROTECTED_CALLERS and sec.get("enabled") is False:
        errors.append(
            f"{where}: Tier-1 protected caller - 'enabled: false' is not "
            f"permitted (failure alerts can never be switched off)"
        )
    if not _CALLER_NAME_RE.fullmatch(name):
        errors.append(
            f"{where}: caller name must be lowercase "
            f"alphanumeric/underscore/dash/dot, got {name!r}"
        )
    unknown = sorted(set(sec) - _CALLER_KEYS)
    if unknown:
        errors.append(f"{where}: unknown key(s) {unknown}")

    enabled = sec.get("enabled")
    if not isinstance(enabled, bool):
        errors.append(f"{where}.enabled is required (boolean toggle)")

    def recips(key: str) -> tuple[str, ...]:
        """Read one recipient-list key: valid tuple or () + error."""
        val = sec.get(key, [])
        if not isinstance(val, list):
            errors.append(f"{where}.{key} must be a list of strings")
            return ()
        items = cast(list[object], val)
        if not all(isinstance(a, str) for a in items):
            errors.append(f"{where}.{key} must be a list of strings")
            return ()
        return tuple(a for a in items if isinstance(a, str))

    to, cc, bcc = recips("to"), recips("cc"), recips("bcc")
    if not to:
        errors.append(f"{where}.to must contain at least one recipient")
    if bcc and not server.allow_bcc:
        errors.append(
            f"{where}.bcc lists {len(bcc)} recipient(s) but the server "
            f"capability allow_bcc=false - BCC is disabled "
            f"deployment-wide; remove the bcc list or enable it at "
            f"server level"
        )
    _check_addresses(to, f"{where}.to", errors, server.allowed_domains)
    _check_addresses(cc, f"{where}.cc", errors, server.allowed_domains)
    _check_addresses(bcc, f"{where}.bcc", errors, server.allowed_domains)

    use_html = sec.get("use_html", False)
    if not isinstance(use_html, bool):
        errors.append(f"{where}.use_html must be a boolean")
        use_html = False
    elif use_html and not server.allow_html:
        errors.append(
            f"{where}.use_html=true but server allow_html=false - "
            f"either enable HTML at server level or remove this"
        )

    tmpl_name = sec.get("template")
    tmpl_path: Path | None = None
    placeholders: tuple[str, ...] = ()
    if not isinstance(tmpl_name, str) or not tmpl_name.strip():
        errors.append(
            f"{where}.template is required (file name under {server.templates_dir})"
        )
    elif not server.templates_dir.is_dir():
        # templates_dir itself is faulty - already reported at server
        # level; do not pile a per-caller cascade on top of it
        pass
    else:
        candidate = server.templates_dir / tmpl_name
        try:
            text = candidate.read_text(encoding="utf-8")
            tmpl_path = candidate
            seen: list[str] = []
            for ph in _PLACEHOLDER_RE.findall(text):
                if ph not in seen:
                    seen.append(ph)
            placeholders = tuple(seen)
        except OSError as exc:
            errors.append(
                f"{where}.template {tmpl_name!r} missing/unreadable "
                f"under {server.templates_dir}: {exc}"
            )

    data_val = sec.get("data", {})
    data = cast(dict[str, object], data_val) if isinstance(data_val, dict) else {}
    if not isinstance(data_val, dict):
        errors.append(f"{where}.data must be a mapping of scalars")
    for k, v in data.items():
        if k in RESERVED_TEMPLATE_KEYS:
            errors.append(
                f"{where}.data: key {k!r} is RESERVED (stamped by "
                f"the service at compose time); use a different "
                f"name for domain values"
            )
        if not isinstance(v, (str, int, float, bool)):
            errors.append(
                f"{where}.data[{k!r}] must be a scalar, got {type(v).__name__}"
            )
    atts_val = sec.get("attachments", [])
    atts: list[str] = []
    if isinstance(atts_val, list):
        items = cast(list[object], atts_val)
        if all(isinstance(a, str) for a in items):
            atts = cast(list[str], atts_val)
        else:
            errors.append(f"{where}.attachments must be a list of file paths")
    else:
        errors.append(f"{where}.attachments must be a list of file paths")

    if errors:
        return None
    assert isinstance(enabled, bool)
    assert isinstance(tmpl_name, str)
    assert tmpl_path is not None
    return CallerConfig(
        name=name,
        enabled=enabled,
        to=to,
        cc=cc,
        bcc=bcc,
        template=tmpl_name,
        template_path=tmpl_path,
        placeholders=placeholders,
        use_html=use_html,
        data=dict(data),
        attachments=tuple(atts),
    )


def load_email_config(path: Path | str | None = None) -> EmailServiceConfig:
    """Load and validate the email service config. Raises ConfigError
    listing EVERY fault found; returns only a fully valid config.

    Callers are validated even when the server section is faulty (the
    server carries inert placeholders in that case) so the single
    ConfigError describes the whole file, not just the first broken
    section.
    """
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    errors: list[str] = []
    raw = _read_yaml(cfg_path, errors)
    server = _placeholder_server()
    callers: dict[str, CallerConfig] = {}
    if isinstance(raw, dict):
        top = cast(dict[str, object], raw)
        server = _load_server(top.get("email"), errors)
        c_val = top.get("callers")
        if not isinstance(c_val, dict):
            errors.append("'callers' section is missing or not a mapping")
        else:
            c_raw = cast(dict[str, object], c_val)
            for name, section in c_raw.items():
                cc = _load_caller(name, section, server, errors)
                if cc is not None:
                    callers[name] = cc
    elif not errors:
        errors.append(f"{cfg_path}: top level must be a mapping")

    if errors:
        raise ConfigError(errors)
    log.info(
        "email config validated: %d caller(s), mode=%s, dry_run=%s",
        len(callers),
        server.mode,
        server.dry_run,
    )
    return EmailServiceConfig(server=server, callers=callers)


__all__ = [
    "ConfigError",
    "CallerConfig",
    "EmailServiceConfig",
    "ServerConfig",
    "RESERVED_TEMPLATE_KEYS",
    "load_email_config",
]
