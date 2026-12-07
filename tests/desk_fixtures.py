"""Shared fixtures for the desk hub tests: a temporary HOME, a throwaway TLS
leaf, a fake peer verifier (no /proc needed), a manual clock and a channel
client speaking the real socket protocol."""

import atexit
import dataclasses
from dataclasses import dataclass, field
import contextlib
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import weakref

from llm_switchboard.desk.config import PORT_ENV, DeskConfig
from llm_switchboard.desk.protocol import MessageType, decode, encode, read_line

SESSION_A = "aaaaaaaa-0000-4000-8000-000000000001"
SESSION_B = "bbbbbbbb-0000-4000-8000-000000000002"
SESSION_C = "cccccccc-0000-4000-8000-000000000003"
REPO = Path(__file__).resolve().parents[1]

_CERT_CONFIG = """[req]
distinguished_name = dn
x509_extensions = v3
prompt = no
[dn]
CN = localhost
[v3]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,digitalSignature
extendedKeyUsage = serverAuth
subjectAltName = DNS:localhost,IP:127.0.0.1
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
"""
_cert_dir: Path | None = None
_cert_lock = threading.Lock()


_state_tokens: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def pair_in_process(state) -> str:
    """A new raw tablet token, paired with this HubState the way the tablet pairs."""
    secret = secrets.token_hex(32)
    started = state.pair_start(hashlib.sha256(secret.encode()).hexdigest())
    state.pair_confirm(started["code"])
    return state.pair_claim(started["pair_id"], secret)["token"]


def activate_in_process(state, token: str) -> str:
    """The bearer (`<token>.<activation>`) of a new page load of `token`."""
    prior = state.activation(token)["prior"]
    return f"{token}.{state.activate(token, True, prior)['activation']}"


def token_for(state) -> str:
    """The bearer of a tablet paired and activated in-process with this
    HubState, made once per state; `raw_token_for` gives its stored token."""
    if state not in _state_tokens:
        token = pair_in_process(state)
        _state_tokens[state] = (token, activate_in_process(state, token))
    return _state_tokens[state][1]


def raw_token_for(state) -> str:
    token_for(state)
    return _state_tokens[state][0]


def request_id(n: int, epoch: str = "e" * 32) -> str:
    """A request id in the hub-issued shape."""
    return f"{epoch}.{n:016x}"


def wait_until(predicate, timeout: float = 5.0, interval: float = 0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition not met in time")


def make_home(case: unittest.TestCase) -> Path:
    # Short path under /tmp: macOS caps Unix socket paths at 104 bytes.
    home = Path(tempfile.mkdtemp(prefix="desk", dir="/tmp"))
    case.addCleanup(shutil.rmtree, home, True)
    return home


def desk_config(home: Path) -> DeskConfig:
    return DeskConfig.from_env(home=home, environ={PORT_ENV: "0"})


def throwaway_cert() -> Path:
    """A self-signed leaf for localhost, made once per test run. Raises
    unittest.SkipTest when the openssl CLI is missing."""
    global _cert_dir
    with _cert_lock:
        if _cert_dir is None:
            if shutil.which("openssl") is None:
                raise unittest.SkipTest("openssl CLI not installed; HTTPS tests need a throwaway cert")
            directory = Path(tempfile.mkdtemp(prefix="desk-cert", dir="/tmp"))
            atexit.register(shutil.rmtree, directory, True)
            (directory / "openssl.cnf").write_text(_CERT_CONFIG)
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                            "-nodes", "-keyout", str(directory / "leaf.key"), "-out", str(directory / "leaf.pem"),
                            "-days", "2", "-config", str(directory / "openssl.cnf")],
                           check=True, capture_output=True, timeout=30)
            _cert_dir = directory
        return _cert_dir


def install_cert(config: DeskConfig) -> Path:
    """Copy the throwaway leaf into this HOME; returns the cert to trust."""
    source = throwaway_cert()
    config.tls_cert.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    shutil.copyfile(source / "leaf.pem", config.tls_cert)
    shutil.copyfile(source / "leaf.key", config.tls_key)
    os.chmod(config.tls_key, 0o600)
    return config.tls_cert


def client_context(cert: Path) -> ssl.SSLContext:
    return ssl.create_default_context(cafile=str(cert))


class Clock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass(frozen=True)
class FakeIdentity:
    channel_pid: int
    channel_start: str
    claude_pid: int
    claude_start: str
    session_id: str
    # As on peer.PeerIdentity: an ordinary launch without the desk plugins.
    mods: bool = field(default=False, kw_only=True)


class FakePeer:
    """Stands in for desk.peer: the test decides who is refused and when a
    recheck fails."""

    class PeerRefused(Exception):
        pass

    def __init__(self):
        self.refuse: dict[str, str] = {}
        self.recheck_failures: dict[str, str] = {}
        # The identity the next verified connection for a session gets, when set.
        self.identities: dict[str, FakeIdentity] = {}
        self._pids = iter(range(5000, 6000))

    def socket_peer_pid(self, sock) -> int:
        return next(self._pids)

    def verify_peer(self, pid, hello_session_id, config, is_enrolled):
        if hello_session_id in self.refuse:
            raise self.PeerRefused(self.refuse[hello_session_id])
        if not is_enrolled(hello_session_id):
            raise self.PeerRefused("not enrolled")
        if hello_session_id in self.identities:
            return self.identities[hello_session_id]
        return FakeIdentity(pid, "1", pid + 1, "2", hello_session_id)

    def recheck(self, identity, config, is_enrolled):
        if identity.session_id in self.recheck_failures:
            return self.recheck_failures[identity.session_id]
        return None if is_enrolled(identity.session_id) else "not enrolled"


class ChannelClient:
    """A channel server's side of the hub socket."""

    def __init__(self, path: Path, session_id: str, timeout: float = 5.0):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(str(path))
        self.stream = self.sock.makefile("rb")
        self.send(MessageType.HELLO, session_id=session_id)
        self.first = self.read()

    def send(self, kind: MessageType, **fields) -> None:
        self.sock.sendall(encode(kind, **fields))

    def send_raw(self, data: bytes) -> None:
        self.sock.sendall(data)

    def read(self) -> tuple[MessageType | None, dict]:
        """The next message other than a heartbeat ping; (None, {}) at EOF."""
        while True:
            line = read_line(self.stream)
            if not line:
                return None, {}
            kind, message = decode(line)
            if kind is not MessageType.PING:
                return kind, message

    def close(self) -> None:
        with contextlib.suppress(OSError):
            self.stream.close()
        with contextlib.suppress(OSError):
            self.sock.close()


def write_fake_process(proc_dir: Path, pid: int, start: str) -> None:
    """A /proc/<pid>/stat entry with `start` as field 22, as peer.read_process reads it."""
    entry = Path(proc_dir) / str(pid)
    entry.mkdir(parents=True, exist_ok=True)
    fields = ["S", "1"] + ["0"] * 17 + [start, "0"]
    (entry / "stat").write_text(f"{pid} (channel) " + " ".join(fields) + "\n")
    (entry / "cmdline").write_bytes(b"channel\0")


def run_desk_cli(home, *args, env=None, input=None):
    """`llm-switchboard desk ...` as a separate process under this HOME;
    `input` makes its stdin a pipe (never the terminal the suite runs in)."""
    environ = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": "", "XDG_STATE_HOME": "", "XDG_DATA_HOME": str(home / "data"),
               "XDG_RUNTIME_DIR": "", "LLM_SWITCHBOARD_DESK_PORT": "", **(env or {})}
    return subprocess.run([sys.executable, "-m", "llm_switchboard", "desk", *args], cwd=REPO, env=environ,
                          capture_output=True, text=True, timeout=30, input=input)


def enroll_file(config: DeskConfig, *session_ids: str) -> None:
    config.config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {"sessions": {sid: {"since": 1} for sid in session_ids}}
    config.enrolled_file.write_text(json.dumps(payload))


class HubCase(unittest.TestCase):
    """A running hub over HTTPS and real sockets, with a fake peer verifier.
    The 5 s loop is parked; tests call `hub.recheck_now()` themselves."""

    sends_enabled = True
    long_poll_seconds = 5.0

    def setUp(self):
        from llm_switchboard.desk.enrollment import DeskSettings
        self.home = make_home(self)
        # An empty process tree of its own: whether a dropped channel still
        # runs never depends on the host's real /proc.
        self.config = dataclasses.replace(desk_config(self.home), proc_dir=self.home / "proc")
        # `self` marks it as a mounted tree, so a missing pid there means a gone process.
        (self.config.proc_dir / "self").mkdir(parents=True)
        self.cert = install_cert(self.config)
        enroll_file(self.config, SESSION_A, SESSION_B)
        DeskSettings(self.config.settings_file).set_sends_enabled(self.sends_enabled)
        self.peer = FakePeer()
        self.hub = self.start_hub()
        self.tls = client_context(self.cert)

    def start_hub(self, **options):
        from llm_switchboard.desk.activity import ActivitySources
        from llm_switchboard.desk.hub import Hub
        from llm_switchboard.tmux import Tmux
        # Never the supervisor's tmux server: a socket name no server uses.
        options.setdefault("tmux", Tmux(socket=f"desk-test-none-{os.getpid()}", timeout=5))
        # No registry evidence for synthetic targets: an empty but readable
        # registry would publish Closed and wake an unrelated test's poll.
        options.setdefault("activity_sources", ActivitySources(self.home / "sessions", self.config.proc_dir,
                                                                self.home / "hosts"))
        hub = Hub(self.config, peer=self.peer, recheck_seconds=3600, long_poll_seconds=self.long_poll_seconds,
                  **options)
        hub.start()
        self.addCleanup(hub.close)
        return hub

    @property
    def port(self) -> int:
        return self.hub.http.port

    @property
    def token(self) -> str:
        """A token for calling the hub's protected API methods directly."""
        return token_for(self.hub.state)

    def call(self, method, path, body=None, *, token=None, headers=None, raw=None, timeout=30):
        import http.client
        conn = http.client.HTTPSConnection("127.0.0.1", self.port, context=self.tls, timeout=timeout)
        sent = {"Host": f"localhost:{self.port}"}
        if method == "POST":
            sent.update({"Origin": f"https://localhost:{self.port}", "Content-Type": "application/json"})
        if token:
            sent["Authorization"] = f"Bearer {token}"
        sent.update(headers or {})
        sent = {k: v for k, v in sent.items() if v is not None}
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        try:
            conn.request(method, path, body=data, headers=sent)
            response = conn.getresponse()
            payload = response.read()
            headers_seen = {k.lower(): v for k, v in response.getheaders()}
        finally:
            conn.close()
        if headers_seen.get("content-type") == "application/json":
            payload = json.loads(payload)
        return response.status, headers_seen, payload

    def pair(self) -> str:
        """A new tablet paired and activated over HTTPS: its bearer."""
        return self.activate(self.pair_raw())

    def activate(self, token: str) -> str:
        """A page load of the stored `token` through both real routes: its bearer."""
        status, _, read = self.call("POST", "/desk/api/activation", {}, token=token)
        self.assertEqual(status, 200, read)
        status, _, activated = self.call("POST", "/desk/api/activate",
                                         {"build": self.hub.http.page_build, "prior": read["prior"]}, token=token)
        self.assertEqual(status, 200, activated)
        return f"{token}.{activated['activation']}"

    def pair_raw(self) -> str:
        """A new tablet paired over HTTPS: the stored token the claim answers."""
        import hashlib
        import secrets
        from llm_switchboard.desk.operator import OperatorOp, operator_request
        secret = secrets.token_hex(32)
        status, _, started = self.call("POST", "/desk/pair/start",
                                       {"secret_hash": hashlib.sha256(secret.encode()).hexdigest()})
        self.assertEqual(status, 200, started)
        confirmed = operator_request(self.config.operator_socket, OperatorOp.PAIR, code=started["code"])
        self.assertTrue(confirmed["ok"], confirmed)
        status, _, claimed = self.call("POST", "/desk/pair/claim", {"pair_id": started["pair_id"], "secret": secret,
                                                                   "build": self.hub.http.page_build})
        self.assertEqual(status, 200, claimed)
        return claimed["token"]

    def channel(self, session_id: str) -> ChannelClient:
        client = ChannelClient(self.config.channel_socket, session_id)
        self.addCleanup(client.close)
        return client

    def target(self, session_id: str) -> dict:
        return next(t for t in self.hub.state_view()["targets"] if t["session_id"] == session_id)
