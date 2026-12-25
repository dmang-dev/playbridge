"""Tests for the UniFi Play emulator."""

import json
import re
import socket
import ssl
import struct
import time
import zlib

import pytest

from playbridge import emulator as vp


@pytest.fixture(scope="session")
def cert_pair(tmp_path_factory):
    return vp.ensure_certificate(tmp_path_factory.mktemp("certs"))


@pytest.fixture
def broker(cert_pair):
    server = vp.Broker(vp.Device(), vp.Progress(), *cert_pair, host="127.0.0.1", port=0)
    server.start()
    yield server
    server.close()


def wait_for_ending(broker):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if broker.progress.endings:
            return broker.progress.endings["127.0.0.1"][0]
        time.sleep(0.01)
    pytest.fail("the server never recorded how the connection ended")


def reached(broker):
    return broker.progress.reached["127.0.0.1"]


def client_context(version=ssl.TLSVersion.TLSv1_3, verify=False):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = context.maximum_version = version
    if not verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def connect(broker, **options):
    raw = socket.create_connection(("127.0.0.1", broker.port), timeout=5)
    return client_context(**options).wrap_socket(raw, server_hostname="amp.local")


# --- Payload formats ---


def test_binme_round_trip():
    message = {"header": {"action": "info"}, "body": {"volume": 25}}
    assert vp.decode_binme(vp.encode_binme(**message)) == message


def test_binme_compressed_body():
    data = zlib.compress(json.dumps({"volume": 3}).encode())
    assert vp.decode_binme(struct.pack(">BBBBI", 2, 1, 1, 0, len(data)) + data) == {
        "body": {"volume": 3}
    }


@pytest.mark.parametrize("bad", [b"\x01\x01", b"hello world", vp.encode_binme({}, {})[:-1]])
def test_binme_rejects_garbage(bad):
    with pytest.raises(ValueError):
        vp.decode_binme(bad)


@pytest.mark.parametrize(
    "pattern, topic, expected",
    [
        ("#", "UPL-AMP/M/status", True),
        ("+/M/status", "UPL-AMP/M/status", True),
        ("UPL-AMP/#", "UPL-AMP/M/status", True),
        ("UPL-DEVICE/M/status", "UPL-AMP/M/status", False),
        ("UPL-AMP/M", "UPL-AMP/M/status", False),
        ("UPL-AMP/M/status/x", "UPL-AMP/M/status", False),
    ],
)
def test_topic_matches(pattern, topic, expected):
    assert vp.topic_matches(pattern, topic) is expected


# --- Discovery ---


@pytest.mark.parametrize("version", ["1.0.38", "1.0.40", "1.0.41"])
def test_clients_can_read_the_firmware_version(version):
    build = vp.Device(firmware=version).build
    assert re.search(r"\.v(\d+(?:\.\d+)+)\.", build).group(1) == version


def test_discovery_answers_only_v1_probes():
    server = vp.DiscoveryServer(vp.Device(), vp.Progress(), host="127.0.0.1", port=0)
    server.start()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(5)
        # A reply from another device must not be answered; if it were, it would arrive first.
        client.sendto(b"\x01\x00\x00\x03abc", ("127.0.0.1", server.port))
        client.sendto(b"\x01\x00\x00\x00", ("127.0.0.1", server.port))
        reply = client.recv(2048)
        client.settimeout(0.3)
        with pytest.raises(TimeoutError):
            client.recv(2048)
    server.close()
    assert reply[:2] == b"\x01\x00"
    assert int.from_bytes(reply[2:4], "big") == len(reply) - 4
    assert bytes.fromhex("0255504C0001") + socket.inet_aton("127.0.0.1") in reply
    assert b"UPL-AMP.qcs405.v1.0.40." in reply


# --- Where a client gave up: the question this program exists to answer ---


TLS_VERSIONS = pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])


@TLS_VERSIONS
def test_client_that_rejects_our_certificate(broker, version):
    with pytest.raises(ssl.SSLCertVerificationError):
        connect(broker, version=version, verify=True)
    # The reason is not checked: if the client resets the connection straight after its alert,
    # the operating system may discard the alert before we read it.
    ending = wait_for_ending(broker)
    assert ending.startswith("during TLS: client")
    assert "after we sent our certificate" in ending
    assert reached(broker) == {vp.TCP_OPEN, vp.TLS_STARTED}


@TLS_VERSIONS
def test_alert_reason_is_reported(broker, version):
    """As above, but the client keeps the socket open so its alert always arrives."""
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = client_context(version, verify=True).wrap_bio(incoming, outgoing, server_hostname="x")
    with socket.create_connection(("127.0.0.1", broker.port), timeout=5) as raw:
        with pytest.raises(ssl.SSLCertVerificationError):
            while True:
                try:
                    tls.do_handshake()
                except ssl.SSLWantReadError:
                    raw.sendall(outgoing.read())
                    incoming.write(raw.recv(65536))
        raw.sendall(outgoing.read())
        ending = wait_for_ending(broker)
    assert ending.startswith("during TLS: client sent a TLS alert")
    assert "unknown ca" in ending
    assert "after we sent our certificate" in ending


def test_client_that_hangs_up_on_seeing_our_certificate(broker):
    """Some clients refuse a certificate by closing the socket, with no alert."""
    incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
    tls = client_context().wrap_bio(incoming, outgoing, server_hostname="amp.local")
    with pytest.raises(ssl.SSLWantReadError):
        tls.do_handshake()
    with socket.create_connection(("127.0.0.1", broker.port), timeout=5) as raw:
        raw.sendall(outgoing.read())
        assert raw.recv(65536)
    ending = wait_for_ending(broker)
    assert ending.startswith("during TLS: client")
    assert "after we sent our certificate" in ending


def test_no_shared_cipher_is_not_blamed_on_the_certificate(broker):
    context = client_context(version=ssl.TLSVersion.TLSv1_2)
    context.set_ciphers("ECDHE-ECDSA-AES128-GCM-SHA256")  # can't work with our RSA key
    raw = socket.create_connection(("127.0.0.1", broker.port), timeout=5)
    with pytest.raises(ssl.SSLError):
        context.wrap_socket(raw)
    assert "before we sent our certificate" in wait_for_ending(broker)


def test_port_check_without_tls(broker):
    socket.create_connection(("127.0.0.1", broker.port), timeout=5).close()
    assert "before any ClientHello" in wait_for_ending(broker)
    assert reached(broker) == {vp.TCP_OPEN}


def test_plain_text_client(broker):
    with socket.create_connection(("127.0.0.1", broker.port), timeout=5) as raw:
        raw.sendall(b"GET / HTTP/1.1\r\n\r\n")
        assert "did not speak TLS" in wait_for_ending(broker)


def test_client_that_leaves_after_tls(broker):
    connect(broker).close()
    assert wait_for_ending(broker).startswith("after TLS, before MQTT CONNECT")
    assert vp.TLS_DONE in reached(broker)


# --- MQTT ---


def text(value):
    return struct.pack(">H", len(value)) + value.encode()


@pytest.mark.parametrize("level, props", [(4, b""), (5, b"\x00")])
def test_info_request(broker, level, props):
    tls = connect(broker)
    stream = tls.makefile("rb")

    def read():
        first, length, shift = stream.read(1)[0], 0, 0
        while True:
            byte = stream.read(1)[0]
            length |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                return first, stream.read(length)

    def read_event():
        first, body = read()
        topic_end = 2 + int.from_bytes(body[:2], "big")
        assert body[2:topic_end].decode() == broker.device.status_topic
        return first, vp.decode_binme(body[topic_end + len(props):])

    tls.sendall(vp.packet(0x10, text("MQTT") + bytes([level, 2]) + b"\x00\x3c" + props + text("app")))
    assert read() == (0x20, b"\x00\x00" + props)

    tls.sendall(vp.packet(0x82, b"\x00\x01" + props + text("+/0255504C0001/status") + b"\x00"))
    assert read() == (0x90, b"\x00\x01" + props + b"\x00")
    first, online = read_event()
    assert first == 0x31  # retained
    assert online["header"]["name"] == "online" and online["body"] == {"status": 1}
    assert read_event()[1]["header"]["name"] == "info"
    assert vp.INFO_REQUESTED not in reached(broker)

    request = vp.encode_binme({"type": "request", "action": "info", "id": "r1"}, {})
    tls.sendall(vp.packet(0x30, text("UPL-MOB/x/action") + props + request))
    _, resp = read_event()  # a typed response echoing the request id comes first
    assert resp["header"]["type"] == "response" and resp["header"]["action"] == "info"
    assert resp["header"]["id"] == "r1" and resp["body"]["deviceName"] == "Virtual PowerAmp"
    _, info = read_event()
    assert info["header"]["name"] == "info"
    assert info["body"]["deviceName"] == "Virtual PowerAmp"
    reply = vp.discovery_reply(broker.device, "127.0.0.1", 0)
    assert b"\x17\x00\x01\x01" in reply  # not set up
    # TLV 56 (0x38) is the flag the Play app reads to classify the device: 0 = "New Device".
    assert b"\x38\x00\x01\x00" in reply

    # As sent by Play app 2.0.3, plus a field that must not be stored.
    changes = {"deviceName": "PowerAmp", "space": "Den", "bogus": 1}
    request = vp.encode_binme({"type": "request", "action": "set_info", "id": "r2"}, changes)
    tls.sendall(vp.packet(0x30, text("UPL-MOB/x/action") + props + request))
    _, resp = read_event()
    assert resp["header"]["type"] == "response" and resp["header"]["action"] == "set_info"
    assert resp["header"]["id"] == "r2"
    assert (resp["body"]["deviceName"], resp["body"]["space"]) == ("PowerAmp", "Den")
    _, info = read_event()
    assert info["header"]["name"] == "info"
    assert (info["body"]["deviceName"], info["body"]["space"]) == ("PowerAmp", "Den")
    assert "bogus" not in info["body"]
    _, setup = read_event()  # first adoption also sends the setup-completed event
    assert setup["header"]["name"] == "setup"
    assert setup["body"] == {"state": "completed"}
    reply = vp.discovery_reply(broker.device, "127.0.0.1", 0)
    assert b"PowerAmp" in reply and b"Virtual" not in reply
    assert b"\x17\x00\x01\x00" in reply  # now set up
    assert b"\x38\x00\x01\x01" in reply  # standalone-setup flag the Play app uses: adopted

    tls.sendall(vp.packet(0xE0))
    assert "client sent MQTT DISCONNECT" in wait_for_ending(broker)
    assert reached(broker) == set(range(vp.TCP_OPEN, vp.SETUP_DONE + 1))


def _send_set_info(tls):
    tls.sendall(vp.packet(0x10, text("MQTT") + b"\x04\x02\x00\x3c" + text("app")))
    tls.sendall(vp.packet(0x82, b"\x00\x01" + text("#") + b"\x00"))
    header = {"type": "request", "action": "set_info", "id": "req-1"}
    changes = {"deviceName": "PowerAmp", "space": "UniFi Play"}
    tls.sendall(vp.packet(0x30, text("UPL-MOB/x/action") + vp.encode_binme(header, changes)))


def test_set_info_sends_setup_completed(broker):
    # Core behaviour (no trial_gap): first set_info gets an info event and a setup-completed event.
    tls = connect(broker)
    _send_set_info(tls)
    received = b""
    while received.count(b'"name": "setup"') < 2:  # one per status topic (UPL-AMP, UPL-DEVICE)
        received += tls.recv(65536)
    assert b'"name": "info"' in received
    assert b'"state": "completed"' in received
    for _ in range(50):  # the stage is marked just after the two publishes; let it settle
        if vp.SETUP_DONE in reached(broker):
            break
        time.sleep(0.01)
    assert vp.SETUP_DONE in reached(broker)


def test_reply_trials(broker):
    broker.trial_gap = 0.01
    tls = connect(broker)
    _send_set_info(tls)
    received = b""
    while b'"remote": "console"' not in received:  # the last of the remote variants
        received += tls.recv(65536)
    assert b'"remote": "standalone"' in received
    # the set_info response echoes the request id with type "response"
    while b'"type": "response"' not in received:
        received += tls.recv(65536)
    assert b'"id": "req-1"' in received


# --- Bonjour ---


def test_bonjour_answers_only_our_service():
    server = vp.BonjourServer(vp.Device(), "127.0.0.1", port=0)
    server.port = server.sock.getsockname()[1]
    server.start()

    def query(name):
        question = vp.dns_name(name) + struct.pack(">HH", vp.PTR, 0x8001)  # wants unicast
        return struct.pack(">HHHHHH", 7, 0, 1, 0, 0, 0) + question

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(0.3)
        client.sendto(query("_airplay._tcp.local"), ("127.0.0.1", server.port))
        with pytest.raises(TimeoutError):
            client.recv(9000)
        client.settimeout(5)
        client.sendto(query("_uiconnect._tcp.local"), ("127.0.0.1", server.port))
        reply = client.recv(9000)
    server.close()
    assert struct.unpack(">HHHHHH", reply[:12]) == (0, 0x8400, 0, 4, 0, 0)
    assert b"mac=02:55:50:4c:00:01" in reply
    assert vp.dns_questions(reply) == []  # a response, so nobody answers it


def test_dns_question_with_compressed_name():
    first = vp.dns_name("_uiconnect._tcp.local") + struct.pack(">HH", vp.PTR, 1)
    second = b"\x03amp\xc0\x0c" + struct.pack(">HH", vp.SRV, 0x8001)
    data = struct.pack(">HHHHHH", 0, 0, 2, 0, 0, 0) + first + second
    assert vp.dns_questions(data) == [
        ("_uiconnect._tcp.local", vp.PTR, False),
        ("amp._uiconnect._tcp.local", vp.SRV, True),
    ]


# --- Actions after setup (volume) and persistence ---


def test_set_volume_reaches_the_hook_and_publishes_info(broker):
    seen = []
    broker.on_action = lambda action, body, changed: seen.append((action, body, changed))
    tls = connect(broker)
    tls.sendall(vp.packet(0x10, text("MQTT") + b"\x04\x02\x00\x3c" + text("app")))
    tls.sendall(vp.packet(0x82, b"\x00\x01" + text("#") + b"\x00"))
    header = {"type": "request", "action": "set_volume", "id": "v1"}
    tls.sendall(vp.packet(0x30, text("UPL-MOB/x/action")
                          + vp.encode_binme(header, {"volume": 140, "info_sync": True})))
    received = b""
    while b'"name": "info"' not in received.split(b'"action": "set_volume"', 1)[-1]:
        received += tls.recv(65536)
    for _ in range(100):
        if seen:
            break
        time.sleep(0.01)
    # Clamped to vol_limit (100); only "volume" is a known info field.
    assert seen == [("set_volume", {"volume": 100, "info_sync": True}, {"volume": 100})]
    assert broker.device.info["volume"] == 100


def test_unchanged_volume_still_answers_but_reports_no_change(broker):
    seen = []
    broker.on_action = lambda *args: seen.append(args)
    broker.device.info["volume"] = 30
    session = type("S", (), {"tag": "t", "mark": lambda self, n: None})()
    broker.received(session, "UPL-MOB/x/action",
                    vp.encode_binme({"action": "set_volume", "id": "a"}, {"volume": 30}))
    assert seen == [("set_volume", {"volume": 30}, {})]


def test_hook_errors_do_not_escape(broker):
    def boom(*args):
        raise RuntimeError("bug")
    broker.on_action = boom
    session = type("S", (), {"tag": "t", "mark": lambda self, n: None})()
    broker.received(session, "UPL-MOB/x/action",
                    vp.encode_binme({"action": "set_balance", "id": "a"}, {"balance": 3}))
    assert broker.device.info["balance"] == 3


def test_virtual_poweramp_remembers_adoption(tmp_path):
    amp = vp.VirtualPowerAmp(tmp_path, name="Den", discovery_port=0, mqtt_port=0, host="127.0.0.1")
    try:
        assert amp.device.is_default
        amp.device.set_info({"deviceName": "Den Amp", "space": "Den"})
        amp._on_action("set_info", {}, {})
    finally:
        amp.stop()
    again = vp.VirtualPowerAmp(tmp_path, name="Den", discovery_port=0, mqtt_port=0, host="127.0.0.1")
    try:
        assert not again.device.is_default
        assert again.device.name == "Den Amp" and again.device.info["space"] == "Den"
        again.reset()
        assert again.device.is_default
    finally:
        again.stop()
    assert (tmp_path / "certs" / "device.key").is_file()


def test_certificate_is_self_signed_rsa(cert_pair):
    from cryptography import x509

    cert = x509.load_pem_x509_certificate(cert_pair[0].read_bytes())
    assert cert.issuer == cert.subject
    assert cert.public_key().key_size == 2048
