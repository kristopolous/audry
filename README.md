# audry

A voice-activated room assistant. You speak into a mic, it transcribes you,
a brain (an LLM with a live-web `search_web` tool) answers, and the result
goes out on two channels that don't repeat each other:

- **Voice** — the spoken summary (TTS)
- **Wall** — the detail, rendered as live, self-animating SVG / markdown on a
  kiosk browser pointed at the projector

The wall is a single refreshing panel (idle → thinking → answer → idle), dark
theme, no cursor, pinned to the top of the screen. It shows what the voice
can't: graphics that draw themselves in.

## Pieces

| file | what it is |
|------|-----------|
| `audry.py` | the assistant loop: mic → VAD → STT → brain (LLM + `search_web`) → TTS + wall. Uses the **OpenAI SDK** pointed at `dyva` (OpenAI-compatible), streaming tool-call accumulation. |
| `server.py` | zero-dependency HTTP server + SSE hub. The wall subscribes to `/events`; `audry.py` posts answers/thinking/idle to it. Also a CLI (`say`, `clear`, `thinking`, `idle`, `demo`). |
| `display.html` | the kiosk page. Subscribes to the SSE hub, renders markdown + **live SVG** (unwraps ` ```svg ` fences so graphics render as markup, not code), dark theme, single refreshing panel. |
| `orchestrate.sh` | starts `server.py` and launches the Firefox kiosk on the display machine. |
| `no-sleep.sh` | keeps the display machine from sleeping. |

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install openai
```

The brain needs the `openai` package (in `.venv`). Everything else (TTS/STT via
`dyva`'s audio endpoints, the display via `server.py`) is stdlib-only.

## Quickstart (copy-paste)

```bash
# 1. brain deps
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# 2. environment (adjust the mic + location to your machine)
export DYVA="https://9ol.es/11434"            # OpenAI-compatible endpoint
export DYVA_VOICE="en-US_m_dan"              # TTS voice
export AUDRY_LOCATION="Seattle"              # assumed only when user names no place
export BRAIN="qwen3.8"                       # the brain model
export MAX_TOKENS="4096"                     # leave room for SVG output
export MIC_SOURCE="alsa_input.pci-0000_07_00.6.HiFi__Mic2__source"  # the good mic

# 3. the wall (server + kiosk on the display machine)
./orchestrate.sh

# 4. the assistant
.venv/bin/python audry.py                    # live mic loop
.venv/bin/python audry.py once "weather in Los Angeles"   # one typed turn
```

To find your mic name: `arecord -l` (pick the input without phantom DC hum —
on this box that's `Mic2`).

## Run

```bash
# the voice loop (mic → answer)
.venv/bin/python audry.py

# one typed turn (no mic)
.venv/bin/python audry.py once "weather in Los Angeles"

# the wall server + kiosk
./orchestrate.sh
```

## Config (env)

| var | default | meaning |
|-----|---------|---------|
| `DYVA` | `https://9ol.es/11434` | the LLM/TTS/STT endpoint (OpenAI-compatible) |
| `DYVA_VOICE` | `en-US_m_dan` | TTS voice |
| `AUDRY_LOCATION` | `Seattle` | assumed location only when the user doesn't name one |
| `BRAIN` | `qwen3.8` | the brain model |
| `MIC_SOURCE` | `alsa_input...Mic2__source` | the mic to listen on |
| `MAX_TOKENS` | `4096` | brain output budget (SVGs need room) |

## How a turn works

1. **Mic** captures audio; VAD detects a wake word (`audry`) + request.
2. **STT** transcribes it. The wall shows a *thinking* card with your words.
3. **Brain** (LLM + `search_web` tool) decides whether to search the live web
   (weather, news, prices, scores) — it's not forced to. It searches as many
   times as it wants (deduped), then answers from the results.
4. The reply is split into **SAY** (spoken) and **SHOW** (the wall detail).
5. TTS speaks the summary; the wall renders the detail — usually an animated
   SVG that draws itself in over ~1s.
6. A "done" phrase resets the wall to idle.

The two channels divide labor: the voice gives the summary, the wall gives the
information the voice can't carry (numbers, charts, the source).
