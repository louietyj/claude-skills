"""Several rooms on the real page, against `wrangler dev` and the fakes (as
worker/test_session.py runs them), in headless Chromium with a fake mic:

- on a phone, tapping another room pauses this one and takes the audio along,
  muted if it was;
- a room whose audio is already on somewhere else is joined without taking it;
- a room Claude couldn't speak in is marked in the list;
- the transcript, once turned on, shows words as they are said, then the turn;
- back closes the settings, then leaves the room for the list, with the audio
  left as Pause leaves it and the room still open; the same on a watch.

    python dev/page_rooms.py

Needs Playwright with Chromium (CHROME=<path> for a preinstalled one) and websockets.
"""
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "worker"))
sys.argv = sys.argv[:1]
import test_session as ts  # noqa: E402

PHONE, WATCH = {"width": 410, "height": 790}, {"width": 456, "height": 456}


def check(ok, what):
    print(("ok   " if ok else "FAIL ") + what)
    if not ok:
        raise SystemExit(1)


def main():
    ts.setUpModule()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=os.environ.get("CHROME"), args=[
                "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                "--autoplay-policy=no-user-gesture-required"])

            def opened(viewport, ui):
                ctx = browser.new_context(viewport=viewport)        # a device of its own
                ctx.add_init_script(f"localStorage.setItem('intercom-k', '{ts.DEV}')")
                page = ctx.new_page()
                page.on("pageerror", lambda e: check(False, f"no error on the page: {e}"))
                page.goto(f"{ts.BASE}/?ui={ui}")
                return page

            def room(page, sid):
                page.wait_for_function(f"sid === '{sid}' && ws?.readyState === 1 && roomAudio !== undefined")

            def events(sid):
                return ts.texts(ts.entries(sid), "event")

            a, b = (ts.create(mode="talk", label=x, isolate=False) for x in ("first", "second"))
            page = opened(PHONE, "phone")
            page.click(f"#list button:has-text('{a}')")
            page.click("#usehere")
            page.wait_for_function("holding")
            page.click("#mute")
            n = ts.stream_count()
            page.click(f"#rooms button:has-text('{b}')", timeout=15000)
            room(page, b)
            page.wait_for_function("holding && muted")
            ts.wait_streams(n + 1)
            check(True, "switching takes the audio along, still muted")
            check(any("left audio" in t.lower() for t in events(a)), "and the first room hears it was left")

            other = opened(PHONE, "phone")
            other.click(f"#list button:has-text('{a}')")
            other.click("#usehere")
            other.wait_for_function("holding")
            page.click(f"#rooms button:has-text('{a}')")
            room(page, a)
            page.wait_for_timeout(1000)
            check(not page.evaluate("holding") and other.evaluate("holding"),
                  "a room with audio on another device keeps it there")
            page.click("#menu")
            check(page.is_visible("#usehere2"), "and the settings offer to bring it here")
            page.go_back()
            check(not page.is_visible("#sheet") and page.evaluate("mode === 'live'"), "back closes the settings")
            page.go_back()
            page.wait_for_selector(f"#list button:has-text('{b}')")
            check(other.evaluate("holding"), "back again: the list, the other device undisturbed")

            check(ts.http("/speak", "POST", {"text": "Your order is ready."}, id=b)[1]["status"] == "queued"
                  and page.wait_for_selector(f"#list .wants:has-text('{b}')", timeout=15000)
                  and "Message waiting" in page.inner_text(f"#list .wants:has-text('{b}')"),
                  "a room with a message waiting is marked in the list")
            page.click(f"#list button:has-text('{b}')")
            room(page, b)
            n = ts.stream_count()
            page.click("#usehere")
            heard = ts.wait_streams(n + 1)["inject"]        # each goes out after the page's next chunk
            words = [("Is", 1), ("it", 1), ("red?", 1)]
            page.click("#menu")
            page.click("#logyes")
            page.go_back()
            heard.append(ts.FAKE.tokens(words, final=False))
            page.wait_for_selector("#tail:has-text('Is it red?')")
            check(page.locator("#log [data-who=You]").count() == 0, "the transcript shows his words as he says them")
            heard.append(ts.FAKE.tokens(words, end=True))
            page.wait_for_selector("#log [data-who=You]:has-text('Is it red?')")
            check(not page.is_visible("#tail"), "then the turn Claude gets takes their place")
            heard.append(ts.FAKE.tokens([("Or", 1), ("blue?", 1)], final=False))
            page.wait_for_selector("#tail:has-text('Or blue?')")
            check(not page.is_visible("#tail small"), "and his next words don't repeat his name")
            say = "text => onMessage({type: 'line', text: text.repeat(30)})"
            at_end = "() => $('lines').getBoundingClientRect().bottom <= $('log').getBoundingClientRect().bottom + 1"
            for _ in range(3):
                page.evaluate(say, "Every Tuesday they argue. ")
            check(page.evaluate("$('log').scrollHeight > $('log').clientHeight") and page.evaluate(at_end),
                  "a long line scrolls into view")
            page.evaluate("$('log').scrollBy(0, -300)")
            page.wait_for_timeout(200)
            was = page.evaluate("$('lines').getBoundingClientRect().top")
            page.evaluate(say, "And the soup? ")
            page.wait_for_timeout(200)
            check(abs(page.evaluate("$('lines').getBoundingClientRect().top") - was) < 3,
                  "but nothing moves while he has scrolled up to read")
            page.evaluate("$('log').scrollTop = -6")
            page.wait_for_timeout(200)
            page.evaluate(say, "It got cold. ")
            page.wait_for_timeout(200)
            check(page.evaluate(at_end), "and back near the end, it follows again")
            check(page.is_visible("#skip"), "a line being said can be skipped")
            said, shown = "One thing first.\n\nThen another.", "$('tail').previousElementSibling.innerText"
            page.evaluate("text => onMessage({type: 'line', text})", said)
            page.evaluate("onMessage({type: 'begun', words: 4})")
            check(said in page.evaluate(shown) and page.evaluate("line.said.textContent") == "One thing first.\n\nThen",
                  "a line keeps its paragraphs as it is lit")
            page.evaluate("onMessage({type: 'unsaid'})")
            check(not page.is_visible("#skip"), "and once it is over, there is nothing to skip")
            page.go_back()

            watch = opened(WATCH, "watch")
            watch.click(f"#list button:has-text('{b}')")
            watch.click("#usehere")
            watch.wait_for_function("holding")
            check(not watch.is_visible("#rooms") and not watch.is_visible("#state"), "a watch shows no other rooms")
            before = len(events(b))
            watch.go_back()
            watch.wait_for_selector(f"#list button:has-text('{b}')")
            ts.wait_for(lambda: any("left audio" in t.lower() for t in events(b)[before:]))
            check(ts.http("/status", id=b)[1]["state"] == "live", "back on a watch pauses; the room stays open")
            watch.click(f"#list button:has-text('{b}')")
            room(watch, b)
            watch.wait_for_selector("#usehere")
            check(True, "and it can be joined again")
            browser.close()
    finally:
        ts.tearDownModule()


if __name__ == "__main__":
    main()
