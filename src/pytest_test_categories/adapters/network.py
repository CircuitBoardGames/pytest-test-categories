"""Production network blocker adapter using socket patching.

This module provides the production implementation of NetworkBlockerPort that
actually intercepts network connections by patching the socket module.

The SocketPatchingNetworkBlocker follows hexagonal architecture principles:
- Implements the NetworkBlockerPort interface (port)
- Patches socket.socket to intercept connection attempts
- Patches the socket module's name resolvers (getaddrinfo and friends)
- Patches ssl.SSLSocket's _real_connect() (behind connect() and connect_ex()) and sendto(), which
  do not reach the patched class
- Patches asyncio's datagram transports' sendto(), which swallow what the socket raises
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
    - AF_INET / AF_INET6 with a (host, port, ...) tuple: checked by host (a bytes or bytearray host,
      which the real socket accepts, is checked as the text it spells; a host of a str or bytes
      subclass as what it holds, not what its own methods say). SMALL blocks all, MEDIUM allows
      localhost only, LARGE/XLARGE allow all.
    - AF_UNIX (a str/bytes filesystem path, or a Linux abstract-namespace name): local IPC that
      never leaves the machine. SMALL blocks it, MEDIUM allows it, LARGE/XLARGE allow it.
    - Every other family (AF_PACKET, AF_NETLINK, AF_BLUETOOTH, AF_VSOCK, ...) and any address
      that is not a (host, port) tuple on a socket without an IP family: not provably local, so
      SMALL and MEDIUM block it and LARGE/XLARGE allow it.
A call the real method rejects before it reaches the network (an IP address of the wrong shape or
types, a port outside 0-65535, an AF_UNIX address that is neither a str nor bytes-like, missing or
extra arguments) is passed to it unchecked, so the caller gets that TypeError or OverflowError at
every size. The resolvers do the same for a host argument they reject, and for arguments that do
not fit their parameters. So does an asyncio datagram transport's sendto() to an address other than
the remote one it was made with (ValueError).

What is checked is what the real call gets: a host of a str subclass is handed on as the plain str
it holds (the real socket and resolvers would look it up as what its own encode() returns), and a
port with __index__ as the int it gave, asked once.

A wrapper enforces only while the activation that installed it lasts: one a caller kept (`from
socket import getaddrinfo` during a test), or a socket made during the test, delegates unchecked
once the blocker is deactivated. A blocker deactivated while another one patched over it leaves
that patch in place and the other blocker enforcing; whoever restores later skips the released
wrappers, so nested blockers may be deactivated in any order.

Out of scope (not intercepted):
    - send()/sendall()/sendmsg() without a destination address: they can only reach the peer an
      earlier connect() named, and that connect() was checked.
    - sockets created before activation, and sockets made through a `socket` class bound earlier
      (`from socket import socket` at import time): they are not instances of the patched class.
      socket.socketpair() and socket.fromfd() are covered: the stdlib builds them from the
      module's `socket` name, which is the patched class while the blocker is active.
      ssl.SSLSocket is such a class (bound when ssl was imported); it is covered by patching its
      _real_connect() and sendto() directly. A subclass of it that overrides one of these without
      calling super() is not.
    - datagram transports of event loops other than asyncio's own (uvloop): only asyncio's selector
      and proactor transports are patched; another loop's transport may swallow the violation its
      socket raises, as asyncio's did. The proactor transport is held by tests over a stand-in
      only: no test runs a real proactor loop (Windows).

See Also:
    - NetworkBlockerPort: The abstract interface in ports/network.py
    - FakeNetworkBlocker: Test adapter in adapters/fake_network.py
    - WallTimer: Similar production adapter pattern for timing

"""

from __future__ import annotations

import contextlib
import functools
import operator
import os
import socket
import threading
from asyncio import (
    proactor_events,
    selector_events,
)
from typing import (
    TYPE_CHECKING,
    Any,
)

from pydantic import Field

try:
    import ssl
except ImportError:  # pragma: no cover - only a Python built without OpenSSL lacks ssl
    ssl = None  # type: ignore[assignment]

from pytest_test_categories.exceptions import (
    UNIX_SOCKET_LABEL_PREFIX,
    NetworkAccessViolationError,
    describe_network_violation,
)
from pytest_test_categories.ports.network import (
    EnforcementMode,
    NetworkBlockerPort,
    is_localhost,
)
from pytest_test_categories.types import TestSize

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Iterator,
    )


# The parameters of each resolver, as the real one takes them (the C resolvers take theirs
# positionally only), each returning the argument the call is about: the host, or getnameinfo()'s
# sockaddr. A call that does not fit them is the TypeError the real resolver raises before any lookup.
def _getaddrinfo_host(  # noqa: PLR0913 - getaddrinfo()'s own parameters
    host: object,
    port: object,  # noqa: ARG001
    family: object = 0,  # noqa: ARG001
    type: object = 0,  # noqa: A002, ARG001
    proto: object = 0,  # noqa: ARG001
    flags: object = 0,  # noqa: ARG001
) -> object:
    """Return the host of a getaddrinfo(host, port, family=0, type=0, proto=0, flags=0) call."""
    return host


def _positional_host(host: object, /) -> object:
    """Return the host of a gethostbyname(), gethostbyname_ex() or gethostbyaddr() call."""
    return host


def _getnameinfo_sockaddr(sockaddr: object, flags: object, /) -> object:  # noqa: ARG001
    """Return the sockaddr of a getnameinfo(sockaddr, flags) call."""
    return sockaddr


def _getfqdn_name(name: object = '') -> object:
    """Return the name of a getfqdn(name='') call: getfqdn() means getfqdn('')."""
    return name


# Name resolution entry points on the socket module. None of these construct a socket.socket, so
# none were reached by patching that class. gethostbyaddr() looks an address or name up (a reverse
# lookup for an address), and getfqdn() resolves through gethostbyaddr().
_RESOLVER_HOSTS: dict[str, Callable[..., object]] = {
    'getaddrinfo': _getaddrinfo_host,
    'gethostbyname': _positional_host,
    'gethostbyname_ex': _positional_host,
    'getnameinfo': _getnameinfo_sockaddr,
    'gethostbyaddr': _positional_host,
    'getfqdn': _getfqdn_name,
}
_RESOLVER_NAMES = tuple(_RESOLVER_HOSTS)

# The host types each resolver takes. Any other type is refused by the real resolver before it looks
# anything up: TypeError from the C resolvers, AttributeError from getfqdn() (which strips it).
# getnameinfo() takes a sockaddr tuple instead: see _resolver_rejects().
_RESOLVER_HOST_TYPES: dict[str, tuple[type, ...]] = {
    'getaddrinfo': (type(None), str, bytes),
    'gethostbyname': (str, bytes, bytearray),
    'gethostbyname_ex': (str, bytes, bytearray),
    'gethostbyaddr': (str, bytes, bytearray),
    'getfqdn': (str, bytes, bytearray),
}

# getfqdn() replaces these names (after strip()) with gethostname(): each names the local host.
_GETFQDN_LOCAL_HOST_NAMES = frozenset({'', '0.0.0.0', '::'})  # noqa: S104 - compared, never bound

# Families whose connect() address is a (host, port, ...) tuple naming an IP endpoint.
_IP_FAMILIES = frozenset({socket.AF_INET, socket.AF_INET6})

# Not every platform has unix-domain sockets (older Windows builds lack AF_UNIX).
_AF_UNIX = getattr(socket, 'AF_UNIX', None)

# Length bounds of an IP address tuple: (host, port) for AF_INET, (host, port[, flowinfo[, scope_id]])
# for AF_INET6. The real socket rejects any other length with TypeError.
_MIN_IP_ADDRESS_LENGTH = 2
_MAX_IP_ADDRESS_LENGTH: dict[int, int] = {socket.AF_INET: 2, socket.AF_INET6: 4}

# The host types the real socket accepts in an IP address tuple (anything else is a TypeError).
_IP_HOST_TYPES = (str, bytes, bytearray)

# The highest port of an IP address. The real socket rejects a port outside 0-65535 with OverflowError.
_MAX_PORT = 0xFFFF

# sendto(data, address) and sendto(data, flags, address): the argument counts after data that name a
# destination. Any other count is a TypeError the real sendto() raises.
_SENDTO_ADDRESS_ARITIES = frozenset({1, 2})

# sendmsg(buffers[, ancdata[, flags[, address]]]): the index of address among the arguments after
# buffers. A missing or None address sends to the connected peer; more arguments are a TypeError.
_SENDMSG_ADDRESS_INDEX = 2

# The attributes a wrapper carries: the activation that installed it, and what it wraps.
_WRAPPER_ACTIVATION = '_pytest_test_categories_activation'
_WRAPPER_ORIGINAL = '_pytest_test_categories_original'

# Which activations this thread is inside a checked resolver call of, and which (activation, socket,
# addresses) it is inside a checked class method call that sends through that socket of. Module level,
# not on the blocker: a threading.local cannot be copied or pickled, and a blocker can be.
_RESOLVING = threading.local()
_SENDING = threading.local()


class _Activation:
    """One activate() of a blocker, until its deactivate() or reset().

    It holds what the activation replaced, keyed by (owner, attribute) names so it stays copyable,
    and whether it still holds. Every wrapper it installs carries it, and enforces only while it is
    live: a wrapper that outlives it (kept by a caller, or left under another blocker's patch)
    delegates unchecked, and a later restore skips it.
    """

    def __init__(self) -> None:
        """Start a live activation that has replaced nothing yet."""
        self.live = True
        self.replaced: dict[tuple[str, str], object] = {}

    @contextlib.contextmanager
    def resolving(self) -> Iterator[None]:
        """Mark this thread as inside a resolver call this activation has already checked.

        getfqdn() resolves through the socket module's gethostbyaddr(), which is wrapped too.
        Without this, getfqdn('') in a medium test would be refused for the local host's own name,
        which is not 'localhost', and a WARN-mode getfqdn() of an external host would be recorded
        twice. Per thread, so a lookup in another thread is still checked; per activation, so
        nested blockers each check once.
        """
        checked = getattr(_RESOLVING, 'activations', None)
        if checked is None:
            checked = _RESOLVING.activations = []
        checked.append(self)
        try:
            yield
        finally:
            checked.pop()

    def is_resolving(self) -> bool:
        """Return True when this thread is inside a resolver call this activation already checked."""
        return any(activation is self for activation in getattr(_RESOLVING, 'activations', ()))

    @contextlib.contextmanager
    def sending(self, sock: object, addresses: tuple[object, ...]) -> Iterator[None]:
        """Mark this thread as inside a class method call that sends through sock to one of addresses, checked.

        An asyncio datagram transport's sendto() is checked, then sends through its socket's sendto(),
        which is checked too: a WARN-mode send was recorded twice. That socket's send to that address
        (the very object the transport was given, or the one handed on in its place) is not checked
        again; any other send made meanwhile, by a protocol callback say, still is.
        """
        calls = getattr(_SENDING, 'calls', None)
        if calls is None:
            calls = _SENDING.calls = []
        calls.append((self, sock, addresses))
        try:
            yield
        finally:
            calls.pop()

    def is_sending(self, sock: object, address: object) -> bool:
        """Return True when this thread is inside a checked call of this activation sending through sock to address."""
        return any(
            activation is self and sent_through is sock and any(address is checked for checked in addresses)
            for activation, sent_through, addresses in getattr(_SENDING, 'calls', ())
        )


def _activation_of(obj: object) -> _Activation | None:
    """Return the activation that installed obj, or None when obj is no wrapper of this module.

    Read from obj's own namespace: a class that merely inherits from a wrapper class is not one,
    and a mock does not grow the attribute by being asked for it.
    """
    try:
        namespace = vars(obj)
    except TypeError:
        return None
    activation = namespace.get(_WRAPPER_ACTIVATION)
    return activation if isinstance(activation, _Activation) else None


def _unwrap_released(obj: object) -> object:
    """Return obj without the wrappers of released activations around it."""
    activation = _activation_of(obj)
    while activation is not None and not activation.live:
        obj = vars(obj)[_WRAPPER_ORIGINAL]
        activation = _activation_of(obj)
    return obj


def _mark_wrapper(wrapper: Any, activation: _Activation, original: object) -> None:  # noqa: ANN401
    """Record on a wrapper the activation that installs it and what it wraps."""
    setattr(wrapper, _WRAPPER_ACTIVATION, activation)
    setattr(wrapper, _WRAPPER_ORIGINAL, original)


def _exact(value: object) -> object:
    """Return a str, bytes or bytearray as an object of exactly that type with the same contents.

    Anything else, and a value that is exactly a str or bytes, is returned unchanged. A subclass's own
    methods are not asked: the real socket and resolvers read what a host holds, not its str(),
    lower(), strip() or bytes(). Except that they hand a str subclass to the idna codec, which looks
    it up as what the object's own encode() returns; so the exact value checked is also the one the
    wrappers hand to the real call. A bytearray is always copied: it can change between the check and
    the call. The type is compared by identity: a metaclass can make a subclass equal to str.
    """
    if type(value) is str or type(value) is bytes:
        return value
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, bytes):
        return bytes.__bytes__(value)
    if isinstance(value, bytearray):
        return bytearray.copy(value)
    return value


def _host_text(host: object) -> object:
    """Return a host as the text the real socket resolves (a bytes host decoded), anything else unchanged."""
    host = _exact(host)
    if isinstance(host, (bytes, bytearray)):
        return bytes(host).decode('ascii', errors='replace')
    return host


def _replace_argument(
    args: tuple[Any, ...], kwargs: dict[str, Any], old: object, new: object
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """Return args and kwargs with every argument that is old (the very object) replaced by new."""
    if new is old:
        return args, kwargs
    return (
        tuple(new if arg is old else arg for arg in args),
        {name: new if value is old else value for name, value in kwargs.items()},
    )


def _is_malformed_ip_address(family: int, address: object) -> bool:
    """Return True for an AF_INET/AF_INET6 address the real socket rejects with TypeError before any I/O.

    Only what the real socket provably rejects: not a tuple, a tuple of the wrong length, a host
    that is not str, bytes or bytearray, or a port with no __index__. Anything it might accept
    is checked as a destination.
    """
    if not isinstance(address, tuple):
        return True
    # tuple's own methods, as the real socket reads an address: a subclass may override __len__ and __getitem__.
    if not _MIN_IP_ADDRESS_LENGTH <= tuple.__len__(address) <= _MAX_IP_ADDRESS_LENGTH[family]:
        return True
    host, port = tuple.__getitem__(address, 0), tuple.__getitem__(address, 1)
    return not isinstance(host, _IP_HOST_TYPES) or not hasattr(type(port), '__index__')


def _exact_ip_address(address: tuple[Any, ...]) -> tuple[Any, ...]:
    """Return a well-formed IP address with its host and port as the real socket reads them.

    The host as _exact() returns it, and the port as the int its __index__ gives, read once here:
    the real socket would ask again, and a port need not answer the same twice. The address itself
    when both already are.
    """
    host, port = tuple.__getitem__(address, 0), tuple.__getitem__(address, 1)
    exact_host, exact_port = _exact(host), operator.index(port)
    if exact_host is host and exact_port is port:
        return address
    return (exact_host, exact_port, *tuple.__getitem__(address, slice(2, None)))


def _is_malformed_unix_address(address: object) -> bool:
    """Return True for an AF_UNIX address the real socket rejects with TypeError: neither a str nor bytes-like."""
    if isinstance(address, str):
        return False
    try:
        memoryview(address).release()  # type: ignore[arg-type]
    except TypeError:
        return True
    return False


def _ssl_real_connect_destination(sock: object, addr: object, connect_ex: object) -> tuple[object, object]:  # noqa: ARG001
    """Return the socket and address of an SSLSocket._real_connect(addr, connect_ex) call.

    connect() and connect_ex() are each a call to _real_connect(), so checking it checks both, and
    a direct call to it too. Its parameters are the real method's: a call that does not fit them
    raises TypeError here, as it does there.
    """
    return sock, addr


def _ssl_sendto_destination(
    sock: object,
    data: object,  # noqa: ARG001
    flags_or_addr: object,
    addr: object = None,
) -> tuple[object, object]:
    """Return the socket and address of an SSLSocket.sendto(data, flags_or_addr, addr=None) call.

    As in SSLSocket.sendto itself: with no addr, flags_or_addr is the address.
    """
    return sock, (flags_or_addr if addr is None else addr)


def _datagram_transport_destination(transport: Any, data: object, addr: object = None) -> tuple[object, object]:  # noqa: ANN401
    """Return the socket and address an asyncio datagram transport's sendto(data, addr=None) sends to.

    A transport made with remote_addr sends there. asyncio connects its socket to that address, and
    connect() checked it then, so None; but with allow_broadcast it only remembers the address and
    nothing has checked it, so that address. None for data that is not bytes-like: sendto() raises
    TypeError for it. None for an addr other than that remote address: asyncio raises ValueError
    ('Invalid address') for it, with the very test it is read with here, and sends nothing.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None, None
    remote = getattr(transport, '_address', None)
    if remote and addr not in (None, remote):
        return None, None
    if remote and transport.get_extra_info('peername'):
        return None, None
    return getattr(transport, '_sock', None), remote or addr


# The classes whose methods are patched, by the name each is recorded under.
_PATCHED_CLASSES: dict[str, type] = {
    'asyncio.selector_events._SelectorDatagramTransport': selector_events._SelectorDatagramTransport,  # type: ignore[attr-defined]  # noqa: SLF001
    'asyncio.proactor_events._ProactorDatagramTransport': proactor_events._ProactorDatagramTransport,  # type: ignore[attr-defined]  # noqa: SLF001
}
if ssl is not None:  # pragma: no branch - only a Python built without OpenSSL lacks ssl
    _PATCHED_CLASSES['ssl.SSLSocket'] = ssl.SSLSocket

# Class methods that reach the network without going through the patched socket class, each with
# the function that finds the (socket, destination) of a call.
#
# ssl.SSLSocket subclasses the socket class bound when ssl was imported, not the patched one, and its
# _real_connect() (behind connect() and connect_ex()) and sendto() call that class's methods with
# super(). sendto() connects too, on an unconnected SSLSocket, with MSG_FASTOPEN (TCP Fast Open).
# sendmsg() is absent: SSLSocket.sendmsg always raises.
#
# asyncio's datagram transports do go through the socket's sendto(), but they catch whatever it
# raises, log a fatal write error and close themselves: the violation never reaches the test. The
# check runs in the transport's sendto(), before that, so it raises in the code that sent.
_METHOD_DESTINATIONS: dict[tuple[str, str], Callable[..., tuple[object, object]]] = {
    ('ssl.SSLSocket', '_real_connect'): _ssl_real_connect_destination,
    ('ssl.SSLSocket', 'sendto'): _ssl_sendto_destination,
    ('asyncio.selector_events._SelectorDatagramTransport', 'sendto'): _datagram_transport_destination,
    ('asyncio.proactor_events._ProactorDatagramTransport', 'sendto'): _datagram_transport_destination,
}

# The owner the socket module's own attributes (the class and the resolvers) are recorded under.
_SOCKET_MODULE = 'socket'


def _owner(owner_name: str) -> object:
    """Return the module or class an activation recorded an attribute of under owner_name."""
    return socket if owner_name == _SOCKET_MODULE else _PATCHED_CLASSES[owner_name]


def _describe_non_ip_address(family: int | None, address: object) -> str:
    """Render a non-(host, port) connect() target as the host shown in violations.

    Args:
        family: The socket's address family.
        address: The address passed to connect()/connect_ex().

    Returns:
        A readable label, e.g. 'unix:/var/run/docker.sock', 'unix:@abstract-name'.

    """
    if family == _AF_UNIX and not _is_malformed_unix_address(address):
        # Read as the real socket reads it: a str as the string it holds, anything else as its bytes.
        path = str.__str__(address) if isinstance(address, str) else os.fsdecode(memoryview(address).tobytes())  # type: ignore[arg-type]
        # A leading NUL marks a Linux abstract-namespace name; '@' is the conventional spelling.
        label = f'@{path[1:]}' if path.startswith('\0') else path
        return f'{UNIX_SOCKET_LABEL_PREFIX}{label}'

    family_name = getattr(family, 'name', str(family))
    return f'{family_name}:{address!r}'


def _resolver_rejects(resolver_name: str, first_arg: object) -> bool:
    """Return True when the real resolver refuses first_arg before it looks anything up.

    getnameinfo() takes a (host, port[, flowinfo[, scope_id]]) tuple whose host is a str and whose
    port has __index__; every other resolver takes a host of the types _RESOLVER_HOST_TYPES lists.
    Such a call is passed to the real resolver unchecked, so the caller gets its error, as it would
    without the blocker, and not a violation for a lookup that never happens.
    """
    if resolver_name == 'getnameinfo':
        return not (
            isinstance(first_arg, tuple)
            # tuple's own methods, as the real resolver reads a sockaddr: see _is_malformed_ip_address.
            and _MIN_IP_ADDRESS_LENGTH <= tuple.__len__(first_arg) <= _MAX_IP_ADDRESS_LENGTH[socket.AF_INET6]
            and isinstance(tuple.__getitem__(first_arg, 0), str)
            and hasattr(type(tuple.__getitem__(first_arg, 1)), '__index__')
        )
    return not isinstance(first_arg, _RESOLVER_HOST_TYPES[resolver_name])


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
    - Every resolver but getnameinfo accepts a bytes host, whose str() would be "b'localhost'".
    - A host of a str or bytes subclass is read as what it holds (see _exact()), not as its str().

    Args:
        resolver_name: The socket module resolver being called.
        first_arg: The first argument the caller passed to it, of a type the resolver accepts.

    Returns:
        The host the call resolves.

    """
    host: Any = _exact(tuple.__getitem__(first_arg, 0) if resolver_name == 'getnameinfo' else first_arg)  # type: ignore[call-overload]

    if host is None:
        return 'localhost'

    if resolver_name == 'getfqdn':
        # Before decoding, as getfqdn() itself decides: an empty name of either type is the local
        # host, but it compares with the str names only, so b'0.0.0.0' is looked up as given.
        host = host.strip()
        if not host or (isinstance(host, str) and host in _GETFQDN_LOCAL_HOST_NAMES):
            return 'localhost'

    return str(_host_text(host))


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
        """Initialize post-Pydantic setup: no activation is in progress."""
        # A private attribute, not a Pydantic field. It holds nothing a copy or a pickle refuses:
        # the per-thread resolver guard lives at module level (_RESOLVING).
        object.__setattr__(self, '_activation', None)

    def _do_activate(self, test_size: TestSize, enforcement_mode: EnforcementMode) -> None:
        """Install the wrappers that check destinations and lookups against the test size.

        Installs a wrapper socket class that intercepts connect()/connect_ex() calls and
        sendto()/sendmsg() destinations, wrappers around the socket module's resolvers, and
        wrappers around the class methods _METHOD_DESTINATIONS lists.

        Args:
            test_size: The size category of the current test.
            enforcement_mode: How to handle violations.

        """
        self.current_test_size = test_size
        self.current_enforcement_mode = enforcement_mode

        activation = _Activation()
        object.__setattr__(self, '_activation', activation)

        self._install(activation, _SOCKET_MODULE, 'socket', self._create_patched_socket_class)

        # DNS DOES NOT GO THROUGH socket.socket. getaddrinfo and friends resolve a name without
        # ever constructing one, so patching the class alone left name resolution -- the first
        # thing most network code does, and a real dependency on the outside world -- entirely
        # unintercepted. A small test doing a DNS lookup passed while the scenario asserting it
        # fails did not.
        for resolver_name in _RESOLVER_NAMES:
            if resolver_name in vars(socket):  # pragma: no branch - every supported platform has all six
                self._install(
                    activation,
                    _SOCKET_MODULE,
                    resolver_name,
                    functools.partial(self._create_patched_resolver, resolver_name),
                )

        # TLS AND ASYNCIO DATAGRAMS DO NOT GO THROUGH THE PATCHED CLASS EITHER: see _METHOD_DESTINATIONS.
        for (owner_name, method_name), find_destination in _METHOD_DESTINATIONS.items():
            owner = _PATCHED_CLASSES.get(owner_name)
            if owner is not None and method_name in vars(owner):  # pragma: no branch - absent only without ssl
                self._install(
                    activation,
                    owner_name,
                    method_name,
                    functools.partial(self._create_patched_method, find_destination),
                )

    def _install(
        self,
        activation: _Activation,
        owner_name: str,
        attribute: str,
        create_wrapper: Callable[[_Activation, Any], Any],
    ) -> None:
        """Replace one attribute with a wrapper of what it holds, recording what it replaced.

        A wrapper a released activation left there is skipped: the new one wraps what that wrapped.
        """
        owner = _owner(owner_name)
        original = _unwrap_released(vars(owner)[attribute])
        wrapper = create_wrapper(activation, original)
        _mark_wrapper(wrapper, activation, original)
        activation.replaced[(owner_name, attribute)] = original
        setattr(owner, attribute, wrapper)

    def _do_deactivate(self) -> None:
        """Restore what activation replaced, and stop its wrappers checking anything."""
        self._restore_socket_module()

    def _restore_socket_module(self) -> None:
        """Put back every attribute activation replaced that still holds this activation's wrapper.

        An attribute someone patched over since (another blocker activated later, a test's mock)
        is left as it is: that patch is still in use, and its owner restores it. This activation's
        wrapper under it delegates unchecked from now on, and whoever restores or wraps that
        attribute later skips it. Nested blockers may so be deactivated in any order.
        """
        activation = object.__getattribute__(self, '_activation')
        if activation is None:
            return

        activation.live = False
        for (owner_name, attribute), original in activation.replaced.items():
            owner = _owner(owner_name)
            if _activation_of(vars(owner).get(attribute)) is activation:
                setattr(owner, attribute, _unwrap_released(original))

        # Forgotten once restored: a second restore (reset() after deactivate()) would undo a
        # patch another blocker installed in the meantime.
        object.__setattr__(self, '_activation', None)

    def _create_patched_method(
        self,
        find_destination: Callable[..., tuple[object, object]],
        activation: _Activation,
        original: Any,  # noqa: ANN401
    ) -> Callable[..., Any]:
        """Create a class method wrapper that checks the destination a call names.

        Args:
            find_destination: Returns the (socket, destination) of a call, with the parameters of
                the method it wraps; a destination of None names nothing to check.
            activation: The activation installing the wrapper; it checks only while that is live.
            original: The method being replaced.

        Returns:
            A wrapper that applies the connect() check to the destination, then delegates with the
            destination as checked (see _check_socket_connect).

        """
        blocker = self

        @functools.wraps(original)
        def patched_method(obj: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            """Check the destination, if the call names one, then delegate to the real method."""
            # Bound as attribute access would bind it: a function gets the object, and an object
            # that is no descriptor (a MagicMock a fixture put on the class) is called without it,
            # as it was before this wrapper stood in front of it.
            bind = getattr(type(original), '__get__', None)
            target = original if bind is None else bind(original, obj, type(obj))
            if not activation.live:
                return target(*args, **kwargs)

            try:
                sock, address = find_destination(obj, *args, **kwargs)
            except TypeError:
                # The call does not fit the method's parameters: the real method raises
                # TypeError for it, and the caller must see that, not a violation.
                sock, address = None, None
            # None is not a destination: the real method rejects it (TypeError), or sends to
            # the connected peer, which connect() checked.
            if address is None:
                return target(*args, **kwargs)

            checked = blocker._check_socket_connect(getattr(sock, 'family', None), address)  # noqa: SLF001
            args, kwargs = _replace_argument(args, kwargs, address, checked)
            # The socket this call sends through is not to check this destination a second time.
            with activation.sending(sock, (address, checked)):
                return target(*args, **kwargs)

        return patched_method

    def _create_patched_resolver(self, name: str, activation: _Activation, original: Any) -> Callable[..., Any]:  # noqa: ANN401
        """Create a name-resolution wrapper.

        Args:
            name: The socket module resolver being wrapped.
            activation: The activation installing the wrapper; it checks only while that is live.
            original: The resolver being replaced. Bound now, not looked up on each call: a
                reference to this wrapper that outlives the blocker (`from socket import
                getaddrinfo` inside a test) must still resolve after the blocker is gone.

        Returns:
            A wrapper that checks permissions before resolving.

        """
        blocker = self

        def patched_resolver(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            """Check permissions then delegate to the real resolver."""
            # Delegated unchecked: a released activation; or a resolver this activation already
            # checked calling this one: getfqdn('') checked the local host, then looks up
            # gethostname() through the module's gethostbyaddr.
            if not activation.live or activation.is_resolving():
                return original(*args, **kwargs)

            try:
                host = _RESOLVER_HOSTS[name](*args, **kwargs)
            except TypeError:
                # Arguments the real resolver does not take: it raises TypeError before any lookup,
                # and the caller must see that, not a violation.
                return original(*args, **kwargs)

            # A host the real resolver refuses before any lookup: it raises, and the caller must see
            # that, not a violation (getfqdn() of such a name looks nothing up either).
            if _resolver_rejects(name, host):
                return original(*args, **kwargs)

            # The resolver is handed the host as checked: it would look a str subclass up as what
            # the object's own encode() returns.
            exact_host = _exact(host)
            args, kwargs = _replace_argument(args, kwargs, host, exact_host)
            host = exact_host

            # No port: a resolution is not a connection. The check only distinguishes localhost
            # from everything else, which is a property of the host.
            target_host = _resolver_host(name, host)
            if not blocker._do_check_connection_allowed(target_host, None):  # noqa: SLF001
                blocker._do_on_violation(target_host, None, blocker.current_test_nodeid, resolver=name)  # noqa: SLF001

            with activation.resolving():
                return original(*args, **kwargs)

        return patched_resolver

    def _do_check_connection_allowed(self, host: str, port: int | None) -> bool:  # noqa: ARG002
        """Check if connection to host:port is allowed by test size rules.

        Rules applied:
        - SMALL: Block all network access
        - MEDIUM: Allow localhost only
        - LARGE/XLARGE: Allow all connections

        Args:
            host: The target hostname or IP address.
            port: The target port number, or None for a name lookup.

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

    def _check_socket_connect(self, family: int | None, address: object, *, check: bool = True) -> object:
        """Enforce the size rules on a socket destination of any address family.

        This is the one check for every destination a socket names: the address passed to
        connect() and connect_ex(), and the destination passed to sendto() and sendmsg().

        An AF_INET/AF_INET6 (host, port, ...) tuple is checked by host, a bytes host as the text it
        spells, a host of a str or bytes subclass as what it holds. An address the real socket
        rejects before it reaches the network is not checked: the call raises that error, as it
        would without the blocker. That is an IP address it rejects with TypeError, a port outside
        0-65535 (OverflowError), and an AF_UNIX address that is neither a str nor bytes-like
        (TypeError). Anything else -- an AF_UNIX path, an abstract-namespace name, another family's
        address -- used to skip the check entirely and connect unconditionally.

        Args:
            family: The socket's address family, or None for a socket class with no family
                attribute (a stand-in, not a real socket), which is judged by the address alone.
            address: The destination address.
            check: False to return the address to hand on without checking it: a checked call
                already did.

        Returns:
            The address to hand the real method: an IP address with its host and port as checked
            (see _exact_ip_address), so the real socket cannot read them differently; any other
            address as given.

        Raises:
            NetworkAccessViolationError: If the connection is not allowed and enforcement
                mode is STRICT.

        """
        if family in _IP_FAMILIES:
            if _is_malformed_ip_address(family, address):
                return address
            address = _exact_ip_address(address)  # type: ignore[arg-type]
            if not 0 <= tuple.__getitem__(address, 1) <= _MAX_PORT:
                return address
        elif _AF_UNIX is not None and family == _AF_UNIX and _is_malformed_unix_address(address):
            return address

        if not check:
            return address

        is_ip_family = family is None or family in _IP_FAMILIES
        if is_ip_family and isinstance(address, tuple) and tuple.__len__(address) >= _MIN_IP_ADDRESS_LENGTH:
            host, port = _host_text(tuple.__getitem__(address, 0)), tuple.__getitem__(address, 1)
            allowed = self._do_check_connection_allowed(host, port)  # type: ignore[arg-type]
        else:
            # None: a non-IP address has no port, so none is reported.
            host, port = _describe_non_ip_address(family, address), None
            allowed = self._is_non_ip_connection_allowed(family)

        if not allowed:
            self._do_on_violation(host, port, self.current_test_nodeid)  # type: ignore[arg-type]
        return address

    def _do_on_violation(
        self,
        host: str,
        port: int | None,
        test_nodeid: str,
        *,
        resolver: str | None = None,
    ) -> None:
        """Handle a network access violation based on enforcement mode.

        Behavior:
        - STRICT: Record violation and raise NetworkAccessViolationError
        - WARN: Record violation, allow connection to proceed
        - OFF: Do nothing

        Args:
            host: The attempted destination host, the label of a non-IP address, or a looked-up host.
            port: The attempted destination port, or None for an address or a lookup that has no port.
            test_nodeid: The pytest node ID of the violating test.
            resolver: The socket module resolver of a refused name lookup, or None for a connection.

        Raises:
            NetworkAccessViolationError: If enforcement mode is STRICT.

        """
        is_strict = self.current_enforcement_mode == EnforcementMode.STRICT
        details = describe_network_violation(host, port, resolver)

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
                resolver=resolver,
            )

    def reset(self) -> None:
        """Reset blocker to initial state, restoring original socket.

        This is safe to call regardless of current state.

        """
        # Restore what activation replaced, as deactivate() does. Nothing is restored when
        # deactivate() already did it.
        self._restore_socket_module()

        super().reset()
        self.current_test_size = None
        self.current_enforcement_mode = None
        self.current_test_nodeid = ''

    def _socket_destination(self, activation: _Activation, sock: socket.socket, address: object) -> object:
        """Return the address a method of sock is to hand the real one: see _check_socket_connect.

        Not checked again when a checked class method call is sending through sock to it.
        """
        family = getattr(sock, 'family', None)
        return self._check_socket_connect(family, address, check=not activation.is_sending(sock, address))

    def _create_patched_socket_class(self, activation: _Activation, original_socket: type) -> type:
        """Create a socket class that intercepts connections.

        Args:
            activation: The activation installing the class; it checks only while that is live.
            original_socket: The socket class being replaced, which the new class subclasses.

        Returns:
            A socket subclass that checks connections against blocker rules.

        """
        destination = functools.partial(self._socket_destination, activation)

        class BlockingSocket(original_socket):  # type: ignore[misc]
            """Socket wrapper that enforces network blocking rules.

            Every parameter is positional-only, as on the real socket methods: an address passed
            by keyword gets the real TypeError, not a check and a connection.
            """

            def connect(self, address: tuple[str, int] | object, /) -> None:
                """Check permissions then delegate to actual connect.

                Args:
                    address: The target address: a (host, port, ...) tuple for
                        AF_INET/AF_INET6, a path or abstract name for AF_UNIX, or
                        another family's address.

                Raises:
                    NetworkAccessViolationError: If connection is not allowed
                        and enforcement mode is STRICT.

                """
                if activation.live:
                    address = destination(self, address)

                # If we get here, either:
                # 1. Connection is allowed
                # 2. Enforcement mode is WARN or OFF
                # 3. The activation that made this class is over
                # Proceed with the actual connection
                return super().connect(address)  # type: ignore[no-any-return]

            def connect_ex(self, address: tuple[str, int] | object, /) -> int:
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
                if activation.live:
                    address = destination(self, address)

                # If we get here, proceed with the actual connection
                return super().connect_ex(address)  # type: ignore[no-any-return]

            def sendto(self, data: Any, /, *args: Any) -> int:  # noqa: ANN401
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
                if activation.live and len(args) in _SENDTO_ADDRESS_ARITIES and args[-1] is not None:
                    args = (*args[:-1], destination(self, args[-1]))

                return super().sendto(data, *args)  # type: ignore[no-any-return]

            # Not every platform has sendmsg() (Windows lacks it); defining it there would make
            # hasattr(sock, 'sendmsg') lie, so it is only overridden where the real one exists.
            if hasattr(original_socket, 'sendmsg'):

                def sendmsg(self, buffers: Any, /, *args: Any) -> int:  # noqa: ANN401
                    """Check the destination, if one is given, then delegate to the actual sendmsg.

                    Args:
                        buffers: The buffers to send.
                        *args: ancdata, flags and address, as for socket.sendmsg. A missing or
                            None address sends to the connected peer, which connect() checked;
                            more arguments than these are the real sendmsg()'s TypeError.

                    Returns:
                        The number of bytes sent.

                    Raises:
                        NetworkAccessViolationError: If the destination is not allowed
                            and enforcement mode is STRICT.

                    """
                    if (
                        activation.live
                        and len(args) == _SENDMSG_ADDRESS_INDEX + 1
                        and args[_SENDMSG_ADDRESS_INDEX] is not None
                    ):
                        address = destination(self, args[_SENDMSG_ADDRESS_INDEX])
                        args = (*args[:_SENDMSG_ADDRESS_INDEX], address)

                    return super().sendmsg(buffers, *args)  # type: ignore[no-any-return]

        return BlockingSocket
