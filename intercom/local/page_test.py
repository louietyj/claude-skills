#!/usr/bin/env python3
"""The real page in headless Chromium against a real local server, a WAV as its mic.

    python page_test.py [speech.wav]      # CHROME=<path> for a preinstalled Chromium

Starts server.py on a spare port with the real models and joins a room from the
page's list, then checks with the `intercom` CLI that the speech arrives as a
turn and a `speak` plays to the end; then mute, a note, switching rooms, going
back, and the settings. Chromium loops the WAV, so later turns repeat it.
SHOTS=<dir> keeps a screenshot of each screen.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CLI = os.path.join(os.path.dirname(HERE), "bin", "intercom.py")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main():
    tmp = tempfile.mkdtemp()
    wav = sys.argv[1] if len(sys.argv) > 1 else os.path.join(tmp, "speech.wav")
    if len(sys.argv) < 2:
        # Two seconds of quiet first, so the speech starts after Talk is tapped.
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-t", "2", "-i",
                        "anullsrc=r=48000:cl=mono", "-i",
                        os.path.join(os.path.dirname(HERE), "worker", "speech-pause.webm"),
                        "-filter_complex", "[0][1]concat=n=2:v=0:a=1,aresample=48000", "-ac", "1", wav],
                       check=True)
    port = free_port()
    env = {**os.environ, "INTERCOM_STATE": tmp}
    server = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py"), "--port", str(port)],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        page_url = None
        for line in server.stdout:
            print("server:", line.rstrip())
            if line.startswith("page:"):
                page_url = line.split()[1]
                break
        with open(os.path.join(tmp, "local-server.json")) as fh:
            tokens = json.load(fh)
        config = os.path.join(tmp, "config.json")
        with open(config, "w") as fh:
            json.dump({"worker_url": f"http://127.0.0.1:{port}", "cli_token": tokens["cli_token"]}, fh)
        cli_env = {**env, "INTERCOM_CONFIG": config}

        def cli(*args, stdin=None, claude="one"):
            for _ in range(50):   # the server may still be binding its port
                p = subprocess.run([sys.executable, CLI, *args], input=stdin, capture_output=True, text=True,
                                   env={**cli_env, "CLAUDE_CODE_SESSION_ID": claude}, timeout=120)
                if "Connection refused" not in p.stderr:
                    break
                time.sleep(0.2)
            if p.returncode:
                sys.exit(f"intercom {' '.join(args)}: {p.stderr}")
            return json.loads(p.stdout)

        sid = cli("start", "--mode", "talk", "--label", "page test")["id"]
        print("session", sid)

        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=os.environ.get("CHROME"), args=[
                "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                f"--use-file-for-fake-audio-capture={wav}", "--autoplay-policy=no-user-gesture-required"])
            page = browser.new_page(viewport={"width": 720, "height": 600}, device_scale_factor=2)
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on("console", lambda m: print("page:", m.text))

            def shot(name):
                if os.environ.get("SHOTS"):
                    page.screenshot(path=os.path.join(os.environ["SHOTS"], f"{name}.png"))

            def state(text):
                page.wait_for_function("t => document.getElementById('state').checkVisibility() && "
                                       "document.getElementById('state').textContent === t", arg=text)

            def heard():
                return page.locator("#log [data-who=You]").count()

            page.goto(page_url)
            page.wait_for_selector("#list .row")
            assert page.inner_text("#list .row").split("\n") == ["page test", sid, "Join"]
            shot("landing")
            page.click("#list .row")        # and its audio is on, with no other tap
            state("Listening")

            w, turns, deadline = {}, [], time.time() + 40
            while not turns and time.time() < deadline:
                w = cli("watch", "--interval", "0", "--budget", "10")
                turns = [line for line in w["new"] if " S1" in line]
            print("watch:", json.dumps(w, indent=1))
            assert turns and "trust" in turns[0].lower(), "no turn from the page's mic"
            assert w["device"] == "local streaming", w["device"]

            cursor = json.load(open(os.path.join(tmp, f"cursor-{sid}.json")))["since"]
            # The looping WAV keeps talking, so allow a refusal and try again at the next quiet.
            out = {}
            for _ in range(10):
                out = cli("speak", "--since", str(cursor), "--no-barge-in",
                          stdin="Got it. The trust pays medical bills, but not rent.")
                if out["status"] != "not_spoken":
                    break
                cli("watch", "--interval", "0", "--budget", "10")
                cursor = json.load(open(os.path.join(tmp, f"cursor-{sid}.json")))["since"]
            print("speak:", out)
            assert out["status"] == "done", out
            assert "Got it. The trust pays medical bills, but not rent." in page.inner_text("#log")
            assert cli("note", stdin="Check the second paragraph of the draft before you send it")["delivered"]
            page.wait_for_selector("#note:not(:empty)")

            page.keyboard.press("m")
            state("Muted")
            page.wait_for_timeout(5000)     # what was said before the mute
            before = heard()
            page.wait_for_timeout(12000)    # longer than the WAV
            assert heard() == before, "heard while muted"

            # Another Claude's room: switching takes the audio along, and the mute.
            other = cli("start", "--mode", "talk", "--label", "design doc", claude="two")["id"]
            page.wait_for_selector("#rooms button:nth-child(2)")
            shot("room")
            page.click("#rooms button:not(.on)")
            page.wait_for_function("id => document.getElementById('sid').textContent.startsWith(id)", arg=other)
            state("Muted")
            assert not heard(), "the other room's transcript"
            assert "another room" in cli("status")["device"]
            assert cli("speak", "--since", "9999", stdin="Are you there?")["status"] == "not_delivered"
            page.wait_for_selector("#rooms .wants")
            shot("wanted")
            page.click("#mute")
            state("Listening")
            page.wait_for_selector("#log [data-who=You]", timeout=30000)
            assert cli("status", claude="two")["device"] == "local streaming"

            page.click("#menu")
            shot("settings")
            assert [h.inner_text() for h in page.locator(".rows h2").all() if h.is_visible()] == [
                "Conversation", "Sound", "Claude's voice"]
            page.click("#holdup")
            page.wait_for_function("document.getElementById('holdval').textContent === '0.5s'")
            page.click("#logno")
            voices = page.eval_on_selector_all("#ttsvoice option", "all => all.map((o) => o.value)")
            print("voices:", voices)
            if len(voices) > 1:
                new = next(v for v in voices if v != page.input_value("#ttsvoice"))
                page.select_option("#ttsvoice", new)
                page.wait_for_function("document.getElementById('voicenote').textContent.startsWith('loading')")
                page.wait_for_function("document.getElementById('voicenote').textContent === ''")
                assert page.input_value("#ttsvoice") == new
            page.click("#done")
            state("Listening")
            assert not page.is_visible("#log")
            shot("no-transcript")

            # Back closes the settings, then leaves the room for the list, and the room stays open.
            page.click("#menu")
            page.go_back()
            assert not page.is_visible("#sheet") and page.is_visible("#pause")
            page.go_back()
            page.wait_for_selector("#list .row:nth-child(2)")
            assert "list of rooms" in cli("status", claude="two")["device"]
            page.click(f"#list .row:has-text('{sid}')")
            state("Listening")
            assert cli("status")["hold_s"] == 0.5, "the turn wait he picked goes for a room nobody has set"

            # Pause, then Talk again; Claude ending the room brings the list back.
            page.click("#pause")
            page.wait_for_selector("#usehere")
            assert "LEFT AUDIO" in cli("status")["device"]
            page.click("#usehere")
            state("Listening")
            cli("stop")
            page.wait_for_function("document.getElementById('msg').textContent === 'Session ended'")
            page.wait_for_selector("#list .row", timeout=8000)
            cli("stop", claude="two")
            assert not errors, errors
            browser.close()
        print("PASS")
    finally:
        server.terminate()


if __name__ == "__main__":
    main()
