from __future__ import annotations

import argparse
import calendar
import html
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

VIDEO_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
WATCH_HISTORY_NAMES = {"watch-history.html", "watch-history.json"}


@dataclass(frozen=True)
class HistoryEntry:
    url: str
    title: str
    source: str
    known_music: bool
    watched_at: datetime | None = None

    @classmethod
    def from_raw(cls, url: str, title: str, source: str, watched_at: datetime | None = None) -> "HistoryEntry":
        return cls(
            url=url,
            title=title,
            source=source,
            known_music=is_youtube_music_source(source) or is_music_host(url),
            watched_at=watched_at,
        )

    def with_url(self, url: str) -> "HistoryEntry":
        return HistoryEntry(
            url=url, title=self.title, source=self.source, known_music=self.known_music, watched_at=self.watched_at
        )


class AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[tuple[str, str]] = []
        self._href: str | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        attrs_dict = {name.lower(): value for name, value in attrs if value is not None}
        href = attrs_dict.get("href")
        if href and looks_like_youtube_url(href):
            self._href = href
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._href is not None:
            self.entries.append((html.unescape(self._href), "".join(self._text).strip()))
            self._href = None
            self._text = []


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.command == "extract":
        return run_extract(args)
    if args.command == "filter-ai":
        return run_filter_ai(args)
    if args.command == "download":
        return run_download(args)
    raise AssertionError(f"unknown command: {args.command}")


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract, classify, and download music from Google Takeout YouTube history."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    extract = commands.add_parser("extract", help="extract and deduplicate recent YouTube history")
    extract.add_argument("--history", required=True, type=Path, help="Takeout zip, directory, or watch-history file")
    extract.add_argument("--last-months", required=True, type=int, help="include entries from the last N calendar months")
    extract.add_argument("--output", type=Path, default=Path("candidates.jsonl"), help="candidate JSONL file")
    extract.add_argument(
        "--ignore-shorts",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="ignore explicit /shorts/ URLs (default: true)",
    )

    classify = commands.add_parser("filter-ai", help="classify candidates with the OpenAI API")
    classify.add_argument("--input", type=Path, default=Path("candidates.jsonl"), help="candidate JSONL file")
    classify.add_argument("--output", type=Path, default=Path("classified.jsonl"), help="classified JSONL file")
    classify.add_argument("--model", default="gpt-5.6-luna", help="OpenAI model")
    classify.add_argument("--batch-size", type=int, default=50, help="titles per API request")
    classify.add_argument("--api-key-env", default="OPENAI_API_KEY", help="environment variable containing the API key")

    download = commands.add_parser("download", help="download entries classified as music")
    download.add_argument("--input", type=Path, default=Path("classified.jsonl"), help="classified JSONL file")
    download.add_argument("--output-dir", type=Path, default=Path("downloads"), help="audio output directory")
    download.add_argument("--status-file", type=Path, default=Path("download-status.jsonl"), help="download journal")
    download.add_argument("--cookies", type=Path, help="cookies.txt passed to yt-dlp")
    download.add_argument("--yt-dlp", default="yt-dlp", help="yt-dlp executable")
    download.add_argument("--audio-format", default="mp3", help="audio format (default: mp3)")
    download.add_argument("--limit", type=int, default=0, help="maximum new downloads; 0 means unlimited")
    download.add_argument(
        "--min-duration-minutes",
        type=float,
        default=1,
        help="minimum duration (default: 1; 0 disables)",
    )
    download.add_argument(
        "--max-duration-minutes",
        type=float,
        default=10,
        help="maximum duration (default: 10; 0 disables)",
    )
    args = parser.parse_args(argv)
    if args.command == "extract" and not args.history.exists():
        parser.error(f"history path does not exist: {args.history}")
    if args.command == "extract" and args.last_months <= 0:
        parser.error("--last-months must be greater than zero")
    if args.command in {"filter-ai", "download"} and not args.input.exists():
        parser.error(f"input file does not exist: {args.input}")
    if args.command == "filter-ai" and not 1 <= args.batch_size <= 200:
        parser.error("--batch-size must be between 1 and 200")
    if args.command == "download":
        if args.min_duration_minutes < 0 or args.max_duration_minutes < 0:
            parser.error("duration limits must be zero or greater")
        if args.max_duration_minutes and args.min_duration_minutes > args.max_duration_minutes:
            parser.error("--min-duration-minutes cannot exceed --max-duration-minutes")
    return args


def run_extract(args: argparse.Namespace) -> int:
    entries = entries_from_last_months(read_history(args.history), args.last_months)
    unique = unique_entries(entries, ignore_shorts=args.ignore_shorts)
    records = []
    for entry in unique.values():
        video_id = video_id_from_url(entry.url)
        if not video_id:
            continue
        records.append(
            {
                "id": video_id,
                "url": entry.url,
                "title": entry.title,
                "watched_at": entry.watched_at.isoformat() if entry.watched_at else None,
                "status": "pending",
            }
        )
    write_jsonl_atomic(args.output, records)
    print(f"Extracted {len(records):,} unique videos to {args.output.resolve()}")
    return 0


def run_filter_ai(args: argparse.Namespace) -> int:
    api_key = os.environ.get(args.api_key_env)
    if not api_key:
        print(f"error: set {args.api_key_env} to your OpenAI API key", file=sys.stderr)
        return 2

    candidates = read_jsonl(args.input)
    completed = {record.get("id") for record in read_jsonl(args.output) if record.get("id")}
    pending = [record for record in candidates if record.get("id") not in completed]
    if not pending:
        print(f"Nothing to classify; {args.output.resolve()} is already complete.")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    classified = 0
    for start in range(0, len(pending), args.batch_size):
        batch = pending[start : start + args.batch_size]
        try:
            results = classify_music_batch(batch, args.model, api_key)
        except (HTTPError, URLError, RuntimeError, ValueError) as error:
            print(f"error: AI classification stopped after {classified:,} new records: {error}", file=sys.stderr)
            print("Run the same command again to resume.", file=sys.stderr)
            return 1

        by_id = {result["id"]: result for result in results}
        output_records = []
        for candidate in batch:
            result = by_id.get(candidate["id"], {"status": "uncertain", "confidence": 0})
            output_records.append(
                {
                    **candidate,
                    "status": result["status"],
                    "confidence": result["confidence"],
                    "model": args.model,
                }
            )
        append_jsonl(args.output, output_records)
        classified += len(output_records)
        music_count = sum(record["status"] == "music" for record in output_records)
        print(f"Classified {classified:,}/{len(pending):,} new records ({music_count} music in this batch)", flush=True)

    print(f"Wrote classifications to {args.output.resolve()}")
    return 0


def run_download(args: argparse.Namespace) -> int:
    if shutil.which(args.yt_dlp) is None:
        print(f"error: cannot find {args.yt_dlp!r}", file=sys.stderr)
        return 2

    args.output_dir.mkdir(parents=True, exist_ok=True)
    music = [record for record in read_jsonl(args.input) if record.get("status") == "music"]
    downloaded = 0
    existing = 0
    failed = 0
    for record in music:
        url = str(record.get("url", ""))
        if has_downloaded_audio(url, args):
            append_download_status(args.status_file, record, "existing")
            existing += 1
            print(f"already downloaded: {url}", flush=True)
            continue
        if args.limit and downloaded >= args.limit:
            break
        if download_audio(url, args):
            append_download_status(args.status_file, record, "downloaded")
            downloaded += 1
        else:
            append_download_status(args.status_file, record, "failed")
            failed += 1

    print(f"Downloaded {downloaded:,}; existing {existing:,}; failed {failed:,}.")
    print(f"Journal: {args.status_file.resolve()}")
    return 0 if failed == 0 else 1


def classify_music_batch(records: list[dict[str, object]], model: str, api_key: str) -> list[dict[str, object]]:
    items = [{"id": record["id"], "title": record.get("title", "")} for record in records]
    schema = {
        "type": "object",
        "properties": {
            "results": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "status": {"type": "string", "enum": ["music", "not_music", "uncertain"]},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["id", "status", "confidence"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["results"],
        "additionalProperties": False,
    }
    payload = {
        "model": model,
        "store": False,
        "instructions": (
            "Classify whether each YouTube title is primarily a complete song or music performance. "
            "Use music for songs, official audio/video, covers, remixes, and full live performances. "
            "Use not_music for comedy, tutorials, commentary, news, games, and other non-song videos. "
            "Use uncertain when the title alone is insufficient. Return every supplied id exactly once."
        ),
        "input": json.dumps(items, ensure_ascii=False),
        "text": {"format": {"type": "json_schema", "name": "music_classification", "strict": True, "schema": schema}},
    }
    request = Request(
        "https://api.openai.com/v1/responses",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=120) as response:
            response_data = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"OpenAI API returned HTTP {error.code}: {detail}") from error
    output_text = extract_response_text(response_data)
    parsed = json.loads(output_text)
    results = parsed.get("results")
    if not isinstance(results, list):
        raise ValueError("OpenAI response did not contain a results array")
    return results


def extract_response_text(response: dict[str, object]) -> str:
    for item in response.get("output", []):
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if isinstance(content, dict) and content.get("type") == "output_text":
                return str(content.get("text", ""))
    raise ValueError("OpenAI response contained no output text")


def read_jsonl(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    records = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError(f"{path}:{line_number}: expected a JSON object")
        records.append(value)
    return records


def write_jsonl_atomic(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def append_jsonl(path: Path, records: list[dict[str, object]]) -> None:
    if not records:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def append_download_status(path: Path, record: dict[str, object], status: str) -> None:
    append_jsonl(
        path,
        [{"id": record.get("id"), "url": record.get("url"), "status": status, "updated_at": datetime.now().astimezone().isoformat()}],
    )


def unique_entries(entries: list[HistoryEntry], ignore_shorts: bool = True) -> dict[str, HistoryEntry]:
    short_urls = {
        canonical
        for entry in entries
        if ignore_shorts and is_short_url(entry.url)
        if (canonical := canonical_video_url(entry.url)) is not None
    }
    unique: dict[str, HistoryEntry] = {}
    for entry in entries:
        canonical = canonical_video_url(entry.url)
        if not canonical or canonical in short_urls:
            continue
        normalized = entry.with_url(canonical)
        previous = unique.get(canonical)
        if previous is None:
            unique[canonical] = normalized
            continue
        unique[canonical] = HistoryEntry(
            url=canonical,
            title=previous.title or normalized.title,
            source=previous.source,
            known_music=previous.known_music or normalized.known_music,
            watched_at=max(filter(None, (previous.watched_at, normalized.watched_at)), default=None),
        )
    return unique


def read_history(path: Path) -> list[HistoryEntry]:
    if path.is_dir():
        entries: list[HistoryEntry] = []
        for file in path.rglob("*"):
            if file.is_file() and is_history_file(file):
                entries.extend(parse_history(file.read_text(encoding="utf-8"), str(file)))
        return entries

    if path.suffix.lower() == ".zip":
        entries: list[HistoryEntry] = []
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                if is_history_name(name):
                    with archive.open(name) as handle:
                        entries.extend(parse_history(handle.read().decode("utf-8"), name))
        return entries

    return parse_history(path.read_text(encoding="utf-8"), str(path))


def is_history_file(path: Path) -> bool:
    return is_history_name(path.as_posix())


def is_history_name(name: str) -> bool:
    normalized = name.replace("\\", "/").lower()
    return "/history/" in normalized and normalized.rsplit("/", 1)[-1] in WATCH_HISTORY_NAMES


def parse_history(content: str, source: str) -> list[HistoryEntry]:
    if source.lower().endswith(".json"):
        return parse_json_history(content, source)
    return parse_html_history(content, source)


def parse_html_history(content: str, source: str) -> list[HistoryEntry]:
    cards = re.findall(r'<div class="outer-cell\b.*?(?=<div class="outer-cell\b|</body>)', content, re.DOTALL)
    if not cards:
        cards = [content]

    entries: list[HistoryEntry] = []
    for card in cards:
        parser = AnchorParser()
        parser.feed(card)
        watched_at = parse_html_timestamp(card)
        entries.extend(HistoryEntry.from_raw(url, title, source, watched_at) for url, title in parser.entries)
    return entries


def parse_json_history(content: str, source: str) -> list[HistoryEntry]:
    data = json.loads(content)
    entries: list[HistoryEntry] = []
    if not isinstance(data, list):
        return entries
    for item in data:
        if not isinstance(item, dict):
            continue
        url = item.get("titleUrl")
        if isinstance(url, str) and looks_like_youtube_url(url):
            title = str(item.get("title", ""))
            entries.append(HistoryEntry.from_raw(url, title, source, parse_json_timestamp(item.get("time"))))
    return entries


def parse_html_timestamp(content: str) -> datetime | None:
    match = re.search(r"(\d{1,2} [A-Z][a-z]{2} \d{4}, \d{2}:\d{2}:\d{2})(?: [A-Z]{2,5})?", content)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%d %b %Y, %H:%M:%S")
    except ValueError:
        return None


def parse_json_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def entries_from_last_months(
    entries: list[HistoryEntry], months: int, now: datetime | None = None
) -> list[HistoryEntry]:
    current = now or datetime.now().astimezone()
    month_index = current.year * 12 + current.month - 1 - months
    cutoff_year, cutoff_month_index = divmod(month_index, 12)
    cutoff_day = min(current.day, calendar.monthrange(cutoff_year, cutoff_month_index + 1)[1])
    cutoff = current.date().replace(year=cutoff_year, month=cutoff_month_index + 1, day=cutoff_day)
    return [entry for entry in entries if entry.watched_at is not None and entry.watched_at.date() >= cutoff]


def canonical_video_url(raw_url: str) -> str | None:
    parsed = urlparse(raw_url)
    host = (parsed.hostname or "").lower()
    if host not in VIDEO_HOSTS:
        return None

    if host == "youtu.be":
        return video_id_url(parsed.path.strip("/"))

    query = parse_qs(parsed.query)
    if query.get("v"):
        return video_id_url(query["v"][0])

    for prefix in ("/shorts/", "/watch/"):
        if parsed.path.startswith(prefix):
            return video_id_url(parsed.path.removeprefix(prefix).strip("/"))
    return None


def video_id_url(video_id: str | None) -> str | None:
    if not video_id:
        return None
    clean = unquote(video_id).split("/", 1)[0].split("?", 1)[0]
    if len(clean) < 6:
        return None
    return f"https://www.youtube.com/watch?v={clean}"


def probe_music_metadata(url: str, args: argparse.Namespace) -> bool:
    command = [args.yt_dlp, "--ignore-config", "--dump-single-json", "--skip-download", "--no-warnings"]
    if args.cookies:
        command.extend(["--cookies", str(args.cookies)])
    command.append(url)

    result = subprocess.run(command, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    if result.returncode != 0:
        first_line = result.stdout.splitlines()[0] if result.stdout.splitlines() else f"exit code {result.returncode}"
        print(f"metadata failed: {url} ({first_line})", file=sys.stderr)
        return False

    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError:
        return False

    categories = {str(value).lower() for value in metadata.get("categories") or []}
    genre = str(metadata.get("genre") or "").lower()
    duration = metadata.get("duration")
    min_duration_seconds = args.min_duration_minutes * 60
    max_duration_seconds = args.max_duration_minutes * 60
    if min_duration_seconds and isinstance(duration, (int, float)) and duration < min_duration_seconds:
        return False
    if max_duration_seconds and isinstance(duration, (int, float)) and duration > max_duration_seconds:
        return False
    return "music" in categories or genre == "music" or bool(metadata.get("track")) or bool(metadata.get("artist"))


def download_audio(url: str, args: argparse.Namespace) -> bool:
    output = str(args.output_dir / "%(title).200B [%(id)s].%(ext)s")
    command = [
        args.yt_dlp,
        "--ignore-config",
        "--ignore-errors",
        "--no-overwrites",
        "--extract-audio",
        "--audio-format",
        args.audio_format,
        "--output",
        output,
    ]
    duration_filters = []
    if args.min_duration_minutes:
        duration_filters.append(f"duration >= {args.min_duration_minutes * 60:g}")
    if args.max_duration_minutes:
        duration_filters.append(f"duration <= {args.max_duration_minutes * 60:g}")
    if duration_filters:
        command.extend(["--match-filter", " & ".join(duration_filters)])
    if args.cookies:
        command.extend(["--cookies", str(args.cookies)])
    command.append(url)

    result = subprocess.run(command, check=False)
    downloaded = has_downloaded_audio(url, args)
    if result.returncode != 0 or not downloaded:
        print(f"download failed: {url}", file=sys.stderr)
        return False
    return True


def video_id_from_url(url: str) -> str | None:
    canonical = canonical_video_url(url)
    if not canonical:
        return None
    values = parse_qs(urlparse(canonical).query).get("v")
    return values[0] if values else None


def has_downloaded_audio(url: str, args: argparse.Namespace) -> bool:
    video_id = video_id_from_url(url)
    if not video_id:
        return False
    expected_suffix = f".{args.audio_format.lower().lstrip('.')}"
    expected_stem_end = f"[{video_id}]"
    return any(
        path.is_file() and path.suffix.lower() == expected_suffix and path.stem.endswith(expected_stem_end)
        for path in args.output_dir.iterdir()
    )


def read_recorded_urls(path: Path) -> set[str]:
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()}


def record_url(url: str, path: Path, recorded_urls: set[str]) -> None:
    if url in recorded_urls:
        return
    with path.open("a", encoding="utf-8") as handle:
        handle.write(url + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    recorded_urls.add(url)


def looks_like_youtube_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme in {"http", "https"} and (parsed.hostname or "").lower() in VIDEO_HOSTS


def is_short_url(url: str) -> bool:
    parsed = urlparse(url)
    return (parsed.hostname or "").lower() in VIDEO_HOSTS and parsed.path.startswith("/shorts/")


def is_music_host(url: str) -> bool:
    return (urlparse(url).hostname or "").lower() == "music.youtube.com"


def is_youtube_music_source(source: str) -> bool:
    parts = source.replace("\\", "/").lower().split("/")
    return "youtube music" in parts
