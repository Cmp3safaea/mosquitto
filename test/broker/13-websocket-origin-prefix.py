#!/usr/bin/env python3

# websockets_origin must be an exact match on the builtin websocket listener.
# These checks fail while a shorter Origin is compared with strncmp using the
# header length, and while a missing or empty Origin skips that allowlist.

from mosq_test_helper import *

from mosquitto_broker import MosquittoBroker

mosq_test.require_features([
    "WITH_WEBSOCKETS",
    "WITH_WEBSOCKETS_BUILTIN",
])

ALLOWED = "https://mqtt.example.com"
ALLOWED_OTHER = "https://other.example.org"
PREFIX_OF_ALLOWED = "https://mqtt.example.co"
PREFIX_OF_OTHER = "https://other.example.or"
LISTENER2_ALLOWED = PREFIX_OF_ALLOWED
LISTENER2_PREFIX = "https://mqtt.example.c"

port_allowed, port_other = mosq_test.get_port(2)

config = f"""
allow_anonymous true
listener {port_allowed}
protocol websockets
websockets_origin {ALLOWED}
websockets_origin {ALLOWED_OTHER}
listener {port_other}
protocol websockets
websockets_origin {LISTENER2_ALLOWED}
"""


def open_ws(port, origin=None, omit_origin=False, timeout=5):
    raw = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    raw.settimeout(timeout)
    if omit_origin:
        def drop_origin(headers):
            headers.pop("Origin", None)
            return headers
        extra = drop_origin
    elif origin is None:
        extra = None
    else:
        extra = {"Origin": origin}
    try:
        return mosq_test.WebsocketWrapper(raw, "127.0.0.1", port, False, "/mqtt", extra)
    except Exception:
        try:
            raw.close()
        except OSError:
            pass
        raise


def mqtt_connect(sock, client_id):
    connect_packet = mqtt_packets.gen_connect(client_id, proto_ver=4)
    connack_packet = mqtt_packets.gen_connack(rc=0, proto_ver=4)
    mosq_test.do_send_receive(sock, connect_packet, connack_packet, "connack "+client_id)


def subscribe(sock, topic):
    sub = mqtt_packets.gen_subscribe(mid=1, topic=topic, qos=0, proto_ver=4)
    suback = mqtt_packets.gen_suback(mid=1, qos=0, proto_ver=4)
    mosq_test.do_send_receive(sock, sub, suback, "suback")


def recv_publish(sock, timeout):
    previous = sock._socket.gettimeout()
    sock._socket.settimeout(timeout)
    try:
        return sock.recv(4096)
    except (socket.timeout, TimeoutError):
        return b""
    finally:
        sock._socket.settimeout(previous)


def attempt_publish(port, origin, omit_origin, client_id, topic, payload):
    """Return (upgraded, connack_ok). upgraded is true when the HTTP 101 is sent."""
    try:
        sock = open_ws(port, origin=origin, omit_origin=omit_origin)
    except (mosq_test.WebsocketConnectionError, ConnectionError, BrokenPipeError, OSError):
        return False, False
    try:
        mqtt_connect(sock, client_id)
        sock.send(mqtt_packets.gen_publish(topic, qos=0, payload=payload, proto_ver=4))
        return True, True
    except (mosq_test.TestError, ConnectionError, BrokenPipeError, OSError, socket.timeout):
        return True, False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def expect_exact_origin_can_publish(port, origin, tag):
    topic = "origin/allow/" + tag
    payload = "allowed-" + tag
    sub = open_ws(port, origin=origin)
    try:
        mqtt_connect(sub, "sub" + tag)
        subscribe(sub, topic)
        upgraded, connack_ok = attempt_publish(port, origin, False, "pub" + tag, topic, payload)
        delivered = recv_publish(sub, 2) == mqtt_packets.gen_publish(topic, qos=0, payload=payload, proto_ver=4)
    finally:
        sub.close()
    if not upgraded or not connack_ok or not delivered:
        raise mosq_test.TestError(
            f"exact origin {origin!r} on port {port} could not publish "
            f"(upgraded={upgraded}, connack_ok={connack_ok}, delivered={delivered})"
        )


def expect_origin_cannot_publish(port, origin, omit_origin, tag, subscriber_origin):
    topic = "origin/block/" + tag
    payload = "blocked-" + tag
    sub = open_ws(port, origin=subscriber_origin)
    try:
        mqtt_connect(sub, "watch" + tag)
        subscribe(sub, topic)
        upgraded, connack_ok = attempt_publish(
            port, origin, omit_origin, "bad" + tag, topic, payload)
        delivered = recv_publish(sub, 0.5) == mqtt_packets.gen_publish(
            topic, qos=0, payload=payload, proto_ver=4)
    finally:
        sub.close()
    if upgraded or connack_ok or delivered:
        label = "<missing>" if omit_origin else repr(origin)
        raise mosq_test.TestError(
            f"origin {label} on port {port} was accepted "
            f"(upgraded={upgraded}, connack_ok={connack_ok}, delivered={delivered})"
        )


def expect_upgrade_rejected(port, origin=None, omit_origin=False, label=""):
    try:
        sock = open_ws(port, origin=origin, omit_origin=omit_origin)
    except (mosq_test.WebsocketConnectionError, ConnectionError, BrokenPipeError, OSError):
        return
    try:
        # A fix that only drops the 101 status line but still speaks MQTT fails here.
        try:
            mqtt_connect(sock, "still" + label[:12])
            spoke = True
        except (mosq_test.TestError, ConnectionError, BrokenPipeError, OSError, socket.timeout):
            spoke = False
    finally:
        sock.close()
    shown = "<missing>" if omit_origin else repr(origin)
    if spoke:
        raise mosq_test.TestError(f"{label}: origin {shown} on port {port} upgraded and completed MQTT CONNECT")
    raise mosq_test.TestError(f"{label}: origin {shown} on port {port} completed the websocket upgrade")


def run_case(failures, fn):
    try:
        fn()
    except mosq_test.TestError as err:
        failures.append(str(err))
        print("FAIL: " + str(err))
    else:
        print("PASS")


broker = MosquittoBroker(port=port_allowed, config=config, add_port_to_config=False)
failures = []
with broker:
    # Positive controls: the configured origins still connect and publish.
    run_case(failures, lambda: expect_exact_origin_can_publish(port_allowed, ALLOWED, "a1"))
    run_case(failures, lambda: expect_exact_origin_can_publish(port_allowed, ALLOWED_OTHER, "a2"))
    run_case(failures, lambda: expect_exact_origin_can_publish(port_other, LISTENER2_ALLOWED, "b1"))

    # The reported bypass: a prefix of an allowed origin is treated as a match,
    # then an anonymous client publishes on that websocket.
    run_case(failures, lambda: expect_origin_cannot_publish(
        port_allowed, PREFIX_OF_ALLOWED, False, "p1", ALLOWED))
    run_case(failures, lambda: expect_origin_cannot_publish(
        port_allowed, PREFIX_OF_OTHER, False, "p2", ALLOWED_OTHER))
    run_case(failures, lambda: expect_origin_cannot_publish(
        port_other, LISTENER2_PREFIX, False, "p3", LISTENER2_ALLOWED))

    # Same comparison: an empty Origin has length 0, and a missing Origin
    # never enters the check. Both must be rejected when any origin is set.
    run_case(failures, lambda: expect_origin_cannot_publish(
        port_allowed, "", False, "empty", ALLOWED))
    run_case(failures, lambda: expect_origin_cannot_publish(
        port_allowed, None, True, "absent", ALLOWED))

    # Exact length in both directions, and the allowlist is per listener.
    run_case(failures, lambda: expect_upgrade_rejected(port_allowed, ALLOWED + ".evil", label="extension"))
    run_case(failures, lambda: expect_upgrade_rejected(port_allowed, ALLOWED + "/", label="slash"))
    run_case(failures, lambda: expect_upgrade_rejected(port_allowed, "https://MQTT.example.com", label="case"))
    run_case(failures, lambda: expect_upgrade_rejected(port_allowed, "http://mqtt.example.com", label="scheme"))
    run_case(failures, lambda: expect_upgrade_rejected(port_allowed, "https://attacker.example", label="other"))
    run_case(failures, lambda: expect_upgrade_rejected(port_allowed, "https://mqtt.exampleXcom", label="middle"))
    # Allowed on the other listener, but longer than this listener's value.
    run_case(failures, lambda: expect_upgrade_rejected(port_other, ALLOWED, label="other-listener"))
    # Allowed here only as a prefix of the other listener's value.
    run_case(failures, lambda: expect_upgrade_rejected(port_allowed, LISTENER2_ALLOWED, label="cross-listener"))

    # An exact origin still works after the rejected attempts.
    run_case(failures, lambda: expect_exact_origin_can_publish(port_allowed, ALLOWED, "a3"))

    if not broker.is_running():
        failures.append("broker exited during origin checks")

if failures:
    raise mosq_test.TestError("\n".join(failures))
