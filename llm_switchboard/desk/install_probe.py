"""Check the real enrolled channel and its two plugins in a disposable scope."""

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import time
import uuid

from ..tmux import Tmux
from .activity import ActivitySources
from .command_ops import registration_parent
from .command_protocol import CommandChannelState
from .config import DeskConfig
from .enrollment import Enrollment
from .http_server import TlsSetupError
from .hub import Hub
from .launch_options import desk_mods
from .protocol import SERVER_NAME
from .qualify import HAIKU, Launch, QualifyFailure, prepare_home, write_probe_json


@contextmanager
def enrolled_probe(config, scope, binary, env):
    # Qualification's extra observer/caller plugins are deliberately not
    # admissible on a real enrolled channel. Test that exact argv separately.
    child_env = prepare_home(config, scope, binary, env)
    child_env.update(XDG_CONFIG_HOME=str(scope.folder / "c"), XDG_STATE_HOME=str(scope.folder / "s"))
    isolated = DeskConfig.from_env(child_env, repo=config.repo)
    versions = isolated.claude_versions_dir
    versions.parent.mkdir(parents=True)
    versions.symlink_to(binary.parent, target_is_directory=True)
    isolated.tls_cert.parent.mkdir(parents=True, mode=0o700)
    isolated.tls_cert.symlink_to(config.tls_cert)
    isolated.tls_key.symlink_to(config.tls_key)
    channel, *args = isolated.channel_argv
    write_probe_json(isolated.mcp_config, {"mcpServers": {SERVER_NAME: {"command": channel, "args": args}}})
    session = str(uuid.uuid4())
    Enrollment(isolated.enrolled_file).enroll(session, time.time())
    argv = (str(binary), "--session-id", session, "--model", HAIKU, "--strict-mcp-config",
            "--setting-sources", "user", *isolated.launch_flags, *isolated.mod_flags)
    activity = ActivitySources(isolated.claude_sessions_dir, isolated.proc_dir, Path(child_env["XDG_STATE_HOME"]) / "hosts")
    # The disposable hub has a private socket directory and ephemeral HTTPS port.
    tmux = Tmux(socket=f"desk-install-{scope.folder.name}", conf=Path("/dev/null"))
    hub = Hub(replace(isolated, port=0), activity_sources=activity, tmux=tmux)
    try:
        hub.start()
        yield Launch(session, argv, child_env), lambda term, pinned: _check(term, pinned, isolated, hub)
    except TlsSetupError as exc:
        raise QualifyFailure("could not start the disposable enrolled hub with the installed TLS leaf") from exc
    finally:
        hub.close()


def _check(term, pinned, config, hub) -> None:
    if desk_mods(pinned.argv, config.launch_flags, config.mod_flags) is not True:
        raise QualifyFailure("enrolled session's kernel argv does not have the pinned mod flags")

    def ready():
        regs = [r for r in hub.state.registrations() if r.session_id == term.launch.session]
        if len(regs) != 1:
            return False
        reg = regs[0]
        # READY is reported by the real channel only after both plugin hellos.
        return (registration_parent(reg) == (pinned.pid, pinned.start)
                and reg.command_state is CommandChannelState.READY
                and reg.command_claude_version == Path(pinned.exe).name)

    term.wait(ready, "enrolled session did not register with both plugin hellos", 30)
