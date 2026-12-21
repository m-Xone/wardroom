"""Whether the settings of a shared install work, before anybody depends on them. For the launcher's guided set-up:

    python -m wardroom.setup_check sign-in      the identity provider answers and has what is needed
    python -m wardroom.setup_check keys         the organization key closes something and opens it again

Reads the same variables as the service (docs/SHARED.md). Prints one sentence; exits 0 when it works.
"""
from __future__ import annotations

import asyncio
import os
import secrets
import sys
from pathlib import Path
from typing import Mapping


async def sign_in(env: Mapping[str, str]) -> str:
    from .oidc import Provider
    from .shared import from_environment
    found = from_environment(env)
    if found is None:
        raise ValueError("WARDROOM_OIDC_ISSUER is not set")
    config = found[1]
    await Provider(config).metadata()
    if config.client_secret_file is not None:
        config.client_secret()                        # there, and readable by this user
    return f"The identity provider at {config.issuer} answers."


async def keys(env: Mapping[str, str], home: Path) -> str:
    from .sealing import from_environment
    wanted = from_environment(env, shared=False)      # the recovery kit comes after this, and is asked for when the service starts
    if wanted is None:
        raise ValueError("WARDROOM_ENCRYPTION is not set")
    if wanted.kind == "file":
        return "The organization key will be made in a file on this machine when Wardroom first starts."
    kms, sample = wanted.kms(home), secrets.token_bytes(32)
    if await kms.unwrap(await kms.wrap(sample, "setup-check"), "setup-check") != sample:
        raise ValueError("Vault did not open what it had just closed")
    return f"The key “{wanted.vault_key}” in Vault works."


def main(argv: list[str], env: Mapping[str, str] | None = None) -> int:
    from . import config
    env = os.environ if env is None else env
    if argv not in (["sign-in"], ["keys"]):
        print("usage: python -m wardroom.setup_check sign-in | keys")
        return 2
    try:
        print(asyncio.run(sign_in(env) if argv == ["sign-in"] else keys(env, Path(env.get("WARDROOM_HOME") or config.default_home("wardroom")))))
        return 0
    except Exception as e:                            # whatever it is, the person setting this up has to hear of it in a sentence
        print(str(e) or e.__class__.__name__)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
