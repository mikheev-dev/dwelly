import aiohttp


async def callback(url: str, body: bytes, headers: dict[str, str]) -> int | None:
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as session,
            session.post(
                url, data=body, headers=headers, allow_redirects=False
            ) as response,
        ):
            return response.status
    except aiohttp.ClientError, TimeoutError:
        return None


async def claude(key: str, body: dict, model: str) -> tuple[int, dict]:

    payload = {
        k: body[k]
        for k in (
            "messages",
            "response_format",
            "tools",
            "tool_choice",
            "parallel_tool_calls",
        )
        if k in body
    }
    payload.update(model=model, max_tokens=2048, stream=False)
    async with (
        aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=50)) as session,
        session.post(
            "https://api.anthropic.com/v1/chat/completions",
            headers={"Authorization": "Bearer " + key},
            json=payload,
            allow_redirects=False,
        ) as response,
    ):
        if response.status != 200:
            return response.status, {}
        return response.status, await response.json()
