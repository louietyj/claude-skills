---
name: session-init
description: "One-touch conversation boot, run as the first action of every conversation. A single bash call that sets up the durable filesystem and the local MCP servers, prints the memory index, prints both of those skills' instructions in full, and denies Claude Code's native WebSearch/WebFetch in favour of mcp-parallel -- replacing five separate tool calls. The user's preferences invoke its script directly, so you normally never load this skill at all; if you are reading this, you have most likely not booted yet, and should run the command below now."
---

# session-init

There is nothing to read here. The skill is one script:

```bash
bash "$(ls -1dt /mnt/skills/*/session-init ~/.claude/skills/synced/*/session-init ~/.claude/plugins/synced/*/session-init/skills/session-init 2>/dev/null | head -1)/session-init.sh"
```

**DO NOT head/tail/grep this command's output.** It prints instructions into
your context; truncating it silently costs you them.

The user's preferences redirect it to `/tmp/session-init.txt` and read that
file with `allow_large` in the same message; that one redirect is fine, because
the whole file is then read.

Run it once, before answering anything. It prints everything you would
otherwise have gone to `durable-filesystem` and `local-mcps` for -- their setup
output, their complete instructions, and the memory index -- so neither of those
skills needs a separate invocation afterwards.

The lookup is deliberate: claude.ai chat puts skills under `/mnt/skills/user/`
or `/mnt/skills/plugins/`, Cowork and cloud Claude Code under
`~/.claude/skills/synced/<bucket>/` or, as plugins,
`~/.claude/plugins/synced/<bucket>/<name>/skills/`, and hardcoding any one
breaks the others.

Its output is a transcript of work already done. Do not re-run the commands it
shows or re-read the files it prints.

It also writes `/tmp/subagent-briefing.md` for subagents, which see neither the
user's preferences nor this output: `subagent-header.md`, then `userPreferences.md`
fetched from this repo on GitHub, then the whole transcript.

If a stage fails the script keeps going and says so in its closing summary --
one failure never costs you the other half of the boot. Report what is down
rather than re-running the script or routing around it.
