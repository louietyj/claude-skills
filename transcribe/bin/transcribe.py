#!/usr/bin/env python3
"""Transcribe an audio or video file (or a direct media URL) with Soniox async STT.

    transcribe <file-or-url> [-o out.txt] [--json raw.json] [--lang en --lang zh]
               [--term Snowflake --term Fragomen] [--context "free text"] [--no-speakers]

Prints a speaker-labelled, timestamped transcript. The upload and the
transcription are deleted from Soniox once the transcript is fetched.
"""

import argparse
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

API = "https://api.soniox.com/v1"
MODEL = "stt-async-v6"
KEY_FILE = Path(__file__).resolve().parent.parent / "soniox.key"
# Re-encode anything bigger than this, and any video, to small mono Opus first.
TRANSCODE_ABOVE = 20 * 1024 * 1024
PARAGRAPH_GAP_MS = 2000      # without diarization, a pause this long starts a new paragraph
PARAGRAPH_MAX_MS = 60000     # and no paragraph runs longer than this


def die(msg):
    print(f"transcribe: {msg}", file=sys.stderr)
    sys.exit(1)


def api_key():
    key = os.environ.get("SONIOX_API_KEY", "").strip()
    if not key and KEY_FILE.exists():
        key = KEY_FILE.read_text(encoding="utf-8").strip()
    if not key:
        die(f"no Soniox key: set SONIOX_API_KEY or put it in {KEY_FILE}")
    return key


def request(method, path, key, body=None, headers=None):
    hdrs = {"Authorization": f"Bearer {key}", **(headers or {})}
    if isinstance(body, (dict, list)):
        body = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{API}{path}", data=body, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        die(f"{method} {path} -> HTTP {e.code}: {e.read()[:500].decode(errors='replace')}")
    return json.loads(raw) if raw else None


def upload(path, key):
    boundary = uuid.uuid4().hex
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"{path.name}\"\r\nContent-Type: {ctype}\r\n\r\n").encode()
    body = head + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    return request("POST", "/files", key, body,
                   {"Content-Type": f"multipart/form-data; boundary={boundary}"})["id"]


def has_video(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                          "stream=codec_type", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True)
    # Cover art in an mp3/m4a shows up as an attached-pic video stream; it is still audio.
    return out.returncode == 0 and "video" in out.stdout and path.suffix.lower() not in (
        ".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aac")


def prepare(path, tmpdir):
    """Shrink videos and big files to 32 kbps mono Opus so the upload is small."""
    if not shutil.which("ffmpeg"):
        return path
    if path.stat().st_size <= TRANSCODE_ABOVE and not has_video(path):
        return path
    out = Path(tmpdir) / (path.stem + ".ogg")
    r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vn", "-ac", "1",
                        "-ar", "16000", "-c:a", "libopus", "-b:a", "32k", str(out)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"transcribe: ffmpeg could not re-encode ({r.stderr.strip()[:200]}); uploading as is",
              file=sys.stderr)
        return path
    return out


def stamp(ms):
    s = ms // 1000
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def render(tokens, speakers):
    """Group tokens into paragraphs: per speaker turn, else per pause."""
    paras, cur = [], None
    for t in tokens:
        spk = t.get("speaker") if speakers else None
        start = t.get("start_ms", 0)
        new = cur is None or (
            spk != cur["spk"] if speakers else
            start - cur["end"] >= PARAGRAPH_GAP_MS or start - cur["start"] >= PARAGRAPH_MAX_MS)
        if new:
            cur = {"spk": spk, "start": start, "end": t.get("end_ms", start), "text": ""}
            paras.append(cur)
        cur["text"] += t["text"]
        cur["end"] = t.get("end_ms", cur["end"])
    lines = []
    for p in paras:
        label = f" Speaker {p['spk']}:" if p["spk"] is not None else ""
        lines.append(f"[{stamp(p['start'])}]{label} {p['text'].strip()}")
    return "\n\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", help="local audio/video file, or a direct http(s) URL to one")
    ap.add_argument("-o", "--out", help="write the transcript here instead of stdout")
    ap.add_argument("--json", help="also save Soniox's raw transcript (tokens with times) here")
    ap.add_argument("--lang", action="append", default=[], help="language hint, e.g. en (repeatable)")
    ap.add_argument("--term", action="append", default=[], help="name/jargon to spell right (repeatable)")
    ap.add_argument("--context", help="free-text background: topic, who is speaking, etc.")
    ap.add_argument("--no-speakers", action="store_true", help="skip speaker diarization")
    ap.add_argument("--model", default=MODEL)
    args = ap.parse_args()

    key = api_key()
    body = {"model": args.model, "enable_speaker_diarization": not args.no_speakers,
            "enable_language_identification": True}
    if args.lang:
        body["language_hints"] = args.lang
    if args.term or args.context:
        body["context"] = {k: v for k, v in (("terms", args.term), ("text", args.context)) if v}

    file_id = None
    with tempfile.TemporaryDirectory() as tmpdir:
        if args.source.startswith(("http://", "https://")):
            body["audio_url"] = args.source
        else:
            src = Path(args.source).expanduser()
            if not src.is_file():
                die(f"no such file: {src}")
            up = prepare(src, tmpdir)
            print(f"transcribe: uploading {up.name} ({up.stat().st_size / 1e6:.1f} MB)", file=sys.stderr)
            file_id = upload(up, key)
            body["file_id"] = file_id

        tid = None
        try:
            tid = request("POST", "/transcriptions", key, body)["id"]
            t0, delay = time.time(), 2
            while True:
                st = request("GET", f"/transcriptions/{tid}", key)
                if st["status"] == "completed":
                    break
                if st["status"] == "error":
                    die(f"Soniox failed: {st.get('error_type')}: {st.get('error_message')}")
                time.sleep(delay)
                delay = min(delay + 1, 10)
            dur = (st.get("audio_duration_ms") or 0) / 1000
            print(f"transcribe: {dur / 60:.1f} min of audio in {time.time() - t0:.0f}s", file=sys.stderr)
            result = request("GET", f"/transcriptions/{tid}/transcript", key)
        finally:
            if tid:
                request("DELETE", f"/transcriptions/{tid}", key)
            if file_id:
                request("DELETE", f"/files/{file_id}", key)

    if args.json:
        Path(args.json).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    text = render(result.get("tokens", []), not args.no_speakers)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"transcribe: wrote {args.out} ({len(text.split())} words)", file=sys.stderr)
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
