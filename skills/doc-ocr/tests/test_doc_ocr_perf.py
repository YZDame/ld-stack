"""Unit tests for HTTP connection pooling, parallel asset downloads, and OCR CAS caching."""

from __future__ import annotations

import http.server
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from doc_ocr import cli, providers


class _MockServerHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    fail_once = True
    requests_seen = 0

    def do_GET(self) -> None:
        _MockServerHandler.requests_seen += 1
        if self.path == "/flaky" and _MockServerHandler.fail_once:
            _MockServerHandler.fail_once = False
            body = b'{"error":"busy"}'
            self.send_response(503)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path.startswith("/img/"):
            time.sleep(0.03)
            body = self.path.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


class DocOcrPerfTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockServerHandler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def test_pooled_http_retries_transient_503(self) -> None:
        _MockServerHandler.fail_once = True
        data = providers._json_request(f"http://127.0.0.1:{self.port}/flaky", method="GET")
        self.assertEqual(data, {"ok": True, "path": "/flaky"})

    def test_parallel_asset_downloads_preserve_order(self) -> None:
        base = f"http://127.0.0.1:{self.port}"
        records = [
            {
                "result": {
                    "layoutParsingResults": [
                        {
                            "markdown": {
                                "text": "# Page 1",
                                "images": {
                                    "images/a.png": f"{base}/img/a",
                                    "images/b.png": f"{base}/img/b",
                                    "images/c.png": f"{base}/img/c",
                                    "images/d.png": f"{base}/img/d",
                                },
                            },
                            "outputImages": {"layout": f"{base}/img/layout"},
                        }
                    ]
                }
            }
        ]
        markdown, assets = providers._parse_paddle_records(records)
        self.assertIn("<!-- page: 001 -->", markdown)
        self.assertEqual(
            [name for name, _ in assets],
            ["images/a.png", "images/b.png", "images/c.png", "images/d.png", "layout-p001.jpg"],
        )
        self.assertEqual(assets[2][1], b"/img/c")

    def test_cli_cas_cache_reuses_ocr_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            img = root / "board.png"
            img.write_bytes(b"fake-png-content")
            cache_dir = root / "cache"
            out_root = root / "projects"

            calls = 0

            class FakeProvider:
                name = "paddleocr"

                def available(self, config):
                    return True, "ok"

                def run(self, path, config):
                    nonlocal calls
                    calls += 1
                    return providers.ProviderResult(
                        markdown="<!-- page: 001 -->\n\nCached MD",
                        raw={"calls": calls},
                        metadata={"job_id": "j1"},
                        assets=[("imgs/fig.png", b"png")],
                    )

            with patch.dict(cli.PROVIDERS, {"paddleocr": FakeProvider()}):
                code1 = cli.main(
                    [
                        "run",
                        str(img),
                        "--backend",
                        "paddleocr",
                        "--project-id",
                        "demo",
                        "--output-root",
                        str(out_root),
                        "--cache-dir",
                        str(cache_dir),
                        "--allow-upload",
                    ]
                )
                code2 = cli.main(
                    [
                        "run",
                        str(img),
                        "--backend",
                        "paddleocr",
                        "--project-id",
                        "demo",
                        "--run-root",
                        str(out_root / "demo2"),
                        "--cache-dir",
                        str(cache_dir),
                        "--allow-upload",
                    ]
                )
            self.assertEqual(code1, 0)
            self.assertEqual(code2, 0)
            self.assertEqual(calls, 1)


if __name__ == "__main__":
    unittest.main()
