#!/usr/bin/env python3
"""The real page in headless Chromium against a real local server, a WAV as its mic.

    python page_test.py [speech.wav]      # CHROME=<path> for a preinstalled Chromium

Starts server.py on a spare port with the real models, opens the page, taps
Talk, and checks with the `intercom` CLI that the speech arrives as a turn and
that a `speak` plays to the end. Chromium loops the WAV, so later turns repeat it.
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

        def cli(*args, stdin=None):
            for _ in range(50):   # the server may still be binding its port
                p = subprocess.run([sys.executable, CLI, *args], input=stdin, capture_output=True,
                                   text=True, env=cli_env, timeout=120)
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
            page = browser.new_page()
            page.on("console", lambda m: print("page:", m.text))
            page.goto(page_url)
            page.wait_for_function("document.getElementById('id').textContent !== '----'")
            page.click("#talk")
            page.wait_for_function("document.getElementById('status').textContent === 'Claude is listening'")

            w, deadline = {"new": []}, time.time() + 40
            turns = []
            while not turns and time.time() < deadline:
                w = cli("watch", "--interval", "0", "--budget", "10")
                turns = [line for line in w["new"] if " S1" in line]
            print("watch:", json.dumps(w, indent=1))
            assert turns and "trust" in turns[0].lower(), "no turn from the page's mic"

            cursor = json.load(open(os.path.join(tmp, f"cursor-{sid}.json")))["since"]
            # The looping WAV keeps talking, so allow a refusal and try again at the next quiet.
            out = {}
            for _ in range(10):
                out = cli("speak", "--since", str(cursor), "--no-barge-in",
                          stdin="Got it. The trust pays medical bills, but not rent.")
                if out["status"] != "not_spoken":
                    break
                w = cli("watch", "--interval", "0", "--budget", "10")
                cursor = json.load(open(os.path.join(tmp, f"cursor-{sid}.json")))["since"]
            print("speak:", out)
            assert out["status"] == "done", out
            def heard():
                return page.locator("#log .turn").count()

            page.keyboard.press("m")
            assert page.inner_text("#status").startswith("muted"), page.inner_text("#status")
            page.wait_for_timeout(5000)     # what was said before the mute
            before = heard()
            page.wait_for_timeout(20000)    # longer than the WAV
            assert heard() == before, "heard while muted"
            page.click("#mute")
            assert page.inner_text("#status") == "Claude is listening"
            page.wait_for_function(f"document.querySelectorAll('#log .turn').length > {before}")
            shown = page.inner_text("#log")
            assert "Claude: Got it." in shown, shown
            print("page log:\n" + shown)
            voices = page.eval_on_selector_all("#voice option", "all => all.map((o) => o.value)")
            print("voices:", voices)
            if len(voices) > 1:
                other = next(v for v in voices if v != page.input_value("#voice"))
                page.select_option("#voice", other)
                page.wait_for_function("document.getElementById('note').textContent.startsWith('loading')")
                page.wait_for_function("document.getElementById('note').textContent === ''")
                assert page.input_value("#voice") == other
            cli("stop")
            browser.close()
        print("PASS")
    finally:
        server.terminate()


if __name__ == "__main__":
    main()
