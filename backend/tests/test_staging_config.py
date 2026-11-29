"""Safety checks for opt-in MongoDB staging configuration."""

import ipaddress
import socket

import dns.resolver
import pytest

from tests import staging_config
from tests.staging_config import (
    INTEGRATION_ENABLE_ENV,
    STAGING_DATABASE_ENV,
    STAGING_DATABASE_PREFIX,
    STAGING_RUN_ID_ENV,
    STAGING_URI_ENV,
    StagingMongoSettings,
    StagingTestConfigurationError,
    create_staging_event_loop,
    ensure_single_worker,
    load_staging_mongo_settings,
    make_srv_host_validator,
)

_RUN_ID = "a" * 32


def _environment(uri: str = "mongodb+srv://staging.example.invalid") -> dict[str, str]:
    return {
        INTEGRATION_ENABLE_ENV: "1",
        STAGING_URI_ENV: uri,
        STAGING_RUN_ID_ENV: _RUN_ID,
        STAGING_DATABASE_ENV: f"{STAGING_DATABASE_PREFIX}{_RUN_ID}",
    }


def test_staging_integration_requires_explicit_enable_flag() -> None:
    with pytest.raises(StagingTestConfigurationError, match="enable"):
        load_staging_mongo_settings({})


@pytest.mark.parametrize(
    "environment",
    [
        {
            INTEGRATION_ENABLE_ENV: "1",
            STAGING_RUN_ID_ENV: _RUN_ID,
            STAGING_DATABASE_ENV: f"{STAGING_DATABASE_PREFIX}{'a' * 32}",
        },
        {
            INTEGRATION_ENABLE_ENV: "1",
            STAGING_URI_ENV: "mongodb+srv://staging.example.invalid",
            STAGING_RUN_ID_ENV: _RUN_ID,
        },
    ],
)
def test_enabled_staging_integration_fails_when_configuration_is_incomplete(
    environment,
) -> None:
    with pytest.raises(StagingTestConfigurationError):
        load_staging_mongo_settings(environment)


def test_staging_database_name_requires_prefix_and_unique_run_id() -> None:
    environment = _environment()
    environment[STAGING_DATABASE_ENV] = "timetable_optimizer"

    with pytest.raises(StagingTestConfigurationError, match="staging prefix"):
        load_staging_mongo_settings(environment)


def test_staging_database_name_must_match_explicit_run_id() -> None:
    environment = _environment()
    environment[STAGING_DATABASE_ENV] = (
        f"{STAGING_DATABASE_PREFIX}{'b' * 32}"
    )

    with pytest.raises(StagingTestConfigurationError, match="TTO_STAGING_RUN_ID"):
        load_staging_mongo_settings(environment)


def test_staging_database_name_is_38_bytes_and_preserves_full_run_id(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        staging_config,
        "_resolve_mongodb_endpoints",
        lambda scheme, hostnames, seed_ports: (
            {
                hostname: {ipaddress.ip_address("8.8.8.8")}
                for hostname in hostnames
            },
            {
                hostname: {port}
                for hostname, port in zip(hostnames, seed_ports)
            },
        ),
    )
    settings = load_staging_mongo_settings(
        _environment("mongodb://cluster.example.invalid:27017/?tls=true")
    )

    assert settings.database_name == f"{STAGING_DATABASE_PREFIX}{_RUN_ID}"
    assert len(settings.database_name.encode("utf-8")) == 38
    assert settings.database_name.endswith(_RUN_ID)


def test_staging_configuration_rejects_local_mongo_targets() -> None:
    environment = _environment("mongodb://localhost:27017")

    with pytest.raises(StagingTestConfigurationError, match="local or development"):
        load_staging_mongo_settings(environment)


@pytest.mark.parametrize(
    "uri",
    [
        "http://staging.example.com",
        "mongodb://staging.example.com:notaport",
        "mongodb://staging.example.com:",
        "mongodb://staging.example.com:+27017",
        "mongodb://staging.example.com:0",
        "mongodb://staging.example.com:70000",
        "mongodb+srv://staging.example.com:27017",
        "mongodb://staging.example.com/timetable_optimizer",
        "mongodb://staging.example.com/#fragment",
        "mongodb://staging.example.com/#",
        "mongodb://user:pass%zz@staging.example.com",
        "mongodb://mongo:27017",
        "mongodb://192.168.1.20:27017",
        "mongodb+srv://staging.example.com:27017",
    ],
)
def test_staging_configuration_rejects_invalid_or_development_uri(uri: str) -> None:
    with pytest.raises(StagingTestConfigurationError):
        load_staging_mongo_settings(_environment(uri))


def test_invalid_uri_error_never_exposes_credentials() -> None:
    secret_uri = "mongodb://staging-user:secret-password@host:notaport"

    with pytest.raises(StagingTestConfigurationError) as error:
        load_staging_mongo_settings(_environment(secret_uri))

    assert "secret-password" not in str(error.value)
    assert secret_uri not in str(error.value)


def test_staging_configuration_rejects_parallel_pytest_workers() -> None:
    with pytest.raises(StagingTestConfigurationError, match="pytest-xdist"):
        ensure_single_worker({"PYTEST_XDIST_WORKER": "gw0"})


def test_staging_configuration_rejects_dns_aliases_to_local_endpoints(
    monkeypatch,
) -> None:
    for prohibited_address in ("127.0.0.1", "10.0.0.10"):
        monkeypatch.setattr(
            staging_config,
            "_resolve_mongodb_endpoints",
            lambda scheme, hostnames, seed_ports, address=prohibited_address: (
                {hostnames[0]: {ipaddress.ip_address(address)}},
                {hostnames[0]: set(seed_ports)},
            ),
        )
        with pytest.raises(
            StagingTestConfigurationError,
            match="permitted public MongoDB endpoints",
        ):
            load_staging_mongo_settings(
                _environment("mongodb://loopback-alias.example.com")
            )


@pytest.mark.parametrize(
            "uri",
            [
                "mongodb://staging.example.com:27017/?tls=false",
                "mongodb://staging.example.com:27017/?ssl=off",
                "mongodb+srv://staging.example.com/?tls=false",
                "mongodb+srv://staging.example.com/?tlsInsecure=true",
                "mongodb+srv://staging.example.com/?tlsAllowInvalidCertificates=true",
                "mongodb+srv://staging.example.com/?sslAllowInvalidHostnames=true",
            ],
)
def test_staging_configuration_rejects_tls_disabling_options(uri: str) -> None:
            with pytest.raises(StagingTestConfigurationError, match="TLS"):
                load_staging_mongo_settings(_environment(uri))


def test_staging_configuration_fails_closed_on_dns_errors(monkeypatch) -> None:
    class FailedResolver:
        timeout = 0
        lifetime = 0

        def resolve(self, *args, **kwargs):
            raise dns.resolver.NXDOMAIN

    monkeypatch.setattr(dns.resolver, "Resolver", FailedResolver)

    with pytest.raises(
        StagingTestConfigurationError,
        match="endpoint DNS resolution failed",
    ):
        load_staging_mongo_settings(
            _environment("mongodb://cluster.example.com")
        )


def test_srv_uri_resolution_checks_each_atlas_target(monkeypatch) -> None:
    class FakeRecord:
        def __init__(self, target: str, port: int = 27017) -> None:
            self.target = target
            self.port = port

    class FakeAnswer:
        def __init__(self, address: str) -> None:
            self.address = address

        def to_text(self) -> str:
            return self.address

    class FakeResolver:
        timeout = 0
        lifetime = 0

        def resolve(self, name: str, record_type: str, **kwargs):
            if record_type == "SRV":
                return [
                    FakeRecord("node-a.atlas.example.com."),
                    FakeRecord("node-b.atlas.example.com."),
                ]
            if record_type == "A" and name.startswith("node-a"):
                return [FakeAnswer("8.8.8.8")]
            if record_type == "A":
                return [FakeAnswer("10.0.0.20")]
            raise dns.resolver.NoAnswer()

    monkeypatch.setattr(dns.resolver, "Resolver", FakeResolver)

    with pytest.raises(
        StagingTestConfigurationError,
        match="permitted public MongoDB endpoints",
    ):
        load_staging_mongo_settings(
            _environment("mongodb+srv://cluster.example.com")
        )


def test_staging_configuration_accepts_explicit_environment_mapping(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        staging_config,
        "_resolve_mongodb_endpoints",
        lambda scheme, hostnames, seed_ports: (
            {
                hostname: {ipaddress.ip_address("8.8.8.8")}
                for hostname in hostnames
            },
            {
                hostname: {port}
                for hostname, port in zip(hostnames, seed_ports)
            },
        ),
    )
    environment = _environment(
        "mongodb://cluster.example.invalid:27017/?tls=true"
    )

    settings = load_staging_mongo_settings(environment)

    assert settings.database_name == environment[STAGING_DATABASE_ENV]
    assert settings.database_uri == environment[STAGING_URI_ENV]


def test_standard_multi_host_uri_pins_every_seed(monkeypatch) -> None:
    endpoints = {
        "node-a.example.com": {ipaddress.ip_address("8.8.8.8")},
        "node-b.example.com": {ipaddress.ip_address("1.1.1.1")},
    }
    monkeypatch.setattr(
        staging_config,
        "_resolve_mongodb_endpoints",
        lambda scheme, hostnames, seed_ports: (
            endpoints,
            {
                "node-a.example.com": {27017},
                "node-b.example.com": {27017},
            },
        ),
    )
    settings = load_staging_mongo_settings(
        _environment(
            "mongodb://node-a.example.com:27017,node-b.example.com:27017/?tls=true"
        )
    )

    assert dict(settings.endpoint_addresses) == {
        "node-a.example.com": ("8.8.8.8",),
        "node-b.example.com": ("1.1.1.1",),
    }
    assert dict(settings.endpoint_ports) == {
        "node-a.example.com": (27017,),
        "node-b.example.com": (27017,),
    }


def test_pinned_event_loop_does_not_reresolve_validated_endpoints() -> None:
    settings = StagingMongoSettings(
        database_uri="mongodb://node.example.com:27017/?tls=true",
        database_name=f"{STAGING_DATABASE_PREFIX}{_RUN_ID}",
        endpoint_addresses=(
            ("node.example.com", ("8.8.8.8", "2001:4860:4860::8888")),
        ),
        endpoint_ports=(("node.example.com", (27017,)),),
    )
    loop = create_staging_event_loop(settings)
    try:
        results = loop.run_until_complete(
            loop.getaddrinfo(
                "node.example.com",
                27017,
                family=socket.AF_UNSPEC,
                type=socket.SOCK_STREAM,
            )
        )
        addresses = {result[4][0] for result in results}
        assert addresses == {"8.8.8.8", "2001:4860:4860::8888"}

        with pytest.raises(socket.gaierror, match="Unvalidated MongoDB endpoint"):
            loop.run_until_complete(loop.getaddrinfo("new-node.example.com", 27017))
        with pytest.raises(socket.gaierror, match="Unvalidated MongoDB endpoint"):
            loop.run_until_complete(loop.getaddrinfo("node.example.com", 27018))
    finally:
        loop.close()


def test_srv_host_validator_rejects_hosts_not_in_validated_snapshot() -> None:
    settings = StagingMongoSettings(
        database_uri="mongodb+srv://cluster.example.com",
        database_name=f"{STAGING_DATABASE_PREFIX}{_RUN_ID}",
        endpoint_addresses=(("node-a.atlas.example.com", ("8.8.8.8",)),),
        endpoint_ports=(("node-a.atlas.example.com", (27017,)),),
        srv_hosts=frozenset({"node-a.atlas.example.com"}),
        srv_hostname="cluster.atlas.example.com",
        srv_parent_suffix="atlas.example.com",
    )
    validator = make_srv_host_validator(settings)

    assert validator("NODE-A.ATLAS.EXAMPLE.COM.")
    assert not validator("node-b.atlas.example.com")

    cross_domain_settings = StagingMongoSettings(
        database_uri="mongodb+srv://cluster.atlas.example.com",
        database_name=f"{STAGING_DATABASE_PREFIX}{_RUN_ID}",
        endpoint_addresses=(("attacker.example.net", ("8.8.8.8",)),),
        endpoint_ports=(("attacker.example.net", (27017,)),),
        srv_hosts=frozenset({"attacker.example.net"}),
        srv_hostname="cluster.atlas.example.com",
        srv_parent_suffix="atlas.example.com",
    )
    assert not make_srv_host_validator(cross_domain_settings)(
        "attacker.example.net"
    )
