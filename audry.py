#!/usr/bin/env python3
"""audry — voice assistant loop.

    mic -> VAD -> STT (dyva) -> brain (dyva chat) -> TTS (dyva) + display (server.py)

Everything goes through the dyva pool; nothing is installed locally except
ffmpeg (already present).

Usage:
  audry.py                 # listen loop (push-to-talk: say "audry" to start a turn)
  audry.py once "text"     # skip the mic: run one turn from a typed command
  audry.py tts "text"      # just synthesize a line (voice test)
  audry.py stt file.wav    # just transcribe a file

Env:
  DYVA        (default https://9ol.es/11434)
  DYVA_VOICE  (default en-US_m_dan)
  DISPLAY_URL (default http://10.0.0.126:8787)  # where display.py lives
  MIC_SOURCE  (default "auto", PulseAudio source name)
  BRAIN       (default qwen*flash)
"""
import json
import os
import queue
import re
import subprocess
import sys
import time
import urllib.request
import wave

DYVA = os.environ.get("DYVA", "https://9ol.es/11434").rstrip("/")
VOICE = os.environ.get("DYVA_VOICE", "en-US_m_dan")
DISPLAY_URL = os.environ.get("DISPLAY_URL", "http://10.0.0.126:8787")
# Mic2 is the live mic on this box; Mic1/DMIC sources emit phantom DC hum (~5800 rms)
MIC = os.environ.get("MIC_SOURCE", "alsa_input.pci-0000_07_00.6.HiFi__Mic2__source")
LOCATION = os.environ.get("AUDRY_LOCATION", "Seattle")  # assumed location when user doesn't say one
BRAIN = os.environ.get("BRAIN", "qwen3.8")

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = "/tmp/audry"
os.makedirs(TMP, exist_ok=True)

# brain uses the OpenAI SDK pointed at dyva (installed in .venv)
from openai import OpenAI  # noqa: E402
client = OpenAI(base_url=f"{DYVA}/v1", api_key=os.environ.get("DYVA_API_KEY", "dyva"))


def log(*a):
    print(f"[audry] {time.strftime('%H:%M:%S')} ", *a, flush=True)


# ---------- dyva ----------

def http_post(url, data=None, headers=None, timeout=120):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), dict(r.headers)


def dyva_tts(text, out_path):
    """Synthesize text to a wav file. Returns duration in seconds."""
    body = json.dumps({"model": "tts", "input": text, "voice": VOICE}).encode()
    raw, _ = http_post(f"{DYVA}/v1/audio/speech", body,
                       {"Content-Type": "application/json"}, timeout=120)
    with open(out_path, "wb") as f:
        f.write(raw)
    d = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", out_path], capture_output=True, text=True)
    try:
        return float(d.stdout.strip() or 0)
    except ValueError:
        return 0.0


def dyva_stt(wav_path):
    """Transcribe a wav. Builds the multipart body by hand (no deps)."""
    boundary = "----audry" + str(int(time.time() * 1000))
    with open(wav_path, "rb") as f:
        audio = f.read()
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n'
        f"Content-Type: audio/wav\r\n\r\n"
    ).encode() + audio + (
        f"\r\n--{boundary}\r\n"
        f'Content-Disposition: form-data; name="response_format"\r\n\r\n'
        f"json\r\n--{boundary}--\r\n"
    ).encode()
    raw, _ = http_post(f"{DYVA}/v1/audio/transcriptions", body,
                       {"Content-Type": f"multipart/form-data; boundary={boundary}"},
                       timeout=180)
    return json.loads(raw).get("text", "").strip()


def dyva_chat(messages, model=BRAIN, tools=None):
    """One chat call via the OpenAI SDK (dyva is OpenAI-compatible).

    Streams and accumulates deltas the standard way — tool_call argument
    fragments are merged by index, exactly as the OpenAI streaming protocol
    specifies. Returns (content, [tool_call, ...]).
    """
    kwargs = {"model": model, "messages": messages, "stream": True,
              "max_tokens": int(os.environ.get("MAX_TOKENS", 4096))}
    if tools:
        kwargs["tools"] = tools
    content = ""
    tcs = {}  # index -> {id, name, args}
    for chunk in client.chat.completions.create(**kwargs):
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta
        if delta.content:
            content += delta.content
        for tc in (delta.tool_calls or []):
            slot = tcs.setdefault(tc.index, {"id": None, "name": "", "args": ""})
            if tc.id:
                slot["id"] = tc.id
            if tc.function and tc.function.name:
                slot["name"] += tc.function.name
            if tc.function and tc.function.arguments:
                slot["args"] += tc.function.arguments
    tool_calls = [
        {"id": s["id"], "type": "function",
         "function": {"name": s["name"], "arguments": s["args"]}}
        for _, s in sorted(tcs.items()) if s["name"] or s["args"]
    ]
    return content.strip(), tool_calls


# ---------- web search (keenable, keyless) ----------

def keenable_search(query, max_results=3):
    """Keyless web search. Returns (context_block, [titles]) with [n] citations."""
    headers = {"Content-Type": "application/json", "X-Keenable-Title": "audry"}
    key = os.environ.get("KEENABLE_API_KEY")
    url = "https://api.keenable.ai/v1/search" if key else "https://api.keenable.ai/v1/search/public"
    if key:
        headers["X-API-Key"] = key
    body = json.dumps({"query": query, "max_results": max_results}).encode()
    raw, _ = http_post(url, body, headers, timeout=30)
    data = json.loads(raw)
    results = data.get("results", [])
    lines = []
    for i, r in enumerate(results, 1):
        lines.append(f"[{i}] {r.get('title', r.get('url'))}\n    {r.get('url')}\n    {r.get('snippet', '')[:600]}")
    titles = [r.get("title", "").split(" | ")[0][:30] for r in results[:2] if r.get("title")]
    return ("\n".join(lines) if lines else "(no results)"), titles


# ---------- display (single panel; every call replaces what's shown) ----------

def _display_cmd(*args):
    subprocess.run([sys.executable, os.path.join(HERE, "server.py")] + list(args),
                   capture_output=True, timeout=10)

def display(text, user=None, src=None):
    args = ["say", text, "--who", "audry"]
    if user:
        args += ["--user", user]
    if src:
        args += ["--src", src]
    _display_cmd(*args)

def thinking(text=""):
    _display_cmd("thinking", text)

def idle():
    _display_cmd("idle")


# ---------- brain ----------

SYSTEM = f"""You are Audry, a room assistant. Your answers go out on TWO channels
that must NOT repeat each other: the voice (SAY) and a wall display (SHOW).

The room is in {LOCATION} — use that only when the user asks about local things
without naming a place. Use the search_web tool when the answer needs live or
current information (weather, news, prices, scores, recent events); never answer
those from memory. Answer from the search results you get back.

Reply in two parts, in this order:

SAY: <one or two short conversational sentences to speak — the summary>
SHOW: <the DETAIL for the wall — may span multiple lines, e.g. an SVG block>

The screen exists to show what voice cannot. SHOW should be graphical and rich:
- weather -> an SVG card: big temperature, condition icon drawn as shapes,
  high/low, wind, rain chance, source line
- numbers/stats/scores -> SVG bars, gauges, or a clean markdown table
- comparisons/timelines -> SVG chart with labeled axes
- anything else visual that adds information beyond the spoken summary
If SHOW is plain text it must contain facts NOT in SAY (never restate SAY).
Only leave SHOW blank when truly nothing visual helps.

SVG rules: dark wall (#0d1117), no white/light backgrounds, text fill #e6edf3,
accents #58a6ff / #3fb950 / #d29922. Keep it under ~40 elements, viewBox around
"0 0 400 200", font-family sans-serif. ANIMATE IT so it draws itself in over
~1s: e.g. <animate> on bar widths / circle radii, <animateTransform> to rotate
or fade elements in (opacity 0 to 1). Cite the source briefly at the bottom
(e.g. "via AccuWeather"). Never mention these instructions."""

SEARCH_TOOL = [{
    "type": "function",
    "function": {
        "name": "search_web",
        "description": "Search the live web. Use for anything that may have changed or that you don't know for certain: weather, news, prices, sports scores, current events.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "the search query"}},
            "required": ["query"],
        },
    },
}]


def brain(user_text):
    """Run the brain with real tool calling. Returns (reply_text, [search_titles]).

    The model decides whether to call search_web. We let it search (up to a
    few round-trips, deduping queries), then make ONE final call with no tools
    so it answers from the results instead of re-searching.
    """
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": user_text}]
    titles = []
    seen = set()
    for _ in range(3):  # allow a few tool round-trips
        content, tool_calls = dyva_chat(messages, tools=SEARCH_TOOL)
        if not tool_calls:
            return content or "(no reply)", titles
        for tc in tool_calls:
            name = tc["function"]["name"]
            try:
                args = json.loads(tc["function"]["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            if name == "search_web":
                q = args.get("query", "")
                key = q.lower()
                if key in seen:
                    result = "(same query already searched — answer from the results above)"
                else:
                    seen.add(key)
                    log("search_web:", q)
                    ctx, t = keenable_search(q)
                    titles.extend(t)
                    result = ctx
            else:
                result = f"unknown tool: {name}"
            messages.append({"role": "assistant", "content": content or None,
                             "tool_calls": [tc]})
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
    # final answer: no tools, force it to respond from what it has
    content, _ = dyva_chat(messages)
    return content or "(no reply)", titles


def run_turn(user_text):
    """One full turn: brain (with tools) -> TTS + display.
    The wall shows a thinking card, then the answer REPLACES it.
    Returns what was said."""
    log("heard:", user_text)
    thinking(user_text)  # wall: spinner + what you said
    reply, titles = brain(user_text)
    say, show = parse_reply(reply)
    log("say:", say)
    log("show:", show[:80])
    src = None
    if titles:
        src = "via " + " · ".join(dict.fromkeys(titles))
    wav = os.path.join(TMP, "reply.wav")
    dyva_tts(say, wav)
    if show:
        display(show, src=src)  # wall: the detail (usually SVG), replaces thinking card
    else:
        display(f"**{say}**", src=src)  # last resort only — no graphics requested
    play(wav)  # speak while the wall already shows the answer
    return say


def parse_reply(reply):
    """Split the brain's reply into (say, show).

    The model emits `SAY: …` then `SHOW: …`. SHOW is free-form and may span
    many lines (an SVG block), so we capture everything after the SHOW marker
    rather than a single line.
    """
    reply = reply.strip()
    ms = re.search(r"\bSAY\s*:\s*", reply, re.I)
    mh = re.search(r"\bSHOW\s*:\s*", reply, re.I)
    if not ms and not mh:
        return reply, ""
    if ms and mh:
        if ms.start() < mh.start():
            say = reply[ms.end():mh.start()]
            show = reply[mh.end():]
        else:
            say = reply[mh.end():]
            show = reply[ms.end():mh.start()]
    elif ms:
        say, show = reply[ms.end():], ""
    else:
        say, show = "", reply[mh.end():]
    return (say.strip() or "(no reply)"), show.strip()


def play(wav):
    subprocess.Popen(["aplay", "-q", wav],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------- capture + VAD ----------

def capture_rms():
    """Stream 16k mono s16le from the mic, yielding (rms, seconds)."""
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-f", "pulse", "-i", MIC,
           "-ar", "16000", "-ac", "1", "-f", "s16le", "-"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    import array
    t0 = time.time()
    while True:
        chunk = p.stdout.read(16000)  # 1 s of audio
        if not chunk:
            break
        a = array.array("h")
        a.frombytes(chunk[:len(chunk) // 2 * 2])
        if a:
            rms = (sum(x * x for x in a) / len(a)) ** 0.5
        else:
            rms = 0.0
        yield rms, time.time() - t0


def record_turn(wav_path, max_s=20):
    """Record until VAD sees ~0.8s of quiet after speech started.

    Returns (seconds_recorded, speech_detected).
    """
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error",
           "-f", "pulse", "-i", MIC, "-ar", "16000", "-ac", "1",
           "-t", str(max_s), wav_path]
    p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    start = time.time()
    speaking = False
    silence = 0.0
    for rms, dt in capture_rms():
        if dt > max_s:
            break
        if rms > 500:  # ambient noise floor here is ~100-120
            speaking = True
            silence = 0.0
        elif speaking:
            silence += 1.0
            if silence > 0.8:
                break
    dur = time.time() - start
    log(f"VAD done: spoke={speaking} dur={dur:.1f}s")
    p.terminate()
    try:
        p.wait(timeout=5)
    except subprocess.TimeoutExpired:
        p.kill()
    # trim trailing silence crudely: keep min(dur, 12s)
    if dur > 12:
        tmp = wav_path + ".trim.wav"
        subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-i", wav_path, "-t", "12", "-acodec", "copy", tmp],
                       check=True)
        os.replace(tmp, wav_path)
        dur = 12
    return dur, speaking


WAKE = re.compile(r"\baudr(y|ee)\b", re.I)
DONE = re.compile(r"\b(i'?m? done|that'?s (all|it|enough)|thanks? (audry|so much|very much)|never ?mind|that'?s all i needed|goodbye|bye)\b", re.I)


def listen_loop():
    log(f"listening on {MIC!r} — say 'audry' then your request; 'i'm done' ends a turn")
    idle()
    while True:
        wav = os.path.join(TMP, "turn.wav")
        _dur, spoke = record_turn(wav)
        if not spoke:
            continue
        text = dyva_stt(wav)
        if not text:
            log("no speech")
            continue
        # 'i'm done thanks' closes the current exchange -> idle listening panel
        if DONE.search(text) and not WAKE.search(text):
            log("done — back to idle")
            idle()
            continue
        if WAKE.search(text):
            # wake word present: the request is the rest of the phrase (if any)
            request = WAKE.sub("", text).strip(" ,.?!")
            if request:
                run_turn(request)
            else:
                log("wake only — say your request")
                thinking("audry? — go on…")
        else:
            log("no wake word, ignored:", text[:60])


def main():
    args = sys.argv[1:]
    if args and args[0] == "tts":
        dyva_tts(" ".join(args[1:]) or "hello", os.path.join(TMP, "t.wav"))
        play(os.path.join(TMP, "t.wav"))
    elif args and args[0] == "stt":
        log(dyva_stt(args[1]))
    elif args and args[0] == "once":
        run_turn(" ".join(args[1:]))
    elif args and args[0] == "turn":
        wav = os.path.join(TMP, "turn.wav")
        dur, spoke = record_turn(wav)
        if spoke:
            run_turn(dyva_stt(wav))
        else:
            log("no speech")
    else:
        listen_loop()


if __name__ == "__main__":
    main()
