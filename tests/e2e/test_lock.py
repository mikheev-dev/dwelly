import asyncio
import os
import sys
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import unused_port

from .driver import Driver


@pytest.mark.parametrize("scenario", ["timed", "lost-receipt", "corrected"])
def test_journey(tmp_path: Path, scenario: str) -> None:
    async def run() -> None:
        ports = set()
        while len(ports) < 3:
            ports.add(unused_port())
        mail, hook, cabinet = ports
        callback = f"http://127.0.0.1:{hook}/webhooks/mail"
        env = {
            "PATH": os.environ["PATH"],
            "MOCK_PORT": str(mail),
            "MOCK_MODEL_MODE": "scripted",
            "MOCK_WEBHOOK_URL": callback,
            "MOCK_API_KEY": "local-mail",
            "MOCK_CONTROL_KEY": "local-control",
            "MOCK_SCENARIO": scenario,
        }
        agent_env = {
            "PATH": os.environ["PATH"],
            "BASE_URL": f"http://127.0.0.1:{mail}",
            "WEBHOOK_PORT": str(hook),
            "CABINET_PORT": str(cabinet),
            "WEBHOOK_URL": callback,
            "DWELLY_DB": str(tmp_path / "db"),
            "API_KEY": "local-mail",
        }
        children = []

        async def launch(module: str, settings: dict[str, str]) -> None:
            children.append(
                await asyncio.create_subprocess_exec(
                    sys.executable,
                    "-c",
                    f"from {module} import main; main()",
                    env=settings,
                )
            )

        async def restart() -> None:
            children[-1].terminate()
            await asyncio.wait_for(children[-1].wait(), 6)
            await launch("dwelly", agent_env)

        try:
            async with aiohttp.ClientSession() as client:
                d = Driver(client, mail, cabinet, 10)
                await launch("dwelly.mock", env)

                async def ready() -> dict:
                    return await d.api("/v1/models")

                await d.until(ready, "mock")
                await launch("dwelly", agent_env)
                if scenario == "timed":
                    await d.lock(restart)
                elif scenario == "lost-receipt":
                    await d.mixed(restart)
                else:
                    await d.corrected()
        finally:
            for proc in reversed(children):
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), 6)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()

    asyncio.run(run())
