#!/usr/bin/env python3
"""Times Claude's voice on this computer, with every model that has been downloaded.

Conversation needs a reply to start in about a second and then never run dry.
"""

import time

import engines

LINES = ["Sure, one second.",
         "It's fixed, and the tests are running again.",
         "Sure. The tests were failing because the config moved, not because of your change, "
         "so I put it back and ran them all again. Want me to push it?"]


def main():
    tts = engines.Tts()
    print(f"running on {tts.device} (mlx or cuda is a GPU), voices: {', '.join(tts.voices())}")
    for size in tts.sizes():
        tts.use(size, tts.voice)
        for line in LINES:
            t = time.time()
            started = silent = 0.0
            for part in tts.split(line):
                for piece in tts.stream(part):
                    now = time.time() - t
                    if not started:
                        started = ends = now
                    silent += max(0, now - ends)
                    ends = max(now, ends) + len(piece) / tts.rate
            print(f"{size}: {ends - started - silent:.1f}s of speech, starting after {started:.1f}s"
                  f"{f', with {silent:.1f}s of gaps' if silent > 0.05 else ''}", flush=True)


if __name__ == "__main__":
    main()
