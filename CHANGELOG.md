# Changelog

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
