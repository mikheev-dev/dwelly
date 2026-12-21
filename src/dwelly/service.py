import asyncio
import logging
import os
import signal
from contextlib import suppress
from pathlib import Path

import aiohttp
from aiohttp import web

from dwelly.diagnostics import failure_location

log = logging.getLogger(__name__)


async def serve() -> None:
    from dwelly.infrastructure.api import API
    from dwelly.infrastructure.store import Store
    from dwelly.orchestration.delivery import Delivery
    from dwelly.orchestration.dispatcher import Dispatcher
    from dwelly.orchestration.mailbox import Reader
    from dwelly.web.cabinet import OperatorCabinet
    from dwelly.web.webhook import Listener

    base = os.environ["BASE_URL"]
    host = os.getenv("LISTEN_HOST", "127.0.0.1")
    path = Path(os.getenv("DWELLY_DB", ".state/mail.sqlite"))
    path.parent.mkdir(parents=True, exist_ok=True)
    store = Store(str(path), base + "|" + os.getenv("RUN_ID", "local"))
    listener = Listener()
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopped.set)
    runners = []
    async with aiohttp.ClientSession() as session:
        api = API(
            session,
            base,
            os.environ["API_KEY"],
            store,
            os.getenv("TRIAGE_MODEL", "anthropic/claude-haiku-5.5"),
            os.getenv("CASE_MODEL", "anthropic/claude-sonnet-5.5"),
        )
        reader = Reader(store, api)
        delivery = Delivery(reader)
        dispatcher = Dispatcher(reader, delivery.send)
        callback = web.Application()
        callback.router.add_post("/webhooks/mail", listener.accept)
        worker = None
        try:
            for app, port in [
                (callback, int(os.getenv("WEBHOOK_PORT", "8091"))),
                (
                    OperatorCabinet(delivery).application(),
                    int(os.getenv("CABINET_PORT", "8092")),
                ),
            ]:
                runner = web.AppRunner(app, access_log=None)
                await runner.setup()
                runners.append(runner)
                await web.TCPSite(runner, host, port).start()
            await api.verify()
            url = os.environ["WEBHOOK_URL"]
            try:
                connected = await listener.subscribe(api, url)
            except RuntimeError:
                connected = False
            reader.callback = connected
            log.info("Callback ready=%s, polling enabled", connected)
            while not stopped.is_set():
                listener.wake.clear()
                try:
                    await reader.sync(wait=worker is None)
                    if not connected:
                        reader.health = "polling only"
                    if worker is None:
                        delivery.reconcile()
                        worker = asyncio.create_task(dispatcher.run())
                        log.info("Ready to handle mail")
                    elif not dispatcher.running and store.has_uncertain():
                        delivery.reconcile()
                    reader.changed.set()
                except (ValueError, KeyError, RuntimeError, TypeError) as exc:
                    reader.health = "sync failed"
                    log.warning("Mailbox sync failed (%s)", failure_location(exc))
                with suppress(TimeoutError):
                    await asyncio.wait_for(listener.wake.wait(), 2)
        finally:
            tasks = list(reader.pending.values())
            if worker:
                tasks.append(worker)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for runner in runners:
                await runner.cleanup()
            store.db.close()
