"""Stand-ins for what a button press reaches besides Telnyx: Anthropic's
routine fire endpoint (`/v1/claude_code/routines/{id}/fire`), which records each
fire and answers as the real one does, the standing keyterm list
(`/keyterms.txt`, the relay's KEYTERMS_URL), and a push service
(`/push/{name}`, a subscription's endpoint), which records each push.

Set `fail` to an HTTP status to make fires fail, and `push_status[name]` to
make one subscription's pushes answer that. Import it and call start() to
run in a background thread (test_session.py does).
"""
import asyncio
import itertools
import threading

from aiohttp import web

KEYTERMS = "Fragomen, Shizuku\nTelnyx\n\nfragomen\n"


class Fake:
    def __init__(self):
        self.fires = []        # {routine, auth, beta, version, body}
        self.fail = None
        self._ids = itertools.count(1)
        self.pushes = []       # {name, headers, body}: what a push service got
        self.push_status = {}  # name -> HTTP status; 201 otherwise

    async def fire(self, request):
        self.fires.append({"routine": request.match_info["rid"], "auth": request.headers.get("Authorization"),
                           "beta": request.headers.get("anthropic-beta"),
                           "version": request.headers.get("anthropic-version"), "body": await request.json()})
        if self.fail:
            return web.json_response({"type": "error", "error": {"type": "authentication_error",
                                                                 "message": "invalid token"}}, status=self.fail)
        n = next(self._ids)
        return web.json_response({"type": "routine_fire", "claude_code_session_id": f"session_fake{n}",
                                  "claude_code_session_url": f"https://claude.ai/code/session_fake{n}"})

    async def keyterms(self, request):
        return web.Response(text=KEYTERMS)

    async def push(self, request):
        name = request.match_info["name"]
        self.pushes.append({"name": name, "headers": dict(request.headers), "body": await request.read()})
        status = self.push_status.get(name, 201)
        return web.Response(status=status, text="" if status == 201 else "push subscription has unsubscribed or expired")


def start(port=8796):
    fake = Fake()
    app = web.Application()
    app.router.add_route("POST", "/v1/claude_code/routines/{rid}/fire", fake.fire)
    app.router.add_route("GET", "/keyterms.txt", fake.keyterms)
    app.router.add_route("POST", "/push/{name}", fake.push)
    ready = threading.Event()

    def run():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        runner = web.AppRunner(app)
        loop.run_until_complete(runner.setup())
        loop.run_until_complete(web.TCPSite(runner, "127.0.0.1", port).start())
        ready.set()
        loop.run_forever()

    threading.Thread(target=run, daemon=True).start()
    ready.wait(10)
    return fake
