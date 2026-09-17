#!/usr/bin/env python3
"""speedprobe — замер скорости скачивания по HTTP(S) со своего компьютера.

Скрипт принимает адрес тяжёлого файла (например, картинки), последовательно
выполняет N запросов (по умолчанию 10), дожидается полного ответа на каждый,
считает среднее время запроса, объём скачанных данных и печатает скорость
в МБ/с (а также МиБ/с и Мбит/с).

Только стандартная библиотека Python 3.8+. Ничего ставить не нужно.

Примеры:
    python speedprobe.py https://example.com/big.jpg
    python speedprobe.py https://example.com/big.jpg -n 5 --timeout 15
    python speedprobe.py https://example.com/big.jpg --json > result.json
"""

from __future__ import annotations

import argparse
import http.client
import json
import platform
import random
import socket
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

__version__ = "1.0.0"

# Тяжёлая картинка по умолчанию (Wikimedia Commons, ~14,7 МБ, JPEG, стабильный CDN).
DEFAULT_URL = "https://upload.wikimedia.org/wikipedia/commons/3/3f/Fronalpstock_big.jpg"
DEFAULT_COUNT = 10
DEFAULT_TIMEOUT = 30.0
DEFAULT_CHUNK = 64 * 1024
DEFAULT_USER_AGENT = "speedprobe/{} (+https://github.com/ermahavwork/speedprobe)".format(__version__)

MB = 1_000_000  # мегабайт по СИ (так считают провайдеры и браузеры)
MIB = 1024 * 1024  # мебибайт (так показывают Windows и большинство утилит)
SMALL_RESPONSE_BYTES = 100_000  # меньше — точность замера низкая

EXIT_OK = 0
EXIT_PARTIAL = 1  # часть запросов упала, но статистика есть
EXIT_FAIL = 2  # ни одного успешного запроса или ошибка параметров


# ----------------------------------------------------------------------------
# Модель данных
# ----------------------------------------------------------------------------


@dataclass
class Attempt:
    """Результат одного запроса."""

    index: int
    ok: bool = False
    seconds: float = 0.0  # от отправки запроса до последнего байта
    ttfb: float = 0.0  # time to first byte: до получения заголовков ответа
    bytes: int = 0  # реально прочитано байт с провода
    status: Optional[int] = None
    content_length: Optional[int] = None
    content_type: str = ""
    content_encoding: str = ""
    final_url: str = ""
    error: str = ""
    error_kind: str = ""
    retries: int = 0
    warnings: List[str] = field(default_factory=list)

    @property
    def bytes_per_second(self) -> float:
        if self.seconds <= 0:
            return 0.0
        return self.bytes / self.seconds


@dataclass
class Summary:
    """Итоговая статистика по серии запросов."""

    url: str
    requested: int
    succeeded: int
    failed: int
    total_bytes: int
    total_seconds: float
    avg_seconds: float
    median_seconds: float
    min_seconds: float
    max_seconds: float
    stdev_seconds: float
    avg_ttfb: float
    avg_bytes: float
    speed_bytes_per_second: float  # сумма байт / сумма времени
    speed_mean_of_requests: float  # среднее из скоростей отдельных запросов
    warnings: List[str]
    interrupted: bool = False

    @property
    def mb_s(self) -> float:
        return self.speed_bytes_per_second / MB

    @property
    def mib_s(self) -> float:
        return self.speed_bytes_per_second / MIB

    @property
    def mbit_s(self) -> float:
        return self.speed_bytes_per_second * 8 / MB


# ----------------------------------------------------------------------------
# Вспомогательные функции
# ----------------------------------------------------------------------------


class SpeedprobeError(Exception):
    """Ошибка параметров или окружения, из-за которой замер невозможен."""


def validate_url(url: str) -> str:
    """Проверяет адрес до запуска замера. Возвращает нормализованный URL."""
    url = url.strip()
    if not url:
        raise SpeedprobeError("адрес пустой")
    if "://" not in url:
        # Пользователь дал 'example.com/big.jpg' — подставляем https.
        url = "https://" + url
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise SpeedprobeError("поддерживаются только http:// и https://, получено '{}://'".format(parsed.scheme))
    if not parsed.hostname:
        raise SpeedprobeError("в адресе нет имени хоста: {}".format(url))
    if any(ch.isspace() for ch in url):
        raise SpeedprobeError("адрес содержит пробелы: {}".format(url))
    return url


def resolve_host(url: str, timeout: float) -> str:
    """Разрешает DNS-имя до замера, чтобы отделить проблемы DNS от проблем канала."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    old = socket.getdefaulttimeout()
    socket.setdefaulttimeout(timeout)
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise SpeedprobeError("DNS не разрешил имя '{}': {} (проверьте адрес и подключение к сети)".format(host, exc)) from exc
    finally:
        socket.setdefaulttimeout(old)
    if not infos:
        raise SpeedprobeError("DNS вернул пустой ответ для '{}'".format(host))
    return infos[0][4][0]


def cache_busted(url: str) -> str:
    """Добавляет уникальный параметр, чтобы CDN/прокси/браузерный кеш не отдали старую копию."""
    parsed = urllib.parse.urlsplit(url)
    query = parsed.query
    token = "_speedprobe={}{}".format(int(time.time() * 1000), random.randint(1000, 9999))
    query = token if not query else query + "&" + token
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))


def build_opener(insecure: bool, no_proxy: bool) -> urllib.request.OpenerDirector:
    if insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    else:
        ctx = ssl.create_default_context()
    handlers: List[urllib.request.BaseHandler] = [urllib.request.HTTPSHandler(context=ctx)]
    if no_proxy:
        # Пустой словарь = игнорировать HTTP_PROXY/HTTPS_PROXY из окружения.
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def classify_exception(exc: BaseException) -> tuple:
    """Переводит исключение в (вид_ошибки, человеческое_описание)."""
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        hint = {
            401: "нужна авторизация",
            403: "доступ запрещён (защита от хотлинка или бот-фильтр — попробуйте другой --user-agent)",
            404: "файл не найден — проверьте адрес",
            429: "сервер ограничивает частоту запросов — увеличьте --interval",
        }.get(code)
        if code >= 500:
            hint = "ошибка на стороне сервера"
        if code in (301, 302, 303, 307, 308):
            hint = "зациклились редиректы"
        reason = "HTTP {} {}".format(code, exc.reason)
        return "http", reason + (" — " + hint if hint else "")
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            return "ssl", "сертификат не прошёл проверку: {} (осознанно можно отключить проверку через --insecure)".format(reason)
        if isinstance(reason, ssl.SSLError):
            return "ssl", "ошибка TLS: {}".format(reason)
        if isinstance(reason, socket.gaierror):
            return "dns", "DNS не разрешил имя: {}".format(reason)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return "timeout", "таймаут соединения"
        if isinstance(reason, ConnectionRefusedError):
            return "refused", "соединение отклонено (порт закрыт или сервис не запущен)"
        if isinstance(reason, OSError):
            return "network", "сетевая ошибка: {}".format(reason)
        return "network", "не удалось открыть адрес: {}".format(reason)
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout", "таймаут при чтении ответа"
    if isinstance(exc, http.client.IncompleteRead):
        return "truncated", "сервер оборвал передачу: получено {} байт".format(len(exc.partial))
    if isinstance(exc, (http.client.RemoteDisconnected, ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return "reset", "соединение разорвано удалённой стороной: {}".format(exc)
    if isinstance(exc, http.client.HTTPException):
        return "protocol", "ошибка HTTP-протокола: {}".format(exc)
    if isinstance(exc, ssl.SSLError):
        return "ssl", "ошибка TLS: {}".format(exc)
    if isinstance(exc, ValueError):
        return "url", "некорректный адрес: {}".format(exc)
    if isinstance(exc, OSError):
        return "network", "сетевая ошибка: {}".format(exc)
    return "unknown", "{}: {}".format(type(exc).__name__, exc)


def retry_after_seconds(exc: BaseException) -> Optional[float]:
    """Читает Retry-After из ответа 429/503, если он есть."""
    if isinstance(exc, urllib.error.HTTPError) and exc.headers is not None:
        value = exc.headers.get("Retry-After")
        if value:
            try:
                return float(value)
            except ValueError:
                return None
    return None


# ----------------------------------------------------------------------------
# Один запрос
# ----------------------------------------------------------------------------


def fetch_once(
    url: str,
    index: int,
    opener: urllib.request.OpenerDirector,
    timeout: float = DEFAULT_TIMEOUT,
    cache_bust: bool = True,
    user_agent: str = DEFAULT_USER_AGENT,
    chunk_size: int = DEFAULT_CHUNK,
    expect_image: bool = True,
) -> Attempt:
    """Скачивает файл полностью и замеряет время. Никогда не бросает исключения."""
    attempt = Attempt(index=index)
    target = cache_busted(url) if cache_bust else url
    headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
        # identity: просим не сжимать, чтобы байты на проводе = байты файла.
        "Accept-Encoding": "identity",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Connection": "close",
    }
    request = urllib.request.Request(target, headers=headers, method="GET")
    started = time.perf_counter()
    response = None
    received = 0
    try:
        response = opener.open(request, timeout=timeout)
        attempt.ttfb = time.perf_counter() - started
        attempt.status = getattr(response, "status", None) or response.getcode()
        attempt.final_url = response.geturl()
        attempt.content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip()
        attempt.content_encoding = (response.headers.get("Content-Encoding") or "").strip()
        length_header = response.headers.get("Content-Length")
        if length_header and length_header.isdigit():
            attempt.content_length = int(length_header)
        while True:
            chunk = response.read(chunk_size)
            if not chunk:
                break
            received += len(chunk)
        attempt.seconds = time.perf_counter() - started
        attempt.bytes = received
        attempt.ok = True
    except Exception as exc:  # noqa: BLE001 — сознательно ловим всё: замер не должен падать
        attempt.seconds = time.perf_counter() - started
        attempt.bytes = received
        if isinstance(exc, http.client.IncompleteRead):
            attempt.bytes = received + len(exc.partial)
        attempt.error_kind, attempt.error = classify_exception(exc)
        if isinstance(exc, urllib.error.HTTPError):
            attempt.status = exc.code
        attempt.ok = False
        attempt._retry_after = retry_after_seconds(exc)  # type: ignore[attr-defined]
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:  # noqa: BLE001
                pass

    if not attempt.ok:
        return attempt

    # Сервер обещал больше, чем отдал, и закрыл соединение: http.client при read(n)
    # не бросает IncompleteRead, а просто возвращает пустой чанк — ловим сами.
    if attempt.content_length is not None and attempt.bytes < attempt.content_length:
        attempt.ok = False
        attempt.error_kind = "truncated"
        attempt.error = "сервер оборвал передачу: получено {} из {} байт".format(attempt.bytes, attempt.content_length)
        return attempt
    # Дальше — проверки качества замера: не ошибки, а предупреждения.
    if attempt.content_length is not None and attempt.content_length != attempt.bytes:
        attempt.warnings.append("Content-Length {} не совпал с полученными {} байт".format(attempt.content_length, attempt.bytes))
    if attempt.bytes == 0:
        attempt.ok = False
        attempt.error_kind = "empty"
        attempt.error = "пустой ответ (0 байт) — скорость посчитать нельзя"
        return attempt
    if attempt.status == 206:
        attempt.warnings.append("сервер отдал частичное содержимое (206)")
    if attempt.content_encoding and attempt.content_encoding.lower() not in ("identity", ""):
        attempt.warnings.append("сервер сжал ответ ({}) — считаем байты на проводе, а не размер файла".format(attempt.content_encoding))
    if expect_image and attempt.content_type and not attempt.content_type.startswith("image/"):
        if attempt.content_type.startswith("text/html"):
            attempt.warnings.append(
                "вместо картинки пришла HTML-страница ({}) — возможно, страница ошибки, капча или портал авторизации Wi-Fi".format(
                    attempt.content_type
                )
            )
        elif attempt.content_type.startswith("text/"):
            attempt.warnings.append("ответ не картинка ({})".format(attempt.content_type))
    if attempt.bytes < SMALL_RESPONSE_BYTES:
        attempt.warnings.append("файл маленький ({} байт) — точность замера низкая, возьмите файл побольше".format(attempt.bytes))
    if attempt.final_url and cache_bust is False and attempt.final_url != url:
        attempt.warnings.append("был редирект на {}".format(attempt.final_url))
    return attempt


# ----------------------------------------------------------------------------
# Серия запросов и статистика
# ----------------------------------------------------------------------------


def run_series(
    url: str,
    count: int = DEFAULT_COUNT,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = 1,
    interval: float = 0.0,
    cache_bust: bool = True,
    insecure: bool = False,
    no_proxy: bool = False,
    user_agent: str = DEFAULT_USER_AGENT,
    chunk_size: int = DEFAULT_CHUNK,
    expect_image: bool = True,
    fail_fast: bool = False,
    on_attempt=None,
) -> List[Attempt]:
    """Выполняет count последовательных запросов. Ctrl+C останавливает серию, а не рушит её."""
    opener = build_opener(insecure=insecure, no_proxy=no_proxy)
    attempts: List[Attempt] = []
    try:
        for index in range(1, count + 1):
            attempt = None
            for retry in range(retries + 1):
                attempt = fetch_once(
                    url,
                    index,
                    opener,
                    timeout=timeout,
                    cache_bust=cache_bust,
                    user_agent=user_agent,
                    chunk_size=chunk_size,
                    expect_image=expect_image,
                )
                attempt.retries = retry
                if attempt.ok:
                    break
                # Повторять бессмысленно, если сервер прямо сказал «нет» или адрес неверный.
                if attempt.error_kind in ("url", "dns", "ssl") or attempt.status in (401, 403, 404, 410):
                    break
                if retry < retries:
                    wait = getattr(attempt, "_retry_after", None) or min(1.0 * (retry + 1), 5.0)
                    time.sleep(min(float(wait), 30.0))
            assert attempt is not None
            attempts.append(attempt)
            if on_attempt:
                on_attempt(attempt)
            if fail_fast and not attempt.ok:
                break
            if interval > 0 and index < count:
                time.sleep(interval)
    except KeyboardInterrupt:
        # Частичный результат полезнее, чем трейсбек.
        attempts.append(Attempt(index=len(attempts) + 1, ok=False, error_kind="interrupted", error="прервано пользователем (Ctrl+C)"))
    return attempts


def summarize(url: str, attempts: List[Attempt], requested: int) -> Summary:
    interrupted = any(a.error_kind == "interrupted" for a in attempts)
    real = [a for a in attempts if a.error_kind != "interrupted"]
    ok = [a for a in real if a.ok]
    times = [a.seconds for a in ok]
    total_bytes = sum(a.bytes for a in ok)
    total_seconds = sum(times)
    warnings: List[str] = []
    seen = set()
    for a in ok:
        for w in a.warnings:
            if w not in seen:
                seen.add(w)
                warnings.append(w)
    if ok:
        speed_per = [a.bytes_per_second for a in ok]
        summary = Summary(
            url=url,
            requested=requested,
            succeeded=len(ok),
            failed=len(real) - len(ok),
            total_bytes=total_bytes,
            total_seconds=total_seconds,
            avg_seconds=statistics.mean(times),
            median_seconds=statistics.median(times),
            min_seconds=min(times),
            max_seconds=max(times),
            stdev_seconds=statistics.stdev(times) if len(times) > 1 else 0.0,
            avg_ttfb=statistics.mean(a.ttfb for a in ok),
            avg_bytes=total_bytes / len(ok),
            speed_bytes_per_second=(total_bytes / total_seconds) if total_seconds > 0 else 0.0,
            speed_mean_of_requests=statistics.mean(speed_per),
            warnings=warnings,
            interrupted=interrupted,
        )
    else:
        summary = Summary(
            url=url,
            requested=requested,
            succeeded=0,
            failed=len(real),
            total_bytes=0,
            total_seconds=0.0,
            avg_seconds=0.0,
            median_seconds=0.0,
            min_seconds=0.0,
            max_seconds=0.0,
            stdev_seconds=0.0,
            avg_ttfb=0.0,
            avg_bytes=0.0,
            speed_bytes_per_second=0.0,
            speed_mean_of_requests=0.0,
            warnings=warnings,
            interrupted=interrupted,
        )
    if ok and len(times) > 1 and summary.stdev_seconds > summary.avg_seconds * 0.5:
        summary.warnings.append(
            "большой разброс времени между запросами (σ {:.2f} с при среднем {:.2f} с) — канал нестабилен или сервер троттлит".format(
                summary.stdev_seconds, summary.avg_seconds
            )
        )
    if ok and summary.failed:
        summary.warnings.append("{} из {} запросов не удались — скорость посчитана только по успешным".format(summary.failed, len(real)))
    return summary


# ----------------------------------------------------------------------------
# Вывод
# ----------------------------------------------------------------------------


def fmt_bytes(n: float) -> str:
    if n >= MB:
        return "{:.2f} МБ".format(n / MB)
    if n >= 1000:
        return "{:.1f} КБ".format(n / 1000)
    return "{} Б".format(int(n))


def fmt_int(n: int) -> str:
    return "{:,}".format(n).replace(",", " ")


def print_header(url: str, args: argparse.Namespace, ip: str) -> None:
    print("speedprobe {} — замер скорости скачивания".format(__version__))
    print("URL:          {}".format(url))
    print("Хост:         {}".format(ip))
    print(
        "Запросов:     {}, последовательно; таймаут {:g} с; повторов при сбое {}; кеш {}".format(
            args.count, args.timeout, args.retries, "обходится" if not args.allow_cache else "разрешён"
        )
    )
    print("Система:      Python {} на {} {}".format(platform.python_version(), platform.system(), platform.release()))
    print()
    print(" {:>2}  {:<8} {:>10} {:>9} {:>13} {:>9}".format("№", "статус", "время, с", "TTFB, с", "байт", "МБ/с"))


def print_attempt(a: Attempt) -> None:
    if a.ok:
        print(
            " {:>2}  {:<8} {:>10.3f} {:>9.3f} {:>13} {:>9.2f}".format(
                a.index, a.status, a.seconds, a.ttfb, fmt_int(a.bytes), a.bytes_per_second / MB
            )
            + ("  (повтор {})".format(a.retries) if a.retries else "")
        )
    else:
        print(" {:>2}  {:<8} {}".format(a.index, "ОШИБКА", a.error))
    sys.stdout.flush()


def print_summary(s: Summary) -> None:
    print()
    if s.interrupted:
        print("Прервано пользователем — ниже статистика по выполненным запросам.")
    print("Итог: успешно {} из {}".format(s.succeeded, s.requested))
    if s.succeeded == 0:
        print("Ни один запрос не завершился успешно — скорость не посчитана.")
    else:
        print(
            "Среднее время запроса:   {:.3f} с (медиана {:.3f}, мин {:.3f}, макс {:.3f}, σ {:.3f}); TTFB {:.3f} с".format(
                s.avg_seconds, s.median_seconds, s.min_seconds, s.max_seconds, s.stdev_seconds, s.avg_ttfb
            )
        )
        print(
            "Скачано всего:           {} ({} байт), по {} на запрос".format(
                fmt_bytes(s.total_bytes), fmt_int(s.total_bytes), fmt_bytes(s.avg_bytes)
            )
        )
        print("Скорость скачивания:     {:.2f} МБ/с  =  {:.2f} МиБ/с  =  {:.1f} Мбит/с".format(s.mb_s, s.mib_s, s.mbit_s))
        print("  (сумма байт / сумма времени; среднее по отдельным запросам: {:.2f} МБ/с)".format(s.speed_mean_of_requests / MB))
    for w in s.warnings:
        print("Внимание: {}".format(w))


def summary_to_dict(s: Summary, attempts: List[Attempt]) -> Dict[str, Any]:
    data = asdict(s)
    data.update(
        {
            "version": __version__,
            "speed_mb_s": round(s.mb_s, 4),
            "speed_mib_s": round(s.mib_s, 4),
            "speed_mbit_s": round(s.mbit_s, 3),
            "speed_mean_of_requests_mb_s": round(s.speed_mean_of_requests / MB, 4),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "attempts": [asdict(a) for a in attempts],
        }
    )
    return data


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="speedprobe",
        description="Замер скорости скачивания: N последовательных запросов к адресу, среднее время, объём и МБ/с.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("url", nargs="?", default=DEFAULT_URL, help="адрес тяжёлого файла (картинки)")
    p.add_argument("-n", "--count", type=int, default=DEFAULT_COUNT, help="сколько запросов выполнить")
    p.add_argument("-t", "--timeout", type=float, default=DEFAULT_TIMEOUT, help="таймаут одного запроса, секунд")
    p.add_argument("-r", "--retries", type=int, default=1, help="повторов одного запроса при временном сбое")
    p.add_argument("-i", "--interval", type=float, default=0.0, help="пауза между запросами, секунд")
    p.add_argument("--allow-cache", action="store_true", help="не обходить кеш (не добавлять уникальный параметр к URL)")
    p.add_argument("--insecure", action="store_true", help="не проверять TLS-сертификат (осознанно, для самоподписанных)")
    p.add_argument("--no-proxy", action="store_true", help="игнорировать HTTP_PROXY/HTTPS_PROXY из окружения")
    p.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="заголовок User-Agent")
    p.add_argument("--chunk-size", type=int, default=DEFAULT_CHUNK, help="размер буфера чтения, байт")
    p.add_argument("--any-content", action="store_true", help="не предупреждать, если ответ не картинка")
    p.add_argument("--fail-fast", action="store_true", help="остановиться после первого неудачного запроса")
    p.add_argument("--json", action="store_true", help="печатать результат в JSON вместо текста")
    p.add_argument("-o", "--out", metavar="FILE", help="сохранить результат в JSON-файл")
    p.add_argument("-q", "--quiet", action="store_true", help="печатать только итоговую строку со скоростью")
    p.add_argument("--version", action="version", version="speedprobe {}".format(__version__))
    return p


def validate_args(args: argparse.Namespace) -> None:
    if args.count < 1:
        raise SpeedprobeError("--count должен быть не меньше 1")
    if args.count > 1000:
        raise SpeedprobeError("--count больше 1000 — это не замер, а нагрузка на чужой сервер")
    if args.timeout <= 0:
        raise SpeedprobeError("--timeout должен быть больше 0")
    if args.retries < 0:
        raise SpeedprobeError("--retries не может быть отрицательным")
    if args.interval < 0:
        raise SpeedprobeError("--interval не может быть отрицательным")
    if args.chunk_size < 1024:
        raise SpeedprobeError("--chunk-size меньше 1024 байт замедлит чтение и исказит замер")


def configure_stdout() -> None:
    """Windows-консоль в cp1251/cp866 не печатает кириллицу — переключаем поток в UTF-8."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


def main(argv: Optional[List[str]] = None) -> int:
    configure_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        validate_args(args)
        url = validate_url(args.url)
        ip = resolve_host(url, timeout=min(args.timeout, 10.0))
    except SpeedprobeError as exc:
        print("Ошибка: {}".format(exc), file=sys.stderr)
        return EXIT_FAIL

    text_mode = not args.json and not args.quiet
    if text_mode:
        print_header(url, args, ip)

    attempts = run_series(
        url,
        count=args.count,
        timeout=args.timeout,
        retries=args.retries,
        interval=args.interval,
        cache_bust=not args.allow_cache,
        insecure=args.insecure,
        no_proxy=args.no_proxy,
        user_agent=args.user_agent,
        chunk_size=args.chunk_size,
        expect_image=not args.any_content,
        fail_fast=args.fail_fast,
        on_attempt=print_attempt if text_mode else None,
    )
    summary = summarize(url, attempts, requested=args.count)
    result = summary_to_dict(summary, attempts)

    if args.out:
        try:
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(result, fh, ensure_ascii=False, indent=2)
        except OSError as exc:
            print("Не удалось записать {}: {}".format(args.out, exc), file=sys.stderr)

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.quiet:
        if summary.succeeded:
            print(
                "{:.2f} МБ/с ({:.1f} Мбит/с), успешно {} из {}".format(summary.mb_s, summary.mbit_s, summary.succeeded, summary.requested)
            )
        else:
            print("ошибка: ни одного успешного запроса ({})".format(attempts[0].error if attempts else "нет попыток"))
    else:
        print_summary(summary)

    if summary.succeeded == 0:
        return EXIT_FAIL
    if summary.failed or summary.interrupted:
        return EXIT_PARTIAL
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
