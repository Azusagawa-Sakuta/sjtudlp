from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import sjtudlp


SAMPLE_LINK = (
    "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/#/play-center?"
    "mko2GSKtqO2hOGpVd4s4XORzLF%2F%2F8shnyl6cDnY%2B48rM9P3%2F1BpcXT4DPQ%2BDHj6F"
)


def make_encrypted_query(plaintext: str) -> str:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad

    raw = (
        sjtudlp.ENCRYPTED_QUERY_PREFIX + plaintext
    ).encode("utf-8")
    encrypted = AES.new(
        sjtudlp.QUERY_AES_KEY, AES.MODE_CBC, sjtudlp.QUERY_AES_IV
    ).encrypt(pad(raw, AES.block_size))
    return quote(base64.b64encode(encrypted).decode("ascii"), safe="")


def make_fake_jwt(exp: int | None) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=")
    claims: dict[str, object] = {"sub": "test-user"}
    if exp is not None:
        claims["exp"] = exp
    payload = base64.urlsafe_b64encode(
        json.dumps(claims).encode("utf-8")
    ).rstrip(b"=")
    return ".".join(
        part.decode("ascii") for part in (header, payload, b"signature123456")
    )


class LinkParsingTests(unittest.TestCase):
    def test_sample_link_decodes_to_expected_teaching_class(self) -> None:
        target = sjtudlp.parse_share_target(SAMPLE_LINK)
        self.assertEqual(target.tecl_id, 8333)
        self.assertIsNone(target.course_id)

    def test_encrypted_round_trip(self) -> None:
        link = (
            "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/#/play-center?"
            + make_encrypted_query("teclId=12345&target=video&courseId=678")
        )
        target = sjtudlp.parse_share_target(link)
        self.assertEqual(target.tecl_id, 12345)
        self.assertEqual(target.course_id, 678)

    def test_plain_query_and_numeric_class_id(self) -> None:
        target = sjtudlp.parse_share_target(
            "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/"
            "#/play-center?teclId=2468&target=video&courseId=1357"
        )
        self.assertEqual(target.tecl_id, 2468)
        self.assertEqual(target.course_id, 1357)
        self.assertEqual(sjtudlp.parse_share_target(" 8333 ").tecl_id, 8333)

    def test_bad_links_are_rejected(self) -> None:
        bad_links = [
            "",
            "8333x",
            "https://example.com/#/play-center?teclId=8333",
            "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/#/play-center",
            "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/#/play-center?teclId=0",
            "https://v.sjtu.edu.cn/jy-application-resourcemanage-ui/#/play-center?not-base64",
            SAMPLE_LINK[:-1] + ("A" if SAMPLE_LINK[-1] != "A" else "B"),
        ]
        for link in bad_links:
            with self.subTest(link=link):
                with self.assertRaises(sjtudlp.SjtuError):
                    sjtudlp.parse_share_target(link)


class AuthTests(unittest.TestCase):
    def test_future_jwt_is_accepted_and_expired_jwt_is_rejected(self) -> None:
        expiry = int(time.time()) + 3600
        self.assertEqual(sjtudlp.validate_jwt(make_fake_jwt(expiry)), expiry)
        with self.assertRaises(sjtudlp.AuthError):
            sjtudlp.validate_jwt(make_fake_jwt(int(time.time()) - 1))
        with self.assertRaises(sjtudlp.AuthError):
            sjtudlp.validate_jwt("not-a-jwt")
        with self.assertRaises(sjtudlp.AuthError):
            sjtudlp.validate_jwt("a.b.c")

    def test_token_comes_from_env_or_ignored_file(self) -> None:
        token = make_fake_jwt(int(time.time()) + 3600)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jwt.txt"
            path.write_text(token + "\n", encoding="utf-8")
            with patch.dict(os.environ, {"SJTU_JWT": ""}, clear=False):
                self.assertEqual(sjtudlp.load_jwt(path), token)
            with patch.dict(os.environ, {"SJTU_JWT": "from-env"}, clear=False):
                self.assertEqual(sjtudlp.load_jwt(path), "from-env")

        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(sjtudlp.AuthError):
                    sjtudlp.load_jwt(Path(tmp) / "missing.txt")


class SelectionTests(unittest.TestCase):
    def test_pick_specs(self) -> None:
        self.assertEqual(sjtudlp.parse_pick_spec("latest", 39), [39])
        self.assertEqual(sjtudlp.parse_pick_spec("all", 3), [1, 2, 3])
        self.assertEqual(
            sjtudlp.parse_pick_spec(" 1, 3-5, 3, latest ", 39),
            [1, 3, 4, 5, 39],
        )
        for spec in ("", "0", "40", "9-3", "3-40", "abc"):
            with self.subTest(spec=spec):
                with self.assertRaises(sjtudlp.SjtuError):
                    sjtudlp.parse_pick_spec(spec, 39)

    def test_view_specs(self) -> None:
        self.assertIsNone(sjtudlp.parse_view_spec("all"))
        self.assertEqual(sjtudlp.parse_view_spec("5,1,5"), [1, 5])
        for spec in ("", "0", "-1", "teacher", "1,all"):
            with self.subTest(spec=spec):
                with self.assertRaises(sjtudlp.SjtuError):
                    sjtudlp.parse_view_spec(spec)


class FormattingTests(unittest.TestCase):
    def test_duration_and_output_name(self) -> None:
        record = {
            "id": 137179,
            "subjName": "数学史",
            "courBeginTime": "2026-09-16 17:55:00",
            "courEndTime": "2026-09-16 18:50:00",
        }
        self.assertEqual(sjtudlp.recording_duration(record), 3300)
        self.assertEqual(sjtudlp.format_duration(3300), "55:00")
        self.assertEqual(sjtudlp.format_duration(3661), "1:01:01")
        self.assertEqual(sjtudlp.format_duration(None), "-")
        target = sjtudlp.build_output_path(Path("downloads"), record, 5)
        self.assertEqual(
            target.as_posix(),
            "downloads/数学史/2026-09-16_1755_137179_view5_PPT.mp4",
        )

    def test_safe_filename_removes_traversal_and_windows_reserved_chars(self) -> None:
        value = sjtudlp.safe_filename('../../CON:< >"|?*%x')
        for char in '<>:"/\\|?*%':
            self.assertNotIn(char, value)
        self.assertFalse(value.startswith(".."))
        self.assertEqual(sjtudlp.safe_filename("CON"), "_CON")
        self.assertEqual(sjtudlp.safe_filename("  ...  "), "未命名")
        self.assertNotIn("..", Path(sjtudlp.safe_filename("../../escape")).parts)

    def test_redaction_and_public_record_have_no_secrets(self) -> None:
        jwt = make_fake_jwt(int(time.time()) + 3600)
        text = (
            "failed https://live.sjtu.edu.cn/mnt/a.mp4?key=SUPERSECRET&x=1 "
            + jwt
        )
        cleaned = sjtudlp.redact_text(text, ("one-more-secret",))
        self.assertNotIn("SUPERSECRET", cleaned)
        self.assertNotIn(jwt, cleaned)
        self.assertIn("key=<redacted>", cleaned)
        record = {
            "id": 1,
            "subjName": "X",
            "courBeginTime": "2026-01-01 08:00:00",
            "courEndTime": "2026-01-01 08:50:00",
            "userIp": "10.0.0.1",
            "courseVodViewList": [{"url": "https://example.invalid/?key=x"}],
        }
        public = sjtudlp.public_recording(record, 1)
        self.assertEqual(public["durationSeconds"], 3000)
        self.assertNotIn("userIp", public)
        self.assertNotIn("https://", json.dumps(public))


class FakeClient(sjtudlp.ResourceClient):
    def __init__(self, responses: list[dict]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, object]] = []

    def get_json(self, path: str, params: object) -> dict:
        self.calls.append((path, params))
        return self.responses.pop(0)


class ResponseParsingTests(unittest.TestCase):
    def test_list_paginates_deduplicates_and_sorts_oldest_first(self) -> None:
        client = FakeClient(
            [
                {
                    "status": 200,
                    "data": {
                        "rowCount": 3,
                        "records": [
                            {
                                "id": 20,
                                "courBeginTime": "2026-09-02 10:00:00",
                                "subjName": "B",
                            },
                            {
                                "id": 10,
                                "courBeginTime": "2026-09-01 10:00:00",
                                "subjName": "A",
                            },
                        ],
                    },
                },
                {
                    "status": 200,
                    "data": {
                        "rowCount": 3,
                        "records": [
                            {
                                "id": 20,
                                "courBeginTime": "2026-09-02 10:00:00",
                                "subjName": "B",
                            },
                            {
                                "id": 30,
                                "courBeginTime": "2026-09-03 10:00:00",
                                "subjName": "C",
                            },
                        ],
                    },
                },
            ]
        )
        records = client.list_recordings(42)
        self.assertEqual([record["id"] for record in records], [10, 20, 30])
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(client.calls[0][0], "/v1/subject_vod_list_new")
        self.assertEqual(client.calls[1][0], "/v1/subject_vod_list_new")
        self.assertIn(("teclIds", "42"), client.calls[0][1])
        self.assertIn(("page.pageIndex", "2"), client.calls[1][1])

    def test_views_are_validated_sorted_and_have_no_invalid_urls(self) -> None:
        client = FakeClient(
            [
                {
                    "status": 200,
                    "data": {
                        "courseVodViewList": [
                            {
                                "viewNum": 5,
                                "url": "https://live.sjtu.edu.cn/b.mp4?key=x",
                                "vodTime": 100,
                            },
                            {
                                "viewNum": 1,
                                "url": "https://live.sjtu.edu.cn/a.mp4?key=y",
                                "vodTime": 99,
                            },
                            {"viewNum": 2, "url": "javascript:alert(1)"},
                            {"viewNum": 3, "url": ""},
                        ]
                    },
                }
            ]
        )
        views = client.fetch_views(123)
        self.assertEqual([view["viewNum"] for view in views], [1, 5])
        self.assertEqual(views[0]["vodTime"], 99)
        self.assertEqual(client.calls[0][0], "/v1/course_vod_urls_new")
        self.assertEqual(client.calls[0][1], [("courseId", "123")])


if __name__ == "__main__":
    unittest.main()
