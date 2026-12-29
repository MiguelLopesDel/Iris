"""HTTPS served by Iris itself: the self-signed certificate and the administrator's own."""

from __future__ import annotations

import datetime as dt
import ipaddress
import ssl
import sys
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from core.accounts import server_identity, tls

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import serve  # noqa: E402


def _spki(certificate: x509.Certificate) -> bytes:
    return certificate.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def _issue(tmp_path: Path, days: int = 90, key=None) -> tuple[Path, Path]:
    """A certificate and key like an administrator would bring, signed by a throwaway CA."""
    key = key or ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "iris.example")])
    now = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=400)).not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("iris.example")]), critical=False)
        .sign(key, hashes.SHA256())
    )
    certfile, keyfile = tmp_path / "cert.pem", tmp_path / "key.pem"
    certfile.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ))
    return certfile, keyfile


def test_the_mode_comes_from_the_environment() -> None:
    assert tls.mode_from_env({}) == "off"
    assert tls.mode_from_env({"IRIS_TLS": " Self "}) == "self"
    with pytest.raises(tls.TlsConfigError):
        tls.mode_from_env({"IRIS_TLS": "on"})


def test_the_certificate_names_the_pairing_hosts_extras_and_loopback() -> None:
    names = tls.certificate_names(
        ["https://Iris.Example", "http://100.64.1.2:8501", "https://iris.example:443"], "home.lan 192.168.1.20"
    )

    assert names == ["iris.example", "100.64.1.2", "home.lan", "192.168.1.20", "localhost", "127.0.0.1"]


def _verify(chain_pem: bytes, authority_pem: bytes, host: str) -> None:
    """Check a served chain the way a browser that trusts the authority does."""
    from cryptography.x509 import verification

    leaf, *intermediates = x509.load_pem_x509_certificates(chain_pem)
    store = verification.Store([x509.load_pem_x509_certificate(authority_pem)])
    try:
        subject = x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        subject = x509.DNSName(host)
    verifier = verification.PolicyBuilder().store(store).build_server_verifier(subject)
    verifier.verify(leaf, intermediates)


def test_the_self_signed_certificate_carries_the_identity_key(tmp_path: Path) -> None:
    files = tls.ensure_self_signed(tmp_path, ["iris.example", "192.168.1.20"])

    certificate = x509.load_pem_x509_certificate(files.certfile.read_bytes())
    # The key a paired device pins is the key this certificate presents.
    assert _spki(certificate) == server_identity.server_identity(tmp_path).public_key_der
    assert files.keyfile == tmp_path / server_identity.KEY_FILE
    assert tls._names_of(certificate) == {"iris.example", "192.168.1.20"}
    # uvicorn's ssl module loads it with its key.
    ssl.create_default_context(ssl.Purpose.CLIENT_AUTH).load_cert_chain(files.certfile, files.keyfile)


def test_the_certificate_is_reissued_only_when_names_change_or_it_nears_its_end(tmp_path: Path) -> None:
    first = tls.ensure_self_signed(tmp_path, ["iris.example"]).certfile.read_bytes()
    assert tls.ensure_self_signed(tmp_path, ["iris.example"]).certfile.read_bytes() == first

    renamed = tls.ensure_self_signed(tmp_path, ["iris.example", "home.lan"]).certfile.read_bytes()
    assert renamed != first

    late = dt.datetime.now(dt.UTC) + tls.SELF_VALIDITY - dt.timedelta(days=1)
    renewed = tls.ensure_self_signed(tmp_path, ["iris.example", "home.lan"], now=late).certfile.read_bytes()
    assert renewed != renamed
    # A reissue never changes the key: devices keep their pin.
    for pem in (first, renamed, renewed):
        assert _spki(x509.load_pem_x509_certificate(pem)) == server_identity.server_identity(tmp_path).public_key_der


def test_a_computer_that_trusts_the_local_authority_accepts_the_certificate(tmp_path: Path) -> None:
    names = ["iris.lan", "192.168.1.20", "localhost", "127.0.0.1"]
    files = tls.ensure_self_signed(tmp_path, names)
    authority = tls.read_local_authority(tmp_path)

    # The file is the chain a server sends: the certificate, then the authority.
    chain = x509.load_pem_x509_certificates(files.certfile.read_bytes())
    assert [c.subject for c in chain] == [chain[0].subject, authority.certificate.subject]
    for host in ("iris.lan", "192.168.1.20"):
        _verify(files.certfile.read_bytes(), authority.pem, host)
    # A browser refuses a name the certificate does not carry.
    with pytest.raises(Exception, match="(?i)name|match|san"):
        _verify(files.certfile.read_bytes(), authority.pem, "other.lan")
    # The authority is a CA (browsers import nothing else as one) that can sign only these names.
    assert authority.certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert tls.constrained_names(authority.certificate) == set(names)
    assert (tmp_path / "tls" / tls.LOCAL_CA_KEY_FILE).stat().st_mode & 0o077 == 0


def test_the_local_authority_cannot_vouch_for_other_sites(tmp_path: Path) -> None:
    from cryptography.x509 import verification

    tls.ensure_self_signed(tmp_path, ["iris.lan"])
    authority = tls.read_local_authority(tmp_path)
    # Someone holding a copy of the authority's key signs a certificate for another site.
    stranger = ec.generate_private_key(ec.SECP256R1())
    now = dt.datetime.now(dt.UTC)
    forged = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "bank.example")]))
        .issuer_name(authority.certificate.subject).public_key(stranger.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1)).not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("bank.example")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(authority.private_key.public_key()), critical=False
        )
        .sign(authority.private_key, hashes.SHA256())
    )

    with pytest.raises(verification.VerificationError, match="name constraints"):
        _verify(forged.public_bytes(serialization.Encoding.PEM), authority.pem, "bank.example")


def test_the_local_authority_is_kept_until_the_names_change(tmp_path: Path) -> None:
    tls.ensure_self_signed(tmp_path, ["iris.lan"])
    first = tls.read_local_authority(tmp_path).sha256

    late = dt.datetime.now(dt.UTC) + tls.SELF_VALIDITY - dt.timedelta(days=1)
    renewed = tls.ensure_self_signed(tmp_path, ["iris.lan"], now=late).certfile.read_bytes()
    # A routine renewal keeps the authority computers already trust.
    assert tls.read_local_authority(tmp_path).sha256 == first
    assert x509.load_pem_x509_certificates(renewed)[0].not_valid_before_utc > late - dt.timedelta(hours=1)

    tls.ensure_self_signed(tmp_path, ["iris.lan", "home.lan"])
    replaced = tls.read_local_authority(tmp_path)
    assert replaced.sha256 != first and tls.constrained_names(replaced.certificate) == {"iris.lan", "home.lan"}


def test_an_address_written_in_full_does_not_replace_the_authority_on_every_start(tmp_path: Path) -> None:
    def start() -> str:
        names = tls.certificate_names(["https://[2001:DB8:0:0:0:0:0:10]:8443"], "2001:db8::0010")
        assert names == ["2001:db8::10", "localhost", "127.0.0.1"]
        tls.ensure_self_signed(tmp_path, names)
        return tls.read_local_authority(tmp_path).sha256

    assert start() == start()


def test_a_certificate_from_before_the_local_authority_is_reissued_under_it(tmp_path: Path) -> None:
    identity = server_identity.server_identity(tmp_path)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Iris old")])
    now = dt.datetime.now(dt.UTC)
    old = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(identity.private_key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=3000))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("iris.lan")]), critical=False)
        .sign(identity.private_key, hashes.SHA256())
    )
    (tmp_path / "tls").mkdir()
    (tmp_path / "tls" / tls.SELF_CERT_FILE).write_bytes(old.public_bytes(serialization.Encoding.PEM))

    files = tls.ensure_self_signed(tmp_path, ["iris.lan"])

    _verify(files.certfile.read_bytes(), tls.read_local_authority(tmp_path).pem, "iris.lan")
    # Same key as before: paired devices keep their pin.
    assert _spki(x509.load_pem_x509_certificates(files.certfile.read_bytes())[0]) == identity.public_key_der


def test_a_custom_certificate_is_checked_before_the_server_starts(tmp_path: Path) -> None:
    certfile, keyfile = _issue(tmp_path)
    env = {"IRIS_TLS_CERT": str(certfile), "IRIS_TLS_KEY": str(keyfile)}

    assert tls.custom_files(tmp_path, env) == tls.TlsFiles(certfile, keyfile)

    with pytest.raises(tls.TlsConfigError, match="not found"):
        tls.custom_files(tmp_path, {**env, "IRIS_TLS_KEY": str(tmp_path / "missing.pem")})
    (tmp_path / "other").mkdir()
    _, other_key = _issue(tmp_path / "other")
    with pytest.raises(tls.TlsConfigError, match="does not match"):
        tls.custom_files(tmp_path, {**env, "IRIS_TLS_KEY": str(other_key)})


def test_an_expired_custom_certificate_stops_the_start(tmp_path: Path) -> None:
    certfile, keyfile = _issue(tmp_path, days=-1)

    with pytest.raises(tls.TlsConfigError, match="expired"):
        tls.custom_files(tmp_path, {"IRIS_TLS_CERT": str(certfile), "IRIS_TLS_KEY": str(keyfile)})


def test_a_custom_certificate_defaults_to_the_data_tls_folder(tmp_path: Path) -> None:
    (tmp_path / "tls").mkdir()
    _issue(tmp_path / "tls")

    files = tls.custom_files(tmp_path, {})

    assert files == tls.TlsFiles(tmp_path / "tls" / "cert.pem", tmp_path / "tls" / "key.pem")


def test_the_launcher_prepares_a_certificate_only_when_asked(tmp_path: Path) -> None:
    assert serve.tls_files({"IRIS_DATA_DIR": str(tmp_path)}) is None

    files = serve.tls_files({"IRIS_DATA_DIR": str(tmp_path), "IRIS_TLS": "self", "IRIS_TLS_NAMES": "home.lan"})
    assert files == tls.TlsFiles(tmp_path / "tls" / tls.SELF_CERT_FILE, tmp_path / server_identity.KEY_FILE)

    with pytest.raises(tls.TlsConfigError):
        serve.tls_files({"IRIS_DATA_DIR": str(tmp_path), "IRIS_TLS": "custom"})


def test_shared_lifespan_waits_until_the_secondary_listener_has_stopped() -> None:
    import asyncio
    from types import SimpleNamespace

    async def check() -> None:
        follower = SimpleNamespace(should_exit=False, force_exit=False)
        follower_stopped = asyncio.Event()
        shutdown = asyncio.create_task(serve._stop_follower_before_lifespan_shutdown(follower, follower_stopped))

        await asyncio.sleep(0)
        assert follower.should_exit is True
        assert not shutdown.done()

        follower_stopped.set()
        await shutdown

    asyncio.run(check())


def test_devices_get_the_https_port_only_when_iris_serves_https() -> None:
    assert tls.device_https_port({}) is None
    assert tls.device_https_port({"IRIS_TLS": "self"}) == 8443
    assert tls.device_https_port({"IRIS_TLS": "custom", "IRIS_TLS_PUBLIC_PORT": "8503"}) == 8503


def test_the_pairing_code_sends_devices_to_https_while_the_page_stays_on_http() -> None:
    from core.accounts.pairing import device_addresses

    page = ["http://192.168.1.20:8501", "https://iris.example", "http://[fd00::1]:8501", "http://192.168.1.20:8501"]

    assert device_addresses(page, None) == page
    assert device_addresses(page, 8443) == ["https://192.168.1.20:8443", "https://iris.example", "https://[fd00::1]:8443"]
    assert device_addresses(["http://iris.lan:8501"], 443) == ["https://iris.lan"]


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_the_server_answers_browsers_over_http_and_devices_over_https(tmp_path: Path) -> None:
    import os
    import signal
    import subprocess
    import time
    import urllib.request

    root = Path(__file__).resolve().parents[1]
    http_port, https_port = _free_port(), _free_port()
    env = dict(
        os.environ, PYTHONPATH=str(root), IRIS_DATA_DIR=str(tmp_path / "data"), IRIS_TLS="self",
        IRIS_HTTP_PORT=str(http_port), IRIS_HTTPS_PORT=str(https_port), IRIS_LOAD_MODEL="0",
        IRIS_SERVER_MODE="private", IRIS_SESSION_HTTPS_ONLY="false",
    )
    process = subprocess.Popen(
        [sys.executable, str(root / "scripts" / "serve.py")], cwd=tmp_path, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    insecure = ssl.create_default_context()
    insecure.check_hostname = False
    insecure.verify_mode = ssl.CERT_NONE
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                plain = urllib.request.urlopen(f"http://127.0.0.1:{http_port}/healthz", timeout=2).status
                secure = urllib.request.urlopen(f"https://127.0.0.1:{https_port}/healthz", timeout=2, context=insecure).status
                break
            except OSError:
                assert process.poll() is None, process.stdout.read() if process.stdout else ""
                assert time.monotonic() < deadline, "server did not come up"
                time.sleep(0.3)
        assert (plain, secure) == (200, 200)

        import socket as socket_module

        with socket_module.create_connection(("127.0.0.1", https_port)) as raw:
            with insecure.wrap_socket(raw, server_hostname="127.0.0.1") as wrapped:
                presented = x509.load_der_x509_certificate(wrapped.getpeercert(binary_form=True))
        # Devices meet the identity key they pinned.
        assert _spki(presented) == server_identity.read_identity(tmp_path / "data").public_key_der
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            # One signal drains HTTPS first, then shuts down the shared app lifespan.
            assert process.wait(timeout=20) in (0, -signal.SIGTERM)
            output = process.stdout.read() if process.stdout else ""
            assert "Application shutdown complete." in output
        finally:
            if process.poll() is None:
                process.kill()


def test_https_in_flight_request_finishes_before_shared_services_shutdown(tmp_path: Path) -> None:
    import os
    import signal
    import subprocess
    import threading
    import time
    import urllib.request

    root = Path(__file__).resolve().parents[1]
    scripts = root / "scripts"
    active_file = tmp_path / "https-request-active"
    shutdown_file = tmp_path / "lifespan-shutdown"
    app_file = tmp_path / "slow_asgi.py"
    app_file.write_text(
        """import asyncio, os
from pathlib import Path

async def app(scope, receive, send):
    if scope['type'] == 'lifespan':
        while True:
            event = await receive()
            if event['type'] == 'lifespan.startup':
                await send({'type': 'lifespan.startup.complete'})
            elif event['type'] == 'lifespan.shutdown':
                Path(os.environ['IRIS_TEST_SHUTDOWN']).write_text('shutdown')
                await send({'type': 'lifespan.shutdown.complete'})
                return
    elif scope['type'] == 'http':
        if scope['path'] == '/slow':
            Path(os.environ['IRIS_TEST_ACTIVE']).write_text('active')
            await asyncio.sleep(1.5)
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b'ok'})
""".lstrip(),
        encoding="utf-8",
    )
    cert_dir = tmp_path / "certs"
    cert_dir.mkdir()
    cert, key = _issue(cert_dir)
    http_port, https_port = _free_port(), _free_port()
    while https_port == http_port:
        https_port = _free_port()
    runner = (
        "import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); "
        "import serve; from core.accounts.tls import TlsFiles; "
        "serve._serve_both(TlsFiles(Path(sys.argv[2]), Path(sys.argv[3])), "
        "int(sys.argv[4]), int(sys.argv[5]), app='slow_asgi:app')"
    )
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join((str(root), str(scripts), str(tmp_path))),
        IRIS_TEST_ACTIVE=str(active_file),
        IRIS_TEST_SHUTDOWN=str(shutdown_file),
    )
    process = subprocess.Popen(
        [
            sys.executable, "-c", runner, str(scripts), str(cert), str(key),
            str(http_port), str(https_port),
        ],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    request_result: list[object] = []

    def request_slow_https() -> None:
        try:
            with urllib.request.urlopen(
                f"https://127.0.0.1:{https_port}/slow",
                timeout=10,
                context=ssl._create_unverified_context(),
            ) as response:
                request_result.append(response.status)
        except Exception as error:  # surfaced by the assertion below
            request_result.append(f"error: {error}")

    request_thread = threading.Thread(target=request_slow_https)
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{http_port}/ready", timeout=1).close()
                break
            except OSError:
                assert process.poll() is None, process.stdout.read() if process.stdout else ""
                assert time.monotonic() < deadline, "server did not start"
                time.sleep(0.05)

        while True:
            try:
                urllib.request.urlopen(
                    f"https://127.0.0.1:{https_port}/ready",
                    timeout=1,
                    context=ssl._create_unverified_context(),
                ).close()
                break
            except OSError:
                assert process.poll() is None, process.stdout.read() if process.stdout else ""
                assert time.monotonic() < deadline, "HTTPS listener did not start"
                time.sleep(0.05)

        request_thread.start()
        deadline = time.monotonic() + 10
        while not active_file.exists() and request_thread.is_alive():
            assert process.poll() is None, process.stdout.read() if process.stdout else ""
            assert time.monotonic() < deadline, "HTTPS request did not start"
            time.sleep(0.05)
        assert active_file.exists(), f"HTTPS request failed before entering the app: {request_result}"
        # The fixture marks the request before sleeping; wait until it is in flight.
        time.sleep(0.1)
        process.send_signal(signal.SIGTERM)
        time.sleep(0.2)
        assert not shutdown_file.exists(), (
            "shared app services shut down before HTTPS drained"
        )
        request_thread.join(timeout=10)
        assert not request_thread.is_alive(), "HTTPS request was not drained"
        assert request_result == [200]
        assert process.wait(timeout=10) in (0, -signal.SIGTERM)
        assert shutdown_file.read_text(encoding="utf-8") == "shutdown"
    finally:
        if process.poll() is None:
            process.kill()
        if request_thread.is_alive():
            request_thread.join(timeout=1)
