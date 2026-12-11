---
name: transcribe
description: "Transcribe an audio or video file, or a direct link to one, into a speaker-labelled, timestamped transcript with Soniox. Use whenever Louie sends or points to a recording (voice memo, call or meeting recording, podcast, video file, an email attachment, a Telegram voice note) and wants it transcribed, summarized, searched or quoted. Not for YouTube or other social video pages (use mcp-supadata for their transcripts, or youtube-download for the file), and not for live audio (intercom)."
---

# transcribe

One command: upload to Soniox's async API (`stt-async-v6`), wait, print the
transcript. Speakers are diarized and languages detected by default. The upload
and the transcription are deleted from Soniox as soon as the transcript is
fetched.

## Setup (once per conversation)

```bash
bash "$(ls -1dt /mnt/skills/*/transcribe ~/.claude/skills/synced/*/transcribe ~/.claude/plugins/synced/*/transcribe/skills/transcribe 2>/dev/null | head -1)/setup.sh"
```

## Use

```bash
transcribe recording.m4a -o recording.txt
transcribe https://example.com/talk.mp3 -o talk.txt      # a direct media URL; Soniox fetches it
transcribe call.mp4 --term Fragomen --term "PM-602-0199" --context "immigration lawyer call" -o call.txt
```

- **Write to a file with `-o`** for anything over a few minutes, then read the
  slice you need. Stdout is fine for a short voice note.
- `--term` (repeatable) for names and jargon you expect, `--context` for a line
  of background: both fix spellings the model would otherwise guess.
- `--lang en --lang zh` hints languages; leave it off to auto-detect.
- `--no-speakers` for a single speaker: paragraphs then break at pauses.
- `--json raw.json` keeps Soniox's tokens with per-word times, speaker,
  language and confidence, for precise quoting or a re-render.

Videos, and any file over 20 MB, are re-encoded to 32 kbps mono Opus with
ffmpeg first, so only the audio is uploaded. Speaker labels are `Speaker 1`,
`Speaker 2`...: name them from context, and say which you inferred. For a
transcript that needs court-quality cleanup, hand the output to
`transcript-humanize`.
