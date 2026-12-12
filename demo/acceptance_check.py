"""Acceptance check: the vault tool wrote it, the library reads it.

The PUBLIC interface only - this is the pattern operators should copy:
resolve_environment() decides the active env (nothing hard-coded),
pass_mgr.init() + get_secret() are the whole surface, values print
MASKED, and the verdict is COUNT-ONLY - the vault's key namespace is
never dumped. Any fault fails LOUD: that is what an acceptance check
is for.
"""

from dpl import secrets as pass_mgr
from dpl.env.environment import resolve_environment


def mask(value: str) -> str:
    """Show enough to prove retrieval, not enough to leak on screen."""
    return value[:4] + "*" * max(len(value) - 4, 4)


def main() -> int:
    # The ACTIVE environment (config/environment.yaml) decides everything;
    # no machine, no env word, no private module is hard-coded here.
    env = resolve_environment()
    pass_mgr.init(env.folder / "secrets" / "pass_mgr.yaml")

    # NAMES are machine-local config (the active env's secrets mapping);
    # swap in the names your vault defines. The verdict counts successes -
    # the key namespace itself is never printed.
    names = ("ora_db.user1.password",)
    retrieved = 0
    for name in names:
        print(f"{name:45s} -> {mask(pass_mgr.get_secret(name))}")
        retrieved += 1

    print(
        f"ACCEPTANCE PASS: {retrieved}/{len(names)} name(s) retrieved "
        "via the public interface"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
