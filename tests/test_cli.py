import json
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from youtube_history_music_downloader.cli import (
    canonical_video_url,
    extract_response_text,
    entries_from_last_months,
    has_downloaded_audio,
    parse_html_history,
    parse_json_history,
    probe_music_metadata,
    read_recorded_urls,
    record_url,
    read_jsonl,
    write_jsonl_atomic,
    read_history,
    unique_entries,
)


class HistoryParsingTests(unittest.TestCase):
    def test_canonical_video_url_handles_common_youtube_urls(self):
        self.assertEqual(
            canonical_video_url("https://music.youtube.com/watch?v=abc12345678&list=RDAM"),
            "https://www.youtube.com/watch?v=abc12345678",
        )
        self.assertEqual(
            canonical_video_url("https://youtu.be/def98765432"),
            "https://www.youtube.com/watch?v=def98765432",
        )
        self.assertEqual(
            canonical_video_url("https://www.youtube.com/shorts/shorts12345"),
            "https://www.youtube.com/watch?v=shorts12345",
        )

    def test_html_history_marks_youtube_music_source_as_music(self):
        entries = parse_html_history(
            '<a href="https://www.youtube.com/watch?v=abc12345678">Song</a>',
            "Takeout/YouTube Music/history/watch-history.html",
        )
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0].known_music)
        self.assertEqual(entries[0].title, "Song")

    def test_json_history_reads_title_urls(self):
        entries = parse_json_history(
            json.dumps([{"title": "Watched Song", "titleUrl": "https://www.youtube.com/watch?v=abc12345678", "time": "2026-08-24T12:30:00Z"}]),
            "Takeout/YouTube/history/watch-history.json",
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].title, "Watched Song")
        self.assertEqual(entries[0].watched_at.isoformat(), "2026-08-24T12:30:00+00:00")

    def test_html_history_reads_watch_timestamp(self):
        entries = parse_html_history(
            '<div class="outer-cell mdl-cell">Watched <a href="https://www.youtube.com/watch?v=abc12345678">Song</a><br>24 Aug 2026, 21:51:10 CEST<br></div></body>',
            "Takeout/YouTube/history/watch-history.html",
        )
        self.assertEqual(entries[0].watched_at, datetime(2026, 8, 24, 21, 51, 10))

    def test_entries_from_last_three_months_uses_calendar_cutoff(self):
        entries = [
            parse_json_history(
                json.dumps([{"title": str(day), "titleUrl": f"https://www.youtube.com/watch?v=video{day:05}", "time": f"2026-05-{day:02}T12:00:00Z"}]),
                "watch-history.json",
            )[0]
            for day in (23, 24)
        ]
        selected = entries_from_last_months(entries, 3, datetime(2026, 8, 24, 22, 0, 0))
        self.assertEqual([entry.title for entry in selected], ["24"])

    def test_unique_entries_deduplicates_and_preserves_music_signal(self):
        entries = parse_html_history(
            """
            <a href="https://www.youtube.com/watch?v=abc12345678">Plain</a>
            <a href="https://music.youtube.com/watch?v=abc12345678">Music</a>
            """,
            "Takeout/YouTube/history/watch-history.html",
        )
        unique = unique_entries(entries)
        self.assertEqual(len(unique), 1)
        self.assertTrue(next(iter(unique.values())).known_music)

    def test_combined_takeout_folder_does_not_mark_every_video_as_music(self):
        entries = parse_html_history(
            '<a href="https://www.youtube.com/watch?v=abc12345678">Video</a>',
            "Takeout/YouTube and YouTube Music/history/watch-history.html",
        )
        self.assertFalse(entries[0].known_music)

    def test_unique_entries_excludes_shorts(self):
        entries = parse_html_history(
            """
            <a href="https://www.youtube.com/shorts/shorts12345">Short</a>
            <a href="https://www.youtube.com/watch?v=normal12345">Normal video</a>
            """,
            "Takeout/YouTube/history/watch-history.html",
        )
        unique = unique_entries(entries)
        self.assertEqual(list(unique), ["https://www.youtube.com/watch?v=normal12345"])

    def test_short_remains_excluded_if_same_video_has_watch_url(self):
        entries = parse_html_history(
            """
            <a href="https://www.youtube.com/shorts/shorts12345">Short</a>
            <a href="https://www.youtube.com/watch?v=shorts12345">Same video</a>
            """,
            "Takeout/YouTube/history/watch-history.html",
        )
        self.assertEqual(unique_entries(entries), {})

    def test_shorts_can_be_included(self):
        entries = parse_html_history(
            '<a href="https://www.youtube.com/shorts/shorts12345">Short</a>',
            "Takeout/YouTube/history/watch-history.html",
        )
        self.assertEqual(
            list(unique_entries(entries, ignore_shorts=False)),
            ["https://www.youtube.com/watch?v=shorts12345"],
        )

    def test_read_history_from_takeout_zip(self):
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "takeout.zip"
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr(
                    "Takeout/YouTube Music/history/watch-history.html",
                    '<a href="https://www.youtube.com/watch?v=abc12345678">Song</a>',
                )
            entries = read_history(zip_path)
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0].known_music)

    def test_existing_download_is_detected_by_video_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            (output_dir / "Changed title [abc12345678].mp3").touch()
            args = SimpleNamespace(output_dir=output_dir, audio_format="mp3")
            self.assertTrue(has_downloaded_audio("https://www.youtube.com/watch?v=abc12345678", args))
            self.assertFalse(has_downloaded_audio("https://www.youtube.com/watch?v=def98765432", args))

    def test_record_url_appends_immediately_without_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "music-urls.txt"
            recorded = read_recorded_urls(path)
            record_url("https://www.youtube.com/watch?v=abc12345678", path, recorded)
            record_url("https://www.youtube.com/watch?v=abc12345678", path, recorded)
            self.assertEqual(path.read_text(encoding="utf-8").splitlines(), ["https://www.youtube.com/watch?v=abc12345678"])

    def test_jsonl_round_trip_preserves_unicode(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "records.jsonl"
            records = [{"id": "abc12345678", "title": "Қазақша ән", "status": "pending"}]
            write_jsonl_atomic(path, records)
            self.assertEqual(read_jsonl(path), records)

    def test_extract_response_text_reads_structured_response(self):
        response = {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": '{"results": []}'}],
                }
            ]
        }
        self.assertEqual(extract_response_text(response), '{"results": []}')

    @patch("youtube_history_music_downloader.cli.subprocess.run")
    def test_metadata_probe_excludes_music_longer_than_ten_minutes(self, run):
        run.return_value = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"categories": ["Music"], "duration": 601}),
        )
        args = SimpleNamespace(yt_dlp="yt-dlp", cookies=None, min_duration_minutes=1, max_duration_minutes=10)
        self.assertFalse(probe_music_metadata("https://www.youtube.com/watch?v=abc12345678", args))

    @patch("youtube_history_music_downloader.cli.subprocess.run")
    def test_metadata_probe_keeps_music_up_to_ten_minutes(self, run):
        run.return_value = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"categories": ["Music"], "duration": 600}),
        )
        args = SimpleNamespace(yt_dlp="yt-dlp", cookies=None, min_duration_minutes=1, max_duration_minutes=10)
        self.assertTrue(probe_music_metadata("https://www.youtube.com/watch?v=abc12345678", args))

    @patch("youtube_history_music_downloader.cli.subprocess.run")
    def test_metadata_probe_excludes_video_shorter_than_one_minute(self, run):
        run.return_value = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"categories": ["Music"], "duration": 59}),
        )
        args = SimpleNamespace(yt_dlp="yt-dlp", cookies=None, min_duration_minutes=1, max_duration_minutes=10)
        self.assertFalse(probe_music_metadata("https://www.youtube.com/watch?v=abc12345678", args))

    @patch("youtube_history_music_downloader.cli.subprocess.run")
    def test_metadata_probe_keeps_video_exactly_one_minute(self, run):
        run.return_value = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"categories": ["Music"], "duration": 60}),
        )
        args = SimpleNamespace(yt_dlp="yt-dlp", cookies=None, min_duration_minutes=1, max_duration_minutes=10)
        self.assertTrue(probe_music_metadata("https://www.youtube.com/watch?v=abc12345678", args))

    @patch("youtube_history_music_downloader.cli.subprocess.run")
    def test_zero_max_duration_disables_duration_limit(self, run):
        run.return_value = SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"categories": ["Music"], "duration": 3600}),
        )
        args = SimpleNamespace(yt_dlp="yt-dlp", cookies=None, min_duration_minutes=0, max_duration_minutes=0)
        self.assertTrue(probe_music_metadata("https://www.youtube.com/watch?v=abc12345678", args))


if __name__ == "__main__":
    unittest.main()
