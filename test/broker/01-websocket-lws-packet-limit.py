#!/usr/bin/env python3

# The libwebsockets receive path must apply the same incoming packet-size
# checks as the TCP reader before it allocates the MQTT packet body.
#
# These tests fail while that allocation happens for a remaining length the
# TCP reader would reject. They pass once the body is not allocated and the
# websocket is closed.
#
# Build and run against the libwebsockets broker (the vulnerable configuration):
#   make -C libcommon -j"$(nproc)"
#   make -C src -j"$(nproc)" WITH_WEBSOCKETS=lws
#   cd test/broker && python3 ./01-websocket-lws-packet-limit.py

import os
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from mosq_test_helper import *

from broker_config import BrokerConfig, ListenerConfig
from mosquitto_broker import MosquittoBroker


CMD_CONNECT = 0x10
CMD_PUBLISH = 0x30
CMD_PINGREQ = 0xC0
# MQTT remaining-length field, four-byte maximum (MQTT-1.5.5).
PROTOCOL_MAX_REMAINING = 268435455
# src/conf.c default, also the TCP reader's db.config->max_packet_size.
DEFAULT_MAX_PACKET_SIZE = 2000000
# src/conf.c default, packet__check_in_packet_oversize CONNECT limit.
PACKET_MAX_CONNECT = 100000

HOOK_SRC = Path(__file__).resolve().parent / "c" / "alloc_watch.c"


def encode_remaining_length(length):
    if length < 0 or length > PROTOCOL_MAX_REMAINING:
        raise ValueError(length)
    encoded = bytearray()
    value = length
    while True:
        byte = value % 128
        value //= 128
        if value:
            byte |= 0x80
        encoded.append(byte)
        if value == 0:
            break
    return bytes(encoded)


def fixed_header(command, remaining_length):
    return bytes([command]) + encode_remaining_length(remaining_length)


def varint_bytes(length):
    if length < 128:
        return 1
    if length < 16384:
        return 2
    if length < 2097152:
        return 3
    return 4


def packet_length(remaining_length):
    """Same total the TCP reader compares with the configured limits."""
    return 1 + varint_bytes(remaining_length) + remaining_length


def compile_hook(directory):
    library = Path(directory) / "alloc_watch.so"
    build = subprocess.run(
        ["gcc", "-shared", "-fPIC", "-O2", "-o", str(library), str(HOOK_SRC), "-ldl"],
        check=False,
        capture_output=True,
        text=True,
    )
    if build.returncode != 0:
        raise mosq_test.TestError(f"alloc watch failed to build:\n{build.stderr}")
    return library


def send_binary_frames(sock, chunks):
    for chunk in chunks:
        frame = sock._create_frame(sock.OPCODE_BINARY, bytearray(chunk))
        sock._socket.sendall(frame)


def read_vm_size(pid):
    with open(f"/proc/{pid}/status", "r", encoding="ascii") as status:
        for line in status:
            if line.startswith("VmSize:"):
                return int(line.split()[1])
    raise mosq_test.TestError(f"VmSize missing for pid {pid}")


def read_allocs(log_path):
    try:
        text = Path(log_path).read_text(encoding="ascii")
    except FileNotFoundError:
        return []
    allocs = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "alloc":
            allocs.append((parts[1], int(parts[2])))
    return allocs


def connection_closed(sock, timeout=0.1):
    sock._socket.settimeout(timeout)
    try:
        data = sock._socket.recv(64)
    except socket.timeout:
        return False
    except OSError:
        return True
    if data == b"":
        return True
    # Server websocket close frame: FIN + opcode 8.
    return bool(data) and (data[0] & 0x0F) == 0x08


def new_oversized_allocs(log_path, prior_count, minimum):
    allocs = read_allocs(log_path)
    return [item for item in allocs[prior_count:] if item[1] >= minimum]


def start_broker(port, hook, log_path, watch_limit, max_packet_size=None):
    log_path.write_text("")
    env = os.environ.copy()
    env["LD_PRELOAD"] = str(hook)
    env["ALLOC_WATCH_LOG"] = str(log_path)
    env["ALLOC_WATCH_LIMIT"] = str(watch_limit)
    broker_config = BrokerConfig(
        listeners=[ListenerConfig(port=port, protocol="websockets")],
        allow_anonymous=True,
        max_packet_size=max_packet_size,
    )
    broker = MosquittoBroker(config=broker_config, env=env)
    broker.start()
    if not broker.is_running():
        raise mosq_test.TestError(f"broker exited on startup:\n{broker.get_log()}")
    return broker


def assert_rejected(broker, sock, log_path, remaining_length, baseline_vm, prior_count):
    """Fail if the body is allocated, or the socket is still open after the header.

    prior_count ignores allocations from broker startup. Libwebsockets asks for
    a multi-megabyte buffer while the process is coming up, which is not the
    MQTT packet body.
    """
    deadline = time.time() + 2.0
    oversized = []
    closed = False
    while time.time() < deadline:
        oversized = new_oversized_allocs(log_path, prior_count, remaining_length)
        closed = connection_closed(sock)
        if oversized or closed:
            break
    if broker.is_running():
        grown = read_vm_size(broker.process.pid) - baseline_vm
    else:
        grown = None
    # VmSize is only decisive for allocations large enough that ordinary
    # handshake traffic cannot explain the growth. Smaller cases are decided
    # by the allocator log and by whether the socket was closed.
    vm_holds_body = (
        grown is not None
        and remaining_length >= 1024 * 1024
        and grown >= (remaining_length // 1024)
    )
    if oversized or not closed or not broker.is_running() or vm_holds_body:
        kinds = ", ".join(f"{kind} {size}" for kind, size in oversized) or "none"
        raise mosq_test.TestError(
            "oversized websocket packet was not rejected before allocation: "
            f"allocs=[{kinds}] closed={closed} broker_running={broker.is_running()} "
            f"VmSize_growth_kB={grown} remaining_length={remaining_length}"
        )


def open_ws(port):
    return mosq_test.client_connect_only(port=port, protocol="websockets", timeout=5)


def test_connect_over_packet_max_connect(hook, work):
    """CONNECT below max_packet_size but above the TCP reader's CONNECT limit."""
    remaining = 150000
    assert packet_length(remaining) > PACKET_MAX_CONNECT
    assert packet_length(remaining) < DEFAULT_MAX_PACKET_SIZE

    port = mosq_test.get_port()
    log_path = work / "connect-packet-max.log"
    broker = start_broker(port, hook, log_path, remaining)
    try:
        for _ in range(2):
            sock = open_ws(port)
            try:
                baseline = read_vm_size(broker.process.pid)
                prior = len(read_allocs(log_path))
                send_binary_frames(sock, [fixed_header(CMD_CONNECT, remaining)])
                assert_rejected(broker, sock, log_path, remaining, baseline, prior)
            finally:
                sock.close()
    finally:
        broker.stop()


def test_default_max_packet_size(hook, work):
    """Default two-megabyte limit, option omitted from the config."""
    remaining = DEFAULT_MAX_PACKET_SIZE + 1
    assert packet_length(remaining) > DEFAULT_MAX_PACKET_SIZE

    port = mosq_test.get_port()
    log_path = work / "default-max.log"
    broker = start_broker(port, hook, log_path, remaining, max_packet_size=None)
    try:
        sock = open_ws(port)
        try:
            baseline = read_vm_size(broker.process.pid)
            prior = len(read_allocs(log_path))
            send_binary_frames(sock, [fixed_header(CMD_CONNECT, remaining)])
            assert_rejected(broker, sock, log_path, remaining, baseline, prior)
        finally:
            sock.close()
    finally:
        broker.stop()


def test_publish_uses_packet_length(hook, work):
    """remaining_length <= max_packet_size, but the TCP packet_length is over."""
    max_packet_size = 100000
    remaining = 99997
    assert remaining <= max_packet_size
    assert packet_length(remaining) > max_packet_size

    port = mosq_test.get_port()
    log_path = work / "publish-packet-length.log"
    broker = start_broker(port, hook, log_path, remaining, max_packet_size=max_packet_size)
    try:
        sock = open_ws(port)
        try:
            connect = mqtt_packets.gen_connect("ws-packet-limit", proto_ver=4)
            connack = mqtt_packets.gen_connack(rc=0, proto_ver=4)
            send_binary_frames(sock, [connect])
            received = sock.recv(len(connack))
            if received != connack:
                raise mosq_test.TestError(f"legal CONNECT was not accepted, got {received!r}")
            baseline = read_vm_size(broker.process.pid)
            prior = len(read_allocs(log_path))
            # One byte per frame, so the check has to run on the assembled length.
            header = fixed_header(CMD_PUBLISH, remaining)
            send_binary_frames(sock, [bytes([byte]) for byte in header])
            assert_rejected(broker, sock, log_path, remaining, baseline, prior)
        finally:
            sock.close()
    finally:
        broker.stop()


def test_publish_at_limit_still_works(hook, work):
    """A packet whose TCP packet_length equals max_packet_size is still served."""
    max_packet_size = 100000
    topic = b"t"
    # PUBLISH remaining length = 2-byte topic length + topic + payload.
    remaining = 99996
    payload_len = remaining - 2 - len(topic)
    assert payload_len > 0
    assert packet_length(remaining) == max_packet_size

    port = mosq_test.get_port()
    log_path = work / "publish-at-limit.log"
    # Watch the next size up. The legal body is one byte smaller and must be allowed.
    broker = start_broker(port, hook, log_path, remaining + 1, max_packet_size=max_packet_size)
    try:
        sock = open_ws(port)
        try:
            connect = mqtt_packets.gen_connect("ws-packet-limit-ok", proto_ver=4)
            connack = mqtt_packets.gen_connack(rc=0, proto_ver=4)
            send_binary_frames(sock, [connect])
            if sock.recv(len(connack)) != connack:
                raise mosq_test.TestError("legal CONNECT was not accepted")

            prior = len(read_allocs(log_path))
            publish = fixed_header(CMD_PUBLISH, remaining)
            publish += len(topic).to_bytes(2, "big") + topic + (b"x" * payload_len)
            send_binary_frames(sock, [publish])
            send_binary_frames(sock, [bytes([CMD_PINGREQ, 0x00])])
            pingresp = sock.recv(2)
            if pingresp != bytes([0xD0, 0x00]):
                raise mosq_test.TestError(
                    f"publish at max_packet_size was not served, pingresp={pingresp!r}"
                )
            oversized = new_oversized_allocs(log_path, prior, remaining + 1)
            if oversized:
                raise mosq_test.TestError(f"legal publish allocated over the limit: {oversized}")
            if not broker.is_running():
                raise mosq_test.TestError("broker exited while serving a legal publish")
        finally:
            sock.close()
    finally:
        broker.stop()


def test_protocol_maximum_split_across_frames(hook, work):
    """Four-byte remaining-length maximum, one MQTT byte per websocket frame."""
    remaining = PROTOCOL_MAX_REMAINING
    assert packet_length(remaining) > DEFAULT_MAX_PACKET_SIZE
    assert encode_remaining_length(remaining) == bytes([0xFF, 0xFF, 0xFF, 0x7F])

    port = mosq_test.get_port()
    log_path = work / "protocol-max.log"
    broker = start_broker(port, hook, log_path, remaining)
    try:
        sock = open_ws(port)
        try:
            baseline = read_vm_size(broker.process.pid)
            prior = len(read_allocs(log_path))
            header = fixed_header(CMD_CONNECT, remaining)
            send_binary_frames(sock, [bytes([byte]) for byte in header])
            assert_rejected(broker, sock, log_path, remaining, baseline, prior)
        finally:
            sock.close()
    finally:
        broker.stop()


def main():
    tests = [
        test_connect_over_packet_max_connect,
        test_default_max_packet_size,
        test_publish_uses_packet_length,
        test_publish_at_limit_still_works,
        test_protocol_maximum_split_across_frames,
    ]
    failures = []
    with tempfile.TemporaryDirectory(prefix="ws-packet-limit-") as temporary:
        work = Path(temporary)
        hook = compile_hook(work)
        for test in tests:
            try:
                test(hook, work)
            except mosq_test.TestError as err:
                failures.append(f"{test.__name__}: {err}")
    if failures:
        raise mosq_test.TestError("\n".join(failures))


if __name__ == "__main__":
    main()
