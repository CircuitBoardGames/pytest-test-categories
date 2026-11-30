"""Production network blocker adapter using socket patching.

This module provides the production implementation of NetworkBlockerPort that
actually intercepts network connections by patching the socket module.

The SocketPatchingNetworkBlocker follows hexagonal architecture principles:
- Implements the NetworkBlockerPort interface (port)
- Patches socket.socket to intercept connection attempts
- Patches the socket module's name resolvers (getaddrinfo and friends)
- Patches ssl.SSLSocket's connect(), connect_ex() and sendto(), which do not reach the patched class
- Raises NetworkAccessViolationError on unauthorized connections
- Restores original socket behavior on deactivation

Example:
    >>> blocker = SocketPatchingNetworkBlocker()
    >>> try:
    ...     blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
    ...     # Any connect()/connect_ex(), or sendto()/sendmsg() with a destination, is now checked
    ... finally:
    ...     blocker.deactivate()  # Restore original socket behavior

Destinations checked: the address passed to connect() and connect_ex(), and the destination address
passed to sendto() and sendmsg(), which a connectionless (e.g. SOCK_DGRAM) socket can use to send
without ever calling connect(). All four go through one check, with the same rules per family:
    - AF_INET / AF_INET6 with a (host, port, ...) tuple: checked by host. SMALL blocks all,
      MEDIUM allows localhost only, LARGE/XLARGE allow all.
    - AF_UNIX (a str/bytes filesystem path, or a Linux abstract-namespace name): local IPC that
      never leaves the machine. SMALL blocks it, MEDIUM allows it, LARGE/XLARGE allow it.
    - Every other family (AF_PACKET, AF_NETLINK, AF_BLUETOOTH, AF_VSOCK, ...) and any address
      that is not a (host, port) tuple on an IP socket: not provably local, so SMALL and MEDIUM
      block it and LARGE/XLARGE allow it.

Out of scope (not intercepted):
    - send()/sendall()/sendmsg() without a destination address: they can only reach the peer an
      earlier connect() named, and that connect() was checked.
    - sockets created before activation, and sockets made through a `socket` class bound earlier
      (`from socket import socket` at import time): they are not instances of the patched class.
      socket.socketpair() and socket.fromfd() are covered: the stdlib builds them from the
      module's `socket` name, which is the patched class while the blocker is active.
      ssl.SSLSocket is such a class (bound when ssl was imported); it is covered by patching its
      connect(), connect_ex() and sendto() directly. A subclass of it that overrides one of these
      without calling super() is not.

See Also:
    - NetworkBlockerPort: The abstract interface in ports/network.py
    - FakeNetworkBlocker: Test adapter in adapters/fake_network.py
    - WallTimer: Similar production adapter pattern for timing

"""

from __future__ import annotations

import contextlib
import functools
import os
import socket
import threading
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
)

from pydantic import Field

try:
    import ssl
except ImportError:  # pragma: no cover - only a Python built without OpenSSL lacks ssl
    ssl = None  # type: ignore[assignment]

from pytest_test_categories.exceptions import (
    UNIX_SOCKET_LABEL_PREFIX,
    NetworkAccessViolationError,
    describe_network_target,
)
from pytest_test_categories.ports.network import (
    EnforcementMode,
    NetworkBlockerPort,
    is_localhost,
)
from pytest_test_categories.types import TestSize

if TYPE_CHECKING:
    from collections.abc import Iterator


# Name resolution entry points on the socket module. None of these construct a socket.socket, so
# none were reached by patching that class. gethostbyaddr() looks an address or name up (a reverse
# lookup for an address), and getfqdn() resolves through gethostbyaddr().
_RESOLVER_NAMES = ('getaddrinfo', 'gethostbyname', 'gethostbyname_ex', 'getnameinfo', 'gethostbyaddr', 'getfqdn')

# The keyword a resolver accepts its host under. The C resolvers take it positionally only.
_RESOLVER_HOST_KEYWORDS = {'getaddrinfo': 'host', 'getfqdn': 'name'}

# The host a resolver uses when the caller passes none: getfqdn() means getfqdn('').
_RESOLVER_HOST_DEFAULTS = {'getfqdn': ''}

# getfqdn() replaces these names (after strip()) with gethostname(): each names the local host.
_GETFQDN_LOCAL_HOST_NAMES = frozenset({'', '0.0.0.0', '::'})  # noqa: S104 - compared, never bound

# Marks a resolver call that passed no host and has no default; the real resolver raises TypeError.
_NO_HOST = object()


def _ssl_connect_destination(args: tuple[Any, ...], kwargs: dict[str, Any]) -> object:
    """Return the address of an SSLSocket.connect(addr) or connect_ex(addr) call, or None."""
    return args[0] if args else kwargs.get('addr')


def _ssl_sendto_destination(args: tuple[Any, ...], kwargs: dict[str, Any]) -> object:
    """Return the address of an SSLSocket.sendto(data, flags_or_addr, addr=None) call, or None.

    As in SSLSocket.sendto itself: with no addr, flags_or_addr is the address.
    """
    addr = args[2] if len(args) > 2 else kwargs.get('addr')  # noqa: PLR2004 - (data, flags_or_addr, addr)
    if addr is not None:
        return addr
    return args[1] if len(args) > 1 else kwargs.get('flags_or_addr')


# ssl.SSLSocket subclasses the socket class bound when ssl was imported, not the patched one, and
# its connect()/connect_ex() (through _real_connect) and sendto() call that class's methods with
# super(): none of them reach the patched socket class. sendto() connects too, on an unconnected
# SSLSocket, with MSG_FASTOPEN (TCP Fast Open). sendmsg() is absent: SSLSocket.sendmsg always raises.
_SSL_SOCKET_DESTINATIONS: dict[str, Callable[[tuple[Any, ...], dict[str, Any]], object]] = {
    'connect': _ssl_connect_destination,
    'connect_ex': _ssl_connect_destination,
    'sendto': _ssl_sendto_destination,
}

# Families whose connect() address is a (host, port, ...) tuple naming an IP endpoint.
_IP_FAMILIES = frozenset({socket.AF_INET, socket.AF_INET6})

# Not every platform has unix-domain sockets (older Windows builds lack AF_UNIX).
_AF_UNIX = getattr(socket, 'AF_UNIX', None)

# Minimum length of an IP address tuple: (host, port).
_MIN_IP_ADDRESS_LENGTH = 2

# sendto(data, address) and sendto(data, flags, address): the argument counts after data that name a
# destination. Any other count is a TypeError the real sendto() raises.
_SENDTO_ADDRESS_ARITIES = frozenset({1, 2})

# sendmsg(buffers[, ancdata[, flags[, address]]]): the index of address among the arguments after
# buffers. A missing or None address sends to the connected peer.
_SENDMSG_ADDRESS_INDEX = 2


def _describe_non_ip_address(family: int | None, address: object) -> str:
    """Render a non-(host, port) connect() target as the host shown in violations.

    Args:
        family: The socket's address family.
        address: The address passed to connect()/connect_ex().

    Returns:
        A readable label, e.g. 'unix:/var/run/docker.sock', 'unix:@abstract-name'.

    """
    if family == _AF_UNIX and isinstance(address, (str, bytes, bytearray)):
        path = os.fsdecode(bytes(address)) if isinstance(address, (bytes, bytearray)) else address
        # A leading NUL marks a Linux abstract-namespace name; '@' is the conventional spelling.
        label = f'@{path[1:]}' if path.startswith('\0') else path
        return f'{UNIX_SOCKET_LABEL_PREFIX}{label}'

    family_name = getattr(family, 'name', str(family))
    return f'{family_name}:{address!r}'


def _resolver_host_argument(resolver_name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> object:
    """Return the host argument of a resolver call, however it was passed.

    Args:
        resolver_name: The socket module resolver being called.
        args: The positional arguments of the call.
        kwargs: The keyword arguments of the call.

    Returns:
        The first positional argument, else the host keyword the resolver accepts, else the
        resolver's default host, else _NO_HOST.

    """
    if args:
        return args[0]

    keyword = _RESOLVER_HOST_KEYWORDS.get(resolver_name)
    if keyword is not None and keyword in kwargs:
        return kwargs[keyword]

    return _RESOLVER_HOST_DEFAULTS.get(resolver_name, _NO_HOST)


def _resolver_host(resolver_name: str, first_arg: object) -> str:
    """Return the host a resolver call is about, as the string is_localhost() checks.

    The resolvers do not share a first argument, so its raw str() is not the host:

    - getnameinfo(sockaddr, flags) takes an address tuple; the host is its first element.
      CPython resolves that element with AI_NUMERICHOST, so it is always an address.
    - getaddrinfo(None, port) names no host at all. It returns the loopback addresses (or the
      wildcard ones, with AI_PASSIVE) without any lookup, so it is resolution of localhost.
    - getfqdn(name) strips the name, and replaces '', '0.0.0.0' and '::' with the local host's
      own name (gethostname()), so those name the local host. Of a bytes name only the empty
      one does: getfqdn() compares with the str names.
    - Every resolver accepts a bytes host, whose str() would be "b'localhost'".

    Args:
        resolver_name: The socket module resolver being called.
        first_arg: The first argument the caller passed to it.

    Returns:
        The host the call resolves. An argument that is none of the above is stringified, which
        no localhost check accepts, so the call is treated as reaching an external host.

    """
    host = first_arg
    if resolver_name == 'getnameinfo' and isinstance(first_arg, tuple) and first_arg:
        host = first_arg[0]

    if host is None:
        return 'localhost'

    if resolver_name == 'getfqdn' and isinstance(host, (str, bytes, bytearray)):
        # Before decoding, as getfqdn() itself decides: an empty name of either type is the local
        # host, but it compares with the str names only, so b'0.0.0.0' is looked up as given.
        host = host.strip()
        if not host or (isinstance(host, str) and host in _GETFQDN_LOCAL_HOST_NAMES):
            return 'localhost'

    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode('ascii', errors='replace')

    return str(host)


class SocketPatchingNetworkBlocker(NetworkBlockerPort):
    """Production adapter that patches socket.socket to block network access.

    This adapter intercepts socket connections by replacing socket.socket with
    a wrapper class that checks permissions before allowing connections, and
    before sendto()/sendmsg() send to a destination address. Every
    address family is checked, not only (host, port) tuples: see the module
    docstring for the per-family rules (AF_UNIX is blocked for SMALL tests and
    allowed for MEDIUM tests).

    The patching is reversible - deactivate() restores the original socket class.

    Attributes:
        state: Current blocker state (inherited from NetworkBlockerPort).
        current_test_size: The test size set during activation.
        current_enforcement_mode: The enforcement mode set during activation.
        current_test_nodeid: The pytest node ID of the current test.

    Warning:
        This adapter modifies global state (socket.socket). Always use in a
        try/finally block or context manager to ensure cleanup.

    Example:
        >>> blocker = SocketPatchingNetworkBlocker()
        >>> try:
        ...     blocker.activate(TestSize.SMALL, EnforcementMode.STRICT)
        ...     requests.get('https://example.com')  # Raises NetworkAccessViolationError
        ... finally:
        ...     blocker.deactivate()

    """

    current_test_size: TestSize | None = Field(default=None, description='Test size')
    current_enforcement_mode: EnforcementMode | None = Field(default=None, description='Enforcement mode')
    current_test_nodeid: str = Field(default='', description='Test node ID')

    def model_post_init(self, context: object, /) -> None:  # noqa: ARG002
        """Initialize post-Pydantic setup, storing reference to original socket."""
        # Store the original socket class as a private attribute (not a Pydantic field)
        # This ensures we can always restore it even if patched multiple times
        object.__setattr__(self, '_original_socket_class', None)
        object.__setattr__(self, '_original_resolvers', {})
        object.__setattr__(self, '_resolving', threading.local())
        object.__setattr__(self, '_original_ssl_socket_methods', {})

    def _do_activate(self, test_size: TestSize, enforcement_mode: EnforcementMode) -> None:
        """Install socket wrapper to intercept connection attempts.

        Installs a wrapper socket class that intercepts connect()/connect_ex() calls and
        sendto()/sendmsg() destinations, and checks them against the test size restrictions.

        Args:
            test_size: The size category of the current test.
            enforcement_mode: How to handle violations.

        """
        self.current_test_size = test_size
        self.current_enforcement_mode = enforcement_mode

        # Store original socket class before patching
        object.__setattr__(self, '_original_socket_class', socket.socket)

        # Create and install the patched socket class
        socket.socket = self._create_patched_socket_class()  # type: ignore[misc,assignment]

        # DNS DOES NOT GO THROUGH socket.socket. getaddrinfo and friends resolve a name without
        # ever constructing one, so patching the class alone left name resolution -- the first
        # thing most network code does, and a real dependency on the outside world -- entirely
        # unintercepted. A small test doing a DNS lookup passed while the scenario asserting it
        # fails did not.
        object.__setattr__(
            self,
            '_original_resolvers',
            {name: getattr(socket, name) for name in _RESOLVER_NAMES if hasattr(socket, name)},
        )
        for resolver_name in object.__getattribute__(self, '_original_resolvers'):
            setattr(socket, resolver_name, self._create_patched_resolver(resolver_name))

        # TLS DOES NOT GO THROUGH THE PATCHED CLASS EITHER: see _SSL_SOCKET_DESTINATIONS.
        ssl_socket_class = getattr(ssl, 'SSLSocket', None)
        object.__setattr__(
            self,
            '_original_ssl_socket_methods',
            {
                name: vars(ssl_socket_class)[name]
                for name in _SSL_SOCKET_DESTINATIONS
                if ssl_socket_class is not None and name in vars(ssl_socket_class)
            },
        )
        for method_name, method in object.__getattribute__(self, '_original_ssl_socket_methods').items():
            setattr(ssl_socket_class, method_name, self._create_patched_ssl_socket_method(method_name, method))

    def _do_deactivate(self) -> None:
        """Restore the original socket.socket class and name resolvers saved during activation."""
        self._restore_socket_module()

    def _restore_socket_module(self) -> None:
        """Put back every socket module attribute activation replaced: the class and the resolvers."""
        original = object.__getattribute__(self, '_original_socket_class')
        if original is not None:
            socket.socket = original  # type: ignore[misc]

        original_resolvers = object.__getattribute__(self, '_original_resolvers')
        for resolver_name, resolver_fn in (original_resolvers or {}).items():
            setattr(socket, resolver_name, resolver_fn)

        original_ssl_socket_methods = object.__getattribute__(self, '_original_ssl_socket_methods')
        for method_name, method in (original_ssl_socket_methods or {}).items():
            setattr(ssl.SSLSocket, method_name, method)

        # Forgotten once restored: a second restore (reset() after deactivate()) would undo a
        # patch another blocker installed in the meantime.
        object.__setattr__(self, '_original_socket_class', None)
        object.__setattr__(self, '_original_resolvers', {})
        object.__setattr__(self, '_original_ssl_socket_methods', {})

    def _create_patched_ssl_socket_method(self, name: str, original: Callable[..., Any]) -> Callable[..., Any]:
        """Create an ssl.SSLSocket method wrapper that checks the destination it names.

        Args:
            name: The SSLSocket method being wrapped: connect, connect_ex or sendto.
            original: The method being replaced, bound now for the reason resolvers bind theirs.

        Returns:
            A wrapper that applies the connect() check to the destination, then delegates.

        """
        blocker = self
        find_destination = _SSL_SOCKET_DESTINATIONS[name]

        @functools.wraps(original)
        def patched_method(sock: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            """Check the destination, if the call names one, then delegate to the real method."""
            # None is not a destination: the real method rejects it (TypeError), or sendto()
            # sends to the connected peer, which connect() checked.
            address = find_destination(args, kwargs)
            if address is not None:
                blocker._check_socket_connect(getattr(sock, 'family', None), address)  # noqa: SLF001

            # Bound as attribute access would bind it: a function gets the socket, and an object
            # that is no descriptor (a MagicMock a fixture put on SSLSocket) is called without it,
            # as it was before this wrapper stood in front of it.
            bind = getattr(type(original), '__get__', None)
            target = original if bind is None else bind(original, sock, type(sock))
            return target(*args, **kwargs)

        return patched_method

    def _create_patched_resolver(self, name: str) -> Callable[..., Any]:
        """Create a name-resolution wrapper.

        Args:
            name: The socket module resolver being wrapped.

        Returns:
            A wrapper that checks permissions before resolving.

        """
        blocker = self
        # Bound now, not looked up on each call: a reference to this wrapper that outlives the
        # blocker (`from socket import getaddrinfo` inside a test) must still resolve after the
        # saved originals are forgotten.
        original = object.__getattribute__(self, '_original_resolvers')[name]

        def patched_resolver(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            """Check permissions then delegate to the real resolver."""
            host = _resolver_host_argument(name, args, kwargs)
            # No host to check (the real resolver raises TypeError), or a resolver this blocker
            # already checked is calling this one: getfqdn('') checked the local host, then looks
            # up gethostname() through the module's gethostbyaddr.
            if host is _NO_HOST or blocker._is_resolving():  # noqa: SLF001
                return original(*args, **kwargs)

            # Port 0: a resolution is not a connection, so there is no port to report. The check
            # only distinguishes localhost from everything else, which is a property of the host.
            target_host = _resolver_host(name, host)
            if not blocker._do_check_connection_allowed(target_host, 0):  # noqa: SLF001
                blocker._do_on_violation(target_host, 0, blocker.current_test_nodeid)  # noqa: SLF001

            with blocker._resolution_checked():  # noqa: SLF001
                return original(*args, **kwargs)

        return patched_resolver

    @contextlib.contextmanager
    def _resolution_checked(self) -> Iterator[None]:
        """Mark this thread as inside a resolver call this blocker has already checked.

        getfqdn() resolves through the socket module's gethostbyaddr(), which is wrapped too.
        Without this, getfqdn('') in a medium test would be refused for the local host's own name,
        which is not 'localhost', and a WARN-mode getfqdn() of an external host would be recorded
        twice. Thread-local, so a lookup in another thread is still checked; per blocker, so nested
        blockers each check once.
        """
        resolving = object.__getattribute__(self, '_resolving')
        resolving.depth = getattr(resolving, 'depth', 0) + 1
        try:
            yield
        finally:
            resolving.depth -= 1

    def _is_resolving(self) -> bool:
        """Return True when this thread is inside a resolver call this blocker already checked."""
        return getattr(object.__getattribute__(self, '_resolving'), 'depth', 0) > 0

    def _do_check_connection_allowed(self, host: str, port: int) -> bool:  # noqa: ARG002
        """Check if connection to host:port is allowed by test size rules.

        Rules applied:
        - SMALL: Block all network access
        - MEDIUM: Allow localhost only
        - LARGE/XLARGE: Allow all connections

        Args:
            host: The target hostname or IP address.
            port: The target port number.

        Returns:
            True if the connection is allowed, False if it should be blocked.

        """
        if self.current_test_size == TestSize.SMALL:
            # Small tests cannot access any network
            return False

        if self.current_test_size == TestSize.MEDIUM:
            # Medium tests can only access localhost
            return is_localhost(host)

        # Large and XLarge tests can access any network
        return True

    def _is_non_ip_connection_allowed(self, family: int | None) -> bool:
        """Check if a connect() to a non-(host, port) address is allowed by test size rules.

        Rules applied:
        - SMALL: Block all of them
        - MEDIUM: Allow AF_UNIX only (local IPC, never leaves the machine); block every other
          family, since none can be shown to stay on localhost
        - LARGE/XLARGE: Allow all of them

        Args:
            family: The socket's address family.

        Returns:
            True if the connection is allowed, False if it should be blocked.

        """
        if self.current_test_size == TestSize.SMALL:
            return False

        if self.current_test_size == TestSize.MEDIUM:
            return _AF_UNIX is not None and family == _AF_UNIX

        return True

    def _check_socket_connect(self, family: int | None, address: object) -> None:
        """Enforce the size rules on a socket destination of any address family.

        This is the one check for every destination a socket names: the address passed to
        connect() and connect_ex(), and the destination passed to sendto() and sendmsg().

        An AF_INET/AF_INET6 (host, port, ...) tuple is checked by host. Anything else -- an
        AF_UNIX path, an abstract-namespace name, another family's address, or a malformed IP
        address -- used to skip the check entirely and connect unconditionally.

        Args:
            family: The socket's address family, or None for a socket class with no family
                attribute (a stand-in, not a real socket), which is judged by the address alone.
            address: The destination address.

        Raises:
            NetworkAccessViolationError: If the connection is not allowed and enforcement
                mode is STRICT.

        """
        is_ip_family = family is None or family in _IP_FAMILIES
        if is_ip_family and isinstance(address, tuple) and len(address) >= _MIN_IP_ADDRESS_LENGTH:
            host, port = address[0], address[1]
            allowed = self._do_check_connection_allowed(host, port)
        else:
            # None: a non-IP address has no port, so none is reported.
            host, port = _describe_non_ip_address(family, address), None
            allowed = self._is_non_ip_connection_allowed(family)

        if not allowed:
            self._do_on_violation(host, port, self.current_test_nodeid)

    def _do_on_violation(self, host: str, port: int | None, test_nodeid: str) -> None:
        """Handle a network access violation based on enforcement mode.

        Behavior:
        - STRICT: Record violation and raise NetworkAccessViolationError
        - WARN: Record violation, allow connection to proceed
        - OFF: Do nothing

        Args:
            host: The attempted destination host, or the label of a non-IP address.
            port: The attempted destination port, or None for an address that has no port.
            test_nodeid: The pytest node ID of the violating test.

        Raises:
            NetworkAccessViolationError: If enforcement mode is STRICT.

        """
        is_strict = self.current_enforcement_mode == EnforcementMode.STRICT
        details = f'Attempted network connection to {describe_network_target(host, port)}'

        # Record violation via callback if set
        if self.violation_callback is not None:
            callback = self.violation_callback
            if callable(callback):
                callback('network', test_nodeid, details, failed=is_strict)

        if is_strict:
            # test_size is guaranteed to be set when ACTIVE (checked by icontract)
            raise NetworkAccessViolationError(
                test_size=self.current_test_size,  # type: ignore[arg-type]
                test_nodeid=test_nodeid,
                host=host,
                port=port,
            )

    def reset(self) -> None:
        """Reset blocker to initial state, restoring original socket.

        This is safe to call regardless of current state.

        """
        # Restore the original socket class and resolvers, as deactivate() does. Nothing is restored
        # when deactivate() already did it.
        self._restore_socket_module()

        super().reset()
        self.current_test_size = None
        self.current_enforcement_mode = None
        self.current_test_nodeid = ''

    def _create_patched_socket_class(self) -> type:
        """Create a socket class that intercepts connections.

        Returns:
            A socket subclass that checks connections against blocker rules.

        """
        blocker = self
        original_socket = object.__getattribute__(self, '_original_socket_class')

        class BlockingSocket(original_socket):  # type: ignore[valid-type,misc]
            """Socket wrapper that enforces network blocking rules."""

            def connect(self, address: tuple[str, int] | object) -> None:
                """Check permissions then delegate to actual connect.

                Args:
                    address: The target address: a (host, port, ...) tuple for
                        AF_INET/AF_INET6, a path or abstract name for AF_UNIX, or
                        another family's address.

                Raises:
                    NetworkAccessViolationError: If connection is not allowed
                        and enforcement mode is STRICT.

                """
                # Check if connection is allowed (accessing parent via closure)
                blocker._check_socket_connect(getattr(self, 'family', None), address)  # noqa: SLF001

                # If we get here, either:
                # 1. Connection is allowed
                # 2. Enforcement mode is WARN or OFF
                # Proceed with the actual connection
                return super().connect(address)  # type: ignore[no-any-return]

            def connect_ex(self, address: tuple[str, int] | object) -> int:
                """Check permissions then delegate to actual connect_ex.

                Args:
                    address: The target address: a (host, port, ...) tuple for
                        AF_INET/AF_INET6, a path or abstract name for AF_UNIX, or
                        another family's address.

                Returns:
                    0 on success, or an error code.

                Raises:
                    NetworkAccessViolationError: If connection is not allowed
                        and enforcement mode is STRICT.

                """
                # Check if connection is allowed (accessing parent via closure)
                blocker._check_socket_connect(getattr(self, 'family', None), address)  # noqa: SLF001

                # If we get here, proceed with the actual connection
                return super().connect_ex(address)  # type: ignore[no-any-return]

            def sendto(self, data: Any, *args: Any) -> int:  # noqa: ANN401
                """Check the destination then delegate to the actual sendto.

                A connectionless socket sends to the address given here without ever calling
                connect(), so this destination needs the same check connect() applies.

                Args:
                    data: The bytes to send.
                    *args: (address,) or (flags, address), as for socket.sendto.

                Returns:
                    The number of bytes sent.

                Raises:
                    NetworkAccessViolationError: If the destination is not allowed
                        and enforcement mode is STRICT.

                """
                # An address of None is not a destination: the real sendto() rejects it with a
                # TypeError, and the caller must see that, not a violation naming no host.
                if len(args) in _SENDTO_ADDRESS_ARITIES and args[-1] is not None:
                    blocker._check_socket_connect(getattr(self, 'family', None), args[-1])  # noqa: SLF001

                return super().sendto(data, *args)  # type: ignore[no-any-return]

            # Not every platform has sendmsg() (Windows lacks it); defining it there would make
            # hasattr(sock, 'sendmsg') lie, so it is only overridden where the real one exists.
            if hasattr(original_socket, 'sendmsg'):

                def sendmsg(self, buffers: Any, *args: Any) -> int:  # noqa: ANN401
                    """Check the destination, if one is given, then delegate to the actual sendmsg.

                    Args:
                        buffers: The buffers to send.
                        *args: ancdata, flags and address, as for socket.sendmsg. A missing or
                            None address sends to the connected peer, which connect() checked.

                    Returns:
                        The number of bytes sent.

                    Raises:
                        NetworkAccessViolationError: If the destination is not allowed
                            and enforcement mode is STRICT.

                    """
                    if len(args) > _SENDMSG_ADDRESS_INDEX and args[_SENDMSG_ADDRESS_INDEX] is not None:
                        address = args[_SENDMSG_ADDRESS_INDEX]
                        blocker._check_socket_connect(getattr(self, 'family', None), address)  # noqa: SLF001

                    return super().sendmsg(buffers, *args)  # type: ignore[no-any-return]

        return BlockingSocket
