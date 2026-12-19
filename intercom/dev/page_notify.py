"""The page's side of notifications, against `wrangler dev` and the fakes (as
worker/test_session.py runs them), in headless Chromium:

- with notifications not yet allowed, the idle page offers the button, and its
  tap subscribes this browser with the relay;
- a room Claude opens then reaches that subscription, and the link it carries
  opens the page straight into the room, with no audio.

Headless Chromium has no push service, so PushManager is stubbed to hand out a
subscription on the fake one; everything past that (the relay's encryption,
signing and delivery) is real.

    python dev/page_notify.py

Needs Playwright with Chromium (CHROME=<path> for a preinstalled one) and websockets.
"""
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "worker"))
sys.argv = sys.argv[:1]
import test_session as ts  # noqa: E402


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what)
    if not ok:
        raise SystemExit(1)


def main():
    ts.setUpModule()
    try:
        b = ts.Browser("page")
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.environ.get("CHROME"))
            ctx = browser.new_context()
            ctx.add_init_script(f"localStorage.setItem('intercom-k', '{ts.DEV}')")
            ctx.add_init_script(f"""
                window.__subscribedWith = null;
                const fake = {json.dumps(b.sub)};
                let held = null;
                PushManager.prototype.getSubscription = async () => held;
                PushManager.prototype.subscribe = async (opts) => {{
                  window.__subscribedWith = btoa(String.fromCharCode(...new Uint8Array(opts.applicationServerKey)));
                  return held = {{ ...fake, toJSON: () => fake }};
                }};
            """)
            page = ctx.new_page()
            page.goto(f"{ts.BASE}/?ui=phone")
            page.wait_for_selector("#notifybtn:not(.hide)", timeout=5000)
            check(True, "notifications not yet allowed: the idle page offers the button")

            ctx.grant_permissions(["notifications"], origin=ts.BASE)
            page.click("#notifybtn")
            page.wait_for_selector("#notifybtn.hide", state="attached", timeout=5000)
            key = page.evaluate("__subscribedWith")
            check(ts.unb64u(ts.VAPID_PUBLIC) == ts.base64.b64decode(key),
                  "its tap subscribes with the relay's key, and the button goes")

            sid = ts.create(label="estate lawyer")
            ts.wait_for(b.pushes)
            message, _ = b.read(b.pushes()[0])
            check(message["url"] == f"{ts.BASE}/?join={sid}", f"a room Claude opens ({sid}) reaches the subscription")

            page = ctx.new_page()
            page.goto(message["url"])
            page.wait_for_function(f"sid === '{sid}' && mode === 'live'", timeout=10000)
            check(not page.evaluate("holding") and page.is_visible("#usehere"),
                  "its link opens the page in that room, with Web and Phone offered and no audio taken")
            check("join=" not in page.url, "and drops ?join from the address")
            check(page.evaluate("navigator.serviceWorker.controller !== null"),
                  "the service worker controls the page")
            browser.close()
    finally:
        ts.tearDownModule()


if __name__ == "__main__":
    main()
