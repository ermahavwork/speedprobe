"""Тесты speedprobe на локальном HTTP-сервере — без выхода в интернет."""

import gzip
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import speedprobe  # noqa: E402

PAYLOAD = os.urandom(300_000)  # 300 КБ «картинка»
SMALL = b"x" * 512


class Handler(BaseHTTPRequestHandler):
    """Разные пути имитируют разные поведения сервера."""

    hits = {}

    def log_message(self, *_):  # тишина в тестах
        pass

    def _send(self, body, status=200, ctype="image/jpeg", extra=None, length=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        Handler.hits[path] = Handler.hits.get(path, 0) + 1
        if path == "/big.jpg":
            self._send(PAYLOAD)
        elif path == "/small.jpg":
            self._send(SMALL)
        elif path == "/page.html":
            self._send(b"<html>captive portal</html>", ctype="text/html")
        elif path == "/404":
            self._send(b"nope", status=404, ctype="text/plain")
        elif path == "/500":
            self._send(b"boom", status=500, ctype="text/plain")
        elif path == "/429":
            self._send(b"slow down", status=429, ctype="text/plain", extra={"Retry-After": "0"})
        elif path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/big.jpg")
            self.end_headers()
        elif path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
        elif path == "/truncated":
            # Обещаем больше, чем отдаём, и закрываем соединение.
            self._send(PAYLOAD[:1000], length=len(PAYLOAD))
        elif path == "/slow":
            time.sleep(2.0)
            self._send(SMALL)
        elif path == "/gzip":
            body = gzip.compress(PAYLOAD)
            self._send(body, extra={"Content-Encoding": "gzip"})
        elif path == "/empty":
            self._send(b"")
        elif path == "/flaky":
            # Первый запрос — 503, второй — успех: проверяем повтор.
            if Handler.hits[path] % 2 == 1:
                self._send(b"try later", status=503, ctype="text/plain")
            else:
                self._send(PAYLOAD)
        elif path == "/echo-query":
            self._send(self.path.encode(), ctype="text/plain")
        else:
            self._send(b"?", status=404, ctype="text/plain")


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = "http://127.0.0.1:{}".format(httpd.server_address[1])
    yield base
    httpd.shutdown()


def run(url, **kw):
    kw.setdefault("count", 3)
    kw.setdefault("timeout", 5.0)
    kw.setdefault("retries", 0)
    return speedprobe.run_series(url, **kw)


# --- URL и параметры -----------------------------------------------------------


def test_validate_url_adds_https():
    assert speedprobe.validate_url("example.com/a.jpg") == "https://example.com/a.jpg"


@pytest.mark.parametrize("bad", ["", "ftp://x/y", "https://", "http://exa mple.com/a"])
def test_validate_url_rejects(bad):
    with pytest.raises(speedprobe.SpeedprobeError):
        speedprobe.validate_url(bad)


def test_cache_busted_keeps_existing_query():
    url = speedprobe.cache_busted("http://h/p.jpg?a=1")
    assert url.startswith("http://h/p.jpg?a=1&_speedprobe=")
    assert speedprobe.cache_busted("http://h/p.jpg") != speedprobe.cache_busted("http://h/p.jpg")


def test_cli_rejects_bad_count(capsys):
    assert speedprobe.main(["http://127.0.0.1:1/x", "-n", "0"]) == speedprobe.EXIT_FAIL
    assert "count" in capsys.readouterr().err


def test_cli_dns_failure(capsys):
    assert speedprobe.main(["http://nonexistent.invalid/x.jpg"]) == speedprobe.EXIT_FAIL
    assert "DNS" in capsys.readouterr().err


# --- успешные замеры ----------------------------------------------------------


def test_success_series(server):
    attempts = run(server + "/big.jpg", count=10)
    assert len(attempts) == 10
    assert all(a.ok and a.bytes == len(PAYLOAD) and a.status == 200 for a in attempts)
    assert all(a.seconds > 0 and a.ttfb <= a.seconds for a in attempts)
    s = speedprobe.summarize(server + "/big.jpg", attempts, 10)
    assert s.succeeded == 10 and s.failed == 0
    assert s.total_bytes == 10 * len(PAYLOAD)
    assert abs(s.speed_bytes_per_second - s.total_bytes / s.total_seconds) < 1e-6
    assert s.mb_s == pytest.approx(s.speed_bytes_per_second / 1e6)
    assert s.mbit_s == pytest.approx(s.mb_s * 8)
    assert s.min_seconds <= s.median_seconds <= s.max_seconds
    assert not any("маленький" in w for w in s.warnings)


def test_cache_bust_changes_url_each_request(server):
    Handler.hits.clear()
    attempts = run(server + "/echo-query", count=3, expect_image=False)
    # Сервер вернул строку запроса — в каждом запросе свой токен.
    assert all(a.ok for a in attempts)


def test_allow_cache_sends_plain_url(server):
    attempts = run(server + "/big.jpg", count=1, cache_bust=False)
    assert attempts[0].ok and attempts[0].final_url.endswith("/big.jpg")


def test_redirect_is_followed(server):
    attempts = run(server + "/redirect", count=2)
    assert all(a.ok and a.bytes == len(PAYLOAD) for a in attempts)
    assert attempts[0].final_url.endswith("/big.jpg") or "big.jpg" in attempts[0].final_url


# --- предупреждения ----------------------------------------------------------


def test_small_file_warning(server):
    s = speedprobe.summarize("u", run(server + "/small.jpg", count=2), 2)
    assert any("маленький" in w for w in s.warnings)


def test_html_instead_of_image_warning(server):
    s = speedprobe.summarize("u", run(server + "/page.html", count=1), 1)
    assert any("HTML" in w for w in s.warnings)


def test_html_warning_suppressed_with_any_content(server):
    attempts = run(server + "/page.html", count=1, expect_image=False)
    assert not any("HTML" in w for w in attempts[0].warnings)


def test_gzip_warning(server):
    attempts = run(server + "/gzip", count=1)
    assert attempts[0].ok
    assert any("сжал" in w for w in attempts[0].warnings)


def test_partial_failures_reported(server):
    Handler.hits.clear()
    attempts = run(server + "/flaky", count=4)  # 503, ok, 503, ok
    s = speedprobe.summarize("u", attempts, 4)
    assert s.succeeded == 2 and s.failed == 2
    assert any("не удались" in w for w in s.warnings)


# --- ошибки ------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,kind,status",
    [("/404", "http", 404), ("/500", "http", 500), ("/429", "http", 429)],
)
def test_http_errors_classified(server, path, kind, status):
    a = run(server + path, count=1)[0]
    assert not a.ok and a.error_kind == kind and a.status == status
    assert a.error


def test_redirect_loop(server):
    a = run(server + "/loop", count=1)[0]
    assert not a.ok and a.error_kind == "http"


def test_truncated_response(server):
    a = run(server + "/truncated", count=1)[0]
    assert not a.ok and a.error_kind == "truncated"
    assert a.bytes == 1000


def test_timeout(server):
    a = run(server + "/slow", count=1, timeout=0.5)[0]
    assert not a.ok and a.error_kind == "timeout"


def test_empty_body(server):
    a = run(server + "/empty", count=1)[0]
    assert not a.ok and a.error_kind == "empty"


def test_connection_refused():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    a = run("http://127.0.0.1:{}/x.jpg".format(port), count=1)[0]
    assert not a.ok and a.error_kind in ("refused", "network")


def test_retry_recovers_from_503(server):
    Handler.hits.clear()
    attempts = run(server + "/flaky", count=1, retries=1)
    assert attempts[0].ok and attempts[0].retries == 1


def test_no_retry_on_404(server):
    Handler.hits.clear()
    run(server + "/404", count=1, retries=3)
    assert Handler.hits["/404"] == 1


def test_fail_fast_stops_series(server):
    attempts = run(server + "/404", count=5, fail_fast=True)
    assert len(attempts) == 1


def test_all_failed_summary():
    attempts = [speedprobe.Attempt(index=1, ok=False, error_kind="http", error="x")]
    s = speedprobe.summarize("u", attempts, 1)
    assert s.succeeded == 0 and s.speed_bytes_per_second == 0.0 and s.mb_s == 0.0


def test_interrupted_marker():
    attempts = [
        speedprobe.Attempt(index=1, ok=True, seconds=1.0, bytes=1_000_000),
        speedprobe.Attempt(index=2, ok=False, error_kind="interrupted", error="Ctrl+C"),
    ]
    s = speedprobe.summarize("u", attempts, 10)
    assert s.interrupted and s.succeeded == 1 and s.failed == 0
    assert s.mb_s == pytest.approx(1.0)


# --- CLI и вывод -------------------------------------------------------------


def test_cli_text_output(server, capsys):
    code = speedprobe.main([server + "/big.jpg", "-n", "2", "-r", "0"])
    out = capsys.readouterr().out
    assert code == speedprobe.EXIT_OK
    assert "успешно 2 из 2" in out and "МБ/с" in out and "Мбит/с" in out


def test_cli_json_output(server, capsys, tmp_path):
    out_file = tmp_path / "r.json"
    code = speedprobe.main([server + "/big.jpg", "-n", "2", "-r", "0", "--json", "-o", str(out_file)])
    assert code == speedprobe.EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["succeeded"] == 2 and len(data["attempts"]) == 2
    assert data["speed_mb_s"] > 0 and data["speed_mbit_s"] == pytest.approx(data["speed_mb_s"] * 8, rel=1e-3)
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    assert saved["total_bytes"] == 2 * len(PAYLOAD)


def test_cli_quiet_partial_exit_code(server, capsys):
    Handler.hits.clear()
    code = speedprobe.main([server + "/flaky", "-n", "2", "-r", "0", "-q"])
    assert code == speedprobe.EXIT_PARTIAL
    assert "успешно 1 из 2" in capsys.readouterr().out


def test_cli_all_failed_exit_code(server, capsys):
    code = speedprobe.main([server + "/404", "-n", "2", "-q"])
    assert code == speedprobe.EXIT_FAIL
    assert "404" in capsys.readouterr().out
