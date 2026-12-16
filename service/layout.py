# Shares a self-contained HTML shell between the Lambda dashboard and local UI.
# Pure and the application skin are bundled so rendering works offline and in SAM.
# Titles and navigation labels are escaped here; callers supply trusted body HTML.
# The masthead holds navigation or session actions supplied by each environment.
# Static CSS is loaded once per process and is compatible with the dashboard CSP.
from html import escape
from pathlib import Path

ASSETS = Path(__file__).with_name("assets")
CSS = "\n".join((ASSETS / f).read_text() for f in ("pure-min.css", "signup.css"))


def document(title, body, tools=""):
    title = escape(title)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{title} | Digital Corpora</title>
<!-- use Pure.css - https://purecss.io/ -->
<style>{CSS}</style></head><body><header class="mast"><div class="wrap"><span class="wordmark">Digital Corpora</span>{tools}</div></header>
<main><div class="titleband"><div class="wrap"><h1>{title}</h1></div></div><div class="content wrap">{body}</div></main></body></html>"""
