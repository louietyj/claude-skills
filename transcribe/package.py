#!/usr/bin/env python3
"""Build the uploadable skill zip.

The zip embeds soniox.key in plaintext. Treat the artefact as a secret: anyone
holding it can spend the Soniox balance.
"""

import os
import re
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
NAME = "transcribe"
MEMBERS = ["SKILL.md", "setup.sh", "bin/transcribe.py"]
KEY = "soniox.key"


def main() -> int:
    with open(os.path.join(HERE, "SKILL.md"), encoding="utf-8") as fh:
        m = re.search(r'^description: "(.*)"$', fh.read(), re.M)
    if not m or len(m.group(1)) > 1024:
        raise SystemExit(f"SKILL.md's description is {len(m.group(1)) if m else '?'} characters; claude.ai allows 1024.")
    key_path = os.path.join(HERE, KEY)
    if not os.path.exists(key_path):
        raise SystemExit(f"{NAME}/{KEY} missing -- put the Soniox API key in it (snapshot: /_devfiles/claude-skills/{NAME}/{KEY}).")
    with open(key_path, encoding="utf-8") as fh:
        key = fh.read().strip()
    if not key:
        raise SystemExit(f"{NAME}/{KEY} is empty.")

    out = os.path.join(HERE, f"{NAME}.zip")
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for member in MEMBERS:
            src = os.path.join(HERE, member)
            if not os.path.exists(src):
                raise SystemExit(f"Missing {member}")
            # LF only: this runs in a Linux sandbox. See session-init/package.py.
            with open(src, "rb") as fh:
                zf.writestr(f"{NAME}/{member}", fh.read().replace(b"\r\n", b"\n"))
        zf.writestr(f"{NAME}/{KEY}", key)

    print(f"Wrote {out}")
    print(f"Contains {KEY} in plaintext (ending ...{key[-4:]}) -- do not commit or share it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
