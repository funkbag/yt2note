# Changelog

## 1.1.0
- Notes: timestamps on every key point, turned into clickable `youtu.be/ID?t=` links; an outline for long videos;
  channel, upload date and duration in the frontmatter and given to the model (so "this year" has a year).
- Long videos: input-truncation detection (`llm_input_truncated`, token counts), automatic chunk size from the
  context length LM Studio reports, one block of overlap between chunks, longer key-point lists for long videos.
- Transcripts: repetition-loop detection and removal, `transcript_quality` in the frontmatter, default model `medium`.
- Topic file: `# topic:` (description), `# glossary:` (names for WhisperX and the model), `# whisper-model:`.
  The folder name is no longer used as the topic description. Relevance rating `core|indirect|off-topic`.
- Action points are now research follow-ups (claims to verify, sources to find, people to contact).
- English only by default; `--translate es,de` adds languages to existing notes later.
- `--export-synthesis TOPIC` writes all notes of a topic into one file for a cross-paper synthesis.
- Ads: `--sponsorblock-remove` replaced by a SponsorBlock lookup that drops transcript parts, so timestamps stay true.
- Model answers are cached per prompt version, so old caches are not reused with new prompts.

## 1.0.2
- Very long videos: the chunk notes are merged in groups before the final note is written, so the final
  request always fits the model's context (previously a multi-hour video could overflow it).

## 1.0.1
- Long audio (more than about 75 minutes) is transcribed in parts of 60 minutes (`--split-minutes`), then merged.
  Prevents WhisperX memory crashes (exit 0xC0000005) on multi-hour recordings and keeps finished parts if a run fails.
- Clear error message when WhisperX crashes with a Windows access violation.

## 1.0.0
- YouTube link -> transcript (WhisperX) -> note with summary, key points, action points and open questions (LM Studio).
- Three output languages by default (English, Spanish, German); the first is written by the model, the others are translations.
- Batch mode: one `input/<topic>.txt` per topic, notes in `notes/<topic>/`, transcripts alongside.
- `processed/processed_links.csv` registry with duplicate detection by video id (`--reprocess` to override).
- Sponsor and self-promotion segments cut from the audio with SponsorBlock; the model is also told to ignore ads.
- Word alignment disabled by default (avoids WhisperX crashes on mis-detected languages and is faster).
- Empty-answer retry for "thinking" models, and caching of finished model steps so failed runs resume.
- `run.cmd` start file for Windows.
