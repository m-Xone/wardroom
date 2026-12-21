"""The few HTML pages Stoa renders itself. Every interpolated value is escaped."""

from __future__ import annotations

from html import escape
from typing import Any, Iterable

_STYLE = """
:root { color-scheme: light dark; --fg: #1c1c1c; --muted: #6b6b6b; --bg: #fafaf8; --line: #dddcd6; --accent: #2f5d50; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #e8e6e1; --muted: #9a978f; --bg: #171716; --line: #34332f; --accent: #8fc7b3; }
}
body { margin: 0; padding: 3rem 1.25rem; background: var(--bg); color: var(--fg);
       font: 16px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 46rem; margin: 0 auto; }
h1 { font-size: 1.4rem; margin: 0 0 .5rem; }
p { margin: .4rem 0; } .muted { color: var(--muted); }
a { color: var(--accent); }
table { width: 100%; border-collapse: collapse; margin-top: 1.5rem; }
th, td { text-align: left; padding: .55rem .6rem; border-bottom: 1px solid var(--line); vertical-align: top; }
th { font-size: .78rem; text-transform: uppercase; letter-spacing: .05em; color: var(--muted); }
pre { overflow-x: auto; padding: .8rem; border: 1px solid var(--line); border-radius: 6px; font-size: .82rem;
      white-space: pre-wrap; word-break: break-word; }
.status { font-size: .85rem; font-weight: 600; }
"""


def _page(title: str, body: str, *, refresh: int | None = None) -> str:
    meta = f'<meta http-equiv="refresh" content="{int(refresh)}">' if refresh else ""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">{meta}'
        f"<title>{escape(title)}</title><style>{_STYLE}</style></head>"
        f"<body><main>{body}</main></body></html>"
    )


def index_page(apps: Iterable[dict[str, Any]]) -> str:
    """Read-only list of hosted apps. `apps` are App objects as returned by the API."""
    rows = []
    for app in apps:
        url = escape(str(app["url"]), quote=True)
        description = escape(str(app["manifest"].get("description") or ""))
        rows.append(
            f'<tr><td><a href="{url}">{escape(str(app["name"]))}</a>'
            f'<div class="muted">{description}</div></td>'
            f"<td>{escape(str(app['kind']))}</td>"
            f'<td class="status">{escape(str(app["status"]))}</td>'
            f"<td>{escape(str(app['release']))}</td>"
            f'<td class="muted">{escape(str(app["updated_at"]))}</td></tr>'
        )
    if rows:
        table = (
            "<table><thead><tr><th>App</th><th>Kind</th><th>Status</th><th>Release</th><th>Updated</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
        )
    else:
        table = '<p class="muted">No apps have been deployed yet.</p>'
    return _page("Stoa", f'<h1>Stoa</h1><p class="muted">Web apps hosted on this machine.</p>{table}')


def not_found_page(host: str) -> str:
    return _page(
        "Not found",
        f'<h1>Nothing is hosted here</h1><p class="muted">No app or preview answers to <code>{escape(host)}</code>.</p>',
    )


def bad_request_page(message: str) -> str:
    return _page("Bad request", f'<h1>Bad request</h1><p class="muted">{escape(message)}</p>')


def file_not_found_page() -> str:
    return _page("Not found", '<h1>Not found</h1><p class="muted">This app has no page at this address.</p>')


def enter_page(action: str, fields: dict[str, str], nonce: str) -> str:
    """Sends its form by itself. Without scripts there is a button."""
    inputs = "".join(f'<input type="hidden" name="{escape(k)}" value="{escape(v, quote=True)}">' for k, v in fields.items())
    form = f'<form method="post" action="{escape(action, quote=True)}">{inputs}<noscript><button>Open the app</button></noscript></form>'
    return _page("Opening the app", f'<p class="muted">Opening the app…</p>{form}<script nonce="{nonce}">document.forms[0].submit()</script>')


def go_on_page(to: str, nonce: str) -> str:
    """Takes this page's place in the history. Without scripts there is a link."""
    link = f'<p class="muted">Opening the app… <a href="{escape(to, quote=True)}">Go on</a></p>'
    return _page("Opening the app", f'{link}<script nonce="{nonce}">location.replace(document.links[0].href)</script>')


def try_again_page(message: str) -> str:
    """The way into an app did not work out. Going on is left to the person: by itself it could go round for ever."""
    return _page("Not opened", f'<h1>The app was not opened</h1><p class="muted">{escape(message)}</p><p><a href="/">Open it again</a></p>')


def starting_page(name: str) -> str:
    return _page(
        "Starting",
        f"<h1>{escape(name)} is starting</h1>"
        '<p class="muted">This page reloads automatically until the app is ready.</p>',
        refresh=2,
    )


def unavailable_page(title: str, message: str, detail: str = "", *, refresh: int | None = None) -> str:
    """An app or preview that cannot be served right now, with optional diagnostic detail."""
    extra = f"<pre>{escape(detail)}</pre>" if detail else ""
    return _page(title, f'<h1>{escape(title)}</h1><p class="muted">{escape(message)}</p>{extra}', refresh=refresh)
