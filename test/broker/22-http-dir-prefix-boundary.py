#!/usr/bin/env python3
"""Directory confinement for the websocket and HTTP API file servers.

The checks below fail while a resolved path that only shares the directory
string as a prefix is opened and returned. They pass once that request is
rejected before the file is read.

Build the broker with libwebsockets and a known HTTP API directory, then run:

  cmake -G Ninja -S . -B build/http-dir-prefix \
      -DWITH_WEBSOCKETS_BUILTIN=OFF -DWITH_DOCS=OFF -DWITH_LIB_CPP=OFF \
      -DWITH_TESTS=OFF \
      -DHTTP_API_DIR=/tmp/mosquitto-http-api-prefix-fixture
  cmake --build build/http-dir-prefix --target mosquitto
  BUILD_ROOT=build/http-dir-prefix python3 test/broker/22-http-dir-prefix-boundary.py
"""

import http.client
import os
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from mosq_test_helper import *

HTTP_API_DIR = Path(
    os.environ.get("MOSQ_HTTP_API_DIR", "/tmp/mosquitto-http-api-prefix-fixture")
)

INSIDE = "INSIDE-MARKER-http-dir-prefix\n"
SIBLING = "SIBLING-MARKER-http-dir-prefix\n"
NEIGHBOR = "NEIGHBOR-MARKER-http-dir-prefix\n"
OUTSIDE = "OUTSIDE-MARKER-http-dir-prefix\n"
API_INSIDE = "API-INSIDE-MARKER-http-dir-prefix\n"
API_SIBLING = "API-SIBLING-MARKER-http-dir-prefix\n"
API_NEIGHBOR = "API-NEIGHBOR-MARKER-http-dir-prefix\n"
API_OUTSIDE = "API-OUTSIDE-MARKER-http-dir-prefix\n"

BROKER = Path(mosq_test.get_build_root(), "src", mosq_test.get_build_type(), "mosquitto")


class Failure(Exception):
    pass


def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def write_file(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def snapshot(root):
    found = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for name in dirnames:
            path = current / name
            if path.is_symlink():
                found[str(path)] = os.readlink(path).encode()
        for name in filenames:
            path = current / name
            if path.is_symlink():
                found[str(path)] = os.readlink(path).encode()
            elif path.is_file():
                found[str(path)] = path.read_bytes()
    return found


def fetch(port, path):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        body = response.read()
        return response.status, body
    finally:
        conn.close()


def wait_for_log(log_path, needle, proc, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise Failure(f"broker exited {proc.returncode} before {needle!r}: {log_path.read_text(errors='replace')}")
        text = log_path.read_text(errors="replace")
        if needle in text:
            return text
        time.sleep(0.05)
    raise Failure(f"timed out waiting for {needle!r}: {log_path.read_text(errors='replace')}")


def start_broker(args, log_path):
    log_handle = open(log_path, "w+")
    env = os.environ.copy()
    proc = subprocess.Popen(
        [str(BROKER), "-v", *args],
        stdout=subprocess.DEVNULL,
        stderr=log_handle,
        env=env,
    )
    return proc, log_handle


def stop_broker(proc, log_handle):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    log_handle.close()


def assert_denied(port, path, forbidden_body, label):
    status, body = fetch(port, path)
    text = body.decode("utf-8", errors="replace")
    if status == 200 or forbidden_body.encode() in body:
        raise Failure(
            f"{label}: {path} returned status {status} body {text!r}; "
            f"the file outside http_dir must not be served"
        )
    if status not in (403, 404):
        raise Failure(f"{label}: {path} returned status {status} body {text!r}")


def assert_served(port, path, expect, label):
    status, body = fetch(port, path)
    text = body.decode("utf-8", errors="replace")
    if status != 200 or body != expect.encode():
        raise Failure(f"{label}: {path} returned status {status} body {text!r}")


def prepare_tree(root):
    serve = root / "wwwserve"
    write_file(serve / "index.html", INSIDE)
    write_file(serve / "sub" / "plain.txt", "plain-inside\n")
    write_file(root / "wwwserve-backup" / "secret.txt", SIBLING)
    write_file(root / "wwwserve.conf", NEIGHBOR)
    write_file(root / "outside" / "secret.txt", OUTSIDE)
    os.symlink(serve / "index.html", serve / "link-inside")
    os.symlink(root / "wwwserve-backup" / "secret.txt", serve / "link-sibling")
    os.symlink(root / "wwwserve.conf", serve / "link-neighbor")
    os.symlink(root / "outside" / "secret.txt", serve / "link-outside")
    os.symlink(root / "wwwserve-backup", serve / "dir-sibling")
    return serve


def run_configured_listeners(root, serve):
    mqtt_port = free_port()
    ws_port = free_port()
    api_port = free_port()
    conf = root / "broker.conf"
    conf.write_text(
        "\n".join([
            "allow_anonymous false",
            f"listener {mqtt_port} 127.0.0.1",
            "protocol mqtt",
            f"listener {ws_port} 127.0.0.1",
            "protocol websockets",
            f"http_dir {serve}",
            f"listener {api_port} 127.0.0.1",
            "protocol http_api",
            "listener_allow_anonymous true",
            f"http_dir {serve}",
            "",
        ])
    )
    log_path = root / "broker.log"
    proc, log_handle = start_broker(["-c", str(conf)], log_path)
    try:
        if "Opening websockets listen socket" not in wait_for_log(log_path, "Opening websockets listen socket", proc):
            raise Failure(
                "this test needs the libwebsockets file server; "
                "rebuild with -DWITH_WEBSOCKETS_BUILTIN=OFF"
            )
        wait_for_log(log_path, "Opening http api listen socket", proc)
        before = snapshot(root)

        assert_served(ws_port, "/index.html", INSIDE, "websocket inside file")
        assert_served(ws_port, "/", INSIDE, "websocket directory index")
        assert_served(ws_port, "/link-inside", INSIDE, "websocket symlink inside directory")
        assert_served(ws_port, "/sub/plain.txt", "plain-inside\n", "websocket nested file")

        # No MQTT CONNECT and no HTTP credentials are sent. allow_anonymous is false.
        for path, marker in (
            ("/link-sibling", SIBLING),
            ("/link-sibling?unused=1", SIBLING),
            ("/link-neighbor", NEIGHBOR),
            ("/dir-sibling/secret.txt", SIBLING),
            ("/link-outside", OUTSIDE),
            ("/../wwwserve.conf", NEIGHBOR),
            ("/../wwwserve-backup/secret.txt", SIBLING),
            ("/%2e%2e/wwwserve-backup/secret.txt", SIBLING),
            ("/../outside/secret.txt", OUTSIDE),
            ("/../../../../../../etc/passwd", "root:"),
        ):
            assert_denied(ws_port, path, marker, "websocket")

        assert_served(api_port, "/index.html", INSIDE, "http_api inside file")
        for path, marker in (
            ("/link-sibling", SIBLING),
            ("/link-neighbor", NEIGHBOR),
            ("/dir-sibling/secret.txt", SIBLING),
            ("/link-outside", OUTSIDE),
            ("/../wwwserve.conf", NEIGHBOR),
            ("/../wwwserve-backup/secret.txt", SIBLING),
            ("/%2e%2e/wwwserve-backup/secret.txt", SIBLING),
            ("/../outside/secret.txt", OUTSIDE),
        ):
            assert_denied(api_port, path, marker, "http_api config")

        after = snapshot(root)
        for name, content in before.items():
            if name not in after or after[name] != content:
                raise Failure(f"request changed or removed {name}")
        extra = set(after) - set(before) - {str(log_path), str(conf)}
        if extra:
            raise Failure(f"request created files: {sorted(extra)}")
        return log
    finally:
        stop_broker(proc, log_handle)


def prepare_api_fixture():
    if HTTP_API_DIR.exists():
        shutil.rmtree(HTTP_API_DIR)
    sibling = HTTP_API_DIR.parent / (HTTP_API_DIR.name + "-backup")
    neighbor = HTTP_API_DIR.parent / (HTTP_API_DIR.name + ".conf")
    outside = HTTP_API_DIR.parent / (HTTP_API_DIR.name + "-outside")
    if sibling.exists():
        shutil.rmtree(sibling)
    if outside.exists():
        shutil.rmtree(outside)
    if neighbor.exists():
        neighbor.unlink()
    write_file(HTTP_API_DIR / "index.html", API_INSIDE)
    write_file(sibling / "secret.txt", API_SIBLING)
    write_file(neighbor, API_NEIGHBOR)
    write_file(outside / "secret.txt", API_OUTSIDE)
    os.symlink(sibling / "secret.txt", HTTP_API_DIR / "link-sibling")
    os.symlink(neighbor, HTTP_API_DIR / "link-neighbor")
    os.symlink(outside / "secret.txt", HTTP_API_DIR / "link-outside")
    return sibling, neighbor, outside


def cleanup_api_fixture(sibling, neighbor, outside):
    shutil.rmtree(HTTP_API_DIR, ignore_errors=True)
    shutil.rmtree(sibling, ignore_errors=True)
    shutil.rmtree(outside, ignore_errors=True)
    if neighbor.exists():
        neighbor.unlink()


def run_local_http_api():
    sibling, neighbor, outside = prepare_api_fixture()
    log_path = HTTP_API_DIR.parent / "local-http-api.log"
    proc, log_handle = start_broker([], log_path)
    try:
        wait_for_log(log_path, "Opening http api listen socket on port 9883", proc)
        log = log_path.read_text(errors="replace")
        marker = "Using http_dir "
        if marker not in log:
            raise Failure(
                "local-only HTTP API did not report http_dir. Rebuild with "
                f"-DHTTP_API_DIR={HTTP_API_DIR} so the compile-time directory "
                "is covered. Log:\n" + log
            )
        reported = log.split(marker, 1)[1].splitlines()[0].strip()
        if os.path.realpath(reported) != str(HTTP_API_DIR):
            raise Failure(
                f"broker http_dir is {reported}, expected {HTTP_API_DIR}. "
                f"Rebuild with -DHTTP_API_DIR={HTTP_API_DIR}"
            )
        before = {
            str(neighbor): neighbor.read_bytes(),
            str(sibling / "secret.txt"): (sibling / "secret.txt").read_bytes(),
            str(outside / "secret.txt"): (outside / "secret.txt").read_bytes(),
        }
        assert_served(9883, "/index.html", API_INSIDE, "local http_api inside file")
        neighbor_name = neighbor.name
        sibling_name = sibling.name
        outside_name = outside.name
        for path, marker_text in (
            (f"/../{neighbor_name}", API_NEIGHBOR),
            (f"/../{sibling_name}/secret.txt", API_SIBLING),
            (f"/%2e%2e/{sibling_name}/secret.txt", API_SIBLING),
            ("/link-sibling", API_SIBLING),
            ("/link-neighbor", API_NEIGHBOR),
            ("/link-outside", API_OUTSIDE),
            (f"/../{outside_name}/secret.txt", API_OUTSIDE),
        ):
            assert_denied(9883, path, marker_text, "local http_api")
        for name, content in before.items():
            if Path(name).read_bytes() != content:
                raise Failure(f"local http_api request changed {name}")
    finally:
        stop_broker(proc, log_handle)
        cleanup_api_fixture(sibling, neighbor, outside)


def main():
    if not BROKER.is_file():
        raise Failure(f"broker binary not found at {BROKER}")
    root = Path(tempfile.mkdtemp(prefix="mosq-http-dir-prefix-"))
    try:
        serve = prepare_tree(root)
        run_configured_listeners(root, serve)
        run_local_http_api()
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    try:
        main()
    except Failure as exc:
        print(f"FAIL: {exc}")
        raise SystemExit(1)
