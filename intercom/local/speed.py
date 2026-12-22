#!/usr/bin/env python3
"""Times Claude's voice on this computer, with every model that has been downloaded.

Conversation needs each sentence made faster than it plays, and a short one in about a second.
"""

import time

import engines

LINES = ["Sure, one second.",
         "It's fixed, and the tests are running again.",
         "The tests were failing because the config moved, not because of your change."]


def main():
    tts = engines.Tts()
    print(f"running on {tts.device} (mlx or cuda is a GPU), voices: {', '.join(tts.voices())}")
    for size in tts.sizes():
        tts.use(size, tts.voice)
        for line in LINES:
            t = time.time()
            plays = len(tts.synth(line)) / tts.rate
            took = time.time() - t
            print(f"{size}: made {plays:.1f}s of speech in {took:.1f}s{'' if took < plays else '  <- too slow'}",
                  flush=True)


if __name__ == "__main__":
    main()
