"""Run the real Core gateway in Core's own interpreter for the contract test."""
import asyncio
import json
import sys

import httpx
from fastapi import FastAPI
from pymentor_core.app import analytics_browser_gateway as gateway


async def main():
    args = json.load(sys.stdin)
    app = FastAPI()
    app.state.analytics_browser_gateway = {
        'endpoint': args['collector'] + gateway.PATH,
        'verify': False,  # Local test-only HTTP; not an mTLS check.
        'slots': asyncio.Semaphore(1),
    }
    app.include_router(gateway.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://core.test') as client:
        replies = []
        for _ in range(2):
            response = await client.post(gateway.PATH, headers=args['headers'], content=args['body'])
            assert response.status_code == 200, response.text
            replies.append(response.json())
    json.dump(replies, sys.stdout)


asyncio.run(main())
