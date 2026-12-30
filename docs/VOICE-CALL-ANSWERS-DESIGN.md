# A voice call that answers, or says why not

29 Dec 2026. The owner opened a call from the Auto page, talked, and got nothing back but a late greeting in a voice he did not know.

## What happened (from the logs of that call)

| When | What |
|---|---|
| 0 s | The call opened. The chat model was asleep and the Mac was short of memory (swap 90 % used). |
| 0 to 9 s | The greeting waited 8 s for the cloned voice, whose model was not in memory, then came from Kokoro: another voice. |
| 23 s | His sentence was transcribed correctly. |
| 23 to 64 s | Silence. The page said "Listening". Two warm-up requests (the chat page's and the call's) were queued in front of his question, and each took more than a minute. |
| 64 s | He hung up. The model started on his question two minutes later. |

The missing memory is not CODEC's to fix. That the call was silent about it is.

## What changes

1. **The greeting comes at once, in the call's own voice** (`VoicePipeline._greet`). The greeting is a handful of fixed sentences, so its sound is kept after the clone has spoken it once: `~/.codec/voice_greetings/<hash>.pcm` (0600), one file per model, clip, clip text and sentence, so another voice never plays an old one. Without a kept file the clone speaks it if its model is loaded; if not, Kokoro does, at once. Afterwards the clone is made ready for the first answer (that replaces the separate warm-up task).
2. **The call listens from its first second.** The greeting runs beside the microphone loop, also on Macs without the cloned voice.
3. **A late answer is announced** (`_until_first_word`): after 7 s without a first word one line on the page and aloud, after 30 s a second one that names the reason when macOS itself reports memory pressure, after 90 s the turn ends with "ask me again" and the request to the model is closed. Speaking ends the wait at once; before, an interrupt was only noticed at the first word.
4. **One warm-up at a time.** The call's warm-up takes `codec_models._WARM_LOCK`, the lock the chat page's warm-up already uses. The Auto page now asks for the warm-up when it opens, like the chat page.
5. **The page shows what the call is doing.** "Listening" is no longer shown while an answer is being made: not after a spoken notice, and not after an empty press of the button.
6. **The model knows it can read projects** (only when `projects.roots` is set): it was asked exactly that, and would have denied it.

## Hold to talk (30 Dec 2026)

In two test calls the first words of the question were missing. The server ignores the microphone until 2.5 s after CODEC's last word (it would hear itself), and it did so with the talk button held too. The page made it worse: the hold began 200 ms after the press, and the release was sent before the last 256 ms of sound.

7. **A hold counts from the press to the release.** `hold_start` goes out at the press and sets `VoicePipeline.holding`: no echo guard, half a second of soft sound kept in front of the first loud one, and a pause does not send. `your_turn` goes out 300 ms after the release, when the last sound has left.
8. **Holding while CODEC speaks stops it**, like the Stop button; otherwise the microphone would record CODEC. Holding while an answer is still being made drops that answer only after 0.9 s of speech, so a tap does not throw it away.
9. **An interrupt ends the echo guard where the sound was cut** (`_speech_interrupted`), not where it would have ended. This also helps hands free: after an interrupted long answer the microphone stayed closed for the rest of its length.

Hands free is otherwise unchanged: the 2.5 s guard stays. The 30 s limit for one utterance also applies to a hold. Tests: `tests/test_voice_hold_to_talk.py`.

## Not changed

Skills, the wire format, the fallback ladder inside a reply, and a call without `live` in `tts_clone.enabled_for`, except for points 2 to 6.

## Tests

`tests/test_voice_call_answers.py`, with a fake speech server and a fake slow model: greeting within 0.25 s with a cold clone, the kept greeting without any request, the microphone read while the greeting is being made, one notice then the answer, the memory line only under pressure, the give-up sentence and the closed request, interrupt during the wait, one warm-up, and the page's state in Node.

## Rollback

Revert the commit. `~/.codec/voice_greetings/` can stay or go; nothing else reads it.
