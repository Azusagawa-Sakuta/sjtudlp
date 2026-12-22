from __future__ import annotations

import argparse
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sjtudlp


RECORD = {
    "id": 137179,
    "subjName": "数学史",
    "courBeginTime": "2026-09-16 17:55:00",
    "courEndTime": "2026-09-16 18:50:00",
}

SAMPLE_DATA = {
    "afterAssemblyList": [
        {
            "bg": 1000,
            "ed": 2500,
            "res": "第一句。",
            "en": "First sentence.",
            "zh": "第一句。",
            "fr": "",
        },
        {
            "bg": "2600",
            "ed": "4000",
            "res": "第二句。",
            "en": "Second sentence.",
        },
    ],
    "originalList": [
        {"bg": 1000, "ed": 1200, "res": "第一句。"},
        {"bg": 2600, "ed": 3000, "res": "第二句。"},
    ],
    "beforeAssemblyList": [{"bg": 1000, "ed": 2500, "res": "备用文本。"}],
}

TRANSCRIPT = {
    "segments": sjtudlp.normalize_transcript_segments(
        SAMPLE_DATA["afterAssemblyList"]
    ),
    "source_list": "afterAssemblyList",
    "use_original": False,
}


class TranscriptNormalizationTests(unittest.TestCase):
    def test_normalize_keeps_source_text_and_nonempty_translations(self) -> None:
        segments = sjtudlp.normalize_transcript_segments(
            SAMPLE_DATA["afterAssemblyList"]
            + [
                {"bg": 500, "ed": 500, "res": "零长度"},
                {"bg": 1, "ed": 2, "res": "   "},
                {"bg": 1, "res": "缺少结束"},
            ]
        )
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]["start_ms"], 1000)
        self.assertEqual(segments[1]["end_ms"], 4000)
        self.assertEqual(
            segments[0]["translations"],
            {"en": "First sentence.", "zh": "第一句。"},
        )
        self.assertNotIn("zh", segments[1]["translations"])

    def test_extract_prefers_grouped_list_and_falls_back(self) -> None:
        segments, source = sjtudlp.extract_transcript_segments(SAMPLE_DATA)
        self.assertEqual(source, "afterAssemblyList")
        self.assertEqual([item["text"] for item in segments], ["第一句。", "第二句。"])

        fallback = {
            "afterAssemblyList": [{"bg": 1, "ed": 1, "res": "invalid"}],
            "originalList": [{"bg": 100, "ed": 500, "res": "回退文本"}],
        }
        segments, source = sjtudlp.extract_transcript_segments(fallback)
        self.assertEqual(source, "originalList")
        self.assertEqual(segments[0]["text"], "回退文本")

        with self.assertRaises(sjtudlp.SjtuError):
            sjtudlp.extract_transcript_segments({})

    def test_transcript_paths_include_variant_suffix(self) -> None:
        plain = sjtudlp.build_transcript_paths(
            Path("transcripts"), RECORD, use_original=False
        )
        self.assertEqual(
            plain["plain"].as_posix(),
            "transcripts/数学史/2026-09-16_1755_137179_transcript.txt",
        )
        self.assertEqual(plain["srt"].suffix, ".srt")
        original = sjtudlp.build_transcript_paths(
            Path("transcripts"), RECORD, use_original=True
        )
        self.assertTrue(original["json"].name.endswith("_transcript_original.json"))
        self.assertTrue(original["timed"].name.endswith(".timed.txt"))

    def test_rendering_produces_plain_timed_srt_and_json(self) -> None:
        rendered = sjtudlp.render_transcript_files(
            RECORD, TRANSCRIPT, use_original=False
        )
        self.assertEqual(rendered["plain"], "第一句。\n第二句。\n")
        self.assertIn("[00:00:01] 第一句。", rendered["timed"])
        self.assertIn("00:00:01,000 --> 00:00:02,500", rendered["srt"])
        self.assertIn("00:00:02,600 --> 00:00:04,000", rendered["srt"])
        payload = json.loads(rendered["json"])
        self.assertEqual(payload["courseId"], 137179)
        self.assertEqual(payload["useOriginal"], False)
        self.assertEqual(payload["sourceList"], "afterAssemblyList")
        self.assertEqual(payload["segmentCount"], 2)
        self.assertEqual(payload["segments"][0]["translations"]["en"], "First sentence.")


class TranscriptClientTests(unittest.TestCase):
    def test_fetch_transcript_posts_course_id_and_use_original(self) -> None:
        class FakePostClient(sjtudlp.ResourceClient):
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict]] = []

            def post_json(self, path: str, json_body: dict) -> dict:
                self.calls.append((path, json_body))
                return {"status": 200, "data": SAMPLE_DATA}

        client = FakePostClient()
        transcript = client.fetch_transcript(137179, use_original=True)
        self.assertEqual(client.calls, [
            (
                "/v1/course/ai/translate/detail",
                {"courseId": 137179, "useOriginal": True},
            )
        ])
        self.assertEqual(transcript["source_list"], "afterAssemblyList")
        self.assertTrue(transcript["use_original"])
        self.assertEqual(len(transcript["segments"]), 2)

    def test_post_json_calls_request_layer_with_post_body(self) -> None:
        client = sjtudlp.ResourceClient("dummy")
        with patch.object(client, "_pace_api", lambda: None):
            with patch.object(
                client,
                "_request_json_once",
                return_value={"status": 200, "data": {"ok": True}},
            ) as request:
                payload = client.post_json("/v1/example", {"courseId": 1})
        self.assertEqual(payload["data"], {"ok": True})
        args, kwargs = request.call_args
        self.assertEqual(args[0], "/v1/example")
        self.assertEqual(kwargs["method"], "POST")
        self.assertEqual(kwargs["json_body"], {"courseId": 1})
        self.assertTrue(kwargs["headers"]["Content-Type"].startswith("application/json"))
        self.assertIn("jwt-token", kwargs["headers"])


class TranscriptHandlerTests(unittest.TestCase):
    def test_handler_writes_four_formats_and_combined_text(self) -> None:
        class FakeClient:
            def __init__(self) -> None:
                self.calls: list[tuple[int, bool]] = []

            def list_recordings(self, tecl_id: int) -> list[dict]:
                self.calls.append(("list", tecl_id))
                return [RECORD]

            def fetch_transcript(
                self, course_id: int, *, use_original: bool = False
            ) -> dict:
                self.calls.append((course_id, use_original))
                return TRANSCRIPT

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "transcripts"
            args = argparse.Namespace(
                target="8333",
                pick="all",
                original=False,
                out=out,
                combine=True,
                jwt_file=Path("unused"),
            )
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                result = sjtudlp._handle_transcript(args, FakeClient())
            self.assertEqual(result, 0)
            self.assertIn("全部完成", stdout.getvalue())
            directory = out / "数学史"
            self.assertTrue((directory / "2026-09-16_1755_137179_transcript.txt").is_file())
            self.assertTrue((directory / "2026-09-16_1755_137179_transcript.timed.txt").is_file())
            self.assertTrue((directory / "2026-09-16_1755_137179_transcript.srt").is_file())
            self.assertTrue((directory / "2026-09-16_1755_137179_transcript.json").is_file())
            self.assertIn("数学史", (out / "all.txt").read_text(encoding="utf-8"))
            self.assertIn("第一句。", (out / "all.txt").read_text(encoding="utf-8"))

    def test_original_flag_changes_output_suffix_and_api_argument(self) -> None:
        class FakeClient:
            def __init__(self) -> None:
                self.use_original = None

            def list_recordings(self, tecl_id: int) -> list[dict]:
                return [RECORD]

            def fetch_transcript(
                self, course_id: int, *, use_original: bool = False
            ) -> dict:
                self.use_original = use_original
                return {**TRANSCRIPT, "use_original": use_original}

        client = FakeClient()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "transcripts"
            args = argparse.Namespace(
                target="8333",
                pick="1",
                original=True,
                out=out,
                combine=False,
                jwt_file=Path("unused"),
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(sjtudlp._handle_transcript(args, client), 0)
            self.assertTrue(client.use_original)
            self.assertTrue(
                (out / "数学史" / "2026-09-16_1755_137179_transcript_original.json").is_file()
            )
            self.assertFalse((out / "all.txt").exists())

    def test_cli_parses_transcript_command(self) -> None:
        parser = sjtudlp.build_parser()
        args = parser.parse_args(
            [
                "transcript",
                "8333",
                "--pick",
                "all",
                "--original",
                "--combine",
                "--out",
                "my-transcripts",
            ]
        )
        self.assertEqual(args.target, "8333")
        self.assertTrue(args.original)
        self.assertTrue(args.combine)
        self.assertEqual(args.out, Path("my-transcripts"))
        self.assertIs(args.func, sjtudlp._handle_transcript)


if __name__ == "__main__":
    unittest.main()
