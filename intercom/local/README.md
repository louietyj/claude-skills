# intercom local mode

Talk mode with no hosted speech service. A small server with open speech models
runs on the computer you talk into; a browser page there holds the mic and
plays Claude's voice. Audio never leaves that computer. The transcript does: it
goes to the Claude session, and so to whoever runs that model. The `intercom` CLI talks to the server exactly
as it talks to the relay, so the Claude session, wherever it runs, uses the
same commands (`start`, `follow`, `speak`, `set --hold`, `status`, `stop`).

Scope: one person, talk mode. No listen mode, speaker labels, voice isolation,
phone line, archive, or notifications with the page closed.

## Installing it, once

On the computer with the mic, from the repo's root. It needs
[uv](https://docs.astral.sh/uv/), Chrome, git and about 13 GB of disk.
Chatterbox needs Python 3.11 or 3.12, so this gives it a private 3.11 and
leaves the computer's own Pythons alone: don't use `pip` or Homebrew instead.

To update, stop the server (below), `git pull` and run the first four lines
again: `--clear` starts the environment afresh, the clips stay, and only models
that are new are downloaded.

```bash
uv venv --clear --managed-python --python 3.11 ~/.intercom/local-venv
uv pip install --python ~/.intercom/local-venv -r intercom/local/requirements.txt
PY=~/.intercom/local-venv/bin/python        # Windows: ~/.intercom/local-venv/Scripts/python
$PY intercom/local/fetch_models.py --turbo  # 5.6 GB into ~/.intercom/models, 8 GB on Apple silicon
mkdir -p ~/.intercom/voices                 # ask the user for their voice clips, and put them here
$PY intercom/local/speed.py                 # is this computer fast enough? Tell the user what it prints
```

## Using it, every conversation

**Claude on the same computer:** one command. It starts the server if it isn't
up, opens the page and prints the guide to follow, so don't filter its output.
Run it only once `speed.py` has shown the voice is fast enough.

```bash
bash intercom/local/start.sh
```

**Mute** (or the M key) sends Claude silence while he still hears it, for a
cough or a word with someone else. **Pause** turns the voice off too.

The page lists the open rooms, and tapping one starts talking in it. Several
Claudes can each have one: in a room, the others are a line of buttons, with a
dot on any where Claude has left a message, which plays on return. Tapping one
pauses this room and carries on talking in that one; the browser's Back pauses it and returns to the list.
No room times out while the page is open. Once it has been closed for 5 minutes,
rooms that were talked in end; after 15, the rest expire.

With "Turn on notifications", the page says when a Claude opens a room or leaves
a message while it is out of sight. That is the browser's own, from the open
page: no push service is involved.

Never plain `intercom/setup.sh`: that is for the hosted relay. To stop the
server and free its memory, `pkill -f intercom/local/server.py`.

**Claude somewhere else:** run `$PY intercom/local/server.py` (`--host`,
`--port`, default 127.0.0.1:8765). It prints the page's address, with its key,
and the CLI's token; both are kept in `~/.intercom/local-server.json`. Open the
page in Chrome. Wherever Claude runs, make the port reachable (an SSH forward, a
tunnel: whatever the setup allows), then:

```bash
bash intercom/setup.sh --local --endpoint http://127.0.0.1:8765 --token <the printed token>
```

Both are saved to `~/.intercom/config.local.json` (`$INTERCOM_CONFIG`), so later
runs need just `setup.sh --local`. `start` arms a session; the page lists it,
and a tap on it opens the mic.

A dropped link between the two loses nothing: audio and transcript live on the
server, `follow` retries and resumes from its cursor, and `speak` retries under
the same call id, which the server answers once.

## Models

| | Model | License |
|---|---|---|
| Speech detection | [FireRedVAD](https://github.com/FireRedTeam/FireRedVAD) | Apache-2.0 |
| End of turn | [Pipecat](https://github.com/pipecat-ai/pipecat) Smart Turn v3.2 | BSD-2-Clause |
| Speech to text | NVIDIA Parakeet TDT 0.6B v2 (sherpa-onnx int8 export) | CC-BY-4.0 |
| Final text, on Apple silicon | Cohere Transcribe 2 (2B, 8-bit), through [mlx-audio](https://github.com/Neywa-Labs/mlx-audio) | Apache-2.0, MIT |
| Text to speech | Resemble AI Chatterbox, Nano or Turbo; [chatterbox-mlx](https://pypi.org/project/chatterbox-mlx/) on Apple silicon | MIT |
| Speaking speed | pedalboard | GPL-3.0 |
| Runtime | sherpa-onnx, onnxruntime, PyTorch | Apache-2.0, MIT, BSD-3-Clause |

Nothing from these is vendored here: `uv` and `fetch_models.py` install them.

## Claude's voice

Chatterbox speaks in the voice of a recording. Every `.wav` in
`~/.intercom/voices` (`$INTERCOM_VOICES`) is a choice on the page, under its
file name; with none there, it uses its built-in voice. The page also picks the
model and the speed, and the server remembers all three.

- **A good clip** is 6-15 s of one person, close to the mic, with no
  background noise. Accent, energy and delivery carry over, not just the tone,
  so pick someone talking the way Claude should. Under 5 s is refused.
- **Whose voice:** use your own, or a recording whose speaker released it for
  reuse, such as [LibriTTS-R](https://www.openslr.org/141/) (LibriVox readers,
  CC-BY-4.0) or [Common Voice](https://commonvoice.mozilla.org/) (CC0). Don't
  commit clips here: a clip in this public repo is that person's voice republished.
- **Nano or Turbo:** Turbo sounds better, Nano is faster. On a CPU alone even
  Nano lags: an ultraportable (Core i7-1250U) needed 7 s to make a 2.5 s
  sentence, and four server cores 4 s. For conversation, use a GPU (NVIDIA or
  Apple). Allow 6 GB of memory for Nano while it loads.
- **Apple silicon** (macOS 15 or later) gets chatterbox-mlx, a port to Apple's
  MLX that reads the same model files. Resemble's own package runs on Apple's
  GPU too, but slower than real time. The port also streams: a reply plays once
  its first 1.6 s of speech are made, up to 35 words are said in one go, and
  gaps mean `FIRST_TOKENS` in `engines.py` is too low. Elsewhere each sentence
  is made whole, on its own, then played.
- Chatterbox adds an inaudible watermark to everything it says.

## How it differs from the relay

The relay's way is the default: this server differs only where a hosted service
is missing or a model behaves differently. So look at how the relay does a thing
before adding it here.

- **The page is the relay's**, `../page/page.html`. The server adds
  `engine.js`, which replaces the page's functions that send the mic and play
  Claude's voice by name, says what this server offers (`OFFERS`), and adds the
  voice settings. The server speaks the relay's `/armed` and `/device`, so
  everything else on the page works as it does there. A change to the page
  reaches both, so run both sets of page tests.
- **Speech detection** is FireRedVAD's, at its defaults, because it hears
  whispers. Silero, the usual choice, lost whole whispered turns that Parakeet
  reads well (2026-12-22). FireRedVAD lets more coughs and sips through, so one
  or two words Parakeet is unsure of (under 0.7) are dropped as noise. That
  stops 34 of 38 noises it had turned into words, and loses about half of
  single words said out of the blue, so answer with a few words. There is
  no volume cutoff: coughs are louder than whispers.
- **Browser processing** is three switches in the page's settings, all on to
  start with and remembered by the browser:
  - Echo cancelling and noise removal garbled whispers on Louie's Mac, though
    Chromium on Linux doesn't (2027-01-02). Turn both off to whisper on
    headphones. On speakers, echo cancelling has to be on, or Claude hears
    itself.
  - Auto gain: FireRedVAD misses a whisper that arrives too quiet. One turned
    down 18 dB had 86% of its words wrong without it and 5% with it. It raises
    faint chatter too, which gave no words but can hold a turn open.
- **End of turn** is a 0.2 s pause judged by Smart
  Turn from the sound of the speech, with 3 s of silence ending a turn whatever
  it says (Soniox's most patient endpoint). Soniox read the words too, so a
  thinking pause gets cut more often here: the turn wait (`set --hold`, the
  page's stepper) covers it. It is never under 0.6 s: Smart Turn took most of
  Louie's pauses inside a spoken passage for the end, all under 0.45 s. The
  turn closes then even if its text isn't ready, so a slow transcriber makes
  turns late, not long.
- **A turn is transcribed as one clip**, however many pauses are in it: Parakeet
  isn't a streaming model, and a fragment of a sentence is misheard ("I think
  hands free" came out as "I think he" and "That's free"). So if Louie goes on
  within the turn wait, everything since the turn began is transcribed again.
  Only past 5 minutes is it split. In one clip Parakeet can skip a lone word
  after a pause, though, so if a piece had words on its own and the clip has
  none there, the piece's text is added instead.
- **On Apple silicon the text is Cohere Transcribe 2's.** On Louie's recordings
  it got 59 of 60 technical terms (Parakeet 56) and about half as many words of
  a whisper wrong, and wrote words for 2 of 51 noises (2027-01-02).
  - The page shows its passes over the turn so far, each begun once the last is
    done, so he can see what is coming out wrong. The final pass stops the one
    in progress. There are none while Claude speaks, as they share the GPU.
  - Parakeet runs too, unseen: for barge-in, which can't wait for the GPU, for
    the time of each word, and for a text if Cohere fails or writes nothing. If
    Cohere's has under two thirds of its words, a `net` entry gives Claude both.
  - Cohere made up two words when a clip ended in 3 s of silence, so it gets
    0.5 s. It takes no keyterms, and its turns carry no confidence.
- **Parakeet's live text** is a pass over the open utterance every 0.5 s (its
  last 10 s), for barge-in's word count. Without Cohere the page shows it.
- **Barge-in**: 0.5 s of voice pauses Claude and 2 s of quiet with no words
  resumes it, as on the relay. But it takes 3 words to stop it (Pipecat's
  example) or one like "stop" or "wait" (Vapi's defaults), as a noise can come
  out as "Okay.". Anything shorter said over Claude is dropped, with a `net`
  entry.
- **Echo** is left to the browser's echo canceller, or to headphones. The
  relay's echo-word guard isn't ported.
- **Word timing** for `spoken`/`unspoken` is estimated by character count
  within each sentence: Chatterbox returns none.
- **Keyterms** nudge Parakeet through sherpa-onnx's hotwords. They fixed
  "kubectl" but not "Krisp", which still comes out as "crisp".

## Tests

```bash
python test_local.py            # the CLI against the server, fake models (~25 s)
python test_local.py --real     # plus the real models on recorded speech
python page_test.py             # the page in headless Chromium, a WAV as its mic
```
