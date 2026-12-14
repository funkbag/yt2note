#!/usr/bin/env python3
"""
yt2note - YouTube links -> transcript -> multilingual Markdown notes, fully local
(yt-dlp + WhisperX + LM Studio).

Batch mode (default):   python yt2note.py
    Reads every  input/<topic>.txt  (one YouTube link per line), writes notes to
    notes/<topic>/..., records finished links in processed/<topic>.txt and removes
    them from the input file. Failed links stay in the input file.

Single mode:            python yt2note.py "https://www.youtube.com/watch?v=XXXX" --topic "my topic"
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
import urllib.request
from datetime import date
from pathlib import Path

__version__ = "1.0.2"
BASE = Path(__file__).resolve().parent

# code: (name used in prompts, heading used in the note)
LANGS = {
    "en": ("English", "English"),
    "es": ("Spanish", "Español"),
    "de": ("German", "Deutsch"),
    "fr": ("French", "Français"),
    "pt": ("Portuguese", "Português"),
}
DIRECTIVES = ("topic", "audio-lang", "out-langs", "hotwords")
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


# ---------------------------------------------------------------- audio + transcript
def download_audio(url, workdir, skip_segments):
    audio = workdir / "audio.wav"
    if audio.exists():
        print("[skip] audio already downloaded")
        return audio
    cmd = [
        "yt-dlp", "-x", "--audio-format", "wav", "--no-playlist", "--write-info-json",
        "--postprocessor-args", "ffmpeg:-ar 16000 -ac 1",
        "-o", workdir / "audio.%(ext)s",
    ]
    if skip_segments and skip_segments.lower() != "none":
        # cut sponsor reads etc. out of the audio before transcription (community data from SponsorBlock)
        cmd += ["--sponsorblock-remove", skip_segments]
    run(cmd + [url])
    return audio


def video_language(workdir):
    """Spoken language from the video metadata written by yt-dlp (e.g. 'en', 'de-DE' -> 'de'), or None."""
    info = workdir / "audio.info.json"
    if info.exists():
        code = (json.loads(info.read_text(encoding="utf-8")).get("language") or "").split("-")[0].lower()
        if re.fullmatch(r"[a-z]{2,3}", code):
            return code
    return None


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


def load_transcript(json_path):
    data = json.loads(Path(json_path).read_text(encoding="utf-8"))
    lines, last = [], None
    for seg in data.get("segments", []):
        text = seg.get("text", "").strip()
        if not text:
            continue
        spk = seg.get("speaker")
        lines.append(f"[{spk}] {text}" if spk and spk != last else text)
        last = spk
    return lines, data.get("language")


def chunk_lines(lines, max_words):
    chunks, cur, n = [], [], 0
    for ln in lines:
        w = len(ln.split())
        if cur and n + w > max_words:
            chunks.append("\n".join(cur))
            cur, n = [], 0
        cur.append(ln)
        n += w
    if cur:
        chunks.append("\n".join(cur))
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
                "Keep every distinct fact, number, name and decision; remove repetition. Do not add anything.",
                f"Notes, in order:\n\n{joined}\n\nMerge them into one concise bullet list.",
                max_tokens=3000,
            )))
        if sum(len(t.split()) for t in merged) >= total:
            texts = merged
            break  # the model did not shorten them; stop instead of looping
        texts = merged
    return texts


def make_note(base, model, chunks, topic, code, cache_dir, limit_words=2500):
    lang = lang_name(code)
    sys_map = (
        "You extract faithful notes from a transcript segment. Use only what is in the text. "
        "Do not invent facts, names or numbers. Write concise bullet points. "
        "Ignore advertisements and sponsor messages (product promotion, discount or promo codes, "
        "'link in the description'), requests to like, subscribe or follow, and merchandise or "
        "channel promotion: leave them out completely."
    )
    partial = []
    for i, ch in enumerate(chunks, 1):
        print(f"[llm] extracting chunk {i}/{len(chunks)}", flush=True)
        partial.append(cached(cache_dir / f"chunk-{i:02d}.md", lambda ch=ch: chat(
            base, model, sys_map,
            "Transcript segment (may contain speaker labels and recognition errors):\n\n"
            f"{ch}\n\nList the main claims, facts, numbers, examples and decisions as bullet points.",
            max_tokens=3000,
        )))
    partial = condense(base, model, partial, cache_dir, limit_words)
    notes = "\n\n".join(f"### Part {i}\n{p}" for i, p in enumerate(partial, 1))

    sys_red = (
        f"You write structured knowledge-base notes in {lang}. Be accurate and concise. "
        "Use only the provided notes; if something is unclear or uncertain, say so. "
        "Do not include advertising, sponsor messages or subscribe/like requests."
    )
    topic_line = f"My topic of interest: {topic}\n" if topic else ""
    user = (
        f"{topic_line}Below are bullet notes from a transcript, in order.\n\n{notes}\n\n"
        f"Write the final note in {lang} in Markdown with exactly these sections:\n"
        "## Summary\n(5-8 sentences)\n"
        "## Key points\n(5-10 bullets)\n"
        "## Action points\n(checkbox list '- [ ]'; concrete next steps for me"
        + (", related to my topic" if topic else "") + ")\n"
        "## Open questions / to verify\n(claims worth checking, unclear parts)\n"
    )
    print("[llm] writing final note", flush=True)
    return cached(cache_dir / f"note-{code}.md",
                  lambda: chat(base, model, sys_red, user, max_tokens=4000))


def translate(base, model, text, code, cache_dir):
    print(f"[llm] translating to {lang_name(code)}", flush=True)
    return cached(cache_dir / f"note-{code}.md", lambda: chat(
        base, model,
        f"You are a precise translator into {lang_name(code)}. Keep the Markdown structure, headings "
        "(translate them too) and checkbox syntax. Do not add or remove content.",
        text, max_tokens=5000,
    ))


# ---------------------------------------------------------------- one video
def process_url(url, topic_name, topic_desc, cfg):
    """Runs the whole pipeline for one link. Returns (note_path, title, audio_language, languages)."""
    key = video_key(url)
    workdir = cfg["work_dir"] / key
    workdir.mkdir(parents=True, exist_ok=True)

    audio = download_audio(url, workdir, cfg["skip_segments"])
    spoken = cfg["audio_lang"] or video_language(workdir)
    if spoken and not cfg["audio_lang"]:
        print(f"[info] spoken language from video metadata: {spoken}")
    tjson = transcribe(audio, workdir, cfg["whisper_model"], spoken,
                       cfg["hf_token"], cfg["whisperx_cmd"], cfg["hotwords"], cfg["split_minutes"])
    lines, detected = load_transcript(tjson)
    if not lines:
        raise RuntimeError("Transcript is empty.")
    print(f"[info] {sum(len(l.split()) for l in lines)} words, language: {detected}")

    title = url
    info = workdir / "audio.info.json"
    if info.exists():
        title = json.loads(info.read_text(encoding="utf-8")).get("title", url)

    langs = cfg["langs"]
    chunks = chunk_lines(lines, cfg["chunk_words"])
    cache_dir = workdir / "llm" / "{}-{}-{}".format(
        slugify(cfg["model"], 40), cfg["chunk_words"], hashlib.sha1(topic_desc.encode()).hexdigest()[:6])
    first = make_note(cfg["lm_url"], cfg["model"], chunks, topic_desc, langs[0], cache_dir,
                     cfg["chunk_words"])
    versions = [(langs[0], first)] + [
        (c, translate(cfg["lm_url"], cfg["model"], first, c, cache_dir)) for c in langs[1:]
    ]

    topic_dir = cfg["notes_dir"] / slugify(topic_name)
    (topic_dir / "transcripts").mkdir(parents=True, exist_ok=True)
    slug = slugify(title)
    note_path = topic_dir / f"{slug}.md"
    if note_path.exists():
        slug = f"{slug}-{key[:6]}"
        note_path = topic_dir / f"{slug}.md"
    tname = f"{slug}-transcript"
    today = date.today().isoformat()
    safe_title = title.replace('"', "'")

    (topic_dir / "transcripts" / f"{tname}.md").write_text(
        f"---\nsource: {url}\ndate: {today}\ntype: transcript\ntopic: \"{topic_name}\"\n---\n"
        f"# Transcript: {title}\n\n" + "\n\n".join(lines) + "\n",
        encoding="utf-8",
    )
    parts = [
        f"---\ntitle: \"{safe_title}\"\nsource: {url}\ndate: {today}\ntopic: \"{topic_name}\"\n"
        f"audio_language: {detected}\nlanguages: [{', '.join(c for c, _ in versions)}]\n"
        f"whisper_model: {cfg['whisper_model']}\nllm: {cfg['model']}\n"
        "status: unreviewed\ntags: [youtube, auto-note]\n---\n",
        f"# {title}\n",
        f"> Auto-generated by a local model. Check against the transcript: [[{tname}]]\n",
    ]
    for i, (code, text) in enumerate(versions):
        if i:
            parts.append("\n---\n")
        parts.append(f"# {lang_heading(code)}\n\n{text}\n")
    note_path.write_text("\n".join(parts), encoding="utf-8")
    return note_path, title, detected, [c for c, _ in versions]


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
        topic_desc = directives.get("topic", topic_name)
        local = dict(cfg)
        if "audio-lang" in directives:
            local["audio_lang"] = directives["audio-lang"]
        if "out-langs" in directives:
            local["langs"] = [c.strip() for c in directives["out-langs"].split(",") if c.strip()]
        if "hotwords" in directives:
            local["hotwords"] = directives["hotwords"]

        removed = set()
        print(f"\n=== Topic: {topic_name}  ({len(urls)} link(s)) ===", flush=True)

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
    ap.add_argument("--out-langs", default="en,es,de",
                    help="comma list; first = written by the model, others = translations (default en,es,de)")
    ap.add_argument("--audio-lang", default=None, help="spoken language (e.g. de); default: auto-detect")
    ap.add_argument("--whisper-model", default="small", help="tiny/base/small/medium/large-v3")
    ap.add_argument("--hf-token", default=None, help="Hugging Face token; enables speaker diarization")
    ap.add_argument("--hotwords", default=None, help='terms WhisperX should spell correctly, e.g. "MRV, NDVI"')
    ap.add_argument("--whisperx-cmd", default="whisperx",
                    help='how to start WhisperX, e.g. "python -m whisperx" or a full path to whisperx.exe')
    ap.add_argument("--lm-url", default="http://localhost:1234/v1")
    ap.add_argument("--model", default=None, help="LM Studio model id (default: first model listed)")
    ap.add_argument("--chunk-words", type=int, default=2500)
    ap.add_argument("--skip-segments", default="sponsor,selfpromo,interaction",
                    help="SponsorBlock categories cut out of the audio before transcription; "
                         "'none' to keep everything (also: intro,outro,preview,filler,music_offtopic)")
    ap.add_argument("--split-minutes", type=int, default=60,
                    help="transcribe audio longer than ~1.25x this in parts of this many minutes (0 = never split)")
    ap.add_argument("--reprocess", action="store_true",
                    help="process links even if they are already in processed_links.csv")
    ap.add_argument("--input-dir", default=str(BASE / "input"))
    ap.add_argument("--processed-dir", default=str(BASE / "processed"))
    ap.add_argument("--out-dir", default=str(BASE / "notes"), help="notes root, e.g. a folder in your Obsidian vault")
    ap.add_argument("--work-dir", default=str(BASE / "work"), help="cache for audio and raw transcripts")
    ap.add_argument("--version", action="version", version=f"yt2note {__version__}")
    args = ap.parse_args()

    langs = [c.strip() for c in args.out_langs.split(",") if c.strip()]
    if not langs:
        sys.exit("--out-langs is empty")
    base_url = args.lm_url.rstrip("/")
    cfg = {
        "langs": langs, "audio_lang": args.audio_lang, "whisper_model": args.whisper_model,
        "hf_token": args.hf_token, "hotwords": args.hotwords, "whisperx_cmd": args.whisperx_cmd,
        "lm_url": base_url, "model": pick_model(base_url, args.model),
        "chunk_words": args.chunk_words,
        "notes_dir": Path(args.out_dir), "work_dir": Path(args.work_dir),
        "processed_dir": Path(args.processed_dir), "reprocess": args.reprocess,
        "skip_segments": args.skip_segments, "split_minutes": args.split_minutes,
    }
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
