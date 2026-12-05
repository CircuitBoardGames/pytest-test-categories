"""Integration tests for the network blocker production adapter.

These tests verify that SocketPatchingNetworkBlocker correctly intercepts
real network connections using actual socket operations.

All tests use @pytest.mark.medium since they involve real socket operations
but do not require external network access.
"""

from __future__ import annotations

import asyncio
import shutil
import socket
import ssl
import sys
import tempfile
import uuid
from http.server import (
    BaseHTTPRequestHandler,
    HTTPServer,
)
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from pytest_test_categories.adapters.network import SocketPatchingNetworkBlocker
from pytest_test_categories.exceptions import NetworkAccessViolationError
from pytest_test_categories.ports.network import EnforcementMode
from pytest_test_categories.types import TestSize

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Coroutine,
        Iterator,
    )


@pytest.mark.medium
class DescribeSocketPatchingNetworkBlockerIntegration:
    """Integration tests for SocketPatchingNetworkBlocker with real sockets."""

    def it_blocks_real_socket_connection_for_small_test(self) -> None:
        """Verify real socket.connect() is blocked for small tests in STRICT mode."""
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

            # Create a real socket and attempt to connect
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1.0)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                # This should be intercepted and raise before actually connecting
                sock.connect(('example.com', 80))

            assert exc_info.value.host == 'example.com'
            assert exc_info.value.port == 80
            assert exc_info.value.test_size == TestSize.SMALL

        finally:
            blocker.reset()
            sock.close()

    def it_blocks_localhost_connection_for_small_test(self) -> None:
        """Verify even localhost is blocked for small tests."""
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1.0)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect(('localhost', 8080))

            assert exc_info.value.host == 'localhost'

        finally:
            blocker.reset()
            sock.close()

    def it_allows_localhost_connection_for_medium_test(self) -> None:
        """Verify localhost connections are allowed for medium tests.

        Note: We cannot actually connect since there's no server listening,
        but the blocker should not raise NetworkAccessViolationError.
        Instead, we should get a connection refused or similar socket error.
        """
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.5)

            # The blocker should NOT raise NetworkAccessViolationError
            # We expect a socket error instead (connection refused, timeout, etc.)
            with pytest.raises((ConnectionRefusedError, OSError, TimeoutError)):
                sock.connect(('127.0.0.1', 59999))  # Use a port unlikely to be in use

        finally:
            blocker.reset()
            sock.close()

    def it_blocks_external_connection_for_medium_test(self) -> None:
        """Verify external connections are blocked for medium tests."""
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1.0)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect(('external.example.com', 443))

            assert exc_info.value.host == 'external.example.com'

        finally:
            blocker.reset()
            sock.close()

    def it_intercepts_connect_ex(self) -> None:
        """Verify connect_ex() is also intercepted."""
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1.0)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect_ex(('example.com', 80))

            assert exc_info.value.host == 'example.com'

        finally:
            blocker.reset()
            sock.close()

    def it_restores_socket_after_deactivation(self) -> None:
        """Verify socket.socket is fully restored after deactivation."""
        original_socket_class = socket.socket
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        # Socket should be patched
        assert socket.socket is not original_socket_class

        blocker.deactivate()

        # Socket should be restored
        assert socket.socket is original_socket_class

    def it_handles_multiple_activate_deactivate_cycles(self) -> None:
        """Verify blocker works correctly through multiple cycles."""
        original_socket_class = socket.socket
        blocker = SocketPatchingNetworkBlocker()

        # First cycle
        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        assert socket.socket is not original_socket_class
        blocker.deactivate()
        assert socket.socket is original_socket_class

        # Second cycle with different settings
        blocker.activate(TestSize.MEDIUM, EnforcementMode.WARN)
        assert socket.socket is not original_socket_class
        blocker.deactivate()
        assert socket.socket is original_socket_class

    def it_handles_ipv6_localhost(self) -> None:
        """Verify IPv6 localhost (::1) is correctly handled for medium tests."""
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)

            # IPv6 socket
            sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            sock.settimeout(0.5)

            # ::1 should be allowed for medium tests
            # We expect a socket error, not NetworkAccessViolationError
            with pytest.raises((ConnectionRefusedError, OSError, TimeoutError)):
                sock.connect(('::1', 59999))

        finally:
            blocker.reset()
            sock.close()


@pytest.mark.medium
class DescribeSocketPatchingNetworkBlockerEdgeCases:
    """Integration tests for edge cases and error scenarios."""

    def it_handles_socket_creation_after_activation(self) -> None:
        """Verify sockets created after activation are still intercepted."""
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

            # Create socket after activation
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(1.0)

            with pytest.raises(NetworkAccessViolationError):
                sock.connect(('example.com', 80))

        finally:
            blocker.reset()
            sock.close()

    def it_cleans_up_on_reset_even_if_active(self) -> None:
        """Verify reset() properly cleans up even when blocker is active."""
        original_socket_class = socket.socket
        blocker = SocketPatchingNetworkBlocker()

        blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

        # Reset without deactivating first
        blocker.reset()

        # Socket should still be restored
        assert socket.socket is original_socket_class

    def it_preserves_socket_functionality_for_allowed_connections(self) -> None:
        """Verify socket functionality is preserved when connections are allowed.

        This test uses large test size which allows all connections.
        We verify that the socket still works as expected (aside from the
        actual network connectivity which we cannot control in a unit test).
        """
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.LARGE, EnforcementMode.STRICT)

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

            # Verify basic socket attributes still work
            assert sock.family == socket.AF_INET
            assert sock.type == socket.SOCK_STREAM

            # Set options should still work
            sock.settimeout(1.0)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        finally:
            blocker.reset()
            sock.close()


def _abstract_unix_name() -> bytes:
    """Return a unique Linux abstract-namespace name, which touches no filesystem path."""
    return b'\0pytest-test-categories-' + uuid.uuid4().hex.encode()


# Windows has no AF_UNIX, and abstract-namespace names and AF_NETLINK are Linux kernel features, so
# these skips fire only on platforms where the code path under test does not exist.
requires_af_unix = pytest.mark.skipif(
    not hasattr(socket, 'AF_UNIX'), reason='SKIPPED: this platform has no AF_UNIX (unix-domain sockets)'
)
requires_linux = pytest.mark.skipif(
    not sys.platform.startswith('linux'),
    reason='SKIPPED: abstract-namespace unix sockets and AF_NETLINK exist only on Linux',
)


@pytest.mark.medium
@requires_af_unix
class DescribeSocketPatchingNetworkBlockerUnixSockets:
    """Integration tests for non-(host, port) addresses, which used to skip the check entirely.

    Each socket is created after activate(): one created earlier is an instance of the socket class
    that was installed before, so the blocker under test would never see its connect().
    """

    def it_blocks_unix_socket_connect_for_small_test(self, tmp_path: Path) -> None:
        """Verify connect() to a unix socket path is blocked for small tests."""
        path = str(tmp_path / 'absent.sock')
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect(path)

            assert exc_info.value.host == f'unix:{path}'
            assert exc_info.value.port is None
            assert f'unix:{path}:' not in str(exc_info.value)
            assert exc_info.value.test_size == TestSize.SMALL

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

    def it_blocks_unix_socket_connect_ex_with_bytes_path_for_small_test(self, tmp_path: Path) -> None:
        """Verify connect_ex() to a bytes unix socket path is blocked for small tests."""
        path = str(tmp_path / 'absent.sock')
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect_ex(path.encode())

            assert exc_info.value.host == f'unix:{path}'
            assert exc_info.value.test_size == TestSize.SMALL

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

    @requires_linux
    def it_blocks_listening_abstract_unix_socket_for_small_test(self) -> None:
        """Verify a live abstract-namespace unix socket cannot be reached by a small test."""
        name = _abstract_unix_name()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(name)
        server.listen(1)
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect(name)

            assert exc_info.value.host == f'unix:@{name[1:].decode()}'
            assert exc_info.value.test_size == TestSize.SMALL

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()
            server.close()

    def it_reports_unix_socket_violation_in_warn_mode(self, tmp_path: Path) -> None:
        """Verify WARN mode records the unix socket violation and lets connect() proceed."""
        path = str(tmp_path / 'absent.sock')
        recorded: list[tuple[str, str, str, bool]] = []
        blocker = SocketPatchingNetworkBlocker()
        blocker.violation_callback = lambda kind, nodeid, details, *, failed: recorded.append(
            (kind, nodeid, details, failed)
        )
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            blocker.current_test_nodeid = 'test_mod.py::test_fn'

            # The connection proceeds to the OS, which reports the missing (or over-long) path.
            with pytest.raises(OSError):  # noqa: PT011
                sock.connect(path)

            assert recorded == [
                ('network', 'test_mod.py::test_fn', f'Attempted network connection to unix:{path}', False)
            ]

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

    @pytest.mark.parametrize('test_size', [TestSize.MEDIUM, TestSize.LARGE, TestSize.XLARGE])
    def it_allows_unix_socket_connect_for_medium_and_larger_tests__control(self, test_size: TestSize) -> None:
        """Verify medium and larger tests may reach a local unix socket service.

        PASSES ON BASE: the base blocker skipped every non-tuple address, so it allowed these too.
        """
        # mkdtemp, not tmp_path: AF_UNIX paths are capped near 104 bytes, and tmp_path embeds the test name.
        directory = tempfile.mkdtemp(prefix='ptc')
        path = str(Path(directory) / 's.sock')
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(path)
        server.listen(1)
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(test_size, EnforcementMode.STRICT)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)

            assert sock.connect_ex(path) == 0

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()
            server.close()
            shutil.rmtree(directory)

    @requires_linux
    def it_blocks_other_address_families_for_medium_test(self) -> None:
        """Verify a non-IP, non-unix family (netlink) is blocked and reported by family name.

        The base blocker read the netlink (pid, groups) tuple as (host, port) and reported host 0.
        """
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect((0, 0))

            assert exc_info.value.host == 'AF_NETLINK:(0, 0)'
            assert exc_info.value.test_size == TestSize.MEDIUM

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()


@pytest.fixture
def unix_datagram_server() -> Iterator[tuple[socket.socket, str]]:
    """Yield a bound, non-blocking AF_UNIX datagram socket and its path, removed afterwards."""
    # mkdtemp, not tmp_path: AF_UNIX paths are capped near 104 bytes, and tmp_path embeds the test name.
    directory = tempfile.mkdtemp(prefix='ptc')
    path = str(Path(directory) / 'd.sock')
    server = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    server.bind(path)
    server.settimeout(0)  # non-blocking: an empty receive raises BlockingIOError
    try:
        yield server, path
    finally:
        server.close()
        shutil.rmtree(directory)


@pytest.fixture
def udp_localhost_server() -> Iterator[tuple[socket.socket, tuple[str, int]]]:
    """Yield a bound, non-blocking UDP socket on 127.0.0.1 and its address."""
    server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    server.bind(('127.0.0.1', 0))
    server.settimeout(0)  # non-blocking: an empty receive raises BlockingIOError
    try:
        yield server, server.getsockname()
    finally:
        server.close()


@pytest.mark.medium
@requires_af_unix
class DescribeSocketPatchingNetworkBlockerDatagramDestinations:
    """Integration tests for sendto()/sendmsg() destinations on real connectionless sockets (#35).

    The receiving socket is bound before activate() and the sending one is created after it, as in
    the unix socket tests above. A datagram the blocker let through is waiting at the receiver.
    """

    def it_blocks_unix_datagram_sendto_for_small_test(self, unix_datagram_server: tuple[socket.socket, str]) -> None:
        """Verify a small test cannot sendto() a live unix datagram socket, as with /dev/log."""
        server, path = unix_datagram_server
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.sendto(b'x', path)

            assert exc_info.value.host == f'unix:{path}'
            assert exc_info.value.port is None

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

        with pytest.raises(BlockingIOError):
            server.recv(16)

    def it_blocks_unix_datagram_sendmsg_for_small_test(self, unix_datagram_server: tuple[socket.socket, str]) -> None:
        """Verify a small test cannot sendmsg() to a live unix datagram socket."""
        server, path = unix_datagram_server
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)

            with pytest.raises(NetworkAccessViolationError):
                sock.sendmsg([b'x'], [], 0, path)

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

        with pytest.raises(BlockingIOError):
            server.recv(16)

    def it_leaves_sendto_without_an_address_to_the_real_socket(self) -> None:
        """Verify sendto(data, None) raises the real socket's TypeError, not a violation.

        PASSES ON BASE: sendto() was not wrapped at all. It fails when the wrapper checks a None
        address, which names no destination.
        """
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

            with pytest.raises(TypeError):
                sock.sendto(b'x', None)  # type: ignore[arg-type]

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

    def it_blocks_udp_sendto_for_small_test(self, udp_localhost_server: tuple[socket.socket, tuple[str, int]]) -> None:
        """Verify a small test cannot send a UDP datagram, even to localhost, in either sendto() form."""
        server, address = udp_localhost_server
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.sendto(b'x', address)
            with pytest.raises(NetworkAccessViolationError):
                sock.sendto(b'x', 0, address)

            assert (exc_info.value.host, exc_info.value.port) == address

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

        with pytest.raises(BlockingIOError):
            server.recv(16)

    def it_reports_unix_datagram_violation_in_warn_mode(self, unix_datagram_server: tuple[socket.socket, str]) -> None:
        """Verify WARN mode records the sendto() destination, without a port, and lets it send."""
        server, path = unix_datagram_server
        recorded: list[tuple[str, str, str, bool]] = []
        blocker = SocketPatchingNetworkBlocker()
        blocker.violation_callback = lambda kind, nodeid, details, *, failed: recorded.append(
            (kind, nodeid, details, failed)
        )
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            blocker.current_test_nodeid = 'test_mod.py::test_fn'
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)

            assert sock.sendto(b'x', path) == 1

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

        assert recorded == [('network', 'test_mod.py::test_fn', f'Attempted network connection to unix:{path}', False)]
        assert server.recv(16) == b'x'

    def it_allows_medium_test_datagrams_to_localhost_and_unix_sockets__control(
        self,
        unix_datagram_server: tuple[socket.socket, str],
        udp_localhost_server: tuple[socket.socket, tuple[str, int]],
    ) -> None:
        """Verify a medium test may still send datagrams to localhost UDP and to a unix socket.

        PASSES ON BASE: sendto()/sendmsg() were not checked at all.
        """
        unix_server, path = unix_datagram_server
        udp_server, address = udp_localhost_server
        blocker = SocketPatchingNetworkBlocker()
        unix_sock = udp_sock = None

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            unix_sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

            assert unix_sock.sendto(b'u', path) == 1
            assert udp_sock.sendmsg([b'i'], [], 0, address) == 1

        finally:
            blocker.reset()
            for sock in (unix_sock, udp_sock):
                if sock is not None:
                    sock.close()

        assert unix_server.recv(16) == b'u'
        assert udp_server.recv(16) == b'i'


@pytest.fixture
def tcp_localhost_listener() -> Iterator[tuple[socket.socket, tuple[str, int]]]:
    """Yield a listening, non-blocking TCP socket on 127.0.0.1 and its address."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(('127.0.0.1', 0))
    server.listen()
    server.settimeout(0)  # non-blocking: accept() with no pending connection raises BlockingIOError
    try:
        yield server, server.getsockname()
    finally:
        server.close()


@pytest.fixture
def unix_stream_listener() -> Iterator[tuple[socket.socket, str]]:
    """Yield a listening, non-blocking AF_UNIX stream socket and its path, removed afterwards."""
    # mkdtemp, not tmp_path: AF_UNIX paths are capped near 104 bytes, and tmp_path embeds the test name.
    directory = tempfile.mkdtemp(prefix='ptc')
    path = str(Path(directory) / 's.sock')
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen()
    server.settimeout(0)  # non-blocking: accept() with no pending connection raises BlockingIOError
    try:
        yield server, path
    finally:
        server.close()
        shutil.rmtree(directory)


def _unconnected_ssl_socket(family: int = socket.AF_INET) -> ssl.SSLSocket:
    """Wrap a fresh stream socket for TLS, as `ctx.wrap_socket(socket.socket())` does, without a handshake."""
    return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).wrap_socket(
        socket.socket(family, socket.SOCK_STREAM),
        server_hostname='localhost',
        do_handshake_on_connect=False,
    )


# connect() and connect_ex() connect; sendto() with MSG_FASTOPEN (TCP Fast Open) connects an
# unconnected stream socket too.
SSL_CONNECTS = {
    'connect': lambda sock, address: sock.connect(address),
    'connect_ex': lambda sock, address: sock.connect_ex(address),
    'sendto_fastopen': lambda sock, address: sock.sendto(b'x', socket.MSG_FASTOPEN, address),
}

# TCP Fast Open is Linux-only: off Linux, socket.MSG_FASTOPEN does not exist, so neither does that
# connect path, by design. CI runs on Linux (ubuntu-latest), where this never fires.
requires_fastopen = pytest.mark.skipif(
    not hasattr(socket, 'MSG_FASTOPEN'),
    reason='SKIPPED: this platform has no socket.MSG_FASTOPEN (TCP Fast Open is Linux-only)',
)
SSL_CONNECT_NAMES = ['connect', 'connect_ex', pytest.param('sendto_fastopen', marks=requires_fastopen)]


@pytest.mark.medium
class DescribeSocketPatchingNetworkBlockerSSLSockets:
    """Integration tests for a socket wrapped with an SSLContext and then connected (#40).

    ssl.SSLSocket subclasses the socket class bound when ssl was imported, not the patched one, so
    its connect() reached the OS: a small test connected to a loopback listener with no violation.
    """

    @pytest.mark.parametrize('call_name', SSL_CONNECT_NAMES)
    def it_blocks_a_wrapped_socket_connecting_for_small_test(
        self, tcp_localhost_listener: tuple[socket.socket, tuple[str, int]], call_name: str
    ) -> None:
        """Verify a small test cannot connect an SSLSocket, even to localhost, and nothing connects."""
        server, address = tcp_localhost_listener
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            sock = _unconnected_ssl_socket()

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                SSL_CONNECTS[call_name](sock, address)

            assert (exc_info.value.host, exc_info.value.port) == address

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

        with pytest.raises(BlockingIOError):
            server.accept()

    def it_allows_a_wrapped_socket_connecting_to_localhost_for_medium_test__control(
        self, tcp_localhost_listener: tuple[socket.socket, tuple[str, int]]
    ) -> None:
        """Verify a medium test may still connect an SSLSocket to localhost.

        PASSES ON BASE: SSLSocket.connect() was not checked at all.
        """
        server, address = tcp_localhost_listener
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            sock = _unconnected_ssl_socket()

            sock.connect(address)

            assert sock.getpeername() == address

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

        server.settimeout(1.0)
        accepted, _ = server.accept()
        accepted.close()

    @requires_af_unix
    def it_blocks_a_wrapped_unix_socket_connecting_for_small_test(
        self, unix_stream_listener: tuple[socket.socket, str]
    ) -> None:
        """Verify a small test cannot connect an AF_UNIX SSLSocket, and the violation names the path, with no port.

        PASSES ON BASE: SSLSocket.connect() was checked by family there too; no test held it (#43).
        """
        server, path = unix_stream_listener
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
            sock = _unconnected_ssl_socket(socket.AF_UNIX)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                sock.connect(path)

            assert (exc_info.value.host, exc_info.value.port) == (f'unix:{path}', None)

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

        with pytest.raises(BlockingIOError):
            server.accept()

    @requires_af_unix
    def it_allows_a_wrapped_unix_socket_connecting_for_medium_test__control(
        self, unix_stream_listener: tuple[socket.socket, str]
    ) -> None:
        """Verify a medium test may connect an AF_UNIX SSLSocket: local IPC.

        PASSES ON BASE: no test held it (#43).
        """
        server, path = unix_stream_listener
        blocker = SocketPatchingNetworkBlocker()
        sock = None

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            sock = _unconnected_ssl_socket(socket.AF_UNIX)

            sock.connect(path)

            assert sock.getpeername() == path

        finally:
            blocker.reset()
            if sock is not None:
                sock.close()

        server.settimeout(1.0)
        accepted, _ = server.accept()
        accepted.close()


async def _send_one_datagram(address: tuple[str, int]) -> None:
    """Open an unconnected UDP datagram endpoint on a fresh loop and send one datagram to address."""
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, family=socket.AF_INET)
    try:
        transport.sendto(b'x', address)
    finally:
        transport.close()


async def _send_text_as_a_datagram(address: tuple[str, int]) -> None:
    """Send a str, which a datagram transport refuses with TypeError, to address."""
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, family=socket.AF_INET)
    try:
        transport.sendto('x', address)  # type: ignore[arg-type]
    finally:
        transport.close()


async def _send_one_datagram_connected(address: tuple[str, int]) -> None:
    """Open a UDP datagram endpoint connected to address and send one datagram, naming no address."""
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, remote_addr=address)
    try:
        transport.sendto(b'x')
    finally:
        transport.close()


async def _send_one_datagram_unconnected_remote(address: tuple[str, int]) -> None:
    """Send one datagram on an endpoint made with remote_addr and allow_broadcast, which asyncio does not connect."""
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        asyncio.DatagramProtocol, remote_addr=address, allow_broadcast=True
    )
    try:
        transport.sendto(b'x')
    finally:
        transport.close()


async def _send_to_another_address_on_an_unconnected_remote(remote: tuple[str, int], address: tuple[str, int]) -> None:
    """Send one datagram to address on an endpoint made with remote_addr and allow_broadcast, which asyncio refuses."""
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(
        asyncio.DatagramProtocol, remote_addr=remote, allow_broadcast=True
    )
    try:
        transport.sendto(b'x', address)
    finally:
        transport.close()


class _FullOnceSocket(socket.socket):
    """A real socket whose first sendto() finds its buffer full: it raises BlockingIOError and sends nothing.

    Put under the blocker's socket class (it is socket.socket when the blocker activates), so the
    blocker checks a send before this class refuses it, as the kernel refuses one with EAGAIN.
    """

    full = True

    def sendto(self, data: object, *args: object) -> int:
        if self.full:
            self.full = False
            raise BlockingIOError
        return super().sendto(data, *args)  # type: ignore[call-overload,no-any-return]


async def _send_one_datagram_after_a_full_buffer(address: tuple[str, int]) -> None:
    """Send one datagram through an unconnected endpoint whose socket's buffer is full at first.

    The transport keeps the datagram and sends it from the event loop once the socket is writable.
    """
    loop = asyncio.get_running_loop()
    transport, _ = await loop.create_datagram_endpoint(asyncio.DatagramProtocol, family=socket.AF_INET)
    try:
        transport.sendto(b'x', address)
        for _ in range(100):  # until the event loop has sent what the transport kept
            if not transport._buffer:  # type: ignore[attr-defined]
                break
            await asyncio.sleep(0)
    finally:
        transport.close()


async def _sock_sendto_after_a_full_buffer(address: tuple[str, int]) -> None:
    """Send one datagram with loop.sock_sendto() on a socket whose buffer is full at first: asyncio retries it."""
    loop = asyncio.get_running_loop()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setblocking(False)  # noqa: FBT003
    try:
        await loop.sock_sendto(sock, b'x', address)
    finally:
        sock.close()


@pytest.mark.medium
class DescribeSocketPatchingNetworkBlockerAsyncioDatagrams:
    """An asyncio datagram transport's sendto() raises the violation in its caller (#43).

    The transport catches what its socket's sendto() raises, logs a fatal write error and closes
    itself, so a violation raised there was swallowed and the test passed.
    """

    def it_raises_the_violation_in_the_code_that_sends_for_small_test(
        self, udp_localhost_server: tuple[socket.socket, tuple[str, int]]
    ) -> None:
        """Verify transport.sendto() raises in the sending coroutine, and nothing is sent."""
        server, address = udp_localhost_server
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                asyncio.run(_send_one_datagram(address))

        finally:
            blocker.reset()

        assert (exc_info.value.host, exc_info.value.port) == address
        with pytest.raises(BlockingIOError):
            server.recv(16)

    def it_raises_the_violation_for_a_remote_address_asyncio_did_not_connect_for_small_test(
        self, udp_localhost_server: tuple[socket.socket, tuple[str, int]]
    ) -> None:
        """Verify sendto(data) on an endpoint made with remote_addr and allow_broadcast raises in the sender.

        asyncio remembers that remote address without connecting the socket to it, so no connect() checked it.
        """
        server, address = udp_localhost_server
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                asyncio.run(_send_one_datagram_unconnected_remote(address))

        finally:
            blocker.reset()

        assert (exc_info.value.host, exc_info.value.port) == address
        with pytest.raises(BlockingIOError):
            server.recv(16)

    @pytest.mark.parametrize('test_size', [TestSize.SMALL, TestSize.MEDIUM])
    def it_raises_asyncios_value_error_for_another_address_on_an_endpoint_with_a_remote_one(
        self, udp_localhost_server: tuple[socket.socket, tuple[str, int]], test_size: TestSize
    ) -> None:
        """Verify sendto(data, other) on an endpoint with an unconnected external remote address gets asyncio's error.

        asyncio refuses any address but the remote one and sends nothing, so nothing was attempted: the
        blocker reported a violation for the remote address instead (#51).
        """
        server, address = udp_localhost_server
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(test_size, EnforcementMode.STRICT)

            with pytest.raises(ValueError, match='Invalid address') as exc_info:
                asyncio.run(_send_to_another_address_on_an_unconnected_remote(('93.184.216.34', 9), address))

        finally:
            blocker.reset()

        assert not isinstance(exc_info.value, NetworkAccessViolationError)
        with pytest.raises(BlockingIOError):
            server.recv(16)

    @pytest.mark.parametrize('send', [_send_one_datagram, _send_one_datagram_unconnected_remote])
    def it_records_a_warn_mode_send_once_for_small_test(
        self,
        udp_localhost_server: tuple[socket.socket, tuple[str, int]],
        send: Callable[[tuple[str, int]], Coroutine[object, object, None]],
    ) -> None:
        """Verify a WARN-mode datagram is one violation, and is sent (#51).

        The transport's check recorded it, then the check of the socket it sends on recorded it again.
        """
        server, address = udp_localhost_server
        violations: list[str] = []
        blocker = SocketPatchingNetworkBlocker()
        blocker.violation_callback = lambda _kind, _nodeid, details, **_flags: violations.append(details)

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            asyncio.run(send(address))
        finally:
            blocker.reset()

        assert violations == [f'Attempted network connection to {address[0]}:{address[1]}']
        server.settimeout(1.0)
        assert server.recv(16) == b'x'

    @pytest.mark.parametrize('send', [_send_one_datagram_after_a_full_buffer, _sock_sendto_after_a_full_buffer])
    def it_records_a_warn_mode_datagram_a_full_buffer_kept_back_once_for_small_test(
        self,
        udp_localhost_server: tuple[socket.socket, tuple[str, int]],
        send: Callable[[tuple[str, int]], Coroutine[object, object, None]],
    ) -> None:
        """Verify a WARN-mode datagram the socket could not take at once is one violation, and is sent (#57).

        The transport's check recorded it, then the event loop sent it from the transport's buffer and its
        socket's check recorded it again; loop.sock_sendto() retried the send, which was checked again too.
        """
        server, address = udp_localhost_server
        violations: list[str] = []
        socket_class = socket.socket
        blocker = SocketPatchingNetworkBlocker()
        blocker.violation_callback = lambda _kind, _nodeid, details, **_flags: violations.append(details)

        try:
            socket.socket = _FullOnceSocket  # type: ignore[misc]
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)
            asyncio.run(send(address))
        finally:
            blocker.reset()
            socket.socket = socket_class  # type: ignore[misc]

        assert violations == [f'Attempted network connection to {address[0]}:{address[1]}']
        server.settimeout(1.0)
        assert server.recv(16) == b'x'

    def it_sends_to_localhost_for_medium_test__control(
        self, udp_localhost_server: tuple[socket.socket, tuple[str, int]]
    ) -> None:
        """Verify a medium test's datagram to localhost still goes out.

        PASSES ON BASE: the socket's own check allowed it there too.
        """
        server, address = udp_localhost_server
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            asyncio.run(_send_one_datagram(address))
        finally:
            blocker.reset()

        server.settimeout(1.0)
        assert server.recv(16) == b'x'

    def it_sends_on_a_connected_endpoint_to_localhost_for_medium_test__control(
        self, udp_localhost_server: tuple[socket.socket, tuple[str, int]]
    ) -> None:
        """Verify a connected endpoint's sendto(data), which names no address, sends to the peer connect() checked.

        PASSES ON BASE: the socket's own check allowed it there too.
        """
        server, address = udp_localhost_server
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            asyncio.run(_send_one_datagram_connected(address))
        finally:
            blocker.reset()

        server.settimeout(1.0)
        assert server.recv(16) == b'x'

    def it_raises_the_transports_type_error_for_data_that_is_not_bytes_for_small_test(
        self, udp_localhost_server: tuple[socket.socket, tuple[str, int]]
    ) -> None:
        """Verify sendto() of a str gets the transport's TypeError, not a violation, and nothing is sent.

        PASSES ON BASE: the transport checked the data before its socket's sendto() was reached.
        """
        server, address = udp_localhost_server
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

            with pytest.raises(TypeError) as exc_info:
                asyncio.run(_send_text_as_a_datagram(address))

        finally:
            blocker.reset()

        assert 'bytes-like' in str(exc_info.value)
        with pytest.raises(BlockingIOError):
            server.recv(16)


@pytest.mark.medium
class DescribeSocketPatchingNetworkBlockerNameLookupReports:
    """A refused name lookup is reported as one (#43)."""

    def it_says_a_small_test_building_an_http_server_looked_a_name_up(self) -> None:
        """Verify HTTPServer(('127.0.0.1', 0), ...) is refused for the getfqdn() it makes, and the message says so.

        It said 'network connection to 127.0.0.1:0' and suggested HTTP mocking libraries.
        """
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)

            with pytest.raises(NetworkAccessViolationError) as exc_info:
                HTTPServer(('127.0.0.1', 0), BaseHTTPRequestHandler)

        finally:
            blocker.reset()

        message = str(exc_info.value)
        assert 'Attempted name lookup of 127.0.0.1 (socket.getfqdn())' in message
        assert '127.0.0.1:0' not in message
        assert 'http.server.HTTPServer' in message


class _EncodesElsewhere(str):
    """A host the real resolvers look up as 93.184.216.34, whatever it holds: they ask a str subclass's own encode()."""

    __slots__ = ()

    def encode(self, encoding: str = 'utf-8', errors: str = 'strict') -> bytes:
        return b'93.184.216.34'


@pytest.mark.medium
class DescribeSocketPatchingNetworkBlockerHostSubclasses:
    """The real resolvers look up the host the blocker checked, not what a str subclass's encode() says (#51)."""

    @pytest.mark.parametrize(
        ('resolve', 'resolved'),
        [
            (lambda host: socket.getaddrinfo(host, 9, flags=socket.AI_NUMERICHOST)[0][4][0], '127.0.0.1'),
            (lambda host: socket.gethostbyname(host), '127.0.0.1'),
            (lambda host: socket.gethostbyname_ex(host)[2], ['127.0.0.1']),
        ],
        ids=['getaddrinfo', 'gethostbyname', 'gethostbyname_ex'],
    )
    def it_resolves_the_loopback_host_a_medium_test_was_allowed(
        self, resolve: Callable[[str], object], resolved: object
    ) -> None:
        """Verify a numeric loopback host of a str subclass resolves to itself, not to the address its encode() names.

        Numeric hosts, so nothing is looked up off the machine either way.
        """
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.MEDIUM, EnforcementMode.STRICT)
            result = resolve(_EncodesElsewhere('127.0.0.1'))
        finally:
            blocker.reset()

        assert result == resolved


@pytest.mark.large
class DescribeSocketPatchingNetworkBlockerExternalNetworkTests:
    """Tests requiring external network access.

    These tests need to make actual network connections to verify
    the blocker allows connections in specific modes. They are marked
    large because medium tests are restricted to localhost only.
    """

    def it_allows_all_connections_for_large_test(self) -> None:
        """Verify all connections are allowed for large tests.

        Note: We cannot actually connect since the host may not exist,
        but the blocker should not raise NetworkAccessViolationError.
        """
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.LARGE, EnforcementMode.STRICT)

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.5)

            # The blocker should NOT raise NetworkAccessViolationError
            # We expect a socket error instead (DNS failure, timeout, etc.)
            with pytest.raises((socket.gaierror, OSError, TimeoutError)):
                sock.connect(('nonexistent.invalid.example', 80))

        finally:
            blocker.reset()
            sock.close()

    def it_allows_connection_in_warn_mode(self) -> None:
        """Verify connections proceed in WARN mode (no exception raised)."""
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.WARN)

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.5)

            # In WARN mode, should NOT raise NetworkAccessViolationError
            # Should get a socket error instead since we're trying to connect
            # to a nonexistent host
            with pytest.raises((socket.gaierror, OSError, TimeoutError)):
                sock.connect(('nonexistent.invalid.example', 80))

        finally:
            blocker.reset()
            sock.close()

    def it_allows_connection_in_off_mode(self) -> None:
        """Verify connections proceed in OFF mode (no interception)."""
        blocker = SocketPatchingNetworkBlocker()

        try:
            blocker.activate(TestSize.SMALL, EnforcementMode.OFF)

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(0.5)

            # In OFF mode, should NOT raise NetworkAccessViolationError
            with pytest.raises((socket.gaierror, OSError, TimeoutError)):
                sock.connect(('nonexistent.invalid.example', 80))

        finally:
            blocker.reset()
            sock.close()
