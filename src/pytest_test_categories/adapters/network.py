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
types, a host its idna converter refuses (a str the codec cannot encode, a NUL), a port outside a C
int, a port outside 0-65535 or an IPv6 flowinfo above 20 bits with a host it resolves without a lookup
(a numeric address as the C library reads one, '127.1' and a scoped 'fe80::1%lo' among them), an
AF_UNIX address that is neither a str nor bytes-like, missing or extra arguments) is passed to it
unchecked, so the caller gets that TypeError, OverflowError or gaierror at every size. The resolvers do
the same for a host argument they reject or cannot encode, for a port string getaddrinfo() cannot
encode, for numbers they cannot parse, and for arguments that do not fit their parameters. So does an
asyncio datagram transport's sendto() to an address other than the remote one it was made with
(ValueError). Types are read as the real socket reads them, from the object's type: a __class__ that
claims str, bytes or tuple is ignored, and whether a number has __index__ is read from its type's
namespaces, which a metaclass cannot hide.

What is checked is what the real call gets: a host of a str subclass is handed on as the plain str
it holds (the real socket and resolvers would look it up as what its own encode() returns), and a
port, flowinfo, scope_id or resolver number with __index__ as the int it gave, asked once.

A WARN-mode datagram is recorded once even when a full socket buffer holds it back: asyncio's selector
transport sends it later from the event loop, and loop.sock_sendto() sends it again after BlockingIOError,
the same data object through the same socket to the same address object, which is then not checked
again. Another datagram to that address is. At most _MAX_HELD_DATAGRAMS are held at once.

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
import importlib
import inspect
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
        Iterable,
        Iterator,
    )


# The parameters of each resolver, as the real one takes them (the C resolvers take theirs
# positionally only), each returning the arguments of a call in that order: the first is the one the
# call is about, the host or getnameinfo()'s sockaddr. A call that does not fit them is the TypeError
# the real resolver raises before any lookup.
def _getaddrinfo_arguments(  # noqa: PLR0913 - getaddrinfo()'s own parameters
    host: object,
    port: object,
    family: object = 0,
    type: object = 0,  # noqa: A002
    proto: object = 0,
    flags: object = 0,
) -> tuple[object, ...]:
    """Return the arguments of a getaddrinfo(host, port, family=0, type=0, proto=0, flags=0) call."""
    return host, port, family, type, proto, flags


def _positional_host(host: object, /) -> tuple[object, ...]:
    """Return the arguments of a gethostbyname(), gethostbyname_ex() or gethostbyaddr() call."""
    return (host,)


def _getnameinfo_arguments(sockaddr: object, flags: object, /) -> tuple[object, ...]:
    """Return the arguments of a getnameinfo(sockaddr, flags) call."""
    return sockaddr, flags


def _getfqdn_name(name: object = '') -> tuple[object, ...]:
    """Return the arguments of a getfqdn(name='') call: getfqdn() means getfqdn('')."""
    return (name,)


# Name resolution entry points on the socket module. None of these construct a socket.socket, so
# none were reached by patching that class. gethostbyaddr() looks an address or name up (a reverse
# lookup for an address), and getfqdn() resolves through gethostbyaddr().
_RESOLVER_PARAMETERS: dict[str, Callable[..., tuple[object, ...]]] = {
    'getaddrinfo': _getaddrinfo_arguments,
    'gethostbyname': _positional_host,
    'gethostbyname_ex': _positional_host,
    'getnameinfo': _getnameinfo_arguments,
    'gethostbyaddr': _positional_host,
    'getfqdn': _getfqdn_name,
}
_RESOLVER_NAMES = tuple(_RESOLVER_PARAMETERS)

# The name of each resolver parameter, by position: a call may pass getaddrinfo()'s and getfqdn()'s by keyword.
_RESOLVER_PARAMETER_NAMES: dict[str, tuple[str, ...]] = {
    name: tuple(inspect.signature(parameters).parameters) for name, parameters in _RESOLVER_PARAMETERS.items()
}

# The position of getaddrinfo()'s port, and of the numbers after it (family, type, proto and flags).
_GETADDRINFO_PORT_INDEX = 1
_GETADDRINFO_NUMBERS = slice(2, 6)

# The position of getnameinfo()'s flags.
_GETNAMEINFO_FLAGS_INDEX = 1

# The host types each resolver takes. Any other type is refused by the real resolver before it looks
# anything up: TypeError from the C resolvers, AttributeError from getfqdn() (which strips it).
# getnameinfo() takes a sockaddr tuple instead: see _read_getnameinfo_sockaddr().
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

# The highest port of an IP address. The real socket rejects a port outside 0-65535 with OverflowError,
# but only after it has resolved the host: see _raises_before_network().
_MAX_PORT = 0xFFFF

# The range of a C int. The real socket and resolvers parse each of their numbers but an IPv6 address's
# flowinfo and scope_id into one, and refuse a value outside it with OverflowError before anything else.
_C_INT_MIN = -(2**31)
_C_INT_MAX = 2**31 - 1

# An IPv6 flowinfo and scope_id are parsed as an unsigned C int, which keeps the low 32 bits of any int.
# A flowinfo above 20 bits is then refused with OverflowError, after the host is resolved; scope_id never is.
_C_UINT_MASK = 0xFFFFFFFF
_MAX_FLOWINFO = 0xFFFFF
_FLOWINFO_INDEX = 2

# Hosts the real socket turns into an address without a lookup, besides a numeric address: '' (the
# wildcard address) and '<broadcast>'.
_HOSTS_SET_WITHOUT_LOOKUP = frozenset({b'', b'<broadcast>'})

# sendto(data, address) and sendto(data, flags, address): the argument counts after data that name a
# destination. Any other count is a TypeError the real sendto() raises.
_SENDTO_ADDRESS_ARITIES = frozenset({1, 2})

# sendmsg(buffers[, ancdata[, flags[, address]]]): the index of address among the arguments after
# buffers. A missing or None address sends to the connected peer; more arguments are a TypeError.
_SENDMSG_ADDRESS_INDEX = 2

# The C socket module, whose getaddrinfo() no blocker patches (they patch the socket module's): asked whether a host
# is a numeric address, see _resolves_without_lookup(). Imported by name: isort does not know it for standard library.
_C_SOCKET = importlib.import_module('_socket')

# The most datagrams one activation holds at once: see _Activation.hold(). Past it the oldest is let go,
# and is checked (and, in WARN mode, recorded) again if it is ever sent.
_MAX_HELD_DATAGRAMS = 256

# type's own descriptors of a class's MRO and namespace. A number's __index__ is read through them, not by
# attribute access on its class, which the class's metaclass can answer as it likes: see _has_index().
_TYPE_MRO = vars(type)['__mro__']
_TYPE_NAMESPACE = vars(type)['__dict__']

# The attributes a wrapper carries: the activation that installed it, and what it wraps.
_WRAPPER_ACTIVATION = '_pytest_test_categories_activation'
_WRAPPER_ORIGINAL = '_pytest_test_categories_original'

# Which activations this thread is inside a checked resolver call of, and which (activation, socket,
# addresses) it is inside a checked class method call that sends through that socket of. Module level,
# not on the blocker: a threading.local cannot be copied or pickled, and a blocker can be.
_RESOLVING = threading.local()
_SENDING = threading.local()

# Guards every activation's held datagrams: sockets send from any thread, and past the bound each hold
# lets the oldest go. Module level for the same reason: a lock cannot be copied or pickled either.
# Re-entrant: the collector can run a finalizer that sends while this thread holds it. What is let go is
# dropped after the lock is released: its finalizer is the caller's code, and may wait on another thread.
_HELD = threading.RLock()

# What a resolver wrapper hands on in place of the host when the real resolver refuses the call before
# it looks anything up: the call is passed to it unchecked.
_REFUSED = object()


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
        # Each datagram this activation checked that was not sent yet, as (socket, address, data, what
        # the address named, what the data held), keyed by the identities of its socket, address and data
        # (the entry keeps them alive, so no other object takes an id while it is held): see hold().
        self.pending: dict[tuple[int, int, int], list[tuple[object, object, object, object, object]]] = {}
        self.held_count = 0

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

    def hold(self, sock: object, address: object, data: object, checked: object) -> None:
        """Record that data, which sock is to send to address, checked by this activation as checked, was not sent yet.

        asyncio's selector datagram transport keeps a datagram its socket could not take at once (its
        buffer was full) and sends it later from the event loop, and loop.sock_sendto() retries a send
        that raised BlockingIOError: the very same data object, sent through the same socket to the very
        same address object. Its check was made; a WARN-mode send was recorded once more.

        What the address named when it was checked is kept beside it: the object is the caller's, and
        a bytearray host in it can be changed before the datagram is sent again. So is what the data
        held: a buffer refilled in place is another datagram.

        At most _MAX_HELD_DATAGRAMS are held: a caller that gives up on each refused datagram and sends
        another would grow the list for as long as the test runs. Past that the oldest is let go.
        """
        key = (id(sock), id(address), id(data))
        entry = (sock, address, data, _frozen_address(checked), _frozen_data(data))
        with _HELD:
            self.pending.setdefault(key, []).append(entry)
            self.held_count += 1
            let_go = self._forget(next(iter(self.pending))) if self.held_count > _MAX_HELD_DATAGRAMS else None
        del let_go

    def take_held(self, sock: object, address: object, data: object, checked: object) -> bool:
        """Forget a datagram of data held through sock to address (the very objects); True when it is unchanged.

        By identity: an address or data that only equals a held one (a tuple subclass can say it equals
        any) is a different send, and is checked. So is the held address object itself once it names
        another destination than the one checked (checked is what it names now), or one that cannot be
        compared, and the held data object once it holds other bytes.
        """
        key = (id(sock), id(address), id(data))
        with _HELD:
            if key not in self.pending:
                return False
            _sock, _address, _data, held_as, held_data = self._forget(key)
        return held_as is not None and held_as == _frozen_address(checked) and held_data == _frozen_data(data)

    def _forget(self, key: tuple[int, int, int]) -> tuple[object, object, object, object, object]:
        """Remove and return the oldest datagram held under key. The caller holds _HELD."""
        held = self.pending[key]
        entry = held.pop(0)
        if not held:
            del self.pending[key]
        self.held_count -= 1
        return entry

    def release_held(self) -> None:
        """Forget every held datagram: the activation is over."""
        with _HELD:
            let_go, self.pending = self.pending, {}
            self.held_count = 0
        del let_go


def _frozen_address(address: object) -> object:
    """Return address as a value that can neither change nor lie about itself, or None when it has no such form.

    Exact str, bytes and int values, and exact tuples of them; a bytearray as the bytes it holds now.
    """
    if type(address) is bytearray:
        return bytes(address)
    if type(address) in (str, bytes, int):
        return address
    if type(address) is tuple:
        parts = tuple(_frozen_address(part) for part in address)
        return None if any(part is None for part in parts) else parts
    return None


def _frozen_data(data: object) -> object:
    """Return the bytes a datagram's data holds now, or None for data with no buffer (sendmsg's list of buffers).

    Data with no buffer is told apart by its identity alone. So is data whose own __buffer__() raises, whatever
    it raises: the caller is to get what its send raised, not that.
    """
    if type(data) is bytes:
        return data
    try:
        return memoryview(data).tobytes()  # type: ignore[arg-type]
    except Exception:  # noqa: BLE001
        return None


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


def _is_a(value: object, types: type | tuple[type, ...]) -> bool:
    """Return True when value's type is one of types or a subclass of one.

    Read from the type, as the real socket and resolvers read it (PyUnicode_Check() and its kin), and
    not with isinstance(), which also believes what an object's __class__ says it is.
    """
    return issubclass(type(value), types)


def _exact(value: Any) -> object:  # noqa: ANN401 - any object a caller passed
    """Return a str, bytes or bytearray as an object of exactly that type with the same contents.

    Anything else, and a value that is exactly a str or bytes, is returned unchanged. A subclass's own
    methods are not asked: the real socket and resolvers read what a host holds, not its str(),
    lower(), strip() or bytes(). Except that they hand a str subclass to the idna codec, which looks
    it up as what the object's own encode() returns; so the exact value checked is also the one the
    wrappers hand to the real call. A bytearray is always copied: it can change between the check and
    the call. The type is compared by identity: a metaclass can make a subclass equal to str.
    An object whose __class__ only claims one of these types is none of them, and is returned unchanged.
    """
    if type(value) is str or type(value) is bytes:
        return value
    if _is_a(value, str):
        return str.__str__(value)
    if _is_a(value, bytes):
        return bytes.__bytes__(value)
    if _is_a(value, bytearray):
        return bytearray.copy(value)
    return value


def _host_text(host: object) -> object:
    """Return a host as the text the real socket resolves (a bytes host decoded), anything else unchanged."""
    exact: Any = _exact(host)
    if _is_a(exact, (bytes, bytearray)):
        return bytes(exact).decode('ascii', errors='replace')
    return exact


def _with_argument(
    args: tuple[Any, ...], kwargs: dict[str, Any], index: int, name: str, value: object
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """Return args and kwargs with the parameter at index, called name, set to value, where the call passed it."""
    if index < len(args):
        return (*args[:index], value, *args[index + 1 :]), kwargs
    return args, {**kwargs, name: value}


def _index_or_none(value: object) -> int | None:
    """Return the int value's __index__ gives, asked once, or None when its type has no __index__.

    What the real socket and resolvers parse a number with: anything else is their TypeError.
    """
    if not _has_index(value):
        return None
    return operator.index(value)  # type: ignore[arg-type]


def _has_index(value: object) -> bool:
    """Return True when value's type has __index__ as the C code reads it: from a namespace of its MRO.

    The real socket and resolvers call the type's index slot, which the class statement fills from
    those namespaces. hasattr(type(value), '__index__') asks the class, and a metaclass whose
    __getattribute__ raises AttributeError for the name answers no while the slot is filled: such a
    port was taken for no integer and handed on unchecked, and the real socket took it.
    """
    return any('__index__' in _TYPE_NAMESPACE.__get__(klass) for klass in _TYPE_MRO.__get__(type(value)))


def _socket_host_name(host: object) -> bytes | None:
    """Return the name the real socket resolves for an IP address's host, or None when it refuses the host.

    host is a str, bytes or bytearray. The name is what the socket's idna converter makes of it: a str
    of ASCII characters as they are, any other str encoded with the idna codec, and a bytes-like
    object as it is; it refuses (TypeError, before any lookup) a str the codec cannot encode and a
    name with a NUL in it. A host of a str or bytes subclass is read as what it holds: see _exact().
    gethostbyname(), gethostbyname_ex() and gethostbyaddr() refuse those hosts too, before any lookup
    (they encode an ASCII str with the codec as well, which may refuse more; that is left checked).
    """
    exact: Any = _exact(host)
    if _is_a(exact, str):
        try:
            name = exact.encode('ascii') if exact.isascii() else exact.encode('idna')
        except UnicodeError:
            return None
    else:
        name = bytes(exact)
    return None if b'\0' in name else name


def _encodes(text: str, encoding: str) -> bool:
    """Return True when encoding encodes text (an exact str): a resolver refuses one it does not, before any lookup."""
    try:
        text.encode(encoding)
    except UnicodeError:
        return False
    return True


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
    that is not str, bytes or bytearray or that its idna converter refuses (see _socket_host_name()),
    or a port, flowinfo or scope_id with no __index__ (see _has_index()). Each type is read as the
    real socket reads it: see _is_a(). Anything it might accept is checked as a destination.
    """
    if not _is_a(address, tuple):
        return True
    # tuple's own methods, as the real socket reads an address: a subclass may override __len__ and __getitem__.
    if not _MIN_IP_ADDRESS_LENGTH <= tuple.__len__(address) <= _MAX_IP_ADDRESS_LENGTH[family]:  # type: ignore[arg-type]
        return True
    host, *numbers = tuple.__getitem__(address, slice(None))  # type: ignore[call-overload]
    if not _is_a(host, _IP_HOST_TYPES) or _socket_host_name(host) is None:
        return True
    return not all(_has_index(number) for number in numbers)


def _exact_ip_address(address: tuple[Any, ...]) -> tuple[Any, ...]:
    """Return a well-formed IP address with its host and numbers as the real socket reads them.

    The host as _exact() returns it, and the port, flowinfo and scope_id as the ints their __index__
    gives, read once here, in the real socket's order: the real socket would ask again, and a number
    need not answer the same twice. A port outside a C int is where the real socket stops (with
    OverflowError), so the numbers after it are left unread. The address itself when all already are.
    """
    items = tuple.__getitem__(address, slice(None))
    exact: list[Any] = [_exact(items[0]), operator.index(items[1])]
    if _C_INT_MIN <= exact[1] <= _C_INT_MAX:
        exact.extend(operator.index(number) for number in items[2:])
    else:
        exact.extend(items[2:])
    if all(new is old for new, old in zip(exact, items, strict=True)):
        return address
    return tuple(exact)


def _resolves_without_lookup(host: object) -> bool:
    """Return True when the real socket turns host (one it does not refuse) into an address without a name lookup.

    The names _HOSTS_SET_WITHOUT_LOOKUP lists, and a numeric address as the C library reads one, of
    either family: the real socket hands what inet_pton() does not parse to getaddrinfo(), which parses
    a numeric address itself ('127.1', '0x7f.0.0.1', a scoped 'fe80::1%lo'; full-width digits are made
    ASCII by the idna codec) and refuses one of the other family (gaierror) without a lookup, as glibc
    does (and musl, by its source). Asked of the C getaddrinfo() itself, with AI_NUMERICHOST, which never
    looks anything up. Any other host is resolved, and that is a lookup.
    """
    name = _socket_host_name(host)
    # None: a host the socket refuses (TypeError), which _is_malformed_ip_address() hands on before this is asked.
    if name is None or name in _HOSTS_SET_WITHOUT_LOOKUP:
        return True
    try:
        _C_SOCKET.getaddrinfo(name, None, 0, 0, 0, socket.AI_NUMERICHOST)
    except (OSError, UnicodeError):
        return False
    return True


def _raises_before_network(address: tuple[Any, ...]) -> bool:
    """Return True when the real socket refuses a well-formed, exact IP address before it reaches the network.

    A port outside a C int is refused as the address is parsed (OverflowError). A port outside 0-65535
    and an IPv6 flowinfo above 20 bits (of the 32 the socket keeps) are refused too (OverflowError), but
    only after the host is resolved: for a host that has to be looked up, that lookup goes out first,
    and is what a test's size may forbid, so the address is checked as usual then. See
    _resolves_without_lookup() for the hosts resolved without one.
    """
    port = tuple.__getitem__(address, 1)
    if not _C_INT_MIN <= port <= _C_INT_MAX:
        return True
    flowinfo = tuple.__getitem__(address, _FLOWINFO_INDEX) if tuple.__len__(address) > _FLOWINFO_INDEX else 0
    out_of_range = not 0 <= port <= _MAX_PORT or flowinfo & _C_UINT_MASK > _MAX_FLOWINFO
    return out_of_range and _resolves_without_lookup(tuple.__getitem__(address, 0))


def _is_malformed_unix_address(address: object) -> bool:
    """Return True for an AF_UNIX address the real socket rejects with TypeError: neither a str nor bytes-like."""
    if _is_a(address, str):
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

# The class methods that may keep a datagram they checked to send later, through their socket's sendto(): the
# selector transport's sendto() buffers one its socket could not take at once, and _sendto_ready() sends it from
# the event loop. See _Activation.hold(). The proactor transport sends without its socket's sendto().
_HOLDING_METHODS = frozenset({('asyncio.selector_events._SelectorDatagramTransport', 'sendto')})


def _buffered_datagrams(transport: object, addresses: tuple[object, ...]) -> list[tuple[object, object]]:
    """Return the (data, address) of each datagram a transport's buffer holds to one of addresses, by identity."""
    return [
        (data, address)
        for data, address in getattr(transport, '_buffer', ())
        if any(address is candidate for candidate in addresses)
    ]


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
        path = str.__str__(address) if _is_a(address, str) else os.fsdecode(memoryview(address).tobytes())  # type: ignore[arg-type]
        # A leading NUL marks a Linux abstract-namespace name; '@' is the conventional spelling.
        label = f'@{path[1:]}' if path.startswith('\0') else path
        return f'{UNIX_SOCKET_LABEL_PREFIX}{label}'

    family_name = getattr(family, 'name', str(family))
    return f'{family_name}:{address!r}'


def _fits_c_int(value: int) -> bool:
    """Return True when a C int holds value: the real socket and resolvers raise OverflowError for any other."""
    return _C_INT_MIN <= value <= _C_INT_MAX


def _read_resolver_call(
    name: str, args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[object, tuple[Any, ...], dict[str, Any]]:
    """Return what a resolver call is about, and the arguments to hand the real resolver.

    What it is about is the host as _exact() returns it, or getnameinfo()'s sockaddr with its host and
    numbers so read; or _REFUSED when the real resolver refuses the call before it looks anything up:
    arguments that do not fit its parameters, a host of a type it does not take, or a number it cannot
    parse. Such a call is passed to it unchecked, so the caller gets its error (TypeError,
    OverflowError, OSError, UnicodeError or AttributeError), as it would without the blocker, and not
    a violation for a lookup that never happens.

    Each number is read as the real resolver reads it, in its order, and handed on as the int its
    __index__ gave, asked once: a number need not answer the same twice. getaddrinfo() parses its
    family, type, proto and flags as C ints before it reads its host, then takes a port that is an
    int, a str, bytes or None (which int subclasses it takes differs by version). getnameinfo()
    parses its flags as a C int, then its sockaddr:
    a tuple of a str host, a C int port and an unsigned flowinfo and scope_id, and a flowinfo above
    20 bits is refused before the host is read. Every other resolver takes a host of the types
    _RESOLVER_HOST_TYPES lists. Types are read as the real resolver reads them: see _is_a().

    A string the resolver cannot encode is refused too: getaddrinfo() encodes a str port as UTF-8
    (UnicodeError), getnameinfo() its host as UTF-8 (UnicodeError, or ValueError for a NUL), and every
    resolver encodes its host as _refuses_host() says.
    """
    try:
        arguments = _RESOLVER_PARAMETERS[name](*args, **kwargs)
    except TypeError:
        return _REFUSED, args, kwargs
    names = _RESOLVER_PARAMETER_NAMES[name]

    if name == 'getnameinfo':
        refused, args, kwargs = _read_c_ints(arguments, names, [_GETNAMEINFO_FLAGS_INDEX], args, kwargs)
        if refused:
            return _REFUSED, args, kwargs
        refused, sockaddr = _read_getnameinfo_sockaddr(arguments[0])
        if sockaddr is not arguments[0]:
            args, kwargs = _with_argument(args, kwargs, 0, names[0], sockaddr)
        return (_REFUSED if refused else sockaddr), args, kwargs

    if name == 'getaddrinfo':
        numbers = range(len(arguments))[_GETADDRINFO_NUMBERS]
        refused, args, kwargs = _read_c_ints(arguments, names, numbers, args, kwargs)
        port = arguments[_GETADDRINFO_PORT_INDEX]
        # An int subclass is not called refused, so its host is checked: CPython 3.13 refuses a bool
        # port, 3.14 takes it and looks the host up.
        # getaddrinfo() encodes the host (see _refuses_host()), then a str port, before it looks anything up.
        unencodable_port = _is_a(port, str) and not _encodes(str.__str__(port), 'utf-8')
        if refused or unencodable_port or not (port is None or _is_a(port, (int, str, bytes))):
            return _REFUSED, args, kwargs
    if not _is_a(arguments[0], _RESOLVER_HOST_TYPES[name]) or _refuses_host(name, arguments[0]):
        return _REFUSED, args, kwargs

    # The resolver is handed the host as checked: it would look a str subclass up as what the object's
    # own encode() returns, and a bytearray can change between the check and the call.
    host = _exact(arguments[0])
    if host is not arguments[0]:
        args, kwargs = _with_argument(args, kwargs, 0, names[0], host)
    return host, args, kwargs


def _refuses_host(name: str, host: object) -> bool:
    """Return True when resolver name refuses host (of a type it takes) as it encodes it, before any lookup.

    getaddrinfo() encodes a str host with the idna codec (UnicodeError), and takes bytes as they are (a
    NUL ends the name). getfqdn() strips its name, and looks the local host's name up for '', '0.0.0.0'
    and '::'; any other it hands to gethostbyaddr(). gethostbyname(), gethostbyname_ex() and
    gethostbyaddr() refuse what the socket's idna converter refuses: see _socket_host_name().
    """
    exact: Any = _exact(host)
    if name == 'getaddrinfo':
        return _is_a(exact, str) and not _encodes(exact, 'idna')
    if name == 'getfqdn':
        exact = exact.strip()
        if not exact or (isinstance(exact, str) and exact in _GETFQDN_LOCAL_HOST_NAMES):
            return False
    return _socket_host_name(exact) is None


def _read_c_ints(
    arguments: tuple[object, ...],
    names: tuple[str, ...],
    indexes: Iterable[int],
    args: tuple[Any, ...],
    kwargs: dict[str, Any],
) -> tuple[bool, tuple[Any, ...], dict[str, Any]]:
    """Read the arguments at indexes as the C ints a real resolver parses them into, in order.

    Returns whether the real resolver refuses one (no __index__: TypeError; outside a C int:
    OverflowError), and args and kwargs with each number read handed on as the int it gave. Reading
    stops where the real resolver stops.
    """
    for index in indexes:
        number = _index_or_none(arguments[index])
        if number is None:
            return True, args, kwargs
        if number is not arguments[index]:
            args, kwargs = _with_argument(args, kwargs, index, names[index], number)
        if not _fits_c_int(number):
            return True, args, kwargs
    return False, args, kwargs


def _read_getnameinfo_sockaddr(sockaddr: object) -> tuple[bool, object]:
    """Return whether the real getnameinfo() refuses a sockaddr before any lookup, and the sockaddr to hand it.

    The sockaddr is handed on with its host and numbers as read (see _read_resolver_call()), up to
    the number the real resolver stops at; the sockaddr itself when its items already are what it reads.
    """
    # tuple's own methods, as the real resolver reads a sockaddr: see _is_malformed_ip_address.
    if not (
        _is_a(sockaddr, tuple)
        and _MIN_IP_ADDRESS_LENGTH <= tuple.__len__(sockaddr) <= _MAX_IP_ADDRESS_LENGTH[socket.AF_INET6]  # type: ignore[arg-type]
        and _is_a(tuple.__getitem__(sockaddr, 0), str)  # type: ignore[call-overload]
    ):
        return True, sockaddr
    items = tuple.__getitem__(sockaddr, slice(None))  # type: ignore[call-overload]
    exact: list[object] = [_exact(items[0])]
    # The host is encoded as UTF-8 before any number is read: one it cannot encode, or with a NUL, is refused.
    if '\0' in exact[0] or not _encodes(exact[0], 'utf-8'):  # type: ignore[operator,arg-type]
        return True, sockaddr
    refused = False
    for position, item in enumerate(items[1:], start=1):
        number = _index_or_none(item)
        if number is None:
            refused = True
            break
        exact.append(number)
        if position == 1 and not _fits_c_int(number):
            refused = True
            break
    exact.extend(items[len(exact) :])
    if not refused and len(exact) > _FLOWINFO_INDEX:
        refused = exact[_FLOWINFO_INDEX] & _C_UINT_MASK > _MAX_FLOWINFO  # type: ignore[operator]
    if all(new is old for new, old in zip(exact, items, strict=True)):
        return refused, sockaddr
    return refused, tuple(exact)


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
                    functools.partial(
                        self._create_patched_method,
                        find_destination,
                        holds=(owner_name, method_name) in _HOLDING_METHODS,
                    ),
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
        activation.release_held()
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
        *,
        holds: bool = False,
    ) -> Callable[..., Any]:
        """Create a class method wrapper that checks the destination a call names.

        Args:
            find_destination: Returns the (socket, destination) of a call, with the parameters of
                the method it wraps; a destination of None names nothing to check.
            activation: The activation installing the wrapper; it checks only while that is live.
            original: The method being replaced.
            holds: True for a datagram transport's sendto() that may buffer the datagram it checked:
                that datagram is held (see _Activation.hold()), so its socket does not check it again
                when the event loop sends it.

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
            addresses = (address, checked)
            # The datagrams already buffered were held by the calls that buffered them: only those this
            # call adds (at the end of the buffer) are held now.
            buffered = len(_buffered_datagrams(obj, addresses)) if holds else 0
            # The socket this call sends through is not to check this destination a second time.
            with activation.sending(sock, addresses):
                result = target(*args, **kwargs)
            if holds:
                for data, held in _buffered_datagrams(obj, addresses)[buffered:]:
                    activation.hold(sock, held, data, held)
            return result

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

            # A call the real resolver refuses before any lookup: it raises, and the caller must see
            # that, not a violation (getfqdn() of such a name looks nothing up either; one with a
            # strip() of its own looks the result up through gethostbyaddr(), which is checked).
            host, args, kwargs = _read_resolver_call(name, args, kwargs)
            if host is _REFUSED:
                return original(*args, **kwargs)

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
        would without the blocker. That is an IP address it rejects with TypeError (a port,
        flowinfo or scope_id that is no integer, and a host its idna converter refuses, among
        them), a port outside a C int (OverflowError), a port outside 0-65535 or an IPv6 flowinfo
        out of range (OverflowError, or gaierror for an address of the other family) with a host
        it resolves without a lookup (see _raises_before_network), and an AF_UNIX address that is
        neither a str nor bytes-like (TypeError). Anything else -- an AF_UNIX path,
        an abstract-namespace name, another family's address -- used to skip the check entirely and
        connect unconditionally.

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
            if _raises_before_network(address):
                return address
        elif _AF_UNIX is not None and family == _AF_UNIX and _is_malformed_unix_address(address):
            return address

        if not check:
            return address

        is_ip_family = family is None or family in _IP_FAMILIES
        if is_ip_family and _is_a(address, tuple) and tuple.__len__(address) >= _MIN_IP_ADDRESS_LENGTH:  # type: ignore[arg-type]
            host, port = _host_text(tuple.__getitem__(address, 0)), tuple.__getitem__(address, 1)  # type: ignore[call-overload]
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

    def _send_to_destination(
        self, activation: _Activation, sock: socket.socket, send: Callable[..., int], args: tuple[Any, ...], index: int
    ) -> int:
        """Call send(*args), with args[index] as the destination the size rules allow: see _check_socket_connect.

        Not checked again when a checked class method call is sending through sock to it, nor when it
        is a datagram held (see _Activation.hold()): one a checked transport kept to send later, or
        one an earlier send through sock of that very data to that very address could not send at
        once. A send that raises BlockingIOError or InterruptedError sent nothing, and its caller
        (asyncio among them) sends that datagram again, so it is held in turn; one a checked transport
        is making is held by that transport. The data is args[0]: sendto()'s data, sendmsg()'s buffers.
        """
        address, data = args[index], args[0]
        family = getattr(sock, 'family', None)
        sending = activation.is_sending(sock, address)
        # What the address names now, read once: a held one skips the check only while it names what was checked.
        checked = self._check_socket_connect(family, address, check=False)
        if not sending and not activation.take_held(sock, address, data, checked):
            checked = self._check_socket_connect(family, checked)
        try:
            return send(*args[:index], checked, *args[index + 1 :])
        except (BlockingIOError, InterruptedError):
            if not sending:
                activation.hold(sock, address, data, checked)
            raise

    def _create_patched_socket_class(self, activation: _Activation, original_socket: type) -> type:
        """Create a socket class that intercepts connections.

        Args:
            activation: The activation installing the class; it checks only while that is live.
            original_socket: The socket class being replaced, which the new class subclasses.

        Returns:
            A socket subclass that checks connections against blocker rules.

        """
        destination = functools.partial(self._socket_destination, activation)
        send_to_destination = functools.partial(self._send_to_destination, activation)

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
                    return send_to_destination(self, super().sendto, (data, *args), len(args))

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
                        return send_to_destination(self, super().sendmsg, (buffers, *args), _SENDMSG_ADDRESS_INDEX + 1)

                    return super().sendmsg(buffers, *args)  # type: ignore[no-any-return]

        return BlockingSocket
