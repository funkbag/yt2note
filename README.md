# yt2note

Turn YouTube videos into structured, multilingual Markdown notes, **fully local**:

`yt-dlp` (audio) → `WhisperX` (transcript) → `LM Studio` (summary, key points, action points, translations)

Notes are written per topic folder, ready for an Obsidian vault. No cloud API, no credits.

## What you get per video

```
notes/<topic>/<video-title>.md                      summary, key points, action points,
                                                    open questions - in English, Spanish, German
notes/<topic>/transcripts/<video-title>-transcript.md   full transcript (linked from the note)
```

Each note has frontmatter (`source`, `date`, `topic`, `status: unreviewed`, ...) and a link to its transcript so you can verify the model's claims.

## Requirements (Windows)

- Python 3.9+
- [`yt-dlp`](https://github.com/yt-dlp/yt-dlp) and [`ffmpeg`](https://ffmpeg.org/) on your PATH
  (`winget install yt-dlp` / `winget install ffmpeg`)
- [WhisperX](https://github.com/m-bain/whisperX) installed in a Python virtual environment
- [LM Studio](https://lmstudio.ai/) with a model downloaded (tested with Qwen3.6-35B-A3B and Gemma 4 12B)

yt2note itself uses only the Python standard library - nothing to `pip install`.

### Installing WhisperX (if you do not have it yet)

```
python -m venv %USERPROFILE%\whisperx-env
%USERPROFILE%\whisperx-env\Scripts\activate
pip install whisperx
whisperx --help
```

See the [WhisperX project](https://github.com/m-bain/whisperX) for details and GPU options. yt2note runs it
on the CPU (`--device cpu --compute_type int8`).

## Setup

1. Clone or unzip this folder anywhere.
2. Open `run.cmd` in a text editor and check the `VENV=` line. It must point to the virtual
   environment that contains WhisperX (default: `%USERPROFILE%\whisperx-env`).
3. In LM Studio: load your model, open the **Developer** tab and **start the server** (`localhost:1234`).
   Use a context length of 16K, and if your model is a "thinking" model (e.g. Qwen3.5/3.6), switch off
   **Enable Thinking** in its load settings - it is much faster and avoids empty answers.

## Usage

### Batch mode (normal use)

1. Create one text file per topic in `input\`. **The file name becomes the topic folder.**
   Example `input\restoration-mrv.txt`:

   ```
   # topic: digital MRV for restoration projects
   # audio-lang: de
   # out-langs: en,es,de
   # hotwords: MRV, NDVI

   https://www.youtube.com/watch?v=XXXXXXXXXXX
   https://youtu.be/YYYYYYYYYYY
   ```

   One link per line. Lines starting with `#` are comments. The optional `# key: value` lines are
   per-topic settings:

   | Setting      | Meaning                                                                  |
   |--------------|--------------------------------------------------------------------------|
   | `topic`      | description used to tailor the action points (default: the file name)    |
   | `audio-lang` | spoken language, e.g. `de` (default: video metadata, else auto-detect)   |
   | `out-langs`  | languages of the note; first is written by the model, others translated  |
   | `hotwords`   | terms WhisperX should spell correctly                                    |

2. Double-click **`run.cmd`** (or run it in a terminal).
3. Results:
   - notes appear in `notes\<topic>\`
   - every finished link is removed from the input file and recorded in `processed\processed_links.csv`
   - links that are already in that table are **skipped**, not processed twice (see below)
   - failed links stay in the input file and are listed in `errors.log`; run again to retry

   You can keep adding new links to the same topic file over time to grow that topic.

### The processed-links table

`processed\processed_links.csv` is the registry of everything yt2note has done:

| Column | Content |
|---|---|
| `date` | day of processing |
| `video_id` | YouTube video id - this is what duplicates are detected by |
| `topic` | topic folder |
| `url`, `title` | link and video title |
| `note_path` | where the note was written |
| `languages`, `whisper_model`, `llm` | settings used |

- **Duplicate check:** before processing, every link is compared with the table by video id, across all
  topics. `youtu.be/ID`, `watch?v=ID`, and links with `&t=30` or `&list=...` count as the same video.
  A duplicate is skipped, and removed from the input file, with a message showing where its note is.
- **Same video, different topic or new settings:** run with `--reprocess` to force it. The table then
  gets an additional row.
- **Excel:** the file opens in Excel, but if your Excel expects semicolons (common with German or Spanish
  regional settings), use *Data → From Text/CSV* and choose the comma delimiter. Close the file in Excel before
  a run if you can; if it is still open, new rows go to `processed_links.pending.csv`, which is
  read automatically (paste its rows into the main file when convenient).
- To let a video be processed again later without `--reprocess`, delete its row from the table.

### Single video

```
python yt2note.py "https://www.youtube.com/watch?v=XXXXXXXXXXX" --topic "my topic"
```

Run it inside the activated WhisperX environment (`run.cmd` does that for batch mode).

## Options

Pass options to `run.cmd` or `python yt2note.py`:

| Option | Default | |
|---|---|---|
| `--out-langs en,es,de` | `en,es,de` | note languages (`en es de fr pt`; other codes work but get no pretty heading) |
| `--whisper-model small` | `small` | `tiny` / `base` / `small` / `medium` / `large-v3` (slower on CPU, more accurate) |
| `--audio-lang de` | auto | spoken language |
| `--hf-token TOKEN` | off | enables speaker labels (diarization); accept the pyannote model terms on Hugging Face first |
| `--hotwords "A, B"` | off | helps with rare or technical terms |
| `--model NAME` | first model in LM Studio | exact model id |
| `--out-dir PATH` | `notes\` | e.g. a folder inside your Obsidian vault |
| `--whisperx-cmd CMD` | `whisperx` | e.g. `python -m whisperx` or a full path to `whisperx.exe` |
| `--chunk-words N` | `2500` | transcript chunk size sent to the model |
| `--skip-segments LIST` | `sponsor,selfpromo,interaction` | parts cut from the audio before transcription (see below); `none` keeps everything |
| `--split-minutes N` | `60` | audio longer than about 1.25x this is transcribed in parts of N minutes (lower memory use, finished parts are kept if a later one fails); `0` = never split |
| `--reprocess` | off | process links even if they are already in `processed_links.csv` |

Example: `run.cmd --whisper-model medium --out-dir "D:\Vault\Knowledge\youtube"`

## Folder layout

```
yt2note/
  yt2note.py      the program
  run.cmd         start file for batch mode
  input/          your link files (one .txt per topic)
  processed/      processed_links.csv - table of finished links (duplicate check)
  notes/          output, one folder per topic       (created on first run)
  work/           cached audio + raw transcripts      (created on first run; safe to delete)
  errors.log      failed links                        (created if something fails)
```

`notes/`, `work/`, `processed/*` and `input/*.txt` are excluded from git by `.gitignore`, so your
links and notes are not uploaded if you push this repository.

## Advertisements

- Ads that YouTube itself inserts into the player are not part of the downloaded audio, so they never
  reach the transcript.
- Sponsor reads spoken by the creator are removed in two layers:
  1. **SponsorBlock** (via yt-dlp): community-submitted time ranges for sponsors, self-promotion and
     "like and subscribe" reminders are cut out of the audio *before* WhisperX runs, so they are not
     transcribed. Control it with `--skip-segments` (`intro`, `outro`, `preview`, `filler`,
     `music_offtopic` are also available; `none` disables it). It needs ffmpeg and internet access; yt-dlp sends
     a short hash of the video id to the SponsorBlock API to look up the segments.
  2. **The language model** is instructed to leave out advertising and subscribe/like requests when
     writing the note. This also covers videos that nobody has annotated in SponsorBlock yet.
- Audio is cached in `work\<video id>`. To re-download a video with different `--skip-segments`, delete that folder
  (and its row in `processed_links.csv`, or use `--reprocess`).

## Notes and limitations

- Very long videos (conference days of several hours) work, but take hours: roughly 10 minutes of transcription per
  hour of audio on a laptop CPU, plus the model time for every 2,500-word chunk. Run them overnight, or
  process one session at a time. Finished steps are cached, so an interrupted run continues where it stopped.
- Language: if you do not set `audio-lang`, yt2note uses the language in the video's YouTube metadata,
  and otherwise lets WhisperX detect it. Set `audio-lang` yourself when a video is mislabeled or mixes languages.
- Memory: LM Studio keeps a large model in RAM while WhisperX runs. If your computer has little free memory,
  enable *Just-in-Time model loading* in LM Studio's Developer settings (the model then loads on the first request),
  and pass the exact model id with `--model` so the right one is loaded.
- Everything runs locally. On a CPU-only laptop expect transcription at roughly real-time speed
  with the `small` model; the LM steps add a few minutes per video.
- Notes are machine-written. Check them against the transcript before relying on them and change
  `status: unreviewed` once you have.
- Videos needing a login, age-restricted or members-only videos may fail in yt-dlp; update it with
  `yt-dlp -U` if downloads suddenly break.
- Only single videos are processed (`--no-playlist`); put each link on its own line.

## Version

`python yt2note.py --version`. See [CHANGELOG.md](CHANGELOG.md).

## Troubleshooting

| Message | Fix |
|---|---|
| `Cannot reach LM Studio` | Start the server in LM Studio's Developer tab and load a model. |
| `'whisperx' ... No such file` | Activate the environment (use `run.cmd`) or set `--whisperx-cmd`. |
| `No such file ... 'yt-dlp'` | Install yt-dlp and reopen the terminal so PATH updates. |
| WhisperX stops with exit status `3221225477` (0xC0000005) | A memory crash, typically on very long audio or when RAM is full. Update to 1.0.1 or later (long audio is split into parts), eject the model in LM Studio before the batch, close other programs, or lower `--split-minutes` (e.g. 30). |
| `empty answer` / `kept returning an empty answer` | The model is "thinking" and runs out of tokens. In LM Studio switch off **Enable Thinking** in the model's load settings and use a context of 16K or more. The script retries with a bigger budget, and finished steps are cached in `work\<video id>\llm`, so a rerun continues where it stopped. |
| `torchcodec is not installed correctly` (warning) | Harmless: WhisperX still transcribes. You can ignore it. |
| yt-dlp: `No supported JavaScript runtime` (warning) | Optional: install Deno (`winget install DenoLand.Deno`) if some videos fail to download. |
| German/Spanish transcript has wrong words | Use `--whisper-model medium` and add `hotwords`. |
| `No default align-model for language: xx` | Fixed in this version (alignment is skipped). If you see it with an older copy, update. |
| Transcript is in the wrong language or mixed | Set the spoken language: `# audio-lang: en` in the topic file, or `--audio-lang en`. |
