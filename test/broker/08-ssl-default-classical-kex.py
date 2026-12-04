#!/usr/bin/env python3

# Spec for the default certificate listener key exchange.
#
# A listener with certfile and keyfile, and with tls_version and ciphers left
# unset, must not complete a handshake that uses a classical key exchange.
# TLS 1.2 ECDHE, finite-field DHE, and RSA key transport must be rejected, and
# so must TLS 1.3 when the client offers only a classical group (X25519,
# X448, P-256, P-384, or P-521). When the linked OpenSSL can name
# X25519MLKEM768, that same default listener must accept a client that offers
# only that group.
#
# These checks fail while the broker still negotiates classical key exchange.
# They pass once each default certificate listener requires TLS 1.3 and a
# hybrid group.

import os
import re
import selectors
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PLACEHOLDER_USER = "placeholder-user"
PLACEHOLDER_PASSWORD = "placeholder-password"
PLACEHOLDER_PAYLOAD = "placeholder-payload"
HYBRID_GROUP = "X25519MLKEM768"

CLASSICAL_TLS12 = (
    ("tls12-ecdhe", ["-tls1_2", "-cipher", "ECDHE-RSA-AES256-GCM-SHA384"]),
    ("tls12-dhe", ["-tls1_2", "-cipher", "DHE-RSA-AES256-GCM-SHA384"]),
    ("tls12-rsa", ["-tls1_2", "-cipher", "AES256-GCM-SHA384"]),
)
CLASSICAL_TLS13_GROUPS = ("X25519", "X448", "P-256", "P-384", "P-521")
HYBRID_MARKERS = ("MLKEM", "KYBER")


def mqtt_string(value):
    raw = value.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def mqtt_connect():
    body = b"\x00\x04MQTT" + bytes([4, 0xC2]) + struct.pack("!H", 30)
    body += mqtt_string("kex-test")
    body += mqtt_string(PLACEHOLDER_USER)
    body += mqtt_string(PLACEHOLDER_PASSWORD)
    if len(body) >= 128:
        raise RuntimeError("CONNECT packet is longer than the test encoder allows")
    return bytes([0x10, len(body)]) + body


def mqtt_publish():
    body = mqtt_string("devices/status") + PLACEHOLDER_PAYLOAD.encode("utf-8")
    if len(body) >= 128:
        raise RuntimeError("PUBLISH packet is longer than the test encoder allows")
    return bytes([0x30, len(body)]) + body


def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def broker_binary():
    override = os.environ.get("MOSQUITTO_BROKER")
    if override:
        path = Path(override)
        if not path.is_file():
            raise SystemExit(f"MOSQUITTO_BROKER is not a file: {path}")
        return path
    root = os.environ.get("BUILD_ROOT")
    candidates = []
    if root:
        candidates.append(Path(root) / "src" / "mosquitto")
        candidates.append(Path(root) / "src" / "RelWithDebInfo" / "mosquitto")
    repo = Path(__file__).resolve().parents[2]
    candidates.append(repo / "build" / "src" / "mosquitto")
    candidates.append(repo / "src" / "mosquitto")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise SystemExit("mosquitto binary not found; set BUILD_ROOT or MOSQUITTO_BROKER")


def broker_env(binary):
    env = os.environ.copy()
    build_root = binary.parent.parent
    prefix = os.pathsep.join([
        str(build_root / "libcommon"),
        str(build_root / "lib"),
        env.get("LD_LIBRARY_PATH", ""),
    ])
    env["LD_LIBRARY_PATH"] = prefix
    return env


def openssl_group_supported(name):
    try:
        proc = subprocess.run(
            ["openssl", "s_client", "-groups", name, "-connect", "127.0.0.1:1"],
            input=b"",
            capture_output=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        return True
    text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    return "cannot be set" not in text and f"group '{name}'" not in text


def parse_handshake(text):
    protocol = None
    cipher = None
    temp_key = None
    match = re.search(r"Protocol(?: version)?\s*:\s*(\S+)", text)
    if match:
        protocol = match.group(1)
    match = re.search(r"Ciphersuite:\s*(\S+)", text)
    if not match:
        match = re.search(r"Cipher\s*:\s*(\S+)", text)
    if not match:
        match = re.search(r"Cipher is\s+(\S+)", text)
    if match:
        cipher = match.group(1)
    match = re.search(r"(?:Server|Peer) Temp Key:\s*(.+)", text)
    if match:
        temp_key = match.group(1).strip()
    completed = cipher is not None and "Cipher is (NONE)" not in text
    return protocol, cipher, temp_key, completed


def is_hybrid(temp_key):
    if not temp_key:
        return False
    upper = temp_key.upper()
    return any(marker in upper for marker in HYBRID_MARKERS)


def handshake(endpoint, extra_args, send_mqtt):
    command = ["openssl", "s_client", "-brief"]
    if send_mqtt:
        # Keep the session open long enough to read the broker's CONNACK.
        command.append("-ign_eof")
    command.extend(endpoint)
    command.extend(extra_args)
    payload = mqtt_connect() + mqtt_publish() if send_mqtt else b""
    proc = subprocess.Popen(
        command,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    proc.stdin.write(payload)
    proc.stdin.close()
    stdout = b""
    stderr = b""
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    selector.register(proc.stderr, selectors.EVENT_READ)
    deadline = time.time() + 3
    while time.time() < deadline and selector.get_map():
        events = selector.select(timeout=max(0, deadline - time.time()))
        if not events and proc.poll() is not None:
            break
        for key, _ in events:
            chunk = os.read(key.fileobj.fileno(), 8192)
            if not chunk:
                selector.unregister(key.fileobj)
                continue
            if key.fileobj is proc.stdout:
                stdout += chunk
            else:
                stderr += chunk
        text_now = (stdout + stderr).decode("utf-8", "replace")
        _, _, _, completed = parse_handshake(text_now)
        if send_mqtt and b"\x20\x02\x00\x00" in stdout and completed:
            break
        if not send_mqtt and (completed or proc.poll() is not None):
            break
        if proc.poll() is not None and not selector.get_map():
            break
    if proc.poll() is None:
        proc.kill()
        proc.wait(timeout=2)
    text = (stdout + stderr).decode("utf-8", "replace")
    protocol, cipher, temp_key, completed = parse_handshake(text)
    return {
        "completed": completed,
        "protocol": protocol,
        "cipher": cipher,
        "temp_key": temp_key,
        "connack": b"\x20\x02\x00\x00" in stdout,
        "text": text,
    }


def wait_until_running(log_path, proc, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        text = log_path.read_text(errors="replace")
        if re.search(r"mosquitto version .+ running", text):
            return True
        time.sleep(0.05)
    return False


def main():
    binary = broker_binary()
    env = broker_env(binary)
    tcp_port = free_port()
    ws_port = free_port()
    failures = []
    skipped = []

    with tempfile.TemporaryDirectory(prefix="mosquitto-kex-") as tmp:
        tmp_path = Path(tmp)
        cert = tmp_path / "server.crt"
        key = tmp_path / "server.key"
        sock_path = tmp_path / "broker.sock"
        config_path = tmp_path / "mosquitto.conf"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048",
                "-keyout", str(key), "-out", str(cert),
                "-days", "1", "-nodes", "-subj", "/CN=localhost",
            ],
            check=True,
            capture_output=True,
        )
        os.chmod(key, 0o600)
        # tls_version and ciphers are intentionally omitted. That is the
        # documented default for a certificate listener.
        config_path.write_text(
            "\n".join([
                "allow_anonymous true",
                "persistence false",
                f"listener {tcp_port} 127.0.0.1",
                f"certfile {cert}",
                f"keyfile {key}",
                f"listener {ws_port} 127.0.0.1",
                "protocol websockets",
                f"certfile {cert}",
                f"keyfile {key}",
                f"listener 0 {sock_path}",
                f"certfile {cert}",
                f"keyfile {key}",
                "",
            ])
        )
        log_path = tmp_path / "broker.log"
        log_file = open(log_path, "w")
        proc = subprocess.Popen(
            [str(binary), "-v", "-c", str(config_path)],
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            if not wait_until_running(log_path, proc):
                log_file.flush()
                text = log_path.read_text(errors="replace")
                if "TLS support not available" in text or "Websockets support not available" in text:
                    print(text)
                    raise SystemExit(77)
                print("Broker did not accept connections")
                print(text)
                return 1

            listeners = [
                ("mqtt", ["-connect", f"127.0.0.1:{tcp_port}"], True),
                ("websockets", ["-connect", f"127.0.0.1:{ws_port}"], False),
                ("unix", ["-unix", str(sock_path)], True),
            ]
            deadline = time.time() + 2
            while not sock_path.exists() and time.time() < deadline:
                time.sleep(0.05)
            if not sock_path.exists():
                listeners = [item for item in listeners if item[0] != "unix"]
                skipped.append("unix socket listener was not created")

            cases = []
            for listener_name, endpoint, send_mqtt in listeners:
                cases.append((listener_name, "default-client", endpoint, [], send_mqtt))
                for case_name, args in CLASSICAL_TLS12:
                    cases.append((listener_name, case_name, endpoint, args, send_mqtt))
                for group in CLASSICAL_TLS13_GROUPS:
                    cases.append((
                        listener_name,
                        f"tls13-{group}",
                        endpoint,
                        ["-tls1_3", "-groups", group],
                        send_mqtt,
                    ))

            for listener_name, case_name, endpoint, args, send_mqtt in cases:
                result = handshake(endpoint, args, send_mqtt)
                label = f"{listener_name}/{case_name}"
                if not result["completed"]:
                    continue
                if case_name == "default-client" and is_hybrid(result["temp_key"]):
                    continue
                detail = (
                    f"{label} negotiated protocol={result['protocol']} "
                    f"cipher={result['cipher']} temp_key={result['temp_key']} "
                    f"mqtt_connack={result['connack']}"
                )
                failures.append(detail)
                print("FAIL " + detail)

            if openssl_group_supported(HYBRID_GROUP):
                result = handshake(
                    ["-connect", f"127.0.0.1:{tcp_port}"],
                    ["-tls1_3", "-groups", HYBRID_GROUP],
                    True,
                )
                if not result["completed"] or not is_hybrid(result["temp_key"]) or not result["connack"]:
                    detail = (
                        f"mqtt/{HYBRID_GROUP} was not accepted "
                        f"protocol={result['protocol']} cipher={result['cipher']} "
                        f"temp_key={result['temp_key']} mqtt_connack={result['connack']}"
                    )
                    failures.append(detail)
                    print("FAIL " + detail)
            else:
                skipped.append(
                    f"{HYBRID_GROUP} is not implemented by the linked OpenSSL; "
                    "the positive hybrid handshake is skipped"
                )
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            log_file.close()

    for line in skipped:
        print("SKIP " + line)
    if failures:
        print(f"{len(failures)} classical key-exchange negotiation(s) still succeed")
        return 1
    print("default certificate listeners rejected classical key exchange")
    return 0


if __name__ == "__main__":
    sys.exit(main())
