"""The rules behind the model endpoint and environment settings: what a base URL, a model name, a variable, a set
of request headers and a path may be, which values are secrets, and how Claude Code's settings file is read.

Everything here is a pure function of its arguments (the one that reads a file takes the path). `endpoint.py` holds
the state and applies it. A `ValueError` raised here is shown to the user as it is, so no message ever repeats a
value: a value may be a secret.
"""
from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path
from urllib.parse import urlsplit

from . import models

DEFAULT_BASE_URL = "https://api.anthropic.com"
MAX_URL, MAX_VALUE, MAX_VARS, MAX_HEADERS, MAX_PATH, MAX_FILE_BYTES, MAX_SKIPPED = 2000, 8192, 50, 20, 1000, 1_000_000, 100

NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,199}\Z")
HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}\Z")
HOST_RE = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)(?:\.(?!-)[a-z0-9-]{1,63}(?<!-))*\Z")
MODEL_VAR_RE = re.compile(r"^ANTHROPIC_DEFAULT_[A-Z0-9]+_MODEL\Z")

BASE_URL_VAR = "ANTHROPIC_BASE_URL"          # has its own field; honoured from Claude Code's file as the base URL
HEADERS_VAR = "ANTHROPIC_CUSTOM_HEADERS"     # extra request headers, one `Name: Value` per line

# ---------------------------------------------------------------------------------------------- names

_LOADER = "it decides which programs and libraries the service itself loads"
_HOME = "the service finds its own files, and your sign-in, through it"
_OWN = "they are the service's own configuration, which is read once when it starts"
RESERVED: dict[str, str] = {
    "PATH": _LOADER, "PYTHONPATH": _LOADER, "PYTHONHOME": _LOADER, "PYTHONSTARTUP": _LOADER, "LD_PRELOAD": _LOADER,
    "LD_LIBRARY_PATH": _LOADER, "DYLD_INSERT_LIBRARIES": _LOADER, "DYLD_LIBRARY_PATH": _LOADER,
    "HOME": _HOME, "USERPROFILE": _HOME,
    BASE_URL_VAR: "the base URL has its own field, so that there is one place to set it",
}
RESERVED_PREFIXES = ("WARDROOM_", "STOA_")

_CLOUD = ("Wardroom talks to the Messages API through the Anthropic SDK and cannot sign in to Bedrock, Vertex or "
          "Foundry itself. To reach one of them, set the base URL to a gateway that speaks the Messages API")
_PICK = ("Wardroom picks a model for each role in Settings (Models). To change the name a model is sent under, use "
         "Model names")
UNSUPPORTED: dict[str, str] = {
    "ANTHROPIC_LOG": "It would have conversations and account names written to the service's log",
    **{name: _CLOUD for name in (
        "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
        "CLAUDE_CODE_SKIP_VERTEX_AUTH", "CLAUDE_CODE_SKIP_FOUNDRY_AUTH", "ANTHROPIC_BEDROCK_BASE_URL",
        "ANTHROPIC_VERTEX_BASE_URL", "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_VERTEX_PROJECT_ID",
        "ANTHROPIC_FOUNDRY_RESOURCE", "ANTHROPIC_FOUNDRY_API_KEY", "AWS_BEARER_TOKEN_BEDROCK", "CLOUD_ML_REGION",
        "ANTHROPIC_SMALL_FAST_MODEL_AWS_REGION")},
    **{name: _PICK for name in ("ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL")},
}
UNSUPPORTED_PREFIXES = ("VERTEX_REGION_",)

SECRET_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "AUTH", "CREDENTIAL", "COOKIE", "HEADER")
_URL_USERINFO = re.compile(r"://[^/\s@]*@")
NAME_RULE = "a variable name starts with a letter or an underscore and has only letters, digits and underscores (at most 128)"


def normal_name(name: str, windows: bool) -> str:
    """Windows keeps one variable per name whatever its case; names are stored in upper case there."""
    return name.upper() if windows else name


def why_refused(name: str, windows: bool) -> str | None:
    """Why this (well-formed) name cannot be set, or None. Compared without regard to case on a Windows host."""
    key = name.upper() if windows else name
    if key in RESERVED:
        return f"{key} is reserved: {RESERVED[key]}"
    for prefix in RESERVED_PREFIXES:
        if key.startswith(prefix):
            return f"names starting with {prefix} are reserved: {_OWN}"
    if key in UNSUPPORTED:
        return f"Wardroom cannot honour {key}. {UNSUPPORTED[key]}"
    if key.startswith(UNSUPPORTED_PREFIXES):
        return f"Wardroom cannot honour {key}. {_CLOUD}"
    return None


def check_name(name: object, windows: bool) -> str:
    """A variable name the user may set, normalised for this host. Raises ValueError with the reason."""
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise ValueError(NAME_RULE)
    refused = why_refused(name, windows)
    if refused:
        raise ValueError(refused)
    return normal_name(name, windows)


def is_secret(name: str, value: str = "") -> bool:
    """A secret's value is written and used but never returned, logged or put in an event. Decided by the name; a
    value that carries credentials inside a URL (a proxy address with a password) is treated the same way."""
    upper = name.upper()
    return any(word in upper for word in SECRET_WORDS) or bool(_URL_USERINFO.search(value or ""))


def model_variable(model_id: str) -> str | None:
    """The variable that supplies a fallback model name for a catalogue model: ANTHROPIC_DEFAULT_<FAMILY>_MODEL."""
    family = models.family(model_id) if model_id in models.CATALOG else ""
    return f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL" if family else None


# ---------------------------------------------------------------------------------------------- values

def check_model_name(value: object) -> str:
    """A model name to send to the API; '' clears it."""
    if not isinstance(value, str):
        raise ValueError("a model name must be a string")
    name = value.strip()
    if name and not MODEL_RE.match(name):
        raise ValueError("a model name starts with a letter or digit and has only letters, digits and . _ : / @ - "
                         "(at most 200 characters)")
    return name


# The SDK owns these: authentication, the API version and betas, and the framing of the request itself.
FORBIDDEN_HEADERS = {"authorization", "x-api-key", "anthropic-version", "anthropic-beta", "host", "content-length",
                     "content-type", "transfer-encoding", "connection"}


def parse_headers(text: object) -> dict[str, str]:
    """`Name: Value` lines as request headers. Raises ValueError naming the line or the header, never a value."""
    if not isinstance(text, str):
        raise ValueError("the value must be a string")
    if len(text) > MAX_VALUE:
        raise ValueError(f"the value is longer than {MAX_VALUE} characters")
    headers: dict[str, str] = {}
    seen: set[str] = set()
    for number, line in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        if not line.strip():
            continue
        name, colon, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if not colon or not HEADER_NAME_RE.match(name):
            raise ValueError(f"line {number} is not `Name: Value` (a header name is 1 to 64 letters, digits or hyphens)")
        if name.lower() in FORBIDDEN_HEADERS:
            raise ValueError(f"the header {name} cannot be set here: the SDK sets it itself")
        if name.lower() in seen:
            raise ValueError(f"the header {name} is listed twice")
        if not value:
            raise ValueError(f"the header {name} has no value")
        if any(not (ch == "\t" or 32 <= ord(ch) < 127) for ch in value):
            raise ValueError(f"the value of the header {name} has characters a header cannot carry (plain ASCII only)")
        seen.add(name.lower())
        headers[name] = value
    if not headers:
        raise ValueError("there is no header in it; remove the variable instead")
    if len(headers) > MAX_HEADERS:
        raise ValueError(f"at most {MAX_HEADERS} headers can be set")
    return headers


def check_value(name: str, value: object) -> str:
    """The value of a variable as it will be stored. `name` is already checked and normalised."""
    if not isinstance(value, str):
        raise ValueError("the value must be a string (or null to remove the variable)")
    if name == HEADERS_VAR:          # the one variable that may span lines; stored in a canonical form
        return "\n".join(f"{k}: {v}" for k, v in parse_headers(value).items())
    value = value.strip()
    if not value:
        raise ValueError("the value is empty; remove the variable instead")
    if len(value) > MAX_VALUE:
        raise ValueError(f"the value is longer than {MAX_VALUE} characters")
    if any(ch in value for ch in "\x00\r\n"):
        raise ValueError("the value must be a single line")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:       # half of a surrogate pair: the operating system would refuse it as a variable
        raise ValueError("the value has characters that cannot be stored in an environment variable") from None
    if MODEL_VAR_RE.match(name):
        try:
            check_model_name(value)
        except ValueError as e:
            raise ValueError(f"it is used as a model name, and {e}") from None
    return value


def is_private_host(host: str) -> bool:
    """This machine or a private network: the only places plain http:// is accepted for."""
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".home.arpa")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_private or ip.is_link_local


def check_base_url(value: object) -> str:
    """The base URL of the model API, normalised; '' (or None) means the SDK's default."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("the base URL must be a string")
    url = value.strip()
    if not url:
        return ""
    if len(url) > MAX_URL:
        raise ValueError(f"the base URL is longer than {MAX_URL} characters")
    if "\\" in url or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in url):
        raise ValueError("the base URL has spaces or characters a URL cannot carry")
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        raise ValueError("the base URL is not a valid URL") from None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not host:
        raise ValueError("the base URL must start with http:// or https:// and name a host")
    if "@" in parts.netloc:
        raise ValueError("the base URL must not carry a user name or password; a credential goes in Model access or "
                         "in a variable")
    if "?" in url or "#" in url:
        raise ValueError("the base URL must not have a query (?…) or a fragment (#…)")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
        if not HOST_RE.match(host) or len(host) > 253:
            raise ValueError("the base URL does not name a valid host") from None
    if port == 0:
        raise ValueError("the base URL does not name a valid port")
    if scheme == "http" and not is_private_host(host):
        raise ValueError("plain http:// is accepted only for this machine and private addresses (localhost, 127.0.0.1, "
                         "10.x, 192.168.x, …). With any other host your credential and every conversation would cross "
                         "the network unencrypted: use https://")
    where = f"[{host}]" if literal is not None and literal.version == 6 else host
    return f"{scheme}://{where}{f':{port}' if port else ''}{parts.path.rstrip('/')}"


def url_host(url: str) -> str | None:
    """`host` or `host:port` of a URL, for telling the user where things are sent. No path, no credentials."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return None
    if not host:
        return None
    return f"{f'[{host}]' if ':' in host else host}{f':{port}' if port else ''}"


def url_shown(url: str) -> str | None:
    """The address for people to read: with its path, and without a user name, a password or a query."""
    host = url_host(url)
    return f"{urlsplit(url).scheme.lower()}://{host}{urlsplit(url).path.rstrip('/')}" if host else None


def check_path(value: object) -> str:
    """Where Claude Code's settings file is; '' (or None) means the default place."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("the path must be a string")
    text = value.strip()
    if not text:
        return ""
    if len(text) > MAX_PATH or "\x00" in text:
        raise ValueError(f"the path is longer than {MAX_PATH} characters or has characters a path cannot carry")
    try:
        path = Path(text).expanduser()
    except (RuntimeError, ValueError):
        raise ValueError("the path could not be resolved") from None
    if not path.is_absolute():
        raise ValueError("the path must be absolute (the whole path from the root of the drive or file system)")
    if path.suffix.lower() != ".json":
        raise ValueError("the path must end in .json (Claude Code keeps its settings in settings.json)")
    if len(str(path)) > MAX_PATH:
        raise ValueError(f"the path is longer than {MAX_PATH} characters")
    return str(path)


# ---------------------------------------------------------------------------------------------- Claude Code's file

def read_claude_file(path: Path) -> tuple[dict | None, str | None]:
    """The top-level `env` object of Claude Code's settings file, as written: `(env, None)`, or `(None, why not)`.
    Nothing else in the file is looked at; in particular nothing in it is ever run (`apiKeyHelper`, hooks)."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_FILE_BYTES + 1)
    except FileNotFoundError:
        return None, "The file was not found."
    except OSError as e:
        return None, f"The file could not be read ({e.strerror or e.__class__.__name__})."
    if len(data) > MAX_FILE_BYTES:
        return None, "The file is larger than 1 MB, which is not a settings file Wardroom will read."
    try:
        doc = json.loads(data.decode("utf-8-sig"))
    except ValueError:          # includes UnicodeDecodeError; the parser's own message could quote the file
        return None, "The file is not valid JSON."
    if not isinstance(doc, dict):
        return None, "The file is not a JSON object."
    env = doc.get("env")
    if env is None:
        return {}, None
    if not isinstance(env, dict):
        return None, "Its `env` is not an object."
    return env, None


def _sentence(text: str) -> str:
    text = text.strip()
    return text[:1].upper() + text[1:] + ("" if text.endswith((".", "…")) else ".")


def sort_claude_env(raw: dict, windows: bool) -> tuple[str | None, dict[str, str], list[dict]]:
    """What Claude Code's `env` gives Wardroom: `(base URL or None, variables to apply, [{name, reason}] skipped)`.
    The same rules as for a variable set in Settings; here a name that breaks one is skipped and listed, not an
    error. `ANTHROPIC_BASE_URL` is the base URL; it is never one of the variables."""
    base_url: str | None = None
    env: dict[str, str] = {}
    skipped: list[dict] = []

    def skip(name: str, reason: str) -> None:
        if len(skipped) < MAX_SKIPPED:
            skipped.append({"name": name, "reason": _sentence(reason)})

    for raw_name, value in raw.items():
        if not isinstance(raw_name, str) or not NAME_RE.match(raw_name):
            skip(re.sub(r"[^A-Za-z0-9_.-]", "?", str(raw_name))[:60], "this is not a valid variable name")
            continue
        name = normal_name(raw_name, windows)
        if not isinstance(value, str):
            skip(name, "its value is not a string")
            continue
        if name == BASE_URL_VAR:
            try:
                url = check_base_url(value)
            except ValueError as e:
                skip(name, str(e))
            else:
                if url:
                    base_url = url
                else:
                    skip(name, "its value is empty")
            continue
        refused = why_refused(name, windows)
        if refused:
            skip(name, refused)
            continue
        if name in env:
            skip(raw_name, f"it is the same variable as {name} on this host, where the case of a name does not count")
            continue
        if len(env) >= MAX_VARS:
            skip(name, f"only the first {MAX_VARS} variables are used")
            continue
        try:
            env[name] = check_value(name, value)
        except ValueError as e:
            skip(name, str(e))
    return base_url, env, skipped
