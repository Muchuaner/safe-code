---
name: seed-audio
description: Add sound effects to videos with Doubao-Seed-Audio-1.5 on Volcengine Ark. 视频配音效、音效、拟音、给视频配声音、数字/标题/转场音效。Generates one asset per sound, places each on its exact frame under the existing voiceover, and delivers a mixed preview. SFX only by default, with no speech and no music unless the user explicitly asks. Also splits audio into stems. Use whenever the user wants sound for a video, or names Seed-Audio, 豆包音频 or 音效生成.
---

Tools in this skill's folder (Python 3.8+, standard library only):
- `seed_audio.py` calls the API: `assets` (batch of single sounds), `gen` (one call, text or text+video), `separate` (stems), `tos-setup`. `--dry-run` is free. Every real call is PAID, billed per second of output.
- `sfx_mix.py` runs locally and is free: `qc` (measure assets), `mix` (place on a timeline), `check` (verify every cue is audible).

## Setup (once; see README.md in the parent folder for the user-facing steps)
- Ark API key: `ARK_API_KEY`, or `~/.config/seed-audio/key` (mode 600). The model `doubao-seed-audio-1-5-261128` must be activated in the Ark console, otherwise the API answers `ModelNotOpen`.
- Only for one-pass mode with a local video: `~/.config/seed-audio/tos.json` (mode 600) = `{"bucket": "...", "region": "cn-beijing", "ak": "...", "sk": "..."}` for a PRIVATE TOS bucket, using an IAM sub-user key limited to TOS. Then run `seed_audio.py tos-setup` once.
- Never print these secrets, copy them into a project or commit them. If the user pastes a console password, do not use or store it, and tell them to change it.
- `ffmpeg`/`ffprobe` wherever the video lives.

## Rules
- **SFX only.** No narrator, music or 氛围配乐 unless the user explicitly asks. 配音 for a finished video usually means sound effects; add speech only when the user says 人声/旁白/念出来.
- **Keep the source audio.** Run `ffprobe` and `volumedetect` on the source first. If it has a voiceover, SFX go under it and every preview contains voice + SFX. Never preview on an `-an` copy.
- **No ambience bed, hum or sustained tone** on explainers and motion graphics. Natural tails on individual sounds are wanted; a constant layer is not.
- **Every visible event gets a sound:** cuts, beams, hits, each number that appears or counts up, each title.
- **You cannot hear.** Timing and level are measured; timbre is not. Say so when delivering and ask which specific sounds to retake.

## Workflow: one asset per sound, then place (default)
Worked example: `examples/explainer_assets.txt` and `examples/explainer_cues.json` (15 s vertical explainer with voiceover: 19 assets, 25 cues, 44 s billed).

1. **Get exact picture times.** If the video was rendered by a script, read the event times from it. Otherwise `ffmpeg -i V -vf fps=4,scale=144:-1,tile=10x6 -frames:v 1 sheet.jpg` gives a contact sheet (frame k = k×0.25 s) and `-vf "select='gte(scene,0)',metadata=print:file=scene.log"` gives cut scores. Extract the voiceover: `ffmpeg -i V -vn -ac 2 -ar 48000 vo.wav`.
2. **Write the asset list**, one line per sound: `name | seconds | description`. 2–4 s each. Describe source/action, texture and how it ends; the tool adds the `纯音效，总时长约N秒。` header and a tail asking for a clean, close, uncut take with no voice or music. Split compound actions into separate assets (beam / impact, counter ticks / final ding) so each lands on its own frame. Plan one asset to reuse for repeated hits.
3. **Generate:** `seed_audio.py assets list.txt --out-dir assets` (5 in parallel, about 12 s each). Retake one sound with `--only name --force` after editing its line.
4. **QC:** `sfx_mix.py qc assets/*.wav` prints onset, loudest point, tail level, low/mid/high share and an envelope bar. Check that booms are low-heavy and pings high-heavy, and look for a second event inside a take or lead-in noise (trim with `start`/`len`) and `CUT-OFF?`.
5. **Cue sheet** (`cues.json`, see the example): `at` = picture time; `anchor: "onset"` puts the attack on that frame, `"peak"` is for risers. Per cue: `gain`, `start`, `len`, `fade_out`, `pitch` (semitones, e.g. rising pings), `pan`. Gains that worked: hero hits −4..0 dB, transitions −7, UI ticks and title thuds −9..−13. Keep natural tails; trim only where a tail would cross a cut or sit under speech for more than about 2 s. Put the biggest hits in voiceover gaps when the picture allows.
6. **Mix and verify:** `sfx_mix.py mix cues.json --out sfx.wav --voice vo.wav --mix-out mix.wav` (SFX duck 4 dB under speech, soft limiter), then `sfx_mix.py check cues.json sfx.wav` must end with `weak cues: 0`.
7. **Deliver** next to the source, never overwriting: mux `mix.wav` onto the ORIGINAL video (`ffmpeg -i V -i mix.wav -map 0:v -map 1:a -c:v copy -c:a aac -b:a 256k out.mp4`), plus an SFX-only version, the SFX wav, the assets folder and the cue sheet.
8. **Revisions** are per sound: retake that asset (2–4 s billed) or change its cue, then re-mix for free.

**Do not** do explainers in one pass. Measured on the example video: one prompt with an ambience bed gave a constant hum (never below −36 dB); one prompt with 25 timecoded events and "每个音效0.3秒内衰减" gave thin, clipped sounds, many at −40 dB or lower and off the picture. The official prompt guide's own limit is 3–5 sounds per scene.

## One-pass mode: `gen` with a reference video
For live-action footage where loose sync is fine, or one continuous scene.
- Prompt: `纯音效，总时长约Ns。` + scene/space + at most 3–5 sounds with `[a.s:b.s]` times + `全程无人声、无音乐。` Describe the sounds; do not write "@视频".
- Video limits: mp4/mov, 4–360 s, 12–60 fps, 360p–1080p, aspect 0.4–2.5, W×H 172800–2086876. Make a 720p reference copy when the source is large.
- The API takes video only as an HTTPS URL or `tos://` (base64 and Ark `file://ID` are rejected). Pass a local path: `--video ref.mp4` uploads it to the user's own private bucket (`seed-audio/<hash>.mp4`) and sends a 3 h presigned URL; `tos-setup` adds a rule deleting that folder after 1 day. Do not upload a user's video to third-party hosts without asking.
- Output: `PREFIX.wav` and `PREFIX.dubbed.mp4` (the model's audio replaces the track; `--no-video-out` to skip).

## Reference
- `separate --audio x.wav --prompt "拆成三轨：人声、背景音乐、非音乐类音效"` splits stems (≤360 s, ≤6 tracks, each stem billed).
- `--audio` on `gen` adds voice references (≤6, 2–30 s). Speech only, so only when asked.
- `PREFIX.response.json` is saved; rerunning the same output within about 23 h re-downloads with no charge, `--force` regenerates. Result URLs expire after 24 h.
- Limits: 5 concurrent requests, 120 RPM, ≤6 min per call, prompt ≤10000 chars. No seed parameter, so a retake always differs.
- Defaults: wav 48 kHz, watermark off. `ARK_BASE_URL` overrides the endpoint.
- `sfx_mix.py` is pure Python: fine for clips of a few minutes, slow beyond that.
- Docs: https://ark.volcengine.com/region:cn-beijing/docs/seed-audio-1-5.md (+ `-prompt-guide.md`, `generate-audio-api.md`).
