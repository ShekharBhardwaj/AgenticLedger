"""The pages a person sees on the way in, when the dashboard itself cannot be shown yet."""
import base64
import hashlib
from html import escape

from fastapi.responses import HTMLResponse

# The dashboard's own rule for light and dark, so the two never disagree.
_THEME = """try{var t=localStorage.getItem("agenticledger.ui.theme");if(t==="light"||(t==="system"&&!matchMedia("(prefers-color-scheme: dark)").matches))document.documentElement.dataset.theme="light"}catch(e){}"""
_HASH = base64.b64encode(hashlib.sha256(_THEME.encode()).digest()).decode()
HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
           "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
                                      f"script-src 'sha256-{_HASH}'; base-uri 'none'; frame-ancestors 'none'"}
_STYLE = """
:root{color-scheme:dark;--bg:#0A0C10;--card:#12161E;--border:rgba(166,184,212,.13);--line:#77828C;--text:#F1F3F7;--dim:#929AA8;--accent:#91B9FF}
:root[data-theme=light]{color-scheme:light;--bg:#F7F8F9;--card:#FFF;--border:#DDE2E7;--line:#78838E;--text:#202428;--dim:#606972;--accent:#245FAB}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;padding:24px 16px;background:var(--bg);color:var(--text);
font:15px/1.55 Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{width:100%;max-width:460px;padding:32px;background:var(--card);border:1px solid var(--border);border-radius:12px}
h1{font-size:22px;line-height:1.3;margin:18px 0 8px}p{margin:8px 0;overflow-wrap:anywhere}ul{margin:8px 0;padding-left:20px}li{margin:6px 0}
.account{margin:18px 0;padding:10px 14px;border:1px solid var(--border);border-radius:8px;background:var(--bg);overflow-wrap:anywhere}
.account small{display:block;color:var(--dim);font-size:13px}
.actions{display:flex;flex-wrap:wrap;gap:10px;margin-top:24px}
a.go,button{font:inherit;font-weight:500;padding:9px 16px;border-radius:6px;border:1px solid var(--line);background:none;color:var(--text);text-decoration:none;cursor:pointer}
a.go:first-child,button:first-of-type{background:var(--accent);border-color:var(--accent);color:var(--bg)}
a.go:focus-visible,button:focus-visible{outline:2px solid var(--accent);outline-offset:3px}
form{margin:0}form .actions{margin-top:20px}label{display:block;margin:8px 0}code{font-size:.93em}
"""


def signin_page(title, body, status=200, *, account=None, actions=()):
    """`body` is HTML: escape what goes into it. `account` is (how they signed in, the address).
    `actions` are (words, address), the first one the most likely next step."""
    seen = f'<div class="account"><small>{escape(account[0])}</small>{escape(account[1])}</div>' if account else ""
    links = "".join(f'<a class="go" href="{escape(to)}">{escape(words)}</a>' for words, to in actions)
    return HTMLResponse(f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)} · Agentic Ledger</title>
<script>{_THEME}</script><style>{_STYLE}</style></head>
<body><main><img src="/app/assets/raccoon.svg" width="44" height="44" alt="">
<h1>{escape(title)}</h1>{seen}{body}{f'<div class="actions">{links}</div>' if links else ""}</main></body></html>""",
                        status_code=status, headers=HEADERS)
