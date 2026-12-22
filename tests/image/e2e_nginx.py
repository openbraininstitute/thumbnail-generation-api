"""End-to-end check of the image: nginx cache + granian app, against a fake entitycore.

``make e2e``. Runs the image as ECS does (read-only root, BASE_PATH) and checks over HTTP: a hit
asks entitycore for access and downloads nothing, a caller without access never gets a stored
image, errors are never stored, CORS per origin, concurrent misses draw once.
"""

import hashlib
import http.client
import json
import socket
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

IMAGE = sys.argv[1] if len(sys.argv) > 1 else "thumbnail-generation-api:local"
BASE = "/api/thumbnail-generation"
ENTITY, ASSET = "00000000-0000-0000-0000-00000000e001", "00000000-0000-0000-0000-00000000a001"
SWC = (Path(__file__).parent.parent / "fixtures/data/morphology.swc").read_bytes()
MEMBER, OUTSIDER = "Bearer member", "Bearer outsider"
ALLOWED_ORIGIN = "http://localhost:3000"
ANSWER_SECONDS = 5


STORAGE_PORT = [0]  # the fake's port, set once it listens (it serves storage too)


class Entitycore:
    """What the fake entitycore counts, and the digest of its one file."""

    metadata = 0
    downloads = 0
    down = False
    storage_seconds = 0.3  # slow, so concurrent misses overlap
    digest = hashlib.sha256(SWC).hexdigest()
    lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    """entitycore's asset routes, readable by MEMBER only (others get 404, as entitycore does)."""

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the base's name
        """Quiet."""

    def _send(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        if Entitycore.down:
            status, body, headers = 503, b"", None
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        """Asset metadata, download redirect, and the stored file."""
        asset_path = f"/cell-morphology/{ENTITY}/assets/{ASSET}"
        member = self.headers.get("Authorization") == MEMBER
        if self.path == asset_path:
            with Entitycore.lock:
                Entitycore.metadata += 1
            if not member:
                return self._send(404, b'{"error_code":"ENTITY_NOT_FOUND"}')
            row = {
                "id": ASSET,
                "content_type": "application/swc",
                "size": len(SWC),
                "sha256_digest": Entitycore.digest,
                "status": "created",
                "path": "m.swc",
            }
            return self._send(200, json.dumps(row).encode(), {"Content-Type": "application/json"})
        if self.path == f"{asset_path}/download":
            if not member:
                return self._send(404)
            location = (
                f"http://host.docker.internal:{STORAGE_PORT[0]}/storage/m.swc?X-Signature=abc"
            )
            return self._send(307, headers={"Location": location})
        if self.path.startswith("/storage/m.swc"):
            with Entitycore.lock:
                Entitycore.downloads += 1
            time.sleep(Entitycore.storage_seconds)
            return self._send(200, SWC)
        return self._send(404)


def docker_logs(name: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", "logs", name], capture_output=True, text=True, check=False)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


RAW_HEADERS: list[tuple[str, str]] = []  # of the last response, duplicates kept


def get(port: int, path: str, **headers: str) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    connection.request("GET", path, headers={k.replace("_", "-"): v for k, v in headers.items()})
    response = connection.getresponse()
    body = response.read()
    connection.close()
    RAW_HEADERS[:] = [(k.lower(), v) for k, v in response.getheaders()]
    return response.status, dict(RAW_HEADERS), body


failures: list[str] = []


def check(name: str, condition: bool, detail: object = "") -> None:  # noqa: FBT001
    print(f"{'ok  ' if condition else 'FAIL'} {name}{'' if condition else f'  ({detail})'}")
    if not condition:
        failures.append(name)


def main() -> int:
    fake = ThreadingHTTPServer(("0.0.0.0", 0), Handler)  # noqa: S104 - the container reaches it
    STORAGE_PORT[0] = fake.server_port
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    port = free_port()
    name = f"thumb-e2e-{port}"
    volumes = ["/tmp", "/var/cache/nginx", "/var/lib/nginx", "/var/run", "/var/cache/fontconfig"]
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--read-only",
            # As ECS mounts them: root-owned, 0755 (entrypoint.sh opens /tmp to the app).
            *[arg for v in volumes for arg in ("--tmpfs", f"{v}:mode=0755")],
            "--add-host=host.docker.internal:host-gateway",
            "-p",
            f"127.0.0.1:{port}:80",
            "-e",
            f"BASE_PATH={BASE}",
            "-e",
            f"ENTITY_CORE_URI=http://host.docker.internal:{fake.server_port}",
            "-e",
            f'WHITELISTED_CORS_URLS=["{ALLOWED_ORIGIN}"]',
            "-e",
            "CORS_ORIGIN_REGEX=http://(localhost|127[.]0[.]0[.]1)(:[0-9]+)?",  # local value
            "-e",
            f"RENDER_ANSWER_SECONDS={ANSWER_SECONDS}",
            IMAGE,
        ],
        check=True,
        capture_output=True,
    )
    try:
        for _ in range(60):
            try:
                if get(port, f"{BASE}/health")[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(0.5)
        run(port, name)
        lines = docker_logs(name).stdout
        nginx_lines = [
            json.loads(line) for line in lines.splitlines() if '"logger":"nginx"' in line
        ]
        check(
            "nginx logs JSON lines with the request id and the cache status",
            bool(nginx_lines)
            and all(line["request_id"] for line in nginx_lines)
            and {"HIT", "MISS"} <= {line["cache"] for line in nginx_lines},
            nginx_lines[-1:],
        )
        hits = [line for line in nginx_lines if line["cache"] == "HIT"]
        check(
            "nginx logs the access check's time on every hit",
            bool(hits) and all(float(line["access_rt"]) >= 0 for line in hits),
            hits[-1:],
        )
    finally:
        if failures:
            logs = docker_logs(name)
            print(logs.stdout[-4000:], logs.stderr[-4000:])
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        fake.shutdown()
    print(f"\n{len(failures)} failed" if failures else "\nall checks passed")
    return 1 if failures else 0


def cors_checks(port: int, preview: str) -> None:
    """CORS, as a browser asks: the preflight with its request headers, then the image."""

    # With request headers, as a browser sends them: a non-simple header must be allowed too.
    def preflight(origin: str, headers: str) -> http.client.HTTPResponse:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        connection.request(
            "OPTIONS",
            preview,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": headers,
            },
        )
        response = connection.getresponse()
        response.read()
        return response

    asked = "authorization,content-type,virtual-lab-id,project-id"
    answer = preflight(ALLOWED_ORIGIN, asked)
    allowed = (answer.getheader("Access-Control-Allow-Headers") or "").lower()
    check(
        "preflight as core-web-app sends it (Authorization, Content-Type, project-id): allowed",
        answer.status == 204
        and answer.getheader("Access-Control-Allow-Origin") == ALLOWED_ORIGIN
        and all(name in allowed for name in asked.split(",")),
        (answer.status, allowed),
    )
    other_port = preflight("http://localhost:5173", asked)
    check(
        "preflight from another localhost port (5173): allowed",
        other_port.getheader("Access-Control-Allow-Origin") == "http://localhost:5173",
        other_port.getheader("Access-Control-Allow-Origin"),
    )
    evil = preflight("http://localhost.evil.test", asked)
    check(
        "preflight from a lookalike origin: no CORS header",
        evil.getheader("Access-Control-Allow-Origin") is None,
        evil.getheader("Access-Control-Allow-Origin"),
    )
    _, headers, _ = get(port, preview, Authorization=MEMBER, Origin="http://localhost:5173")
    check(
        "an image for another localhost port gets that origin back",
        headers.get("access-control-allow-origin") == "http://localhost:5173",
        headers.get("access-control-allow-origin"),
    )


def run(port: int, name: str) -> None:
    query = f"entity_id={ENTITY}&asset_id={ASSET}&dpi=100&format=webp"
    preview = f"{BASE}/core/cell-morphology/preview?{query}"
    status, headers, _ = get(port, f"{BASE}/health")
    check(
        "health answers through nginx under BASE_PATH",
        status == 200 and headers.get("server") == "nginx",
        (status, headers.get("server")),
    )

    status, headers, body = get(port, preview)
    check(
        "no token: 401 problem from the app, cache not read",
        status == 401 and json.loads(body)["code"] == "UNAUTHENTICATED",
        (status, body[:80]),
    )

    status, headers, body = get(port, preview, Authorization=OUTSIDER)
    check("outsider on a miss: entitycore refuses, 404", status == 404, status)

    metadata = Entitycore.metadata
    status, headers, first = get(port, preview, Authorization=MEMBER)
    check(
        "a miss reads the metadata once: the route uses the check's plan",
        Entitycore.metadata == metadata + 1,
        Entitycore.metadata - metadata,
    )
    check(
        "member after the refusal: 200 from a MISS (the 404 was not stored)",
        status == 200
        and headers.get("content-type") == "image/webp"
        and headers.get("x-cache") == "MISS",
        (status, headers),
    )
    check(
        "browser caching headers",
        headers.get("cache-control") == "private, max-age=86400, stale-while-revalidate=2592000"
        and headers.get("etag", "").startswith('"'),
        headers,
    )
    timing = headers.get("server-timing", "")
    check(
        "a miss carries the app's phases in Server-Timing",
        all(f"{name};dur=" in timing for name in ("download", "render", "app"))
        and 'cache;desc="MISS"' in timing,
        timing,
    )
    etag = headers.get("etag", "")
    check("one download for the miss", Entitycore.downloads == 1, Entitycore.downloads)

    metadata = Entitycore.metadata
    status, headers, again = get(port, preview, Authorization=MEMBER)
    check(
        "member again: HIT, same bytes",
        status == 200 and headers.get("x-cache") == "HIT" and again == first,
        (status, headers.get("x-cache")),
    )
    check(
        "a hit asks entitycore for access once (metadata) and downloads nothing",
        (Entitycore.metadata, Entitycore.downloads) == (metadata + 1, 1),
        (Entitycore.metadata - metadata, Entitycore.downloads),
    )
    check(
        "a hit says HIT in Server-Timing, not the miss's old times",
        headers.get("server-timing") == 'cache;desc="HIT"',
        headers.get("server-timing"),
    )
    names = [k for k, _ in RAW_HEADERS]
    check(
        "a hit has one Cache-Control, one Content-Type, one ETag",
        all(names.count(n) == 1 for n in ("cache-control", "content-type", "etag")),
        RAW_HEADERS,
    )

    shuffled = f"format=webp&dpi=100&asset_id={ASSET}&entity_id={ENTITY}&x=1"
    reordered = f"{BASE}/core/cell-morphology/preview?{shuffled}"
    status, headers, body = get(port, reordered, Authorization=MEMBER)
    check(
        "other parameter order and an unknown parameter: same entry, HIT",
        headers.get("x-cache") == "HIT" and body == first,
        headers.get("x-cache"),
    )

    status, headers, body = get(port, preview, Authorization=MEMBER, If_None_Match=etag)
    check("current browser copy: 304, empty", status == 304 and body == b"", status)

    _, headers, _ = get(port, preview, Authorization=MEMBER, Origin=ALLOWED_ORIGIN)
    check(
        "allowed origin gets its own origin on a cached image",
        headers.get("access-control-allow-origin") == ALLOWED_ORIGIN,
        headers.get("access-control-allow-origin"),
    )
    _, headers, _ = get(port, preview, Authorization=MEMBER, Origin="http://evil.test")
    check(
        "other origin gets no CORS header",
        "access-control-allow-origin" not in headers,
        headers.get("access-control-allow-origin"),
    )
    status, headers, _ = get(port, preview, Origin=ALLOWED_ORIGIN)
    check(
        "401 for no token still has CORS for the allowed origin",
        status == 401 and headers.get("access-control-allow-origin") == ALLOWED_ORIGIN,
        (status, headers.get("access-control-allow-origin")),
    )

    cors_checks(port, preview)

    burst = preview.replace("dpi=100", "dpi=150")
    downloads = Entitycore.downloads
    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(lambda _: get(port, burst, Authorization=MEMBER), range(8)))
    check(
        "8 concurrent misses: all 200, same image",
        all(r[0] == 200 for r in results) and len({r[2] for r in results}) == 1,
        [r[0] for r in results],
    )
    check(
        "8 concurrent misses: one download (cache lock)",
        Entitycore.downloads == downloads + 1,
        Entitycore.downloads - downloads,
    )

    access_checks(port, preview, first)
    slow_images_check(port, preview)
    app_down_check(port, name, preview)


def access_checks(port: int, preview: str, image: bytes) -> None:
    for who, token in (("an outsider", OUTSIDER), ("a made-up token", "Bearer junk")):
        status, headers, body = get(port, preview, Authorization=token, Origin=ALLOWED_ORIGIN)
        check(
            f"cached image, {who}: the app's 404 problem, not the image",
            status == 404
            and json.loads(body)["code"] == "ASSET_NOT_FOUND"
            and headers.get("content-type") == "application/problem+json"
            and "x-cache" not in headers
            and headers.get("access-control-allow-origin") == ALLOWED_ORIGIN,
            (status, headers.get("x-cache"), body[:80]),
        )
    status, headers, body = get(port, preview)
    check(
        "cached image, no token: 401 problem with one WWW-Authenticate",
        status == 401
        and json.loads(body)["code"] == "UNAUTHENTICATED"
        and [k for k, _ in RAW_HEADERS].count("www-authenticate") == 1,
        (status, RAW_HEADERS),
    )

    other = "00000000-0000-0000-0000-00000000e002"
    status, headers, _ = get(port, f"{preview}&entity_id={other}", Authorization=MEMBER)
    check(
        "a repeated parameter: the app's reading decides, no stored image of the other reading",
        status == 404 and "x-cache" not in headers,
        (status, headers.get("x-cache")),
    )

    status, _, _ = get(port, f"/_access{preview}", Authorization=MEMBER)
    check("a client cannot ask the gate itself: 404", status == 404, status)

    forged = preview.replace("dpi=100", "dpi=80")
    status, _, _ = get(port, forged, Authorization=MEMBER, X_Preview_Plan="not-a-plan")
    check("a client's X-Preview-Plan never reaches the app", status == 200, status)

    Entitycore.down = True
    metadata = Entitycore.metadata
    status, headers, body = get(port, preview, Authorization=MEMBER)
    Entitycore.down = False
    check(
        "entitycore down: no stored image, a 503 from nginx, entitycore asked once",
        status == 503
        and json.loads(body)["code"] == "SERVICE_UNAVAILABLE"
        and Entitycore.metadata == metadata + 1,
        (status, body[:80], Entitycore.metadata - metadata),
    )

    status, headers, body = get(port, preview, Authorization=MEMBER)
    check(
        "the member after all the refusals: still the HIT, same bytes",
        status == 200 and headers.get("x-cache") == "HIT" and body == image,
        (status, headers.get("x-cache")),
    )

    times = []
    for _ in range(100):
        started = time.perf_counter()
        get(port, preview, Authorization=MEMBER)
        times.append((time.perf_counter() - started) * 1000)
    print(f"info hit with its access check: median {statistics.median(times):.1f} ms (100 hits)")


def slow_images_check(port: int, preview: str) -> None:
    """Eight images slower than the answer time: each is drawn once, by the process asked first."""

    def ask_until_drawn(dpi: int) -> tuple[list[int], str | None]:
        path, statuses = preview.replace("dpi=100", f"dpi={dpi}"), []
        while len(statuses) < 20:
            status, _, _ = get(port, path, Authorization=MEMBER)
            statuses.append(status)
            if status != 409:
                break
            time.sleep(0.5)
        return statuses, get(port, path, Authorization=MEMBER)[1].get("x-cache")

    downloads, Entitycore.storage_seconds = Entitycore.downloads, ANSWER_SECONDS + 3
    try:
        with ThreadPoolExecutor(8) as pool:
            asked = list(pool.map(ask_until_drawn, range(200, 208)))
    finally:
        Entitycore.storage_seconds = 0.3
    check(
        "slow images: 409 to ask again, then the image, then a HIT",
        all(s[0] == 409 and s[-1] == 200 and cache == "HIT" for s, cache in asked),
        asked,
    )
    drawn = Entitycore.downloads - downloads
    check("slow images: each downloaded and drawn once", drawn == len(asked), drawn)


def app_down_check(port: int, name: str, preview: str) -> None:
    supervisorctl = [
        "docker",
        "exec",
        name,
        "supervisorctl",
        "-c",
        "/etc/supervisor/supervisord.conf",
    ]
    for process in ("app:0", "app:1"):
        subprocess.run([*supervisorctl, "stop", process], check=True, capture_output=True)
        dpis = range(210, 216) if process == "app:0" else range(220, 226)
        paths = [preview.replace("dpi=100", f"dpi={dpi}") for dpi in dpis]
        statuses = [get(port, path, Authorization=MEMBER)[0] for path in paths]
        subprocess.run([*supervisorctl, "start", process], check=True, capture_output=True)
        check(f"{process} down: the other process draws", statuses == [200] * 6, statuses)
        time.sleep(5)  # started: supervisor says so before the app listens
    subprocess.run([*supervisorctl, "stop", "app:*"], check=True, capture_output=True)
    try:
        status, headers, body = get(port, preview, Authorization=MEMBER, Origin=ALLOWED_ORIGIN)
    finally:
        subprocess.run([*supervisorctl, "start", "app:*"], check=True, capture_output=True)
    check(
        "app down: 503 problem with CORS and Retry-After, not nginx's HTML 500",
        status == 503
        and headers.get("content-type") == "application/problem+json"
        and json.loads(body)["status"] == 503
        and json.loads(body)["code"] == "SERVICE_UNAVAILABLE"
        and headers.get("access-control-allow-origin") == ALLOWED_ORIGIN
        and "retry-after" in headers
        and "x-cache" not in headers,
        (status, headers, body[:120]),
    )


if __name__ == "__main__":
    sys.exit(main())
