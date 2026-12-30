---
name: "transcript-export"
description: "Export this session's JSONL transcript, tool results and sub-agent transcripts as a zip and present it, with an HTML page that shows them the way claude.ai does. Use for /transcript-export or when asked to export the conversation."
---

# transcript-export

Claude Code-style session files live in `~/.claude/projects/<project>/`: `<session-id>.jsonl` is the main transcript. Beside it is a `<session-id>/` directory holding `tool-results/` (oversized tool outputs) and `subagents/` (sub-agent transcripts, if any were spawned).

The script zips them to `/mnt/user-data/outputs/transcript-export.zip`, with one `<session-id>.html` that shows the whole session, sub-agents included, in the [claude-jsonl-viewer](https://github.com/louietyj/claude-jsonl-viewer). Run it as is:

```bash
bash "${CLAUDE_SKILL_DIR}/export.sh"
```

Making the page needs `node` and claude-jsonl.louietyj.me. If it fails, the script says why and leaves the zip without it.

Then call SendUserFile on `/mnt/user-data/outputs/transcript-export.zip` with `display: attach`. Reply in one or two lines:
- it is a snapshot as of now, so turns after the export are not included;
- the `.html` opens in a browser and loads its viewer from claude-jsonl.louietyj.me, so it needs a network; if there is no `.html`, the zip can be dropped onto that site instead;
- mention if no `subagents/` entries appeared (none were spawned).
