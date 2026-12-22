"""Supervised access: the only way an administrator of a shared install reads somebody's content (docs/SHARED.md).

It is a process of its own (`python -m wardroom.unlock`), with a database of its own (store.py) and its own credential for the
key service, and it is the only thing that hands content to an administrator. The main server has no route that does,
whoever asks; nothing here changes that.

What being separate protects against, on its own:

  * An approval cannot be made up in the main database or by the main server's code: it is a signature with a security key
    registered here, over the exact request, checked here (webauthn.py).
  * More than was approved is not opened: the view is limited to one namespace or one thread three times over (view.py),
    and ends when the time is up, which this service enforces whatever the key service is.
  * Nothing opens, and nothing is read, unless the log outside Wardroom confirmed the entry first (outlog.py).
  * People are told in Wardroom and by email whatever the main server does: this service writes the notice itself.

What it does not protect against: somebody who has taken over the main server, or this one, or the machine. The main server
can unwrap every namespace's key to run agents, and so can whoever controls it. Run this service as another system user,
with its own data directory and its own token for Vault: then a mistake in one is not a way into the other. On one machine
under one user the separation is between processes only. The key service cannot limit this service to one namespace
either (Vault's Transit engine has no such rule), so the scope is this code's. And whoever administers the key service and
is a Wardroom administrator as well can read everything without any of this.

    WARDROOM_UNLOCK_LOG, WARDROOM_UNLOCK_LOG_TOKEN_FILE, WARDROOM_UNLOCK_LOG_CA_FILE     the log outside (outlog.py); required
    WARDROOM_UNLOCK_HOME            its own data (default <home>/unlock)
    WARDROOM_UNLOCK_PORT            default 7701, on 127.0.0.1; the proxy sends /unlock/ here
    WARDROOM_UNLOCK_VAULT_TOKEN_FILE  its own Vault token, with the same rights as Wardroom's (decrypt is enough). Without it, Wardroom's
    WARDROOM_SMTP_...               mail (mail.py)
and the settings of Wardroom itself: WARDROOM_HOME, WARDROOM_PUBLIC_URL, WARDROOM_OIDC_ISSUER, WARDROOM_ENCRYPTION and what goes with it.
"""
from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

log = logging.getLogger("wardroom")


def from_environment(env: Mapping[str, str]):
    """(Unlock, public address, web folder). ValueError says what is missing."""
    from .. import config, mail
    from ..crypto import Keyring, KeyStore, Mode
    from ..sealing import from_environment as encryption_from
    from ..shared import from_environment as shared_from
    from . import outlog
    from .service import Place, Unlock
    from .store import Store
    shared = shared_from(env)
    if not shared:
        raise ValueError("The unlock service is for a shared install: set WARDROOM_OIDC_ISSUER and the rest as for Wardroom.")
    public = shared[0]
    encryption = encryption_from(env, shared=True)
    if encryption.kind == "vault" and env.get("WARDROOM_UNLOCK_VAULT_TOKEN_FILE", "").strip():
        encryption = replace(encryption, vault_token_file=Path(env["WARDROOM_UNLOCK_VAULT_TOKEN_FILE"].strip()).expanduser())
    elif encryption.kind == "vault":
        log.warning("WARDROOM_UNLOCK_VAULT_TOKEN_FILE is not set, so the unlock service uses Wardroom's token: Vault's log cannot tell the two apart")
    sink = outlog.from_setting(env.get("WARDROOM_UNLOCK_LOG", ""), env.get("WARDROOM_UNLOCK_LOG_TOKEN_FILE", ""), env.get("WARDROOM_UNLOCK_LOG_CA_FILE", ""))
    if sink.trial:
        log.warning("the unlock log is a file on this machine (%r). That is for trying it out only: whoever runs the machine can change it", sink)
    cfg = config.load()
    home = cfg.home
    store = Store(Path(env.get("WARDROOM_UNLOCK_HOME", "").strip() or home / "unlock").expanduser() / "unlock.db")
    ring = Keyring(Mode.REQUIRED, KeyStore(encryption.store_path(home), create=False), encryption.kms(home))
    place = Place(public, urlsplit(public).hostname or "")
    return Unlock(cfg.db_path, store, ring, sink, place, mail.from_environment(env), public), public, cfg.web_dir
