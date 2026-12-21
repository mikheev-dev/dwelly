import secrets
from html import escape

from aiohttp import web

from dwelly.domain.policy import urgency
from dwelly.orchestration.delivery import Delivery

STYLE = """body{max-width:970px;margin:32px auto;padding:0 20px;background:#f6f7f4;color:#163333;font:16px/1.5 system-ui}
a{color:#006961;text-decoration:none}a:hover{text-decoration:underline}
section,form{padding:18px 22px;background:white;border:1px solid #dfe7df;border-radius:12px;margin:12px 0;overflow-wrap:anywhere}
header,small{font-size:14px;color:#516666}header{border-bottom:1px solid #ccd8d4;padding:12px 0}
h1{font-size:28px;letter-spacing:-.7px}b{color:#007361}strong{color:#b43e23}
pre{white-space:pre-wrap;font:inherit}textarea{width:100%;font:inherit}button{background:#005e55;color:white;padding:10px 20px;border:0;border-radius:6px;cursor:pointer}
.emergency{border-left:6px solid #c23e25}.urgent{border-left:6px solid #ecc069}"""


def page(title: str, content: str, refresh: bool = False) -> web.Response:
    reload = '<meta http-equiv="refresh" content="4">' if refresh else ""
    return web.Response(
        content_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'",
        },
        text=f"""<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width, initial-scale=1">{reload}
<title>{escape(title)} · Dwelly</title><style>{STYLE}</style><header><a href="/">Dwelly / Agency mailbox</a></header><main><h1>{escape(title)}</h1>{content}</main>""",
    )


class OperatorCabinet:
    """Serve case views and accept revision-checked operator decisions."""

    def __init__(self, delivery: Delivery) -> None:
        self.delivery = delivery
        self.reader = delivery.reader
        self.store = delivery.store
        self.token = secrets.token_urlsafe()

    def application(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/", self.index)
        app.router.add_get("/usage", self.usage)
        app.router.add_get(r"/cases/{id:\d+}", self.detail)
        app.router.add_post(r"/cases/{id:\d+}/decision", self.decide)
        return app

    async def index(self, request: web.Request) -> web.Response:
        cases = sorted(
            self.store.cases(),
            key=lambda c: (
                c.status == "closed",
                c.urgency != "emergency",
                c.status != "needs_operator",
            ),
        )
        body = f"<small>Mailbox {escape(self.reader.health)} · Callback {'registered' if self.reader.callback else 'unavailable'} · Latest simulated date {escape(self.store.meta('now'))} · <a href='/usage'>Model calls</a></small>"
        for m in self.store.mail(True):
            body += f"<section><strong>{urgency(m.text, m.date)} · Pending classification</strong><pre>{escape(m.text)}</pre></section>"
        for c in cases:
            deadline = c.deadline.isoformat() if c.deadline else "—"
            body += f"""<section class="{c.urgency}"><b>{c.urgency}</b> · {c.status} · Reply due {deadline}
            <h2><a href="/cases/{c.id}">#{c.id} {escape(c.topic)} · {escape(c.address or c.history[0].email)}</a></h2>
            {escape(c.reason or "Working")}<br><small>Latest · {escape(c.history[-1].email)} · {escape(c.history[-1].text[:110])}</small></section>"""
        return page(f"Cases ({len(cases)})", body, True)

    async def detail(self, request: web.Request) -> web.Response:
        try:
            c = self.store.get(int(request.match_info["id"]))
        except KeyError:
            raise web.HTTPNotFound() from None
        body = f"""<b>{c.urgency} · {c.status}</b> · Revision {c.revision} · {escape(c.address)} · Limit £{escape(c.limit or "—")}
        <p><strong>{escape(c.reason)}</strong></p>"""
        if c.hold:
            body += f"""<form method="post" action="/cases/{c.id}/decision">
            <input type=hidden name="token" value="{self.token}"><input type=hidden name="revision" value="{c.revision}"><input type=hidden name="hold" value="{c.hold}">
            """
            if self.store.has_uncertain(c.id):
                body += "<p>Verify the matching sent copy. If none matches, keep the hold.</p>"
                for receipt in self.delivery.receipt_options(c.id):
                    body += f'<button name="receipt" value="{escape(receipt.id)}">Confirm {escape(receipt.id)} · {escape(receipt.date.isoformat())}</button><pre>{escape(receipt.text)}</pre>'
            else:
                for option in self.store.link_options(c):
                    body += f'<button name="link" value="{option.id}-{option.revision}">Attach to #{option.id} {escape(option.topic)} for review</button>'
                body += f"""<label>Exact non-binding reply to {escape(c.history[0].email)}<textarea rows="3" maxlength="800" name="instruction"></textarea></label>
            <p>Leave blank to retry. Check the recipient and evidence before returning.</p>
            <button>Return to agent</button>"""
            body += "</form>"
        for m in reversed(c.history):
            body += f"<section><b>{escape(m.action or m.role)} · {escape(m.email)}</b><pre>{escape(m.text)}</pre><small>{m.date.isoformat()} · {escape(m.thread)} / {escape(m.id)}</small></section>"
        body += "<h2>Decision log</h2>"
        for kind, detail in self.store.events(c.id):
            body += f"<p>{escape(kind)} · {escape(detail)}</p>"
        body += "<h2>Case model calls</h2>"
        for info in self.store.usage(c.id):
            body += f"<p>{escape(info['id'])} · {escape(info['model'])} · {info['ms']} ms · {escape(', '.join(info.get('tools', [])) or info['status'])}</p>"
        return page(f"#{c.id} {c.topic}", body)

    async def decide(self, request: web.Request) -> web.Response:
        form = await request.post()
        if form.get("token") != self.token:
            raise web.HTTPForbidden()
        cid = int(request.match_info["id"])
        text = str(form.get("instruction", "")).strip()
        if len(text) > 800:
            raise web.HTTPBadRequest()
        try:
            rev, hold = int(str(form["revision"])), str(form["hold"])
            if "receipt" in form:
                self.delivery.select_receipt(cid, rev, hold, str(form["receipt"]))
            elif "link" in form:
                target, target_rev = str(form["link"]).split("-")
                self.store.link(cid, rev, hold, int(target), int(target_rev))
                cid = int(target)
            else:
                self.store.decide(cid, rev, hold, text)
        except KeyError, ValueError:
            raise web.HTTPConflict(
                text="Case changed or delivery unresolved. Reload and inspect evidence."
            ) from None
        self.reader.changed.set()
        raise web.HTTPSeeOther(location=f"/cases/{cid}")

    async def usage(self, request: web.Request) -> web.Response:
        rows = self.store.usage()
        return web.json_response(
            {
                "calls": rows,
                "count": len(rows),
                "unknown_usage": sum(not r.get("usage") for r in rows),
                "cached_input": sum(
                    ((r.get("usage") or {}).get("prompt_tokens_details") or {}).get(
                        "cached_tokens", 0
                    )
                    or 0
                    for r in rows
                ),
                "cost": "Use proxy pricing and call IDs. For local Claude see /_mock/usage.",
                "input": sum(
                    (r.get("usage") or {}).get("prompt_tokens", 0) for r in rows
                ),
                "output": sum(
                    (r.get("usage") or {}).get("completion_tokens", 0) for r in rows
                ),
            }
        )
