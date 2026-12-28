"""Focused tests for pilot host defaults and listener binding."""

import json
import logging
import socket
import time

import pytest
from conftest import CONFIG

import longhaul.config as config_module
import longhaul.pilot as pilot_module
from longhaul.config import LsfSettings, load_config
from longhaul.pilot import PilotPool


def _settings(**overrides) -> LsfSettings:
    values = {
        "enabled": True, "queue": "normal", "project": None, "max_jobs": 1,
        "memory_mb": 128, "timeout_s": 30.0,
    }
    values.update(overrides)
    return LsfSettings(**values)


def _config_with_lsf(tmp_path, body: str):
    path = tmp_path / "lsf.toml"
    path.write_text(CONFIG.read_text() + "\n[execution.lsf]\n" + body + "\n")
    return path


class _FakeSocket:
    def __init__(self, factory, family, socktype, proto):
        self.factory = factory
        self.family = family
        self.socktype = socktype
        self.proto = proto
        self.options = []
        self.bound = None
        self.listen_backlog = None
        self.timeout = None
        self.closed = False
        self.port = factory.next_port()

    def _fail(self, stage):
        message = self.factory.failures.get((self.family, stage))
        if message is not None:
            raise OSError(message)

    def setsockopt(self, level, option, value):
        self.options.append((level, option, value))
        if (level == socket.IPPROTO_IPV6
                and option == socket.IPV6_V6ONLY):
            self._fail("v6only")
        else:
            self._fail("reuse")

    def bind(self, address):
        self.bound = address
        self._fail("bind")

    def listen(self, backlog):
        self.listen_backlog = backlog
        self._fail("listen")

    def settimeout(self, timeout):
        self.timeout = timeout
        self._fail("timeout")

    def getsockname(self):
        assert self.bound is not None
        return (self.bound[0], self.bound[1] or self.port)

    def accept(self):
        raise OSError("test listener stopped")

    def close(self):
        self.closed = True


class _SocketFactory:
    def __init__(self, failures=None):
        self.failures = dict(failures or {})
        self.created = []
        self._port = 41000

    def next_port(self):
        self._port += 1
        return self._port

    def __call__(self, family, socktype, proto):
        message = self.failures.get((family, "create"))
        if message is not None:
            raise OSError(message)
        sock = _FakeSocket(self, family, socktype, proto)
        self.created.append(sock)
        return sock


def _resolve_to(monkeypatch, infos, calls=None):
    def fake_getaddrinfo(host, port, type=0, *args, **kwargs):
        if calls is not None:
            calls.append((host, port, type))
        if isinstance(infos, OSError):
            raise infos
        return infos

    monkeypatch.setattr(pilot_module.socket, "getaddrinfo", fake_getaddrinfo)


def _make_pool(tmp_path, host, port=0) -> PilotPool:
    return PilotPool(
        _settings(pilot_host=host, pilot_port=port),
        tmp_path / "farm", scheduler=object(),
    )


@pytest.mark.parametrize(("fqdn", "hostname", "expected"), [
    ("localhost.localdomain", "worker-17", "worker-17"),
    ("LocalHost", "worker-17", "worker-17"),
    ("localhost.localdomain", "localhost", "localhost.localdomain"),
    ("worker-17.example.test", "worker-17", "worker-17.example.test"),
])
def test_default_pilot_host_prefers_nonlocalhost_hostname(
        tmp_path, monkeypatch, fqdn, hostname, expected):
    monkeypatch.setattr(config_module.socket, "getfqdn", lambda: fqdn)
    monkeypatch.setattr(config_module.socket, "gethostname", lambda: hostname)
    assert _settings().pilot_host == expected
    body = '''\
enabled = true
queue = "normal"
max_jobs = 1
memory_mb = 128
timeout_s = 30
'''
    lsf = load_config(_config_with_lsf(tmp_path, body)).execution_lsf
    assert lsf is not None and lsf.pilot_host == expected


def test_hostname_listener_binds_dual_stack_wildcard_and_advertises_hostname(
        tmp_path, monkeypatch):
    host = "build-01.example.test"
    calls = []
    _resolve_to(monkeypatch, [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
         "", ("127.0.1.1", 0)),
    ], calls)
    factory = _SocketFactory()
    monkeypatch.setattr(pilot_module.socket, "socket", factory)
    pool = _make_pool(tmp_path, host)
    try:
        pool._start_server()
        assert calls == [(host, 0, socket.SOCK_STREAM)]
        assert len(factory.created) == 1
        server = factory.created[0]
        assert server.family == socket.AF_INET6
        assert server.options == [
            (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1),
            (socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0),
        ]
        assert server.bound == ("::", 0)
        assert server.listen_backlog is not None
        assert server.timeout is not None
        assert not server.closed
        assert pool._endpoint is not None
        assert pool._endpoint["host"] == host
        assert pool._endpoint["port"] == server.port
        saved = json.loads((pool.directory / "endpoint.json").read_text())
        assert saved == pool._endpoint
    finally:
        pool.close()
    assert server.closed
    assert not (pool.directory / "endpoint.json").exists()


@pytest.mark.parametrize("failure", [
    "create", "v6only", "bind", "listen", "timeout",
])
def test_hostname_ipv6_wildcard_failure_falls_back_to_ipv4(
        tmp_path, monkeypatch, failure):
    host = "build-01.example.test"
    _resolve_to(monkeypatch, [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
         "", ("127.0.1.1", 0)),
    ])
    failures = {(socket.AF_INET6, failure): f"ipv6 {failure} failed"}
    factory = _SocketFactory(failures)
    monkeypatch.setattr(pilot_module.socket, "socket", factory)
    pool = _make_pool(tmp_path, host)
    try:
        pool._start_server()
        ipv6 = [sock for sock in factory.created
                if sock.family == socket.AF_INET6]
        ipv4 = [sock for sock in factory.created
                if sock.family == socket.AF_INET]
        assert len(ipv4) == 1
        assert all(sock.closed for sock in ipv6)
        server = ipv4[0]
        assert server.options == [
            (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1),
        ]
        assert server.bound == ("0.0.0.0", 0)
        assert server.listen_backlog is not None
        assert server.timeout is not None
        assert not server.closed
        assert pool._endpoint is not None
        assert pool._endpoint["host"] == host
        assert pool._endpoint["port"] == server.port
    finally:
        pool.close()


@pytest.mark.parametrize("missing", ["no_ipv6", "no_v6only"])
def test_hostname_skips_dual_stack_when_unavailable_and_binds_ipv4(
        tmp_path, monkeypatch, missing):
    host = "build-01.example.test"
    _resolve_to(monkeypatch, [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
         "", ("127.0.1.1", 0)),
    ])
    if missing == "no_ipv6":
        monkeypatch.setattr(pilot_module.socket, "has_ipv6", False)
    else:
        monkeypatch.delattr(pilot_module.socket, "IPV6_V6ONLY", raising=False)
    factory = _SocketFactory()
    monkeypatch.setattr(pilot_module.socket, "socket", factory)
    pool = _make_pool(tmp_path, host)
    try:
        pool._start_server()
        assert len(factory.created) == 1
        server = factory.created[0]
        assert server.family == socket.AF_INET
        assert server.bound == ("0.0.0.0", 0)
        assert server.options == [
            (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1),
        ]
        assert pool._endpoint is not None
        assert pool._endpoint["host"] == host
    finally:
        pool.close()


def test_wildcard_bind_failures_leave_file_fallback_clean(
        tmp_path, monkeypatch, caplog):
    host = "build-01.example.test"
    _resolve_to(monkeypatch, [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
         "", ("127.0.1.1", 0)),
    ])
    factory = _SocketFactory({
        (socket.AF_INET6, "bind"): "ipv6 wildcard bind failed",
        (socket.AF_INET, "bind"): "ipv4 wildcard bind failed",
    })
    monkeypatch.setattr(pilot_module.socket, "socket", factory)
    pool = _make_pool(tmp_path, host)
    try:
        with caplog.at_level(logging.WARNING, logger="longhaul.lsf"):
            pool._start_server()
        assert len(factory.created) == 2
        assert all(sock.closed for sock in factory.created)
        assert pool._server_socket is None
        assert pool._endpoint is None
        assert pool._accept_thread is None
        assert not (pool.directory / "endpoint.json").exists()
        assert "cannot listen" in caplog.text
        assert "ipv4 wildcard bind failed" in caplog.text
    finally:
        pool.close()


@pytest.mark.parametrize("resolution", [
    socket.gaierror(socket.EAI_NONAME, "name or service not known"),
    [],
])
def test_invalid_hostname_uses_file_fallback_without_opening_sockets(
        tmp_path, monkeypatch, caplog, resolution):
    host = "not-a-real-host.invalid"
    _resolve_to(monkeypatch, resolution)
    factory = _SocketFactory()
    monkeypatch.setattr(pilot_module.socket, "socket", factory)
    pool = _make_pool(tmp_path, host)
    try:
        with caplog.at_level(logging.WARNING, logger="longhaul.lsf"):
            pool._start_server()
        assert factory.created == []
        assert pool._server_socket is None
        assert pool._endpoint is None
        assert not (pool.directory / "endpoint.json").exists()
        assert "cannot resolve pilot_host" in caplog.text
        assert host in caplog.text
    finally:
        pool.close()


@pytest.mark.parametrize(("host", "family", "sockaddr"), [
    ("203.0.113.7", socket.AF_INET, ("203.0.113.7", 0)),
    ("2001:db8::7", socket.AF_INET6, ("2001:db8::7", 0, 0, 0)),
])
def test_explicit_ip_binds_that_address_and_advertises_it(
        tmp_path, monkeypatch, host, family, sockaddr):
    _resolve_to(monkeypatch, [
        (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr),
    ])
    factory = _SocketFactory()
    monkeypatch.setattr(pilot_module.socket, "socket", factory)
    pool = _make_pool(tmp_path, host)
    try:
        pool._start_server()
        assert len(factory.created) == 1
        server = factory.created[0]
        assert server.family == family
        assert server.bound == sockaddr
        assert server.options == [
            (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1),
        ]
        assert pool._endpoint is not None
        assert pool._endpoint["host"] == host
    finally:
        pool.close()


def test_explicit_localhost_stays_on_loopback(tmp_path, monkeypatch):
    infos = [
        (socket.AF_INET6, socket.SOCK_STREAM, socket.IPPROTO_TCP,
         "", ("::1", 0, 0, 0)),
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP,
         "", ("127.0.0.1", 0)),
    ]
    _resolve_to(monkeypatch, infos)
    factory = _SocketFactory({
        (socket.AF_INET6, "bind"): "ipv6 loopback unavailable",
    })
    monkeypatch.setattr(pilot_module.socket, "socket", factory)
    pool = _make_pool(tmp_path, "localhost")
    try:
        pool._start_server()
        assert len(factory.created) == 2
        ipv6, ipv4 = factory.created
        assert ipv6.family == socket.AF_INET6 and ipv6.closed
        assert ipv6.bound == ("::1", 0, 0, 0)
        assert ipv4.family == socket.AF_INET and not ipv4.closed
        assert ipv4.bound == ("127.0.0.1", 0)
        assert pool._endpoint is not None
        assert pool._endpoint["host"] == "localhost"
    finally:
        pool.close()


def test_connections_waiting_to_authenticate_are_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot_module, "MAX_UNAUTHENTICATED", 2)
    pool = _make_pool(tmp_path, "127.0.0.1")
    peers = []
    try:
        pool._start_server()
        address = ("127.0.0.1", pool._endpoint["port"])
        for _ in range(3):
            peer = socket.create_connection(address, timeout=5)
            peer.settimeout(5)
            peers.append(peer)
        # The first two hold the slots and are challenged; the third is closed unheard.
        assert peers[0].recv(4) and peers[1].recv(4)
        assert peers[2].recv(4) == b""
        # A finished handshake attempt frees its slot.
        peers[0].close()
        deadline = time.monotonic() + 5
        while True:
            late = socket.create_connection(address, timeout=5)
            late.settimeout(5)
            peers.append(late)
            if late.recv(4):
                break
            assert time.monotonic() < deadline, "the closed peer never freed its slot"
            time.sleep(0.05)
    finally:
        for peer in peers:
            peer.close()
        pool.close()
