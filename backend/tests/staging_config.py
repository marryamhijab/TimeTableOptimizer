"""Strict, dotenv-independent configuration for opt-in MongoDB staging tests."""

import asyncio
import ipaddress
import os
import re
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit

INTEGRATION_ENABLE_ENV = "TTO_MONGODB_INTEGRATION_TESTS"
STAGING_URI_ENV = "TTO_STAGING_MONGODB_URI"
STAGING_DATABASE_ENV = "TTO_STAGING_DATABASE_NAME"
STAGING_RUN_ID_ENV = "TTO_STAGING_RUN_ID"
STAGING_DATABASE_PREFIX = "tto_s_"
_RUN_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_INVALID_PERCENT_ESCAPE_PATTERN = re.compile(r"%(?![0-9a-fA-F]{2})")
_DNS_LABEL_PATTERN = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"
)
_LOCAL_HOSTS = {
    "db",
    "database",
    "host.docker.internal",
    "localhost",
    "mongo",
    "mongodb",
}
_LOCAL_SUFFIXES = (
    ".cluster.local",
    ".docker",
    ".home.arpa",
    ".internal",
    ".lan",
    ".local",
    ".localdomain",
    ".localhost",
    ".svc",
    ".test",
)


class StagingTestConfigurationError(ValueError):
    """Raised when explicit staging-only integration settings are unsafe."""


@dataclass(frozen=True)
class StagingMongoSettings:
    database_uri: str = field(repr=False)
    database_name: str
    endpoint_addresses: tuple[tuple[str, tuple[str, ...]], ...] = field(
        repr=False
    )
    endpoint_ports: tuple[tuple[str, tuple[int, ...]], ...] = field(repr=False)
    srv_hosts: frozenset[str] = field(default_factory=frozenset, repr=False)
    srv_hostname: str | None = field(default=None, repr=False)
    srv_parent_suffix: str | None = field(default=None, repr=False)


def _normalize_hostname(hostname: str) -> str:
    normalized_host = hostname.casefold().rstrip(".")
    try:
        return str(ipaddress.ip_address(normalized_host))
    except ValueError:
        return normalized_host.encode("idna").decode("ascii")


def load_staging_mongo_settings(
    environ: Mapping[str, str] | None = None,
) -> StagingMongoSettings:
    """Load only explicit process-environment settings; never read dotenv."""
    values = os.environ if environ is None else environ
    if values.get(INTEGRATION_ENABLE_ENV) != "1":
        raise StagingTestConfigurationError(
            f"Set {INTEGRATION_ENABLE_ENV}=1 to enable MongoDB integration tests."
        )

    database_uri = values.get(STAGING_URI_ENV, "").strip()
    database_name = values.get(STAGING_DATABASE_ENV, "").strip()
    run_id = values.get(STAGING_RUN_ID_ENV, "").strip()
    if not database_uri:
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must be explicitly configured."
        )
    if not _RUN_ID_PATTERN.fullmatch(run_id):
        raise StagingTestConfigurationError(
            f"{STAGING_RUN_ID_ENV} must be a 32-character lowercase hexadecimal UUID."
        )
    expected_database_name = f"{STAGING_DATABASE_PREFIX}{run_id}"
    if database_name != expected_database_name:
        raise StagingTestConfigurationError(
            f"{STAGING_DATABASE_ENV} must exactly match the staging prefix and "
            f"{STAGING_RUN_ID_ENV}."
        )

    scheme, hostnames, seed_ports = _validate_mongodb_uri(database_uri)
    if any(_is_local_or_development_host(hostname) for hostname in hostnames):
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must not target a local or development MongoDB server."
        )
    addresses_by_host, ports_by_host = _resolve_mongodb_endpoints(
        scheme,
        hostnames,
        seed_ports,
    )
    all_addresses = {
        address
        for addresses in addresses_by_host.values()
        for address in addresses
    }
    if (
        not addresses_by_host
        or set(addresses_by_host) != set(ports_by_host)
        or not all_addresses
        or any(not ports for ports in ports_by_host.values())
        or any(not address.is_global for address in all_addresses)
    ):
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must resolve only to permitted public MongoDB endpoints."
        )

    srv_parent_suffix = None
    if scheme == "mongodb+srv":
        hostname_labels = hostnames[0].split(".")
        srv_parent_suffix = (
            ".".join(hostname_labels[1:])
            if len(hostname_labels) > 2
            else hostnames[0]
        )

    return StagingMongoSettings(
        database_uri=database_uri,
        database_name=database_name,
        endpoint_addresses=tuple(
            sorted(
                (
                    hostname,
                    tuple(sorted(str(address) for address in addresses)),
                )
                for hostname, addresses in addresses_by_host.items()
            )
        ),
        endpoint_ports=tuple(
            sorted(
                (hostname, tuple(sorted(ports)))
                for hostname, ports in ports_by_host.items()
            )
        ),
        srv_hosts=(
            frozenset(addresses_by_host)
            if scheme == "mongodb+srv"
            else frozenset()
        ),
        srv_hostname=hostnames[0] if scheme == "mongodb+srv" else None,
        srv_parent_suffix=srv_parent_suffix,
    )


def _split_host_port(host_port: str) -> tuple[str, int, bool]:
    if not host_port:
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must be a structurally valid MongoDB URI."
        )
    port_text: str | None = None
    if host_port.startswith("["):
        closing_bracket = host_port.find("]")
        if closing_bracket < 0:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} must be a structurally valid MongoDB URI."
            )
        hostname = host_port[1:closing_bracket]
        suffix = host_port[closing_bracket + 1 :]
        if suffix:
            if not suffix.startswith(":"):
                raise StagingTestConfigurationError(
                    f"{STAGING_URI_ENV} must be a structurally valid MongoDB URI."
                )
            port_text = suffix[1:]
        try:
            if ipaddress.ip_address(hostname).version != 6:
                raise ValueError
        except ValueError:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} must contain a valid MongoDB hostname."
            ) from None
    else:
        if host_port.count(":") > 1:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} must use brackets around IPv6 addresses."
            )
        if ":" in host_port:
            hostname, port_text = host_port.rsplit(":", maxsplit=1)
        else:
            hostname = host_port
    if port_text is not None and (
        not port_text
        or not port_text.isascii()
        or not port_text.isdigit()
        or len(port_text) > 5
        or not 0 < int(port_text) <= 65535
    ):
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must contain a valid MongoDB port."
        )
    try:
        normalized_host = _normalize_hostname(hostname)
    except UnicodeError:
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must contain a valid MongoDB hostname."
        ) from None
    if not normalized_host:
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must contain a valid MongoDB hostname."
        )
    return (
        normalized_host,
        int(port_text) if port_text is not None else 27017,
        port_text is not None,
    )


def _split_authority_hosts(
    authority: str,
) -> tuple[tuple[str, ...], tuple[int, ...], tuple[bool, ...]]:
    hosts: list[tuple[str, int, bool]] = []
    start = 0
    bracketed = False
    for position, character in enumerate(authority):
        if character == "[":
            if bracketed:
                raise StagingTestConfigurationError(
                    f"{STAGING_URI_ENV} must be a structurally valid MongoDB URI."
                )
            bracketed = True
        elif character == "]":
            if not bracketed:
                raise StagingTestConfigurationError(
                    f"{STAGING_URI_ENV} must be a structurally valid MongoDB URI."
                )
            bracketed = False
        elif character == "," and not bracketed:
            hosts.append(_split_host_port(authority[start:position]))
            start = position + 1
    if bracketed:
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must be a structurally valid MongoDB URI."
        )
    hosts.append(_split_host_port(authority[start:]))
    return (
        tuple(host for host, _, _ in hosts),
        tuple(port for _, port, _ in hosts),
        tuple(has_port for _, _, has_port in hosts),
    )


def _validate_tls_options(query: str, scheme: str) -> None:
    try:
        options = parse_qsl(query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must contain valid URI options."
        ) from None

    tls_switches = {"tls", "ssl"}
    insecure_switches = {
        "tlsinsecure",
        "sslinsecure",
        "tlsallowinvalidcertificates",
        "sslallowinvalidcertificates",
        "tlsallowinvalidhostnames",
        "sslallowinvalidhostnames",
    }
    false_values = {"0", "false", "no", "off"}
    true_values = {"1", "true", "yes", "on"}
    for raw_name, raw_value in options:
        name = raw_name.casefold().replace("-", "").replace("_", "")
        value = raw_value.strip().casefold()
        if name in tls_switches and value in false_values:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} must not disable TLS."
            )
        if name in tls_switches and value not in true_values:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} contains an invalid TLS option."
            )
        if name in insecure_switches and value not in false_values:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} must not disable TLS certificate or hostname validation."
            )

    if scheme not in {"mongodb", "mongodb+srv"}:
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must use a supported MongoDB URI scheme."
        )


def _validate_mongodb_uri(
    database_uri: str,
) -> tuple[str, tuple[str, ...], tuple[int, ...]]:
    """Validate URI syntax before a MongoDB client can be constructed."""
    try:
        parsed_uri = urlsplit(database_uri)
    except ValueError:
        parsed_uri = None

    if parsed_uri is None:
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must be a structurally valid MongoDB URI."
        )

    authority = parsed_uri.netloc.rsplit("@", maxsplit=1)[-1]
    if (
        parsed_uri.scheme not in {"mongodb", "mongodb+srv"}
        or not parsed_uri.netloc
        or any(character.isspace() or ord(character) < 32 for character in database_uri)
        or _INVALID_PERCENT_ESCAPE_PATTERN.search(database_uri)
        or "#" in database_uri
        or parsed_uri.path not in {"", "/"}
        or parsed_uri.netloc.count("@") > 1
        or (parsed_uri.username is not None and not parsed_uri.username)
        or (parsed_uri.password is not None and parsed_uri.username is None)
    ):
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} must be a structurally valid MongoDB URI."
        )

    _validate_tls_options(parsed_uri.query, parsed_uri.scheme)
    hosts, ports, ports_present = _split_authority_hosts(authority)
    if parsed_uri.scheme == "mongodb+srv" and (
        len(hosts) != 1 or ports_present[0]
    ):
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} mongodb+srv URIs must contain one DNS hostname."
        )
    if parsed_uri.scheme == "mongodb+srv":
        try:
            ipaddress.ip_address(hosts[0])
        except ValueError:
            pass
        else:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} must use a DNS hostname with mongodb+srv."
            )
    for hostname in hosts:
        if hostname in _LOCAL_HOSTS or any(
            hostname.endswith(suffix) for suffix in _LOCAL_SUFFIXES
        ):
            continue
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            labels = hostname.split(".")
            if (
                len(hostname) > 253
                or len(labels) < 2
                or any(not _DNS_LABEL_PATTERN.fullmatch(label) for label in labels)
            ):
                raise StagingTestConfigurationError(
                    f"{STAGING_URI_ENV} must contain valid MongoDB hostnames."
                )
    return parsed_uri.scheme, hosts, ports


def _resolve_mongodb_endpoints(
    scheme: str,
    hostnames: tuple[str, ...],
    seed_ports: tuple[int, ...],
) -> tuple[
    dict[str, set[ipaddress.IPv4Address | ipaddress.IPv6Address]],
    dict[str, set[int]],
]:
    """Resolve all MongoDB endpoints and fail closed on DNS errors."""
    import dns.resolver

    try:
        resolver = dns.resolver.Resolver()
        resolver.timeout = 2.0
        resolver.lifetime = 5.0
    except Exception:
        raise StagingTestConfigurationError(
            f"{STAGING_URI_ENV} endpoint DNS resolution failed."
        ) from None

    if scheme == "mongodb+srv":
        try:
            srv_records = resolver.resolve(
                f"_mongodb._tcp.{hostnames[0]}",
                "SRV",
                lifetime=resolver.lifetime,
            )
        except Exception:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} endpoint DNS resolution failed."
            ) from None
        if not srv_records:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} endpoint DNS resolution failed."
            )
        try:
            target_ports: dict[str, set[int]] = {}
            for record in srv_records:
                target = _normalize_hostname(str(record.target))
                port = int(record.port)
                if not target or not 0 < port <= 65535:
                    raise ValueError
                target_ports.setdefault(target, set()).add(port)
        except (UnicodeError, ValueError, TypeError):
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} endpoint DNS resolution failed."
            ) from None
        targets = set(target_ports)
    else:
        targets = set(hostnames)
        target_ports = {}
        for hostname, port in zip(hostnames, seed_ports):
            target_ports.setdefault(hostname, set()).add(port)

    resolved_addresses: dict[
        str, set[ipaddress.IPv4Address | ipaddress.IPv6Address]
    ] = {}
    for target in targets:
        try:
            resolved_addresses[target] = {ipaddress.ip_address(target)}
            continue
        except ValueError:
            pass

        target_addresses: set[ipaddress.IPv4Address | ipaddress.IPv6Address] = set()
        for record_type in ("A", "AAAA"):
            try:
                answers = resolver.resolve(
                    target,
                    record_type,
                    lifetime=resolver.lifetime,
                )
            except (dns.resolver.NoAnswer, dns.resolver.NXDOMAIN):
                continue
            except Exception:
                raise StagingTestConfigurationError(
                    f"{STAGING_URI_ENV} endpoint DNS resolution failed."
                ) from None
            for answer in answers:
                try:
                    target_addresses.add(ipaddress.ip_address(answer.to_text()))
                except ValueError:
                    raise StagingTestConfigurationError(
                        f"{STAGING_URI_ENV} endpoint DNS resolution failed."
                    ) from None
        if not target_addresses:
            raise StagingTestConfigurationError(
                f"{STAGING_URI_ENV} endpoint DNS resolution failed."
            )
        resolved_addresses[target] = target_addresses

    return resolved_addresses, target_ports


def create_staging_event_loop(
    settings: StagingMongoSettings,
) -> asyncio.AbstractEventLoop:
    """Create an event loop that cannot resolve unvalidated MongoDB endpoints."""
    pinned_addresses = {
        hostname: tuple(ipaddress.ip_address(address) for address in addresses)
        for hostname, addresses in settings.endpoint_addresses
    }
    pinned_ports = {
        hostname: frozenset(ports)
        for hostname, ports in settings.endpoint_ports
    }
    base_loop = (
        asyncio.ProactorEventLoop
        if os.name == "nt"
        else asyncio.SelectorEventLoop
    )

    class PinnedEndpointEventLoop(base_loop):
        async def getaddrinfo(
            self,
            host: str | bytes,
            port: int | str,
            family: int = 0,
            type: int = 0,
            proto: int = 0,
            flags: int = 0,
        ) -> list[tuple[Any, ...]]:
            try:
                normalized_host = _normalize_hostname(
                    host.decode("ascii") if isinstance(host, bytes) else host
                )
                addresses = pinned_addresses[normalized_host]
                allowed_ports = pinned_ports[normalized_host]
                normalized_port = int(port)
            except (KeyError, UnicodeError, ValueError, TypeError):
                raise socket.gaierror(
                    socket.EAI_NONAME,
                    "Unvalidated MongoDB endpoint.",
                ) from None
            if normalized_port not in allowed_ports:
                raise socket.gaierror(
                    socket.EAI_NONAME,
                    "Unvalidated MongoDB endpoint.",
                ) from None

            results: list[tuple[Any, ...]] = []
            for address in addresses:
                address_family = (
                    socket.AF_INET
                    if address.version == 4
                    else socket.AF_INET6
                )
                if family not in (0, socket.AF_UNSPEC, address_family):
                    continue
                socket_type = type or socket.SOCK_STREAM
                protocol = proto or socket.IPPROTO_TCP
                sockaddr: tuple[Any, ...] = (
                    (str(address), port)
                    if address.version == 4
                    else (str(address), port, 0, 0)
                )
                results.append(
                    (address_family, socket_type, protocol, "", sockaddr)
                )
            if not results:
                raise socket.gaierror(
                    socket.EAI_NONAME,
                    "No validated address matches the requested family.",
                )
            return results

    return PinnedEndpointEventLoop()


def make_srv_host_validator(settings: StagingMongoSettings):
    """Permit only SRV targets whose endpoints were pinned during validation."""
    permitted_hosts = settings.srv_hosts
    base_host = settings.srv_hostname
    parent_suffix = settings.srv_parent_suffix

    def validate(hostname: str) -> bool:
        try:
            normalized = _normalize_hostname(hostname)
            if (
                normalized not in permitted_hosts
                or parent_suffix is None
                or base_host is None
            ):
                return False
            if normalized == base_host and len(base_host.split(".")) < 3:
                return False
            return normalized.endswith(f".{parent_suffix}")
        except (UnicodeError, ValueError):
            return False

    return validate


def _is_local_or_development_host(hostname: str) -> bool:
    normalized_host = hostname.casefold().rstrip(".")
    try:
        host_ip = ipaddress.ip_address(normalized_host)
    except ValueError:
        return (
            normalized_host in _LOCAL_HOSTS
            or any(normalized_host.endswith(suffix) for suffix in _LOCAL_SUFFIXES)
        )
    return (
        host_ip.is_loopback
        or host_ip.is_private
        or host_ip.is_link_local
        or host_ip.is_unspecified
        or host_ip.is_reserved
        or host_ip.is_multicast
    )


def ensure_single_worker(environ: Mapping[str, str] | None = None) -> None:
    """Reject xdist worker processes; the fixture is intentionally serial."""
    values = os.environ if environ is None else environ
    if values.get("PYTEST_XDIST_WORKER"):
        raise StagingTestConfigurationError(
            "MongoDB staging integration tests cannot run under pytest-xdist."
        )
