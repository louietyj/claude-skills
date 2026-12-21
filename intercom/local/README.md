# intercom local mode

Talk mode with no hosted speech service. A small server with open speech models
runs on the computer you talk into; a browser page there holds the mic and
plays Claude's voice. Audio never leaves that computer. The transcript does: it
goes to the Claude session, and so to whoever runs that model. The `intercom` CLI talks to the server exactly
as it talks to the relay, so the Claude session, wherever it runs, uses the
same commands (`start`, `follow`, `speak`, `set --hold`, `status`, `stop`).

Scope: one person, talk mode. No listen mode, speaker labels, voice isolation,
phone line, watch notes, archive or push notifications.

## Running it

On the computer with the mic (tested on Linux; macOS and Windows use the same wheels):

```bash
pip install -r intercom/local/requirements.txt
python intercom/local/fetch_models.py     # ~1 GB into ~/.intercom/models
python intercom/local/server.py           # --host / --port, default 127.0.0.1:8765
```

It prints the page's address (with its key) and the CLI's token. Open the page
in Chrome and keep it open. Tokens are kept in `~/.intercom/local-server.json`.

Wherever Claude runs, make the server's port reachable (an SSH forward, a port
forward, a tunnel: whatever the setup allows), then:

```bash
bash intercom/setup.sh --local --endpoint http://127.0.0.1:8765 --token <the printed token>
```

Both are saved to `~/.intercom/config.local.json` (`$INTERCOM_CONFIG`), so later
runs need just `setup.sh --local`. `start` arms a session; the page shows its
id and a Talk button, and the tap opens the mic.

A dropped link between the two loses nothing: audio and transcript live on the
server, `follow` retries and resumes from its cursor, and `speak` retries under
the same call id, which the server answers once.

## Models

| | Model | License |
|---|---|---|
| Speech detection | Silero VAD v4 | MIT |
| End of turn | Pipecat Smart Turn v3.2 | BSD-2-Clause |
| Speech to text | NVIDIA Parakeet TDT 0.6B v2 (sherpa-onnx int8 export) | CC-BY-4.0 |
| Text to speech | Kokoro 82M v1.0, full precision | Apache-2.0 |
| Pronunciation | espeak-ng, phonemizer | GPL-3.0 |
| Runtime | sherpa-onnx, kokoro-onnx, onnxruntime | Apache-2.0, MIT, MIT |

Nothing from these is vendored here: `pip` and `fetch_models.py` install them.

Claude's voice is `server.py --voice af_heart --speed 1.2`; the
[voice list](https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md)
has the others (`af_`/`am_` American, `bf_`/`bm_` British).

## How it differs from the relay

- **End of turn** is a pause (Silero, 0.2 s as the relay's VAD) judged by Smart
  Turn from the sound of the speech, with 3 s of silence ending a turn whatever
  it says (Soniox's most patient endpoint). Soniox read the words too, so a
  thinking pause gets cut more often here: the turn wait (`set --hold`, the
  page's stepper) covers it.
- **The live tail** re-transcribes the open utterance every 0.5 s (its last
  10 s), for barge-in's word count and `heard_so_far`.
- **Barge-in** uses the relay's numbers: 0.5 s of voice pauses Claude, 2 s of
  quiet with no words resumes it, 2 live words or 1 finished word stop it.
- **Echo** is left to the browser's echo canceller, plus headphones if needed.
  The relay's echo-word guard isn't ported.
- **Word timing** for `spoken`/`unspoken` is estimated by character count
  within each sentence: Kokoro returns none.
- **Keyterms** are accepted and stored, not yet used for recognition.

## Tests

```bash
python test_local.py            # the CLI against the server, fake models (~25 s)
python test_local.py --real     # plus the real models on recorded speech
python page_test.py             # the page in headless Chromium, a WAV as its mic
```
