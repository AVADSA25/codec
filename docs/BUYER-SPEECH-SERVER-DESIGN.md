# The buyer app's speech server (design)

Status: waiting for the owner's approval. Nothing here is built. Checked 2026-12-11 on main 5be561e.

## The problem

On a buyer's Mac, CODEC cannot speak. The `kokoro-82m` service runs `python3 -m mlx_audio.server`, and in the
buyer lock's environment four separate things stop it. CI sees none of them, because
`packaging/macos/verify/bundle_imports.py` only imports `mlx_audio`, not the server.

1. `mlx_audio/server.py` imports `webrtcvad`, which is not in the lock. The server exits at start.
2. Kokoro imports `misaki.en` and `misaki.espeak`, not in the lock either. The usual fix, `misaki[en]`, pulls
   `phonemizer-fork` (GPLv3+) and the espeak-ng library (GPL). The app's licence rule forbids both, and
   mlx-audio imports `misaki.espeak` outside its try block, so leaving them out breaks every sentence.
3. A request that names no `response_format` gets mp3, which needs ffmpeg. Without ffmpeg the server answers 200 with
   0 bytes, so nothing is heard and nothing looks wrong. Only the `tts_say` skill asks for wav.
4. `models.json` downloads `hexgrad/Kokoro-82M`, whose weights are a PyTorch `.pth` file. CODEC asks for
   `mlx-community/Kokoro-82M-bf16`, so the server downloads that at first use, at no pinned version.

The Studio is not affected: its own Python has all of these.

## The fix

**A small launcher, `scripts/tts_server.py`.** It prepares, then runs `mlx_audio.server` with the same arguments.

- If `phonemizer` is installed (the Studio), it changes nothing about pronunciation.
- If it is not (the buyer app), it puts a stand-in for `misaki.espeak` in place. Kokoro then uses misaki's own dictionary
  (Apache-2.0), and a word the dictionary does not know goes through a spelling-to-sound table of our own.
- If ffmpeg is not found, the default format, and a request for mp3, becomes wav. `afplay` and browsers play it.
- If `~/.codec/models/kokoro-82m` holds the weights, requests for the Kokoro id load from there.

`codec_letter_sounds.py` holds the table (about 60 entries, longest match first, standard library only).

**Lock:** add `webrtcvad-wheels` (the same module as `webrtcvad`, which has no wheel), `misaki`, `num2words`, `spacy`
and what they need: 20 packages, all MIT, BSD or Apache-2.0 except `num2words` (LGPL, allowed). Also spaCy's English
model `en-core-web-sm` 3.8.0 (MIT), by its GitHub URL with a hash, because it is not on PyPI. The packages grow
from 1,014 MB to 1,083 MB. `requirements.txt` gets the direct ones; the notices file is regenerated.

**Model pin:** `models.json` and `model_licences.json` point at `mlx-community/Kokoro-82M-bf16`, commit
`a71e4d38b236d968966a2002c4c895dbd12b1c3c` (the Studio's copy, Apache-2.0).

**Service line:** `ecosystem.config.js` starts the launcher instead of `-m mlx_audio.server`. The Studio's running
service keeps its old command until the owner reloads it, which is not needed.

**CI:** `bundle_imports.py` checks `mlx_audio.server`, `misaki.en` and `en_core_web_sm`. The macOS job, which has no
GPL packages, starts the launcher from the locked environment, asks for one sentence and requires real audio.

## What was tried (prototype, throwaway environment)

| Check | Result |
|---|---|
| Server starts, no GPL package installed | yes |
| "I read the book yesterday for $12.50", transcribed back | word for word |
| Names with no fallback | left out: "Ask to email and about the Marbella booking" |
| Names with the table | spoken: "Mikkel asked Quen to email Seobhan and Zeeami about the Marbella booking" |
| Time for a short sentence | 1.5 s the first time, then about 0.2 s |
| Memory | 519 MB |
| No ffmpeg: wav / mp3 | 62 KB / 0 bytes |

## What it costs

- Unusual names are read by spelling, so some sound wrong ("Seobhan"). They are no longer skipped.
- English only. Other languages need espeak, so on a buyer's Mac they stay unavailable, as today.

## Set aside

- **macOS's built-in voice:** no packages at all, but a plainer voice than the one the product is sold with.
- **Qwen3-TTS:** needs no misaki, but is a 4.2 GB download and slower to start speaking.
- **Asking macOS for a word's sounds** (`phonemesFromText`): returns an error for every voice on this macOS.

## Tests

- The table: names, accents, empty and non-letter input never raise.
- The launcher: stand-in only when `phonemizer` is missing; wav only when ffmpeg is missing; local folder only when it
  holds weights; arguments reach the server unchanged.
- No GPL package in the lock (existing test, extended to `phonemizer-fork` and `espeakng-loader`).
- The macOS CI sentence, described above. A built app on the Mac Air stays the final check before any release.

## Rollback

Revert the PR. Buyers have nothing working to lose, and the Studio's running service is not touched.
