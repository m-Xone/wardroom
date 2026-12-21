"""A custom model endpoint and environment, set by the user in Settings (docs/API.md §1.6).

Three things can be set: the base URL of the model API, the name each catalogue model is sent under, and named
environment variables for this service. The same three can be taken, in place, from the `env` object of Claude
Code's own settings file.

For every name there are three layers, highest first:

  1. what is set in Wardroom's Settings: base URL, model names and the Claude Code switch in the settings table;
     variables in `<home>/secrets/env.json` (mode 0600), never in the database;
  2. Claude Code's settings file, when the user has turned that on. It is read at use (at start-up, when the
     setting changes, and when asked to re-read) and its values are never stored;
  3. what the service process was started with.

The winning value of each variable is put into this process's environment (procenv.py), and taken back out, to
whatever the process had before, when its layer goes away. Nothing here reaches a sandbox, the egress proxy, Stoa
or a hosted app, and no agent tool can read or change any of it: it is the user's, like the spending ceilings.

A secret's value (endpoint_rules.is_secret) is used but never returned by `describe()`, never logged and never put
in an event. `version` goes up whenever something a model call uses has changed; the provider rebuilds its client
when it sees a new one.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import logging
import os
import platform
import secrets
import sys
from pathlib import Path
from urllib.request import getproxies_environment

from . import endpoint_rules as rules
from . import models, procenv
from .config import Config
from .db import DB, now
from .secretfile import write_private

log = logging.getLogger("wardroom.endpoint")

# What else decides who can read along on the way to the model API, besides proxies: which certificates are trusted, and a file
# that the keys of every connection are written to.
CERTIFICATES, TLS_KEYS = ("SSL_CERT_FILE", "SSL_CERT_DIR"), "SSLKEYLOGFILE"


def _in_wsl() -> bool:
    return sys.platform == "linux" and ("microsoft" in platform.release().lower() or bool(os.environ.get("WSL_DISTRO_NAME")))


class Endpoint:
    def __init__(self, cfg: Config, db: DB, *, windows: bool | None = None, wsl: bool | None = None,
                 mnt_root: Path | str = "/mnt"):
        self.cfg, self.db = cfg, db
        self.windows = (os.name == "nt") if windows is None else windows     # names compare without case there
        self.wsl = _in_wsl() if wsl is None else wsl
        self.mnt_root = Path(mnt_root)                # where WSL mounts the Windows drives
        self.version = 0
        self._settings = self._load_settings()
        self._env = self._load_env()
        self._claude = self._unread()
        self._candidates: list[str] | None = None
        self._plan_now: dict[str, tuple[str, str]] = {}
        self._state: tuple | None = None
        if self._settings["claude_settings"]["enabled"]:
            self._read_claude()
        self._apply()

    # ------------------------------------------------------------------ what is stored
    def _load_settings(self) -> dict:
        """The stored settings, checked again: a row that was damaged or edited by hand falls back to the default
        for that part, it is never applied as it is."""
        out = {"base_url": "", "model_names": {}, "claude_settings": {"enabled": False, "path": ""}}
        try:
            raw = self.db.get_setting("endpoint")
        except ValueError:
            raw = None
        if not isinstance(raw, dict):
            return out
        try:
            out["base_url"] = rules.check_base_url(raw.get("base_url"))
        except ValueError:
            log.warning("the stored base URL is not valid and is ignored")
        names = raw.get("model_names")
        for model_id, name in (names.items() if isinstance(names, dict) else ()):
            try:
                name = rules.check_model_name(name)
            except ValueError:
                continue
            if model_id in models.CATALOG and name:
                out["model_names"][model_id] = name
        claude = raw.get("claude_settings")
        if isinstance(claude, dict):
            try:
                out["claude_settings"] = {"enabled": claude.get("enabled") is True, "path": rules.check_path(claude.get("path"))}
            except ValueError:
                log.warning("the stored path of Claude Code's settings is not valid; the file is not used")
        return out

    def _load_env(self) -> dict[str, str]:
        try:
            raw = json.loads(self.cfg.env_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            log.warning("the stored environment variables could not be read and are ignored")
            return {}
        env: dict[str, str] = {}
        for name, value in (raw.items() if isinstance(raw, dict) else ()):
            if len(env) >= rules.MAX_VARS:
                break
            try:
                key = rules.check_name(name, self.windows)
                env[key] = rules.check_value(key, value)
            except ValueError:
                log.warning("a stored environment variable breaks the rules for one and is ignored")
        return env

    def _write_env(self, env: dict[str, str]) -> None:
        if env:
            write_private(self.cfg.env_path, json.dumps(env, indent=1, sort_keys=True) + "\n")
        else:
            self.cfg.env_path.unlink(missing_ok=True)

    # ------------------------------------------------------------------ Claude Code's settings file
    @staticmethod
    def _unread() -> dict:
        # host, names and skipped describe the file as last read; base_url and env hold its values, and only
        # while the user has turned the file on.
        return {"read_at": None, "error": None, "host": None, "names": [], "skipped": [], "base_url": None, "env": {}}

    def default_claude_path(self) -> Path:
        folder = procenv.process_value("CLAUDE_CONFIG_DIR")       # as the service was started, not as overridden here
        return (Path(folder).expanduser() if folder else Path(os.path.expanduser("~")) / ".claude") / "settings.json"

    def claude_path(self) -> Path:
        chosen = self._settings["claude_settings"]["path"]
        return Path(chosen) if chosen else self.default_claude_path()

    def _read_claude(self) -> None:
        """Open the file and sort what its `env` holds. Called only when the file is in use, or when the user asks
        to see what is in it; in the second case the values are dropped again at once."""
        state = self._unread()
        state["read_at"] = now()
        raw, state["error"] = rules.read_claude_file(self.claude_path())
        if raw is not None:
            base_url, env, skipped = rules.sort_claude_env(raw, self.windows)
            state.update(host=rules.url_host(base_url) if base_url else None, skipped=skipped,
                         names=([rules.BASE_URL_VAR] if base_url else []) + sorted(env))
            if self._settings["claude_settings"]["enabled"]:
                state.update(base_url=base_url, env=env)
        self._claude = state

    def _find_candidates(self) -> list[str]:
        """Inside WSL, Claude Code's settings usually live on the Windows side. List where (at most 5), by looking
        at names only; a candidate is never opened unless the user picks it."""
        found: list[str] = []
        try:
            drives = sorted(p for p in self.mnt_root.iterdir() if len(p.name) == 1 and p.name.isalpha())
        except OSError:
            return found
        for drive in drives[:26]:
            try:
                people = sorted((drive / "Users").iterdir())[:200]
            except OSError:
                continue
            for person in people:
                candidate = person / ".claude" / "settings.json"
                try:
                    if candidate.is_file():
                        found.append(str(candidate))
                except OSError:
                    continue
                if len(found) >= 5:
                    return found
        return found

    # ------------------------------------------------------------------ what is in force
    def _plan(self) -> dict[str, tuple[str, str]]:
        """Every variable Wardroom sets in the process: name -> (value, the layer it comes from)."""
        plan: dict[str, tuple[str, str]] = {}
        if self._settings["claude_settings"]["enabled"]:
            plan.update({name: (value, "claude") for name, value in self._claude["env"].items()})
        plan.update({name: (value, "settings") for name, value in self._env.items()})
        return plan

    def _apply(self) -> bool:
        """Put the plan into the process environment (restoring what is no longer overridden). True if anything a
        model call uses is different from before."""
        self._plan_now = self._plan()
        procenv.set_overrides({name: value for name, (value, _) in self._plan_now.items()})
        state = (self.base_url(), tuple(sorted(self._plan_now.items())), tuple(sorted(self._settings["model_names"].items())))
        changed = state != self._state
        self._state = state
        if changed:
            self.version += 1
        return changed

    def base_url(self, below_settings: bool = False) -> tuple[str, str]:
        """(the base URL model calls go to, where it comes from: settings | claude | environment | default).
        `below_settings`: what it would be with the Settings field empty, i.e. what clearing the field falls back to."""
        if self._settings["base_url"] and not below_settings:
            return self._settings["base_url"], "settings"
        if self._settings["claude_settings"]["enabled"] and self._claude["base_url"]:
            return self._claude["base_url"], "claude"
        ambient = (os.environ.get(rules.BASE_URL_VAR) or "").strip()     # never overridden here: the SDK reads it itself
        if ambient:
            return ambient.rstrip("/"), "environment"
        return rules.DEFAULT_BASE_URL, "default"

    def sent_to(self) -> str | None:
        """The host the credential and every conversation go to, when that is not the SDK's default."""
        url, source = self.base_url()
        return None if source == "default" else (rules.url_host(url) or "the address in ANTHROPIC_BASE_URL")

    # ------------------------------------------------------------------ where a person's own key may go (own_keys.py)
    def _on_the_way(self) -> dict[str, str]:
        """As the HTTP client finds it, from Settings and from what the service was started with alike, in either spelling."""
        proxies, scheme = getproxies_environment(), self.base_url()[0].partition(":")[0].lower()
        proxy = proxies.get(scheme) or proxies.get("all")
        found = {"proxy": proxy, "past the proxy": proxies.get("no")} if proxy else {}
        found |= {name: os.environ.get(name) for name in (*CERTIFICATES, TLS_KEYS)}
        return {name: value for name, value in found.items() if value}

    @property
    def elsewhere(self) -> bool:
        """The model API is not Anthropic's own address, whoever may be in between."""
        return self.base_url()[0] != rules.DEFAULT_BASE_URL

    def destination(self) -> str:
        """Who gets to see what is sent, as something to compare and not to read; '' for Anthropic with nobody in between."""
        way = self._on_the_way()
        return hashlib.sha256(json.dumps([self.base_url()[0], sorted(way.items())]).encode()).hexdigest() if way or self.elsewhere else ""

    def token(self) -> str:
        """The same for a page to hand back. A proxy's address can have a password in it, so nobody is given what it could be guessed from."""
        salt = self.db.get_setting("destination_salt")
        if not salt:
            salt = secrets.token_hex(16)
            self.db.set_setting("destination_salt", salt)
        return hmac.new(salt.encode(), self.destination().encode(), hashlib.sha256).hexdigest()

    def shown_destination(self) -> str | None:
        """The same for people to read, with what they need to see that it changed; None for Anthropic with nobody in between."""
        way = self._on_the_way()
        if not way and not self.elsewhere:
            return None
        said = [rules.url_shown(self.base_url()[0]) or "the address in ANTHROPIC_BASE_URL" if self.elsewhere else "Anthropic"]
        if "proxy" in way:
            url = way["proxy"]
            said.append(f"through the proxy {rules.url_host(url if '://' in url else 'http://' + url) or 'that is set'}")
        if any(name in way for name in CERTIFICATES):
            said.append("trusting certificates that were set for this service")
        if TLS_KEYS in way:
            said.append("with the keys of the connection written to a file, so that it can be read")
        return ", ".join(said)

    def may_send(self, agreed: str) -> bool:
        """Whether a key that was saved to go to `agreed` may go where model calls go now. Anthropic itself may always have it."""
        return self.destination() in ("", agreed)

    def client_options(self) -> dict:
        """Constructor arguments for the SDK client: `base_url` and `default_headers`, when they are set here."""
        options: dict = {}
        url, source = self.base_url()
        if source in ("settings", "claude"):
            options["base_url"] = url
        headers = self._plan_now.get(rules.HEADERS_VAR)
        if headers:
            try:
                options["default_headers"] = rules.parse_headers(headers[0])
            except ValueError:           # checked when stored and when read, so this does not happen
                log.warning("the custom request headers are not valid and are not sent")
        return options

    def _wire(self, model_id: str) -> tuple[str, str]:
        chosen = self._settings["model_names"].get(model_id)
        if chosen:
            return chosen, "settings"
        variable = rules.model_variable(model_id)
        fallback = (os.environ.get(variable) or "").strip() if variable else ""
        if fallback and rules.MODEL_RE.match(fallback):
            return fallback, "variable"
        return model_id, "catalogue"

    def wire_model(self, model_id: str) -> str:
        """The `model` string to put on the wire for a catalogue model. Nothing else uses it: features, prices,
        what agents and threads store and what the UI shows all keep the catalogue id."""
        return self._wire(model_id)[0]

    def source_of(self, name: str) -> str | None:
        """'settings' or 'claude' if Wardroom sets this variable, else None."""
        entry = self._plan_now.get(rules.normal_name(name, self.windows))
        return entry[1] if entry else None

    @property
    def custom(self) -> bool:
        s = self._settings
        return bool(s["base_url"] or s["model_names"] or self._env or s["claude_settings"]["enabled"])

    def ensure(self) -> None:
        """The service is starting: what is stored is in force (it already is, unless `close()` came in between)."""
        self._apply()

    def close(self) -> None:
        """The service is stopping: nothing is overridden any more."""
        procenv.restore_all()

    # ------------------------------------------------------------------ the API's view
    def describe(self) -> dict:
        """`Settings.endpoint` (docs/API.md §1.6). No secret value is in it, whichever layer it comes from."""
        s, claude, switch = self._settings, self._claude, self._settings["claude_settings"]
        url, source = self.base_url()
        below = self.base_url(below_settings=True)
        wires = {model_id: self._wire(model_id) for model_id in models.CATALOG}
        rows = []
        for name in sorted(self._plan_now):
            value, layer = self._plan_now[name]
            secret = rules.is_secret(name, value)
            rows.append({"name": name, "secret": secret, "value": None if secret else value, "source": layer,
                         "overrides_process": procenv.process_value(name) is not None,
                         "overrides_claude": layer == "settings" and name in claude["env"]})
        path = self.claude_path()
        try:
            exists = path.is_file()                   # a look at the directory entry; the file is not opened
        except OSError:
            exists = False
        if self._candidates is None:
            self._candidates = self._find_candidates() if self.wsl and not exists else []
        home = os.path.expanduser("~")
        shown = "~" + str(path)[len(home):] if home not in ("", "~") and str(path).startswith(home + os.sep) else str(path)
        return {
            "base_url": s["base_url"], "effective_base_url": url, "base_url_source": source,
            "fallback_base_url": below[0], "fallback_base_url_source": below[1],
            "default_base_url": rules.DEFAULT_BASE_URL,
            "model_names": {model_id: s["model_names"].get(model_id, "") for model_id in models.CATALOG},
            "effective_model_names": {model_id: wire[0] for model_id, wire in wires.items()},
            "model_name_sources": {model_id: wire[1] for model_id, wire in wires.items()},
            "model_name_variables": {model_id: rules.model_variable(model_id) for model_id in models.CATALOG},
            "env": rows,
            "reserved": sorted(rules.RESERVED), "reserved_prefixes": list(rules.RESERVED_PREFIXES),
            "names_ignore_case": self.windows, "max_variables": rules.MAX_VARS,
            "claude_settings": {
                "enabled": switch["enabled"], "path": str(path), "path_shown": shown, "path_is_default": not switch["path"],
                "exists": exists, "error": claude["error"], "read_at": claude["read_at"],
                "base_url_host": claude["host"], "names": list(claude["names"]),
                "overridden": sorted(n for n in claude["names"]
                                     if n in self._env or (n == rules.BASE_URL_VAR and s["base_url"])),
                "skipped": [dict(item) for item in claude["skipped"]],
                "candidates": [] if exists else list(self._candidates),
            },
            "custom": self.custom,
        }

    # ------------------------------------------------------------------ changing it
    def check(self, patch: object) -> dict:
        """Validate `PATCH /settings {"endpoint": …}` in full and return what the stored state would become. Nothing
        is changed here: `commit()` does that, and only once every part of the request has been found valid."""
        if not isinstance(patch, dict):
            raise ValueError("endpoint: this must be an object")
        settings, env = copy.deepcopy(self._settings), dict(self._env)
        if "base_url" in patch:
            try:
                settings["base_url"] = rules.check_base_url(patch["base_url"])
            except ValueError as e:
                raise ValueError(f"endpoint.base_url: {e}") from None
        if "model_names" in patch:
            if not isinstance(patch["model_names"], dict):
                raise ValueError("endpoint.model_names: this must be an object of catalogue model id to name")
            for model_id, name in patch["model_names"].items():
                if model_id not in models.CATALOG:
                    raise ValueError(f"endpoint.model_names: '{str(model_id)[:80]}' is not a model in the catalogue "
                                     f"({', '.join(models.CATALOG)})")
                try:
                    name = rules.check_model_name(name)
                except ValueError as e:
                    raise ValueError(f"endpoint.model_names.{model_id}: {e}") from None
                if name:
                    settings["model_names"][model_id] = name
                else:
                    settings["model_names"].pop(model_id, None)
        if "env" in patch:
            if not isinstance(patch["env"], dict):
                raise ValueError("endpoint.env: this must be an object of variable name to value (null removes one)")
            for name, value in patch["env"].items():
                try:
                    key = rules.check_name(name, self.windows)
                except ValueError as e:
                    where = f".{name}" if isinstance(name, str) and rules.NAME_RE.match(name) else ""
                    raise ValueError(f"endpoint.env{where}: {e}") from None
                if value is None:
                    env.pop(key, None)
                    continue
                try:
                    env[key] = rules.check_value(key, value)
                except ValueError as e:
                    raise ValueError(f"endpoint.env.{key}: {e}") from None
            if len(env) > rules.MAX_VARS:
                raise ValueError(f"endpoint.env: at most {rules.MAX_VARS} variables can be set")
        if "claude_settings" in patch:
            claude = patch["claude_settings"]
            if not isinstance(claude, dict):
                raise ValueError("endpoint.claude_settings: this must be an object with `enabled` and `path`")
            if "enabled" in claude:
                if not isinstance(claude["enabled"], bool):
                    raise ValueError("endpoint.claude_settings.enabled: this must be true or false")
                settings["claude_settings"]["enabled"] = claude["enabled"]
            if "path" in claude:
                try:
                    settings["claude_settings"]["path"] = rules.check_path(claude["path"])
                except ValueError as e:
                    raise ValueError(f"endpoint.claude_settings.path: {e}") from None
        return {"settings": settings, "env": env}

    def commit(self, plan: dict) -> bool:
        """Store what `check()` returned and put it in force. True if anything a model call uses changed."""
        settings, env = plan["settings"], plan["env"]
        if settings == self._settings and env == self._env:
            return False
        if env != self._env:
            try:
                self._write_env(env)
            except OSError as e:
                raise ValueError(f"endpoint.env: the variables could not be saved ({e.strerror or e.__class__.__name__})") from None
        if settings != self._settings:
            try:
                self.db.set_setting("endpoint", settings)
            except Exception:
                if env != self._env:                  # both or neither: put the variables back as they were
                    try:
                        self._write_env(self._env)
                    except OSError:
                        log.error("the stored environment variables could not be put back after a failed save")
                raise
        was = (self._settings, self._env, self._claude)
        before, after = self._settings["claude_settings"], settings["claude_settings"]
        self._settings, self._env = settings, env
        try:
            if after != before:
                self._candidates = None
                if after["enabled"]:
                    self._read_claude()               # turned on, or pointed somewhere else while on
                elif after["path"] != before["path"]:
                    self._claude = self._unread()     # another file: nothing is known about it until it is read
                else:
                    self._claude = {**self._claude, "base_url": None, "env": {}}      # turned off: its values are let go
            changed = self._apply()
        except Exception as e:
            # Putting it in force failed part-way (the operating system refused a variable, say). Nothing may be
            # left half applied: go back to what was stored and in force before, and say so.
            self._settings, self._env, self._claude = was
            try:
                self._write_env(self._env)
                self.db.set_setting("endpoint", self._settings)
                self._apply()
            except Exception:
                log.error("the model endpoint settings could not be put back after a change failed")
            raise ValueError(f"endpoint: the change could not be put in force and was undone ({e.__class__.__name__})") from None
        log.info("model endpoint settings saved (base URL from %s, %d variables set, Claude Code settings %s)",
                 self.base_url()[1], len(self._plan_now), "in use" if after["enabled"] else "not in use")
        return changed

    def reload(self) -> bool:
        """Read Claude Code's settings file again, because the user asked. In use: what changed in it takes effect
        (a name that has gone is restored to the layer below). Not in use: this is how the user sees what turning
        it on would do; nothing is applied and no value is kept. True if anything a model call uses changed."""
        self._candidates = None
        self._read_claude()
        return self._apply()
