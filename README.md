# Download Music From YouTube History

Three-step Python CLI for extracting recent YouTube history from Google Takeout, classifying music with the OpenAI API, and downloading only the classified music through `yt-dlp`.

Each step is a separate invocation with a durable JSONL file between steps. Interrupted classification and download runs can be resumed.

## Prerequisites

- Python 3.10+
- `yt-dlp` and `ffmpeg` for step 3
- an OpenAI API key for step 2

On Debian/Ubuntu-like systems:

```bash
sudo apt install yt-dlp ffmpeg
```

Set the API key without putting it in a command or file:

```bash
export OPENAI_API_KEY="your-api-key"
```

## Get YouTube History

1. Open [Google Takeout](https://takeout.google.com/) and sign in.
2. Click **Deselect all**.
3. Select **YouTube and YouTube Music**.
4. Click **All YouTube data included**, keep **history**, and confirm.
5. Click **Next step**.
6. Choose an export-once ZIP archive and create the export.
7. Download the ZIP when Google emails the link.

## Step 1: Extract

Extract entries watched within the last three calendar months, normalize URLs, remove duplicate video IDs, and exclude explicit `/shorts/` URLs:

```bash
PYTHONPATH=src ./download_music_history.py extract \
  --history /path/to/takeout.zip \
  --last-months 3 \
  --output candidates.jsonl
```

Each candidate is stored with `id`, `url`, `title`, `watched_at`, and `status: pending`. Extraction is local and does not contact YouTube or OpenAI. The output file is replaced atomically.

Use `--no-ignore-shorts` to retain URLs explicitly represented as Shorts.

## Step 2: Filter With AI

Classify candidate titles through the OpenAI Responses API:

```bash
PYTHONPATH=src ./download_music_history.py filter-ai \
  --input candidates.jsonl \
  --output classified.jsonl
```

Results have one of three statuses:

- `music`: a song, official audio/video, remix, cover, or full music performance;
- `not_music`: other content;
- `uncertain`: the title does not provide enough evidence.

The command sends titles in groups of 50 by default and appends every completed group to `classified.jsonl` immediately. If it stops, run the same command again; IDs already in the output are skipped.

Useful options:

```text
--model gpt-5.6-luna       OpenAI model
--batch-size 50            Titles per request (1–200)
--api-key-env OPENAI_API_KEY
```

Only the video ID, title, and classification instructions are sent to OpenAI. No YouTube request is made during this step.

## Step 3: Download

Download only records with `status: music`:

```bash
PYTHONPATH=src ./download_music_history.py download \
  --input classified.jsonl \
  --output-dir downloads \
  --yt-dlp /path/to/yt-dlp
```

The default duration range is 1–10 minutes. `yt-dlp` checks duration only for the much smaller AI-filtered music list.

Useful options:

```text
--min-duration-minutes 1    Default: 1; use 0 to disable
--max-duration-minutes 10   Default: 10; use 0 to disable
--audio-format mp3          Default: mp3
--limit 12                  Limit new downloads; default 0 is unlimited
--cookies /path/cookies.txt Pass cookies to yt-dlp
--status-file download-status.jsonl
```

Downloaded filenames contain the YouTube video ID. Existing IDs in the output directory are skipped even if their titles changed. Every `downloaded`, `existing`, or `failed` result is appended and flushed immediately to `download-status.jsonl`.

## Complete Example

```bash
PYTHONPATH=src ./download_music_history.py extract \
  --history /home/user/Downloads/takeout.zip \
  --last-months 3

PYTHONPATH=src ./download_music_history.py filter-ai

PYTHONPATH=src ./download_music_history.py download \
  --output-dir downloads \
  --yt-dlp yt-dlp
```

Only download content you have the right to download and keep.
