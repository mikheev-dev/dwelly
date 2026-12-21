import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

from aiohttp import web

from .budget import Budget
from .chat import Chat
from .chat import failure as error
from .mailbox import Mailbox
from .models import Advance, Inbound, Outbound, Query
from .webhooks import Hooks

log = logging.getLogger(__name__)


def application(
    key: str,
    control: str,
    url: str = "http://127.0.0.1:8091/webhooks/mail",
    scenario: str = "default",
    provider: tuple[str, Budget] | None = None,
) -> web.Application:
    if not key or not control or key == control:
        raise ValueError("Two distinct credentials required")
    box = Mailbox()
    hooks = Hooks(url, box)
    dropped = False
    routes = web.RouteTableDef()

    @web.middleware
    async def guard(
        request: web.Request, handler: Callable[[web.Request], Awaitable[web.Response]]
    ) -> web.Response:
        token = control if request.path.startswith("/_mock/") else key
        if (
            request.method == "POST"
            and request.path in ("/messages", "/subscriptions")
            and request.headers.get("Authorization") == "Bearer inactive"
            and token != "inactive"
        ):
            return error(403, "inactive")
        if request.headers.get("Authorization") != "Bearer " + token:
            return error(401, "unauthorized")
        try:
            return await handler(request)
        except KeyError:
            return error(404, "not_found")
        except ValueError, OverflowError:
            return error(422, "invalid_request")

    @routes.get("/subscriptions")
    async def current(request: web.Request) -> web.Response:
        return web.json_response(
            {"subscription": hooks.subscription.wire() if hooks.subscription else None}
        )

    @routes.post("/_mock/release")
    async def release(request: web.Request) -> web.Response:
        hooks.schedule(hooks.held.pop((await request.json())["message_id"]))
        return web.json_response({"released": True})

    @routes.get("/messages")
    async def messages(request: web.Request) -> web.Response:
        return web.json_response(
            box.page(Query.model_validate(dict(request.query))).wire()
        )

    @routes.get("/messages/{id}")
    async def message(request: web.Request) -> web.Response:
        return web.json_response(box.messages[request.match_info["id"]].wire())

    @routes.post("/messages")
    @routes.post("/_mock/inbound")
    async def append(request: web.Request) -> web.Response:
        cls = Outbound if request.path == "/messages" else Inbound
        letter = cls.model_validate_json(await request.read())
        msg = box.append(letter)
        log.info("Stored %s %s", msg.direction, msg.id)
        nonlocal dropped
        if isinstance(letter, Inbound):
            hooks.notify(msg, letter.delivery)
        elif not dropped and scenario == "lost-receipt" and request.transport:
            dropped = True
            request.transport.close()
        return web.json_response(msg.wire(), status=201)

    @routes.get("/contacts")
    async def contacts(request: web.Request) -> web.Response:
        filters = {
            k: request.query[k].lower() for k in ("email", "role") if k in request.query
        }
        if not filters:
            return error(400, "missing_filter")
        return web.json_response(
            {
                "contacts": [
                    c.wire()
                    for c in box.contacts
                    if all(getattr(c, k).lower() == v for k, v in filters.items())
                ]
            }
        )

    @routes.post("/_mock/advance")
    async def advance(request: web.Request) -> web.Response:
        box.now += timedelta(
            seconds=Advance.model_validate_json(await request.read()).seconds
        )
        return web.json_response({"now": box.now.isoformat()})

    app = web.Application(middlewares=[guard])
    app.on_cleanup.append(hooks.close)
    app.router.add_post("/subscriptions", hooks.register)
    chat = Chat(box, scenario, provider)
    app.router.add_get("/_mock/usage", chat.usage)
    app.router.add_get("/v1/models", chat.models)
    app.router.add_post("/v1/chat/completions", chat.complete)

    async def unsupported(request: web.Request) -> web.Response:
        return error(501, "unsupported")

    app.router.add_post("/v1/decisions", unsupported)
    app.add_routes(routes)
    return app
