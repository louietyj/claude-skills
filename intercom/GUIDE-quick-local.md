# intercom: local mode

`intercom` is talking to the local server (`local/README.md`), not the relay.
It runs on Louie's computer: his browser holds the mic and plays your voice, and
speech is recognised and synthesised there with open models. So, unlike a relay
session:

- **Talk mode only**, one person. `intercom start --mode talk`; listen mode,
  the gate, the phone line (`call`/`hangup`), voice isolation and `--archive`
  don't exist here. Speaker labels are always `S1`.
- **No room to join on a phone, and no Web to tap** (`start` says otherwise).
  Tell Louie the id and label: the local page lists the room, and his tap on it
  opens the mic. If he is already talking to another Claude there, your room
  waits beside that one, so give it a `--label` he will recognise.
- **`intercom note` shows on the page**, above the transcript of both of you:
  for something short to read, not to hear.
- **Other Claudes can have rooms open too**, and he is in one at a time. When he
  is in another, or back at the list of rooms, `speak` returns `not_delivered`
  and marks your room as wanting him. Keep following and say it once his audio
  is back, if it still matters.
- **Rooms don't time out while his page is open**, so `intercom stop` yours when
  the conversation is over.
- **The device line** reads `local streaming` while his mic is on, and `Louie
  LEFT AUDIO` while he has paused. Anything else, tell him in chat. He can also
  mute: he still hears you, and you are not told.
- **If a call fails with a connection error**, the link to his computer dropped.
  `follow` and `speak` retry by themselves and nothing he says is lost; if it
  lasts, tell him in chat.
- **Spell out what isn't a word.** The local voice invents a sound for coined
  terms: write "kube control", not `kubectl`.
- **A lone "Yeah." or "Okay." can be a cough, a sip or a breath.** The server
  drops the ones its recogniser is unsure of, but a few get through, and now
  and then a quiet "yes" is dropped with them. Before anything that matters,
  don't act on a lone word below c.7: ask again.
- Recognition is a little weaker than the relay's on names and jargon, and the
  end of his turn is judged by pauses and intonation, not words. If he says you
  cut in, raise the turn wait (`intercom set --hold`).

What follows is the talk-mode part of the full guide, as written.
