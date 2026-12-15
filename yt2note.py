#!/usr/bin/env python3
"""
yt2note - YouTube links -> transcript -> Markdown research notes, fully local
(yt-dlp + WhisperX + LM Studio).

Batch mode (default):   python yt2note.py
    Reads every  input/<topic>.txt  (one YouTube link per line), writes notes to
    notes/<topic>/..., records finished links in processed/processed_links.csv and removes
    them from the input file. Failed links stay in the input file.

Single mode:            python yt2note.py "https://www.youtube.com/watch?v=XXXX" --topic "my topic"
Translate later:        python yt2note.py --translate es,de
Export for synthesis:   python yt2note.py --export-synthesis my-topic
"""
import argparse
import csv
import hashlib
import json
import re
import shlex
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

__version__ = "1.1.0"
PROMPT_VERSION = "p2"  # change when prompts change: old cached model answers are then not reused
BASE = Path(__file__).resolve().parent

# code: (name used in prompts, heading used in the note)
LANGS = {
    "en": ("English", "English"),
    "es": ("Spanish", "Español"),
    "de": ("German", "Deutsch"),
    "fr": ("French", "Français"),
    "pt": ("Portuguese", "Português"),
}
DIRECTIVES = ("topic", "audio-lang", "out-langs", "whisper-model", "glossary", "hotwords")
REGISTRY_NAME = "processed_links.csv"
CSV_FIELDS = ["date", "video_id", "topic", "url", "title", "note_path",
              "languages", "whisper_model", "llm"]


# ---------------------------------------------------------------- helpers
def run(cmd):
    print(">", " ".join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True)


def slugify(text, maxlen=60):
    text = re.sub(r"[^\w\s-]", "", str(text), flags=re.UNICODE).strip().lower()
    return re.sub(r"[\s_-]+", "-", text)[:maxlen].strip("-") or "untitled"


def video_key(url):
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([\w-]{11})", url)
    return m.group(1) if m else hashlib.sha1(url.encode()).hexdigest()[:10]


def lang_name(code):
    return LANGS.get(code, (code, code))[0]


def lang_heading(code):
    return LANGS.get(code, (code, code))[1]


def yq(text):
    """Quote a value for the YAML frontmatter."""
    return '"' + str(text).replace("\\", "/").replace('"', "'").replace("\n", " ") + '"'


# ---------------------------------------------------------------- timestamps
TS_RE = re.compile(r"\[(\d{1,2}:\d{2}:\d{2}|\d{1,2}:\d{2})\](?!\()")
LINK_RE = re.compile(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\]\(https://youtu\.be/[\w-]{11}\?t=\d+\)")


def fmt_ts(sec):
    sec = int(sec)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}"


def ts_to_sec(ts):
    p = [int(x) for x in ts.split(":")]
    return p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1]


def unlink(text):
    return LINK_RE.sub(r"[\1]", text)


def linkify(text, video_id):
    """[0:12:34] -> clickable YouTube link at that time (only for real YouTube ids)."""
    if not re.fullmatch(r"[\w-]{11}", video_id or ""):
        return text
    return TS_RE.sub(lambda m: f"[{m.group(1)}](https://youtu.be/{video_id}?t={ts_to_sec(m.group(1))})",
                     unlink(text))


# ---------------------------------------------------------------- audio + transcript
def download_audio(url, workdir):
    audio = workdir / "audio.wav"
    if audio.exists():
        print("[skip] audio already downloaded")
        return audio
    run([
        "yt-dlp", "-x", "--audio-format", "wav", "--no-playlist", "--write-info-json",
        "--postprocessor-args", "ffmpeg:-ar 16000 -ac 1",
        "-o", workdir / "audio.%(ext)s", url,
    ])
    (workdir / "audio.v2").write_text("full audio, nothing cut\n", encoding="utf-8")
    return audio


def video_language(workdir):
    """Spoken language from the video metadata written by yt-dlp (e.g. 'en', 'de-DE' -> 'de'), or None."""
    info = workdir / "audio.info.json"
    if info.exists():
        code = (json.loads(info.read_text(encoding="utf-8")).get("language") or "").split("-")[0].lower()
        if re.fullmatch(r"[a-z]{2,3}", code):
            return code
    return None


def video_meta(workdir, url):
    info = {}
    p = workdir / "audio.info.json"
    if p.exists():
        info = json.loads(p.read_text(encoding="utf-8"))
    ud = str(info.get("upload_date") or "")
    return {
        "title": info.get("title") or url,
        "channel": info.get("channel") or info.get("uploader") or "",
        "upload_date": f"{ud[:4]}-{ud[4:6]}-{ud[6:8]}" if len(ud) == 8 else "",
        "duration": info.get("duration"),
    }


def media_duration(path):
    """Length of an audio file in seconds (needs ffprobe, which comes with ffmpeg), or None."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, check=True).stdout.strip()
        return float(out)
    except (OSError, subprocess.CalledProcessError, ValueError):
        return None


def whisperx_run(audio, out_dir, model, language, hf_token, whisperx_cmd, hotwords):
    """Runs WhisperX on one file; returns the JSON path (<audio name>.json in out_dir)."""
    out = out_dir / (Path(audio).stem + ".json")
    if out.exists():
        print(f"[skip] {out.name} already exists")
        return out
    prefix = [p.strip('"') for p in shlex.split(whisperx_cmd, posix=False)]
    cmd = prefix + [
        audio, "--model", model, "--device", "cpu", "--compute_type", "int8",
        "--batch_size", "4", "--output_format", "json", "--output_dir", out_dir,
    ]
    if language:
        cmd += ["--language", language]
    # Word-level alignment is not needed for the notes, and it crashes when WhisperX mis-detects a
    # language it has no alignment model for (seen with "jw"). Only align when speakers are wanted
    # and the language is known.
    if not (hf_token and language):
        cmd += ["--no_align"]
    if hotwords:
        cmd += ["--hotwords", hotwords]
    if hf_token:
        cmd += ["--diarize", "--hf_token", hf_token]
    try:
        run(cmd)
    except subprocess.CalledProcessError as e:
        if e.returncode in (3221225477, -1073741819):  # 0xC0000005, Windows access violation
            raise RuntimeError(
                "WhisperX crashed (Windows memory access violation, exit 0xC0000005). This usually means too "
                "little free memory or a very long file. Close other programs, unload the model in LM Studio "
                "while transcribing, or use a smaller --split-minutes (e.g. 30)."
            ) from e
        raise
    return out


def split_audio(audio, parts_dir, seconds):
    parts_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted(parts_dir.glob("part_*.wav"))
    if existing:
        return existing
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", audio, "-f", "segment", "-segment_time", int(seconds),
         "-c", "copy", "-reset_timestamps", "1", parts_dir / "part_%03d.wav"])
    return sorted(parts_dir.glob("part_*.wav"))


def transcribe(audio, workdir, model, language, hf_token, whisperx_cmd, hotwords, split_minutes=60):
    final = workdir / "audio.json"
    if final.exists():
        print("[skip] transcript JSON already exists")
        return final
    duration = media_duration(audio)
    if not split_minutes or not duration or duration <= split_minutes * 60 * 1.25:
        return whisperx_run(audio, workdir, model, language, hf_token, whisperx_cmd, hotwords)

    # Long audio: transcribe in parts (lower peak memory, finished parts are kept if a later one fails)
    seconds = split_minutes * 60
    parts_dir = workdir / "parts"
    parts = split_audio(audio, parts_dir, seconds)
    print(f"[info] audio is {duration / 60:.0f} min: transcribing in {len(parts)} parts of {split_minutes} min")
    if hf_token:
        print("[warn] speaker labels are assigned per part, so a label can mean different people in different parts")
    segments, offset, lang = [], 0.0, language
    for i, part in enumerate(parts, 1):
        print(f"[info] part {i}/{len(parts)}", flush=True)
        pj = whisperx_run(part, parts_dir, model, lang, hf_token, whisperx_cmd, hotwords)
        data = json.loads(pj.read_text(encoding="utf-8"))
        lang = lang or data.get("language")  # detected on part 1, reused for the rest
        for seg in data.get("segments", []):
            seg["start"] = round(seg.get("start", 0) + offset, 3)
            seg["end"] = round(seg.get("end", 0) + offset, 3)
            segments.append(seg)
        offset += media_duration(part) or seconds
    final.write_text(json.dumps({"language": lang, "segments": segments}, ensure_ascii=False), encoding="utf-8")
    for part in parts:  # the audio parts are no longer needed (the .json files stay)
        part.unlink(missing_ok=True)
    return final


def load_segments(json_path):
    data = json.loads(Path(json_path).read_text(encoding="utf-8"))
    segs = []
    for seg in data.get("segments", []):
        text = (seg.get("text") or "").strip()
        if text:
            segs.append({"start": float(seg.get("start", 0) or 0), "end": float(seg.get("end", 0) or 0),
                         "text": text, "speaker": seg.get("speaker")})
    return segs, data.get("language")


# ---------------------------------------------------------------- ads, loops, quality
def sponsor_ranges(workdir, video_id, categories):
    """Time ranges of sponsor/self-promo/... from the community SponsorBlock database.
    The audio is NOT cut, so all timestamps stay true to the video; the transcript parts are dropped instead.
    Only a 4-character hash prefix of the video id is sent."""
    if not categories or categories.lower() == "none" or not re.fullmatch(r"[\w-]{11}", video_id):
        return []
    cache = workdir / "sponsorblock.json"
    cats = [c.strip() for c in categories.split(",") if c.strip()]
    if cache.exists():
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if saved.get("categories") == cats:
            return [tuple(r) for r in saved["ranges"]]
    prefix = hashlib.sha256(video_id.encode()).hexdigest()[:4]
    url = (f"https://sponsor.ajay.app/api/skipSegments/{prefix}?categories="
           + urllib.parse.quote(json.dumps(cats)))
    ranges = []
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            data = json.load(r)
        for item in data:
            if item.get("videoID") == video_id:
                for seg in item.get("segments", []):
                    a, b = seg["segment"]
                    ranges.append((float(a), float(b), seg.get("category", "")))
    except urllib.error.HTTPError as e:
        if e.code != 404:  # 404 = nobody has annotated this video
            print(f"[warn] SponsorBlock lookup failed ({e.code}); ad filtering by the model only")
            return []
    except Exception as e:
        print(f"[warn] SponsorBlock lookup failed ({e}); ad filtering by the model only")
        return []
    cache.write_text(json.dumps({"categories": cats, "ranges": ranges}), encoding="utf-8")
    return ranges


def drop_ranges(segs, ranges):
    """Removes transcript segments that lie (mostly) inside a sponsor range. Returns (kept, n, seconds)."""
    if not ranges:
        return segs, 0, 0.0
    kept, n, secs = [], 0, 0.0
    for s in segs:
        length = max(s["end"] - s["start"], 0.001)
        over = max((min(s["end"], b) - max(s["start"], a) for a, b, _ in ranges), default=0)
        if over / length >= 0.5:
            n += 1
            secs += length
        else:
            kept.append(s)
    return kept, n, secs


def _norm(text):
    return re.sub(r"\W+", " ", text.lower()).strip()


def assess_quality(segs, duration=None):
    """Flags Whisper repetition loops. Returns (label, details)."""
    words = [w for s in segs for w in _norm(s["text"]).split()]
    n = len(words)
    if n < 5:
        return "poor", "almost no speech recognised"
    grams = [tuple(words[i:i + 5]) for i in range(n - 4)]
    ratio = 1 - len(set(grams)) / len(grams) if grams else 0.0
    run = best = 1
    prev = None
    for s in segs:
        t = _norm(s["text"])
        run = run + 1 if t and t == prev else 1
        best = max(best, run)
        prev = t
    wpm = n / (duration / 60) if duration else None
    detail = f"{ratio:.0%} repeated phrases, longest loop {best}x"
    if ratio >= 0.40 or best >= 20:
        return "poor", detail
    if ratio >= 0.20 or best >= 5 or (wpm is not None and duration > 300 and wpm < 25):
        return "partial", detail + (f", only {wpm:.0f} words/min" if wpm is not None and wpm < 25 else "")
    return "good", detail


def collapse_repeats(segs):
    """Drops segments that repeat one of the last few segments (typical Whisper loops)."""
    kept, recent, removed = [], [], 0
    for s in segs:
        t = _norm(s["text"])
        if len(t.split()) >= 4 and t in recent:
            removed += 1
            continue
        kept.append(s)
        recent = (recent + [t])[-4:]
    return kept, removed


# ---------------------------------------------------------------- blocks and chunks
def build_blocks(segs, block_seconds=45):
    """Groups segments into ~45 s blocks, each starting at a timestamp the model can cite."""
    blocks, cur, start, last = [], [], 0.0, None
    for s in segs:
        spk = s.get("speaker")
        cur_piece = f"[{spk}] {s['text']}" if spk and spk != last else s["text"]
        last = spk
        if not cur:
            start = s["start"]
        cur.append(cur_piece)
        if s["end"] - start >= block_seconds:
            blocks.append((start, " ".join(cur)))
            cur = []
    if cur:
        blocks.append((start, " ".join(cur)))
    return blocks


def make_chunks(blocks, max_words, overlap=True):
    groups, cur, n = [], [], 0
    for b in blocks:
        w = len(b[1].split())
        if cur and n + w > max_words:
            groups.append(cur)
            cur, n = [], 0
        cur.append(b)
        n += w
    if cur:
        groups.append(cur)
    chunks = []
    for i, g in enumerate(groups):
        text = "\n\n".join(f"[{fmt_ts(t)}] {x}" for t, x in g)
        if overlap and i > 0:
            t, x = groups[i - 1][-1]
            text = (f"(context repeated from the previous part - do not note it again)\n[{fmt_ts(t)}] {x}\n\n"
                    f"(the new part starts here)\n\n" + text)
        chunks.append({"start": g[0][0], "text": text})
    return chunks


# ---------------------------------------------------------------- LM Studio
def lm_get(base, path):
    with urllib.request.urlopen(base + path, timeout=30) as r:
        return json.load(r)


def pick_model(base, wanted):
    try:
        models = lm_get(base, "/models")["data"]
    except (urllib.error.URLError, OSError) as e:
        sys.exit(
            f"\nCannot reach LM Studio at {base}  ({e}).\n"
            "Open LM Studio > Developer tab > start the server, and load a model."
        )
    if wanted:
        return wanted
    ids = [m["id"] for m in models if "embed" not in m["id"].lower()]
    if not ids:
        sys.exit("LM Studio is running but lists no model. Download or load one first.")
    print(f"[model] using {ids[0]}  (override with --model)")
    return ids[0]


def get_context_length(base, model):
    """Context length the model is currently loaded with in LM Studio, or None if unknown."""
    root = base[:-3] if base.endswith("/v1") else base
    try:
        data = lm_get(root, "/api/v0/models/" + urllib.parse.quote(model, safe="/"))
        return int(data.get("loaded_context_length") or 0) or None
    except Exception:
        return None


STATS = {"prompt_max": 0, "prompt_total": 0, "completion_total": 0, "truncated": 0}
_NO_THINK = {"on": True}  # turned off for the rest of the run if the server rejects the option


def _post(base, body):
    req = urllib.request.Request(
        base + "/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer lm-studio"},
    )
    with urllib.request.urlopen(req, timeout=3600) as r:
        return json.load(r)


def chat(base, model, system, user, max_tokens=3000):
    """One request to LM Studio. Retries with a bigger token budget when the answer comes back empty
    (reasoning models can use the whole budget on 'thinking')."""
    body = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0.3,
        "max_tokens": max_tokens,
    }
    for _ in range(4):
        extra = {"chat_template_kwargs": {"enable_thinking": False}} if _NO_THINK["on"] else {}
        try:
            data = _post(base, {**body, **extra})
        except urllib.error.HTTPError as e:
            if extra and e.code == 400:
                print("[warn] server rejected the 'no thinking' option; continuing without it")
                _NO_THINK["on"] = False
                continue
            raise
        choice = data["choices"][0]
        msg = choice["message"]
        text = re.sub(r"<think>.*?</think>", "", msg.get("content") or "", flags=re.S).strip()
        if text:
            usage = data.get("usage") or {}
            pt = usage.get("prompt_tokens")
            if pt:
                STATS["prompt_max"] = max(STATS["prompt_max"], pt)
                STATS["prompt_total"] += pt
                STATS["completion_total"] += usage.get("completion_tokens") or 0
                # Text always has more tokens than words. Fewer means LM Studio cut the input to fit its context.
                if pt < 0.9 * len((system + " " + user).split()):
                    STATS["truncated"] += 1
                    print(f"[warn] the model received only {pt} tokens for a {len((system + ' ' + user).split())}-word "
                          "request: LM Studio cut the input. Reload the model with a larger context (16384+).")
            return text
        body["max_tokens"] = min(body["max_tokens"] * 2, 8000)
        print(f"[warn] empty answer (finish_reason={choice.get('finish_reason')}, "
              f"model was thinking: {'yes' if msg.get('reasoning_content') else 'no'}); "
              f"retrying with max_tokens={body['max_tokens']}", flush=True)
    raise RuntimeError(
        "The model kept returning an empty answer, most likely because it spends its whole token budget "
        "on 'thinking'. In LM Studio, switch off 'Enable Thinking' in the model's load settings "
        "(or raise the context length), then run again - finished steps are cached."
    )


def cached(path, fn):
    """Re-use an earlier model answer so a failed run does not repeat finished steps."""
    if path.exists():
        print(f"[cache] {path.name}", flush=True)
        return path.read_text(encoding="utf-8")
    text = fn()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


# ---------------------------------------------------------------- note writing
def split_topic(text):
    """Chunk answer -> (topic line, bullets)."""
    m = re.match(r"\s*\**TOPIC:?\**:?\s*(.+)", text)
    if not m:
        first = next((l for l in text.splitlines() if l.strip()), "")
        return TS_RE.sub("", first).lstrip("-* ").strip()[:90], text
    body = text[m.end():].lstrip("\n")
    return m.group(1).strip(), body


def context_lines(ctx):
    parts = [f'Video: "{ctx["title"]}"']
    if ctx.get("channel"):
        parts.append(f"channel: {ctx['channel']}")
    if ctx.get("upload_date"):
        parts.append(f"published: {ctx['upload_date']} (expressions like 'this year' or 'last year' refer to that date)")
    out = ", ".join(parts) + "\n"
    if ctx.get("glossary"):
        out += ("Known names and terms (use exactly this spelling and correct likely mis-hearings of them, "
                f"e.g. a name written phonetically): {ctx['glossary']}\n")
    if ctx.get("quality") and ctx["quality"] != "good":
        out += ("Warning: the transcript quality is " + ctx["quality"] +
                "; some passages may be garbled. Do not guess; say when something is unclear.\n")
    return out


def condense(base, model, texts, cache_dir, limit_words):
    """Very long videos give many chunk notes. Merge them in groups until they fit into one request."""
    for level in range(1, 6):
        total = sum(len(t.split()) for t in texts)
        if total <= limit_words or len(texts) < 2:
            break
        groups, cur, n = [], [], 0
        for t in texts:
            w = len(t.split())
            if cur and n + w > limit_words:
                groups.append(cur)
                cur, n = [], 0
            cur.append(t)
            n += w
        if cur:
            groups.append(cur)
        if len(groups) >= len(texts):
            break  # every note is already as big as a group: nothing to merge
        print(f"[llm] condensing {len(texts)} notes ({total} words) into {len(groups)} (pass {level})", flush=True)
        merged = []
        for gi, g in enumerate(groups, 1):
            joined = "\n\n".join(g)
            merged.append(cached(cache_dir / f"merge-{level}-{gi:02d}.md", lambda joined=joined: chat(
                base, model,
                "You merge bullet-point notes into one shorter list, in the same language. "
                "Keep every distinct fact, number, name and decision; remove repetition. Do not add anything. "
                "Keep the [h:mm:ss] timestamp at the end of each bullet.",
                f"Notes, in order:\n\n{joined}\n\nMerge them into one concise bullet list.",
                max_tokens=3000,
            )))
        done = sum(len(t.split()) for t in merged) >= total
        texts = merged
        if done:
            break  # the model did not shorten them; stop instead of looping
    return texts


def make_note(base, model, chunks, ctx, topic, code, cache_dir, limit_words=2500):
    """Returns (note text in language `code`, outline markdown or '')."""
    lang = lang_name(code)
    cl = context_lines(ctx)
    sys_map = (
        "You extract faithful notes from a transcript segment. Use only what is in the text. "
        "Do not invent facts, names or numbers. Never ask what a term means. "
        "Ignore advertisements and sponsor messages (product promotion, discount or promo codes, "
        "'link in the description'), requests to like, subscribe or follow, and merchandise or "
        "channel promotion: leave them out completely."
    )
    topics, bodies = [], []
    for i, ch in enumerate(chunks, 1):
        print(f"[llm] extracting chunk {i}/{len(chunks)}", flush=True)
        raw = cached(cache_dir / f"chunk-{i:02d}.md", lambda ch=ch: chat(
            base, model, sys_map,
            f"{cl}\nTranscript segment. Each block starts with a [h:mm:ss] timestamp.\n\n{ch['text']}\n\n"
            "Write, in the language of the transcript:\n"
            "TOPIC: <what this part is about, at most 12 words>\n"
            "then bullet points with the main claims, facts, numbers, examples and decisions. "
            "End EVERY bullet with the [h:mm:ss] timestamp of the block where it was said, "
            "copied from the markers.",
            max_tokens=3000,
        ))
        t, b = split_topic(raw)
        topics.append(t)
        bodies.append(b)

    parts = condense(base, model, bodies, cache_dir, limit_words)
    notes = "\n\n".join(f"### Part {i}\n{p}" for i, p in enumerate(parts, 1))
    long_video = len(chunks) > 3
    sys_red = (
        f"You write structured research notes in {lang} for a researcher. Be accurate and concise. "
        "Use only the provided notes; if something is unclear or uncertain, say so. "
        "Do not include advertising, sponsor messages or subscribe/like requests. "
        "Never ask what the topic label means and do not address the reader."
    )
    topic_line = f"My research topic: {topic}\n" if topic else ""
    user = (
        f"{cl}{topic_line}Below are bullet notes from the video transcript, in order. "
        "Each bullet ends with a [h:mm:ss] timestamp.\n\n"
        f"{notes}\n\n"
        f"Write the final note in {lang} in Markdown with exactly these sections:\n"
        "## Summary\n(5-8 sentences covering the whole video, not just one part)\n"
        f"## Key points\n({'12-20' if long_video else '6-12'} bullets spread over all parts; "
        "each bullet ends with the [h:mm:ss] timestamp copied from the notes)\n"
        "## Action points\n(research follow-ups as a checkbox list '- [ ]': claims to verify, "
        "primary sources or data to find, people or organisations to contact"
        + (", and how it relates to my research topic" if topic else "") +
        ". Do not write operational instructions for running a business.)\n"
        "## Open questions / to verify\n(unclear passages, possible transcription errors, missing evidence)\n"
    )
    print("[llm] writing final note", flush=True)
    text = cached(cache_dir / f"note-{code}.md",
                  lambda: chat(base, model, sys_red, user, max_tokens=4000))
    outline = ""
    if len(chunks) > 1:
        outline = "## Outline\n\n" + "\n".join(
            f"- [{fmt_ts(c['start'])}] {t}" for c, t in zip(chunks, topics)) + "\n"
    return text, outline


def translate(base, model, text, code, cache_dir):
    print(f"[llm] translating to {lang_name(code)}", flush=True)
    return cached(cache_dir / f"note-{code}.md", lambda: chat(
        base, model,
        f"You are a precise translator into {lang_name(code)}. Keep the Markdown structure, headings "
        "(translate them too), checkbox syntax and every [h:mm:ss] timestamp exactly as written. "
        "Do not translate proper names or acronyms. Do not add or remove content.",
        text, max_tokens=5000,
    ))


def classify_relevance(base, model, topic, text, cache_dir):
    """core | indirect | off-topic, plus a one-sentence reason."""
    raw = cached(cache_dir / "relevance.md", lambda: chat(
        base, model,
        "You judge whether a video note is relevant to a research topic.",
        f"Research topic: {topic}\n\nNote:\n{text}\n\n"
        "Is the video core to the topic, only indirectly related, or off-topic? "
        "Reply in exactly this format: <core|indirect|off-topic> | <one sentence reason in English>",
        max_tokens=300,
    ))
    m = re.search(r"\b(core|indirect|off-topic|off topic)\b", raw.lower())
    label = (m.group(1) if m else "unknown").replace(" ", "-")
    reason = raw.split("|", 1)[1].strip() if "|" in raw else ""
    return label, reason


# ---------------------------------------------------------------- one video
def process_url(url, topic_name, topic_desc, cfg):
    """Runs the whole pipeline for one link. Returns (note_path, title, audio_language, languages)."""
    key = video_key(url)
    workdir = cfg["work_dir"] / key
    workdir.mkdir(parents=True, exist_ok=True)
    glossary = cfg.get("glossary") or ""
    whisper_model = cfg["whisper_model"]

    audio = download_audio(url, workdir)
    legacy_audio = not (workdir / "audio.v2").exists()  # downloaded by an older version (ads may have been cut)
    spoken = cfg["audio_lang"] or video_language(workdir)
    if spoken and not cfg["audio_lang"]:
        print(f"[info] spoken language from video metadata: {spoken}")
    tjson = transcribe(audio, workdir, whisper_model, spoken,
                       cfg["hf_token"], cfg["whisperx_cmd"], glossary or None, cfg["split_minutes"])
    segs, detected = load_segments(tjson)
    if not segs:
        raise RuntimeError("Transcript is empty.")
    meta = video_meta(workdir, url)
    title = meta["title"]

    # advertisements: drop transcript parts that SponsorBlock marks (timestamps stay true)
    ad_n, ad_s = 0, 0.0
    if legacy_audio:
        print("[warn] audio from an older version of yt2note: SponsorBlock filtering skipped for this video")
    else:
        segs, ad_n, ad_s = drop_ranges(segs, sponsor_ranges(workdir, key, cfg["skip_segments"]))
        if ad_n:
            print(f"[info] dropped {ad_n} sponsor/self-promo segments ({ad_s / 60:.1f} min)")

    # transcript quality and Whisper loops
    quality, qdetail = assess_quality(segs, meta["duration"])
    segs, removed = collapse_repeats(segs)
    nwords = sum(len(s["text"].split()) for s in segs)
    print(f"[info] {nwords} words, language: {detected}, transcript quality: {quality} ({qdetail})"
          + (f", {removed} repeated segments removed" if removed else ""))
    if not segs:
        raise RuntimeError("No speech left after removing ads and repetitions.")
    if quality == "poor":
        print("[warn] poor transcript: try a larger --whisper-model (medium, large-v3-turbo) or set audio-lang")

    ctx = {"title": title, "channel": meta["channel"], "upload_date": meta["upload_date"],
           "glossary": glossary, "quality": quality}

    # chunk size must fit the model's context, otherwise LM Studio silently cuts the input
    chunk_words = cfg["chunk_words"]
    n_ctx = get_context_length(cfg["lm_url"], cfg["model"])
    if n_ctx:
        fit = int((n_ctx - 3500) / 1.7)
        if fit < chunk_words:
            chunk_words = max(300, fit)
            print(f"[warn] LM Studio loaded the model with a context of {n_ctx} tokens; using chunks of "
                  f"{chunk_words} words. Reload it with 16384 or more for better notes.")

    blocks = build_blocks(segs)
    chunks = make_chunks(blocks, chunk_words)
    langs = cfg["langs"]
    for k in STATS:
        STATS[k] = 0
    sig = hashlib.sha1(f"{PROMPT_VERSION}|{topic_desc}|{glossary}|{quality}".encode()).hexdigest()[:6]
    cache_dir = workdir / "llm" / f"{slugify(cfg['model'], 40)}-{chunk_words}-{sig}"
    base_url, model = cfg["lm_url"], cfg["model"]

    first, outline = make_note(base_url, model, chunks, ctx, topic_desc, langs[0], cache_dir, chunk_words)
    if outline:
        first = first.rstrip() + "\n\n" + outline
    relevance, reason = ("n/a", "")
    if topic_desc:
        relevance, reason = classify_relevance(base_url, model, topic_desc, first, cache_dir)
    versions = [(langs[0], first)] + [
        (c, translate(base_url, model, first, c, cache_dir)) for c in langs[1:]
    ]
    if STATS["truncated"]:
        print(f"[warn] {STATS['truncated']} request(s) were cut by LM Studio's context limit. "
              "Parts of the video may be missing from the note.")

    # ---- write files
    topic_dir = cfg["notes_dir"] / slugify(topic_name)
    (topic_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    slug = slugify(title)
    note_path = topic_dir / f"{slug}.md"
    if note_path.exists():
        slug = f"{slug}-{key[:6]}"
        note_path = topic_dir / f"{slug}.md"
    tname = f"{slug}-transcript"
    today = date.today().isoformat()

    tlines = [f"[{fmt_ts(t)}] {x}" for t, x in blocks]
    (topic_dir / "transcripts" / f"{tname}.md").write_text(
        f"---\nsource: {url}\nvideo_id: {key}\ndate: {today}\ntype: transcript\ntopic: {yq(topic_name)}\n"
        f"transcript_quality: {quality}\n---\n"
        f"# Transcript: {title}\n\n" + linkify("\n\n".join(tlines), key) + "\n",
        encoding="utf-8",
    )

    dur_min = f"{meta['duration'] / 60:.0f}" if meta["duration"] else ""
    fm = [
        "---",
        f"title: {yq(title)}",
        f"video_id: {key}",
        f"source: {url}",
        f"channel: {yq(meta['channel'])}",
        f"upload_date: {meta['upload_date']}",
        f"duration_min: {dur_min}",
        f"date: {today}",
        f"topic: {yq(topic_name)}",
        f"relevance: {relevance}",
        f"transcript_quality: {quality}",
        f"repeated_segments_removed: {removed}",
        f"ad_segments_dropped: {ad_n}",
        f"audio_language: {detected}",
        f"languages: [{', '.join(c for c, _ in versions)}]",
        f"whisper_model: {whisper_model}",
        f"llm: {yq(model)}",
        f"llm_prompt_tokens_max: {STATS['prompt_max']}",
        f"llm_input_truncated: {'true' if STATS['truncated'] else 'false'}",
        "status: unreviewed",
        "tags: [youtube, auto-note]",
        "---",
    ]
    head = [
        "\n".join(fm) + "\n",
        f"# {title}\n",
        f"> Auto-generated by a local model. Check claims against the transcript: [[{tname}]]\n",
    ]
    if relevance not in ("n/a",):
        head.append(f"> Relevance to topic: **{relevance}**" + (f" - {reason}" if reason else "") + "\n")
    if quality != "good":
        head.append(f"> Transcript quality: **{quality}** ({qdetail}). Treat with caution.\n")
    parts = list(head)
    for i, (code, text) in enumerate(versions):
        if i:
            parts.append("\n---\n")
        parts.append(f"<!-- lang:{code} -->\n# {lang_heading(code)}\n\n{linkify(text, key)}\n<!-- /lang:{code} -->\n")
    note_path.write_text("\n".join(parts), encoding="utf-8")
    return note_path, title, detected, [c for c, _ in versions]


# ---------------------------------------------------------------- notes: translate later, export
def read_note(path):
    text = path.read_text(encoding="utf-8")
    fm = {}
    m = re.match(r"---\n(.*?)\n---\n", text, re.S)
    if m:
        for line in m.group(1).splitlines():
            k, _, v = line.partition(":")
            fm[k.strip()] = v.strip().strip('"')
    return text, fm


def note_languages(fm):
    m = re.match(r"\[(.*)\]", fm.get("languages", ""))
    return [c.strip() for c in m.group(1).split(",") if c.strip()] if m else []


def extract_section(text, code):
    m = re.search(rf"<!-- lang:{code} -->\n(.*?)\n<!-- /lang:{code} -->", text, re.S)
    body = m.group(1) if m else None
    if body is None:  # notes written by version 1.0.x have no markers
        m = re.search(rf"^# {re.escape(lang_heading(code))}\n\n(.*?)(?=\n---\n\n# |\Z)", text, re.S | re.M)
        body = m.group(1) if m else None
    if body is None:
        return None
    return re.sub(r"^# .*\n\n?", "", body, count=1).strip()


def topic_notes(notes_dir, topic=None):
    root = notes_dir / slugify(topic) if topic else notes_dir
    for md in sorted(root.rglob("*.md")):
        if md.parent.name == "transcripts" or md.name.startswith("_"):
            continue
        yield md


def translate_notes(codes, cfg, topic=None):
    base_url, model = cfg["lm_url"], cfg["model"]
    done = 0
    for md in topic_notes(cfg["notes_dir"], topic):
        text, fm = read_note(md)
        langs = note_languages(fm)
        if not langs:
            continue
        src = extract_section(text, langs[0])
        if not src:
            print(f"[skip] {md.name}: could not find the {langs[0]} section")
            continue
        vid = fm.get("video_id") or video_key(fm.get("source", ""))
        add = [c for c in codes if c not in langs]
        for code in add:
            print(f"[translate] {md.name} -> {lang_name(code)}", flush=True)
            out = chat(base_url, model,
                       f"You are a precise translator into {lang_name(code)}. Keep the Markdown structure, headings "
                       "(translate them too), checkbox syntax and every [h:mm:ss] timestamp exactly as written. "
                       "Do not translate proper names or acronyms. Do not add or remove content.",
                       unlink(src), max_tokens=5000)
            text = text.rstrip() + (f"\n\n---\n\n<!-- lang:{code} -->\n# {lang_heading(code)}\n\n"
                                    f"{linkify(out, vid)}\n<!-- /lang:{code} -->\n")
            langs.append(code)
            text = re.sub(r"^languages:.*$", f"languages: [{', '.join(langs)}]", text, count=1, flags=re.M)
            md.write_text(text, encoding="utf-8")  # saved after every language: nothing is lost on a failure
            done += 1
    print(f"\nDone: {done} translation(s) added.")


def export_synthesis(topic, cfg, prompt_file=None, include_off_topic=False):
    topic_dir = cfg["notes_dir"] / slugify(topic)
    if not topic_dir.exists():
        sys.exit(f"No notes folder for topic '{topic}' at {topic_dir}")
    out = []
    if prompt_file:
        out.append(Path(prompt_file).read_text(encoding="utf-8").strip() + "\n\n---\n")
    out.append(f"# Notes for synthesis: {topic}\n")
    n = skipped = 0
    for md in topic_notes(cfg["notes_dir"], topic):
        text, fm = read_note(md)
        langs = note_languages(fm)
        if not langs:
            continue
        if fm.get("relevance") == "off-topic" and not include_off_topic:
            skipped += 1
            continue
        sec = extract_section(text, langs[0])
        if not sec:
            continue
        sec = re.sub(r"\n## Outline\n.*?(?=\n## |\Z)", "\n", sec, flags=re.S).strip()
        n += 1
        out.append(f"\n## Source {n}: {fm.get('title', md.stem)}\n"
                   f"- Channel: {fm.get('channel', '')}; published: {fm.get('upload_date', '')}; "
                   f"relevance: {fm.get('relevance', '')}; transcript quality: {fm.get('transcript_quality', '')}\n"
                   f"- Link: {fm.get('source', '')}\n\n{sec}\n")
    target = topic_dir / "_synthesis-input.md"
    body = "\n".join(out)
    target.write_text(body, encoding="utf-8")
    print(f"Wrote {target}: {n} notes, {len(body.split())} words"
          + (f", {skipped} off-topic note(s) left out" if skipped else ""))
    if len(body.split()) > 25000:
        print("[warn] very long: a small local model will struggle with this; use a stronger model or fewer notes")


# ---------------------------------------------------------------- batch
def parse_input_file(path):
    """Returns (directives, [(line_index, url), ...], all_lines)."""
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    directives, urls = {}, []
    for i, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            m = re.match(r"#\s*([\w-]+)\s*:\s*(.+)$", line)
            if m and m.group(1).lower() in DIRECTIVES:
                directives[m.group(1).lower()] = m.group(2).strip()
            continue
        token = line.split()[0]
        if token.lower().startswith("http"):
            urls.append((i, token))
        else:
            print(f"[warn] {path.name} line {i + 1}: not a link, ignored: {line[:60]}")
    return directives, urls, lines


def load_registry(processed_dir):
    """video_id -> row, from processed_links*.csv (plus logs written by older versions)."""
    reg = {}
    for path in sorted(processed_dir.glob("processed_links*.csv")):
        with path.open(newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if row.get("video_id"):
                    reg[row["video_id"]] = row
    for txt in processed_dir.glob("*.txt"):  # per-topic logs of the first version
        for ln in txt.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                reg.setdefault(video_key(ln.split()[0]), {
                    "date": "", "topic": txt.stem, "note_path": "(logged by an earlier version)"})
    return reg


def register(processed_dir, row):
    """Append one row to the CSV. If the file is locked (e.g. open in Excel), use a side file."""
    main = processed_dir / REGISTRY_NAME
    for path in (main, processed_dir / "processed_links.pending.csv"):
        new = not path.exists()
        try:
            with path.open("a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
                w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
                if new:
                    w.writeheader()
                w.writerow(row)
            if path is not main:
                print(f"[warn] {main.name} is locked (open in Excel?). Saved to {path.name}; "
                      "it is read automatically, you can paste its rows into the main file later.")
            return
        except PermissionError:
            continue
    raise PermissionError("Cannot write to the processed-links CSV. Close it and run again.")


def process_and_register(url, topic_name, topic_desc, cfg):
    """Skips links already in the CSV; otherwise processes them and records them."""
    key = video_key(url)
    prev = cfg["registry"].get(key)
    if prev and not cfg["reprocess"]:
        return "skipped", prev
    note, title, detected, codes = process_url(url, topic_name, topic_desc, cfg)
    try:
        shown = note.resolve().relative_to(BASE).as_posix()
    except ValueError:  # notes folder outside the repo, e.g. an Obsidian vault
        shown = note.as_posix()
    row = {
        "date": date.today().isoformat(), "video_id": key, "topic": topic_name, "url": url,
        "title": title, "note_path": shown, "languages": " ".join(codes),
        "whisper_model": cfg["whisper_model"], "llm": cfg["model"],
    }
    register(cfg["processed_dir"], row)
    cfg["registry"][key] = row
    return "done", row


def run_batch(args, cfg):
    input_dir = Path(args.input_dir)
    processed_dir = Path(args.processed_dir)
    input_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)
    files = sorted(input_dir.glob("*.txt"))
    if not files:
        print(f"No .txt files in {input_dir}. Create one per topic, e.g. {input_dir / 'my-topic.txt'}")
        return

    done_n, skipped_n, failed = 0, 0, []
    for f in files:
        directives, urls, lines = parse_input_file(f)
        if not urls:
            continue
        topic_name = f.stem
        topic_desc = directives.get("topic", "")  # no description: the folder name is not passed to the model
        local = dict(cfg)
        if "audio-lang" in directives:
            local["audio_lang"] = directives["audio-lang"]
        if "out-langs" in directives:
            local["langs"] = [c.strip() for c in directives["out-langs"].split(",") if c.strip()]
        if "whisper-model" in directives:
            local["whisper_model"] = directives["whisper-model"]
        glossary = directives.get("glossary") or directives.get("hotwords")
        if glossary:
            local["glossary"] = glossary

        removed = set()
        print(f"\n=== Topic: {topic_name}  ({len(urls)} link(s)) ===", flush=True)
        if not topic_desc:
            print("[hint] no '# topic: ...' line in this file: the notes will not be tailored to a topic "
                  "and no relevance rating is made")

        for n, (idx, url) in enumerate(urls, 1):
            print(f"\n--- [{n}/{len(urls)}] {url}", flush=True)
            try:
                status, row = process_and_register(url, topic_name, topic_desc, local)
                if status == "skipped":
                    skipped_n += 1
                    print(f"[skip] already processed on {row.get('date') or '?'} "
                          f"(topic: {row.get('topic')}, note: {row.get('note_path')})")
                else:
                    done_n += 1
                    print(f"[done] {row['note_path']}")
                removed.add(idx)
                f.write_text(
                    "\n".join(l for j, l in enumerate(lines) if j not in removed) + "\n",
                    encoding="utf-8",
                )
            except KeyboardInterrupt:
                print("\nInterrupted. Finished links are already saved; run again to continue.")
                sys.exit(1)
            except Exception as e:  # keep going with the next link
                failed.append((url, str(e)))
                print(f"[FAILED] {url}\n         {e}", flush=True)

    print(f"\n==== Finished: {done_n} note(s) written, {skipped_n} already processed (skipped), {len(failed)} failed ====")
    if failed:
        log = BASE / "errors.log"
        with log.open("a", encoding="utf-8") as lg:
            for u, msg in failed:
                lg.write(f"{date.today().isoformat()}  {u}  {msg}\n")
        print(f"Failed links stay in their input file. Details: {log}")


# ---------------------------------------------------------------- main
def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url", nargs="?", help="single YouTube link; omit to process the input folder")
    ap.add_argument("--topic", default="", help="single mode: topic name / description")
    ap.add_argument("--out-langs", default="en",
                    help="comma list; first = written by the model, others = translations (default en). "
                         "Add languages later with --translate")
    ap.add_argument("--audio-lang", default=None, help="spoken language (e.g. de); default: video metadata, else auto")
    ap.add_argument("--whisper-model", default="medium",
                    help="tiny/base/small/medium/large-v3/large-v3-turbo (default medium)")
    ap.add_argument("--glossary", default=None,
                    help='names and terms to spell correctly, e.g. "Kilifi, CRIG, EUDR" (WhisperX hotwords + model context)')
    ap.add_argument("--hf-token", default=None, help="Hugging Face token; enables speaker diarization")
    ap.add_argument("--whisperx-cmd", default="whisperx",
                    help='how to start WhisperX, e.g. "python -m whisperx" or a full path to whisperx.exe')
    ap.add_argument("--lm-url", default="http://localhost:1234/v1")
    ap.add_argument("--model", default=None, help="LM Studio model id (default: first model listed)")
    ap.add_argument("--chunk-words", type=int, default=2500)
    ap.add_argument("--skip-segments", default="sponsor,selfpromo,interaction",
                    help="SponsorBlock categories dropped from the transcript; 'none' keeps everything "
                         "(also: intro,outro,preview,filler,music_offtopic)")
    ap.add_argument("--split-minutes", type=int, default=60,
                    help="transcribe audio longer than ~1.25x this in parts of this many minutes (0 = never split)")
    ap.add_argument("--reprocess", action="store_true",
                    help="process links even if they are already in processed_links.csv")
    ap.add_argument("--translate", default=None, metavar="CODES",
                    help="add translations (e.g. es,de) to existing notes instead of processing links")
    ap.add_argument("--only-topic", default=None, help="with --translate: only this topic folder")
    ap.add_argument("--export-synthesis", default=None, metavar="TOPIC",
                    help="write notes/<topic>/_synthesis-input.md (all notes of a topic in one file)")
    ap.add_argument("--synthesis-prompt", default=None, help="text file placed at the top of the synthesis export")
    ap.add_argument("--include-off-topic", action="store_true", help="with --export-synthesis: keep off-topic notes")
    ap.add_argument("--input-dir", default=str(BASE / "input"))
    ap.add_argument("--processed-dir", default=str(BASE / "processed"))
    ap.add_argument("--out-dir", default=str(BASE / "notes"), help="notes root, e.g. a folder in your Obsidian vault")
    ap.add_argument("--work-dir", default=str(BASE / "work"), help="cache for audio and raw transcripts")
    ap.add_argument("--version", action="version", version=f"yt2note {__version__}")
    args = ap.parse_args()

    notes_dir = Path(args.out_dir)
    if args.export_synthesis:  # needs no model
        export_synthesis(args.export_synthesis, {"notes_dir": notes_dir}, args.synthesis_prompt, args.include_off_topic)
        return

    langs = [c.strip() for c in args.out_langs.split(",") if c.strip()]
    if not langs:
        sys.exit("--out-langs is empty")
    base_url = args.lm_url.rstrip("/")
    cfg = {
        "langs": langs, "audio_lang": args.audio_lang, "whisper_model": args.whisper_model,
        "glossary": args.glossary, "hf_token": args.hf_token, "whisperx_cmd": args.whisperx_cmd,
        "lm_url": base_url, "model": pick_model(base_url, args.model),
        "chunk_words": args.chunk_words,
        "notes_dir": notes_dir, "work_dir": Path(args.work_dir),
        "processed_dir": Path(args.processed_dir), "reprocess": args.reprocess,
        "skip_segments": args.skip_segments, "split_minutes": args.split_minutes,
    }
    if args.translate:
        translate_notes([c.strip() for c in args.translate.split(",") if c.strip()], cfg, args.only_topic)
        return
    cfg["work_dir"].mkdir(parents=True, exist_ok=True)
    cfg["processed_dir"].mkdir(parents=True, exist_ok=True)
    cfg["registry"] = load_registry(cfg["processed_dir"])

    if args.url:
        topic = args.topic.strip()
        status, row = process_and_register(args.url, topic or "inbox", topic, cfg)
        if status == "skipped":
            print(f"\nAlready processed on {row.get('date') or '?'}: {row.get('note_path')}\n"
                  "Use --reprocess to run it again.")
        else:
            print(f"\nDone.\n  Note: {row['note_path']}")
    else:
        run_batch(args, cfg)


if __name__ == "__main__":
    main()
