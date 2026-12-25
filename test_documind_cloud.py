import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import documind_cloud
from documind_cloud import Documind, DocumindError, Rejected, StillWaiting, final_results

A, B = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
calls, answers = [], []


class Handler(BaseHTTPRequestHandler):
    def _any(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        calls.append((f"{self.command} {self.path}", body, dict(self.headers)))
        answer = answers.pop(0)
        if answer == "lost":
            return self.connection.close()
        status, body, *headers = answer
        raw = json.dumps(body).encode()
        self.send_response(status)
        for name, value in (headers[0] if headers else {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PUT = _any

    def log_message(self, *args):
        pass


def item(document_id, status):
    return {"document_id": document_id, "status": status}


def found(**fields):
    return 200, {"items": [{"needs_review": True, "is_reviewed": False, "is_rejected": False, "results": {"n": 1}, **fields}], "total": 1}


class Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.api = Documind("dm_x", f"http://127.0.0.1:{cls.server.server_port}/api/v1", timeout=5, extract_timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        calls.clear()
        answers.clear()
        patch = mock.patch.object(documind_cloud.time, "sleep")
        self.sleep = patch.start()
        self.addCleanup(patch.stop)

    def test_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            paths = [os.path.join(folder, name) for name in ("a.pdf", "b.pdf")]
            for path in paths:
                with open(path, "wb") as file:
                    file.write(b"%PDF\r\n\x00\xff")
            answers.append((200, [A, B]))
            self.assertEqual(self.api.upload(*paths), [A, B])
            answers.append((200, [A]))
            with self.assertRaisesRegex(DocumindError, "2 files and named 1"):
                self.api.upload(*paths)
        _, body, headers = calls[0]
        boundary = headers["Content-Type"].split("boundary=")[1].encode()
        parts = body.split(b"--" + boundary)
        self.assertEqual(len(parts), 4)
        self.assertIn(b'name="files"; filename="b.pdf"', parts[2])
        self.assertTrue(parts[2].endswith(b"\r\n\r\n%PDF\r\n\x00\xff\r\n"))
        self.assertEqual(headers["X-Api-Key"], "dm_x")

    def test_modes(self):
        for mode, expected in [("qwen-3-vl", {"model": "qwen-3-vl"}), ("vlm", {"extraction_mode": "vlm"}), ("advanced", {})]:
            answers.append((200, {"results": {}}))
            self.api.extract(A, mode, {"named_entities": {}}, review_threshold=85)
            self.assertEqual(json.loads(calls[-1][1]), {"schema": {"named_entities": {}}, "review_threshold": 85, **expected})
        for wrong in [lambda: self.api.extract(A, "gpt-5"), lambda: self.api.extract(A, "vlm", include_citations=True), lambda: self.api.extract("../credits", "vlm"), lambda: self.api.start_batch([], "vlm")]:
            with self.assertRaises(ValueError):
                wrong()
        self.assertEqual(len(calls), 3)

    def test_an_extraction_is_never_paid_twice(self):
        answers.append("lost")
        with self.assertRaisesRegex(DocumindError, "not sent again"):
            self.api.extract(A, "vlm")
        answers.append((500, {"detail": "Extraction failed"}))
        with self.assertRaises(DocumindError) as caught:
            self.api.extract(A, "vlm")
        self.assertEqual((caught.exception.status, len(calls)), (500, 2))
        answers.append(found(id=B))
        self.assertEqual(self.api.latest(A)["id"], B)
        self.assertEqual(calls[-1][0], f"GET /api/v1/data/extractions?document_id={A}&limit=1")

    def test_refused_and_reading_calls_are_repeated(self):
        answers.extend([(429, {"detail": "Rate limit exceeded"}, {"Retry-After": "7"}), (200, {"results": {}})])
        self.api.extract(A, "vlm")
        self.assertEqual(self.sleep.call_args.args, (7,))
        answers.extend(["lost", (503, {}), (200, {"available_credits": 750})])
        self.assertEqual(self.api.credits()["available_credits"], 750)
        answers.append((429, {}, {"Retry-After": "3600"}))
        with self.assertRaises(DocumindError):
            self.api.credits()

    def test_a_batch_with_a_failure_is_waited_for_to_the_end(self):
        answers.append((202, {"batch_id": B, "status": "pending"}))
        self.assertEqual(self.api.start_batch([A, B], "vlm", prompt="x"), B)
        self.assertEqual(json.loads(calls[0][1]), {"document_ids": [A, B], "extraction_request": {"prompt": "x", "extraction_mode": "vlm"}})
        early = {"status": "partial_failed", "items": [item(A, "failed"), item(B, "pending")]}
        answers.extend([(200, early), (200, {"status": "partial_failed", "items": [item(A, "failed"), item(B, "completed")]})])
        self.assertEqual(self.api.wait_for_batch(B)["items"][1]["status"], "completed")
        answers.append((200, early))
        with self.assertRaises(StillWaiting) as caught:
            self.api.wait_for_batch(B, max_wait=0)
        self.assertEqual(caught.exception.last, early)

    def test_reviews(self):
        answers.extend([(200, {"items": [], "total": 0}), found(), found(is_reviewed=True, reviewed_results={"n": 2})])
        self.assertEqual(final_results(self.api.wait_for_review(A)), {"n": 2})
        answers.append(found(is_reviewed=True, is_rejected=True, rejection_reason="Wrong file"))
        with self.assertRaisesRegex(Rejected, "Wrong file"):
            self.api.wait_for_review(A)
        answers.append(found(needs_review=False))
        self.assertEqual(final_results(self.api.wait_for_review(A)), {"n": 1})
        answers.extend([(200, {"status": "success"}), (200, {"is_rejected": True})])
        self.api.review(A, {"n": 3})
        self.api.reject(A, "Wrong file")
        self.assertEqual([(c[0], json.loads(c[1])) for c in calls[-2:]], [(f"PUT /api/v1/review/{A}", {"reviewed_results": {"n": 3}}), (f"POST /api/v1/review/{A}/reject", {"reason": "Wrong file"})])

    def test_lists_all_pages(self):
        answers.extend([(200, {"items": [1, 2], "total": 3}), (200, {"items": [3], "total": 3})])
        self.assertEqual(list(self.api.extractions(needs_review=True)), [1, 2, 3])
        self.assertEqual(calls[1][0], "GET /api/v1/data/extractions?limit=100&needs_review=true&skip=2")

    def test_errors(self):
        answers.append((402, {"detail": "Insufficient credits."}))
        with self.assertRaisesRegex(DocumindError, "402: Insufficient credits"):
            self.api.extract(A, "vlm")
        answers.append((422, {"detail": [{"loc": ["body", "document_ids"], "msg": "too short"}]}))
        with self.assertRaisesRegex(DocumindError, "body.document_ids: too short"):
            self.api.start_batch([A], "vlm")
        answers.append((302, {}, {"Location": "http://127.0.0.1:1/"}))
        with self.assertRaises(DocumindError) as caught:
            self.api.extract(A, "vlm")
        self.assertEqual(caught.exception.status, 302)
        with self.assertRaises(ValueError) as caught:
            Documind("dm_secret\n")
        self.assertNotIn("dm_secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
