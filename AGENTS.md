# llm-switchboard

Python 3.11+ backend on FastAPI and Pydantic v2, served by Uvicorn, with
dependencies locked by uv. The Mac host agent, the SSH commands
(`host-exchange`, `host-authorize`), `search`/`index` and the `settings` CLI
stay standard-library only and must not import the HTTP stack
(`tests/test_http_imports.py`). Use the system Python only:
`UV_PYTHON_PREFERENCE=only-system uv sync --frozen`. The picker in `web/`
(Vite, React, TypeScript, Mantine) is served at `/`; former `/next/` URLs
permanently redirect to the same root path, preserving the query string.
Run `npm ci` in `web/` once, then the whole
suite with `.venv/bin/python -m unittest discover -s tests -f` (Python, the
`web/` typecheck, unit tests, Node-based react-app checks and build,
architecture contracts, and the repo-owned backend-layout suite). After
UI changes, use the existing `browser_clean` MCP driver with isolated fixtures
from `tests/browser/fixture.py` and the behaviors in `tests/browser/next-ui.mjs`
(at `/`; also checks the `/next/` redirect; browser_clean reads files
only under this checkout). The page's design rules are `docs/design.md`. Use separate fixture homes,
tmux sockets and loopback ports. For refactor comparisons, keep fixture timestamps
and path lengths equivalent, compute DOM/style hashes inside the page, and return
only hashes and bounded diagnostics to the driver. Use bounded action timeouts
and small comparison batches. The service runs from this checkout:
`bin/llm-switchboard` runs the checkout's `.venv/bin/python` when it exists,
otherwise `python3`; the fallback serves only the standard-library commands,
so never restart the service without `.venv`. After a code change:
`systemctl --user restart llm-switchboard` (sessions keep running; the
supervisor adopts their windows). Production logs a response that doesn't
match its schema and still sends it; `LLM_SWITCHBOARD_STRICT_RESPONSES=1`
(set by the tests and the parity runner) makes that fatal. After changing a
route or record, run `npm run gen:api` in `web/`; a test fails while the
generated schema and types are stale.

To run a second instance (say, to try UI changes) without touching the real
one, give it its own HOME, socket and port (and `LLM_SWITCHBOARD_CODEX_SOCKET=`
to leave Codex out, or point it at `tests/fake_codex.py`):
`HOME=/tmp/fakehome LLM_SWITCHBOARD_TMUX_SOCKET=switchboard-dev bin/llm-switchboard --port 8790 serve --host 127.0.0.1`.
Sharing the socket would let its supervisor close the real windows.

## Where things live

| Module | Concern |
| --- | --- |
| `llm_switchboard/paths.py` | Shared locations, names, the managed-process env marker, default port |
| `llm_switchboard/settings.py`, `settings_cli.py` | Canonical install settings, validation and locked `settings.json` persistence; the lightweight `settings` / `settings set` CLI |
| `llm_switchboard/local_config.py` | This install's machine names and Mac search page-origin allow-list from the untracked `local.env` (`local.env.example` lists them) |
| `llm_switchboard/session_id.py` | Session id validation and short ids |
| `llm_switchboard/store.py` | The enabled-session list (locked, atomic JSON) |
| `llm_switchboard/transcripts.py` | Finding and summarizing `~/.claude/projects/*/*.jsonl` (cached); the record markers and the custom-title line |
| `llm_switchboard/live_registry.py` | Which claude processes are running (`~/.claude/sessions`, `/proc`) |
| `llm_switchboard/tmux.py` | The dedicated tmux server and its windows |
| `llm_switchboard/launcher.py` | The pane command (goes through `claudepd`) |
| `llm_switchboard/screen.py` | Reading a captured Claude Code screen: `/rc` indicator, blocking prompts |
| `llm_switchboard/connectivity.py` | API reachability gate |
| `llm_switchboard/supervisor_state.py` | Pure `State`/`Status`/`Exit` records, backoff and screen-state decisions |
| `llm_switchboard/supervisor.py` | Reconcile loop and ordered tmux effects; keeps the state module's former public names available |
| `llm_switchboard/session_actions.py` | Rename / create / delete / move / fork / restore, aware of running processes (`Conflict` → 409); per-folder unique names |
| `llm_switchboard/conflict.py` | `Conflict`: an action the session's current state doesn't allow (→ 409) |
| `llm_switchboard/session_names.py` | Pure title validation (`clean_title`, `MAX_TITLE_LEN`) and comparison keys |
| `llm_switchboard/names.py` | Per-folder uniqueness across sources (`Names`); compatibility imports for title validation |
| `llm_switchboard/trash.py` | Deleted transcripts, kept 30 days for restore |
| `llm_switchboard/folders.py` | Folders a new session may use (existing, trusted per `~/.claude.json`, never `~`); `existing_folder` for typed paths |
| `llm_switchboard/notify.py` | Push notifications via `~/scripts/ntfy_send.sh` (`LLM_SWITCHBOARD_NOTIFY` overrides; empty disables) |
| `llm_switchboard/relocate.py` | Moving or forking a transcript into a working folder (Claude Code's project-folder naming, line rewriting) |
| `llm_switchboard/conversation.py` | Recent prompts and replies from a transcript's tail |
| `llm_switchboard/catalog.py` | Row shape shared by the web API and CLI (Claude and Codex rows; `tool` field) |
| `llm_switchboard/codex_client.py` | JSON-RPC over WebSocket to Codex's app-server daemon (`CodexUnavailable`, `CodexError`) |
| `llm_switchboard/codex_threads.py` | Listing Codex threads (cached), their messages, `CodexState`, short ids |
| `llm_switchboard/codex_actions.py` | Rename / delete (archive) / restore / fork / create Codex sessions |
| `llm_switchboard/codex_trash.py` | Which Codex sessions were deleted here, for Recently deleted and the 30-day purge |
| `llm_switchboard/json_file.py` | `JsonFile`: locked, atomic JSON files shared by the service and short-lived commands (store, hosts, Mac ledger) |
| `llm_switchboard/host_protocol.py` | The Mac → Pi exchange: version, timing (`PUSH_INTERVAL`, `OFFLINE_AFTER`), `SessionState`, row validation |
| `llm_switchboard/host_actions_protocol.py` | Mac actions: `ActionKind` allow-list, `ActionState`, TTL and size caps, body/result/trash validation (both machines) |
| `llm_switchboard/hosts.py` | `Hosts`: per-host snapshots under `~/.local/share/llm-switchboard/hosts/`, the exchange, page rows for other machines |
| `llm_switchboard/host_queue.py` | The Mac action queue: enqueue, dispatch, results, expiry (at-most-once delivery) |
| `llm_switchboard/host_exchange.py`, `host_authorize.py` | The SSH forced command, and installing a host's restricted key in `~/.ssh/authorized_keys` |
| `llm_switchboard/ssh_authorized_keys.py` | The one edit of `~/.ssh/authorized_keys`: its lock, replacing or removing the line whose final comment is a marker, every other line kept (v1's `host-authorize` and the desk link's commands) |
| `llm_switchboard/ssh_public_key.py` | The one check of an OpenSSH public key blob against its key type (pure, both machines): v1's `host-authorize` and the desk link's signer and proof checks |
| `llm_switchboard/host_import.py` | Fork onto the Pi: folder mapping, checks, writing the uploaded transcript as a new not-running session |
| `llm_switchboard/host_web.py` | The `/api/hosts/<host>/sessions/<id>/<action>` route |
| `llm_switchboard/host_cli.py` | `host-exchange`, `host-authorize`, `host-agent`, `host-install`, `host-search` (light imports; `__main__` dispatches them before cli.py) |
| `llm_switchboard/host_agent.py`, `host_transport.py` | Mac side: the 10 s push loop, and bounded `ssh` I/O |
| `llm_switchboard/host_launchd.py` | Mac side: the launchd jobs, the publisher (`dev.llm-switchboard.host-agent`), the 30 s background transcript indexer (`dev.llm-switchboard.search-index`), and loopback search (`dev.llm-switchboard.host-search`) |
| `llm_switchboard/mac_search_server.py` | Mac-only stdlib read-only HTTP search on `127.0.0.1:SEARCH_PORT`, Host guard and CORS allow-list; reuses `search_api` over the Mac's own index, never sends text to the Pi |
| `llm_switchboard/mac_catalog.py`, `mac_registry.py` | Mac side: metadata-only rows (titles, no prompt fields), macOS live-process check |
| `llm_switchboard/mac_actions.py`, `mac_action_runner.py` | Mac side: running allowed actions with its own checks; the durable ledger that never repeats one |
| `llm_switchboard/mac_uploads.py` | Mac side: the one transcript export path (notification, log, 10/hour quota) |
| `llm_switchboard/search_records.py` | Transcript search vocabulary (`SearchTool`, `SearchRole`, `IndexState`) and API record shapes |
| `llm_switchboard/search_query.py` | Transcript search syntax; user terms become quoted, bound FTS5 parameters |
| `llm_switchboard/search_extract.py` | What is indexed from Claude Code and Codex JSONL: your prompts and the visible replies; a Codex rollout's first prompt (the Mac's title for an unnamed session when Codex is offline) |
| `llm_switchboard/search_index.py` | The SQLite FTS5 schema, status, results grouped per session, context around a match |
| `llm_switchboard/search_indexer.py` | Incremental indexing: offsets, rebuilds on shrink or new inode, removals, the bulk first build |
| `llm_switchboard/search_process.py` | `serve`'s 30 s low-priority indexer child |
| `llm_switchboard/search_api.py`, `search_cli.py` | Search routes (plus Mac title/folder matches) and the `search` / `index` commands (light imports; `__main__` dispatches them before cli.py) |
| `llm_switchboard/desk/` | The voice desk (tablet page -> enrolled Claude sessions through per-session MCP channels); standard library only, never imports the HTTP stack; module map, files, API and state rules in `docs/voice-desk.md` |
| `llm_switchboard/desk/hub.py`, `desk/hub_state.py`, `desk/model.py` | `desk serve`: wiring of the channel socket, operator socket, HTTPS and the 5 s recheck; the state machine (tickets, requests, locks) and its records and limits; pairing and tokens are in `pairing_tokens.py` |
| `llm_switchboard/desk/activity.py`, `desk/activity_pi.py`, `desk/activity_hosts.py` | Display-only `Activity`, the hub thread polling both sources, the bounded Pi registry scan, and read-only host snapshot reader (digest parse reuse and monotonic freshness); `HubState` publishes dated readings only in page targets |
| `llm_switchboard/desk/pairing_tokens.py`, `desk/hub_pairing.py` | Pairing, paired tokens and page activations: the `HubState` mixin (pair start, confirm and claim, issue, revoke, `activation` and `activate`, `resolve_bearer`, `authorized`, `token_in_use`; a token never expires, the cap of 4 evicts nothing) and the `Hub` mixin that reaches it from the HTTP routes and operator ops (`check_token` for the bare stored token, `check_bearer` for `<token>.<activation>`) |
| `llm_switchboard/desk/token_store.py`, `desk/durable_write.py` | `TokenStore`, the strictly validated `tokens.json` (hashes and times, never a bearer; a missing file is empty, an unreadable one is `TokenStoreError`); `write_durably`, the one crash-durable whole-file replace, shared with `locks.py` |
| `llm_switchboard/desk/token_revoke.py` | `desk revoke [--token ID]`: through the hub (`settled`, `stored`), or with no hub and the `hub.lock` probe held, an edit of `tokens.json` itself; its messages and exit codes |
| `llm_switchboard/desk/startup_identity.py`, `desk/startup_ack.py`, `desk/startup_registry.py` | The startup acknowledgement: launch-identity rules and refusal vocabulary; the tmux and `/proc` adapter that shows the development-channel warning and presses Enter once per view behind tmux's own guard; the bounded read of claude's session file |
| `llm_switchboard/desk/grants.py`, `desk/page_build.py` | Conversation mode on the hub: grants, the one-page rule and the voice-send checks (a `HubState` mixin); the page files served from memory and their build id, which a pairing claim must match |
| `llm_switchboard/desk/shallow_json.py` | JSON another process wrote, parsed only after its nesting depth is counted against a bound (strings skipped), because CPython 3.13 crashes instead of raising RecursionError on deep nesting in a small-stack thread; every desk reader of JSON from a file or a socket parses through it (a structural test enforces it) |
| `llm_switchboard/desk/session_list.py` | `GET /desk/api/sessions`: the store's enabled sessions not in the published enrollment view, newest first, at most 64, labelled from transcripts through `labels.py` (the store's title and cwd only before a transcript exists); one bounded read of `paths.STORE_FILE`, never `Store.load()` |
| `llm_switchboard/desk/child_process.py` | Bounded child runs for the Mac link (`ssh-keygen`, `ssh -G`, `ssh`): no shell, `close_fds`, an explicit environment, pipes read to their caps, a total deadline, and on every path SIGTERM, 2 s, SIGKILL and `waitpid`, the cleanup a separate bound after the deadline |
| `llm_switchboard/desk/run_lock.py` | Run locks (`hub.lock`, `relay.lock`): a process-lifetime exclusive `flock` (`O_NOFOLLOW`, `O_CLOEXEC`, a regular file, never released before exit, an optional bounded start wait) and the non-blocking probe held for a block by the offline decisions |
| `llm_switchboard/desk/link_writer.py` | The Mac link's one-thread writer (hub link, relay ssh pipe, relay channels): non-blocking writes, per-frame deadlines from submit, the begun mark, one outcome cell per frame (`model.WriteOutcome`), shutdown before the decision; only the writer thread closes the descriptor |
| `llm_switchboard/desk/link_protocol.py` | The Mac link's framing (both machines): `LinkType`, `Side`, `LINK_VERSIONS`, `MAX_LINK_LINE_BYTES`, the one code table `LINK_CODES` and its keyed maps over `ReplyRefusal`, `UndeliverableReason` and `ChannelProcess`, `encode_frame`/`decode_frame` over one set of exact shapes (parsed through `shallow_json`), `LineSplitter`, the field validators, link timing and caps |
| `llm_switchboard/desk/link_proof.py` | The Mac link's proof of possession (both machines): the exact signed message, `ssh-keygen -Y sign` and `-Y verify` through `child_process` (no agent, 5 s, 4 KiB, the signer line and signature as `/dev/fd` pipes), `verify_proof` binding the host it checks, the self-test vector, and the one strict reader and writer of `link-signers` |
| `llm_switchboard/desk/link_pump.py`, `bin/desk-link` | The Mac link's forced command on the Pi: connects to the hub's `link.sock` and copies whole lines both ways, each checked against `MAX_LINK_LINE_BYTES` before it is forwarded, never a partial line; the no-hub `link_refused` frame; one `desk-link: <code>` exit line (`PumpExit`); parses nothing |
| `llm_switchboard/desk/link_hub.py` | The Mac link on the hub (Pi): `LinkHub` owns `link.sock`, accept caps, publication under the links lock (the signer line reread, per-host rate, host cap, replacement), one reader per link dispatching its frames to the hub's handlers, the heartbeat and idle rule, the signer check (first step of housekeeping), presence for a Mac lock, the link-wait caps (`LinkWaitSurface`), link records |
| `llm_switchboard/desk/link_admission.py` | Admission steps 2 to 6 on `link.sock` (uid, hello and versions, the hello host's signer line, challenge, proof through `link_proof.verify_proof`) within one deadline; `AdmissionRefusals`, the unattributed refusals, one entry per `link_refused` code |
| `llm_switchboard/desk/link_session.py` | `LinkSession`, one published link (host, verified key and fingerprint, machine, writer, chan and query high-water marks, presence queries, `retired`), and `RemoteChannel`, a Mac registration's proxy in `Hub._connections` with the `ChannelConnection` surface plus `send_event` |
| `llm_switchboard/desk/link_views.py` | The Mac link's part of `HubState` (a mixin): `LinkState`, `set_links`, `set_admission_refusals`, `set_label` for Mac targets, `lock_info` for a clear's presence prefetch, and their snapshot and `status` fields |
| `llm_switchboard/desk/remote_enrollment.py` | Mac enrollment on the Pi: `enrolled-hosts.json` (`HostEnrollment`, locked by `enrolled.json`'s lock), the owners map and the published view (an id with two owners routes nowhere), and the one edit rule online and offline (`enroll_checked`: both files read fresh, owners, registrations and locks on another host; an unenroll needs only its own file) |
| `llm_switchboard/desk/enrollment_views.py` | Enrollment in `HubState` (a mixin): `set_enrollment(enrollment, conflicts)` set whole by `Hub.refresh_files`, the routing checks (`enrolled on two hosts`, a registration's host must be the view's), an enroll's check against registrations and locks, `set_candidates` |
| `llm_switchboard/desk/hub_enrollment.py` | Enrollment edits on the hub (a `Hub` mixin): `enroll`/`unenroll` and the host-qualified `enroll_host`/`unenroll_host` from the page and the operator socket (a phase 1 message carrying `host` refused), unenroll dropping registrations before it returns, and the operator-only `clear_stopped` |
| `llm_switchboard/desk/hub_link_ops.py` | The Mac link's operator ops on the hub (a `Hub` mixin): `link_drop` (the signer check now, answering `{readable, signer, link}` from one hold of the links lock) and `link_fence` (`LinkHub.fence_check`, then `HubState.fence_lock_view`) |
| `llm_switchboard/desk/link_fence.py` | The rollback fence's rules, shared by the hub and the offline half: no signer line, and no lock whose host isn't `pi` in `locks.json` (read through `inspect_lock_file`) or the hub's list, no store error (`FenceLockView`) |
| `llm_switchboard/desk/link_authorize.py` | The Mac link's commands on the Pi's shell: `desk link-authorize [--self-test]` (the Ed25519 check, both files checked and written inside `link-signers.lock` then the `authorized_keys` lock, the proposed `link-signers` passed through the hub's reader first) and `link-revoke`, each step idempotent and reported, confirmed by the hub's `link_drop` answer; `desk link-fence`; with no hub answering, every confirmation and the fence decide from the files under the run lock (`run_lock.probe`) or refuse while a hub process holds it |
| `llm_switchboard/desk/link_candidates.py` | Mac sessions asking to join (`Candidates`): a `register` refused only as not enrolled, capped, cut and expiring on an injected clock, with the recently-unenrolled table |
| `llm_switchboard/desk/relay_ssh.py` | Mac SSH route and host-key selection from two bounded `ssh -G` reads; prepares an isolated desk-key-only invocation and classifies stderr without logging it |
| `llm_switchboard/desk/peer_mac.py`, `desk/mac_process.py` | Verify and recheck the Mac channel and its parent, and query process presence; `LibprocReader` is the Darwin kernel adapter |
| `llm_switchboard/desk/relay_channels.py` | Mac relay: the channel socket (`DeskConfig.channel_socket`) where the phase 1 channel connects: uid before hello, the `peer_mac` check, `register` over the link (`Uplink`), the hub's text for its codes, local ping/pong and the idle rule, the 5 s and per-event/per-reply rechecks, one `LinkWriter` per channel and the evidence rules for events, local reply refusals, the 25 s not-enrolled cache |
| `llm_switchboard/desk/relay_link.py` | Mac relay: `RelayLink`, one ssh attempt and link (the child through `child_process`, the 30 s handshake on `CLOCK_MONOTONIC`, negotiation and the proof, the ssh writer, 15 s pings, the 45 s idle rule, the ping records and the 40 s freshness rule), the `Uplink` relay_channels registers on; `RelayConnector`, links one after another with the backoff each end calls for |
| `llm_switchboard/desk/relay.py`, `bin/desk-relay` | Mac relay process: `relay.lock` for its life (a second exits 3), the rotating `desk-relay.log` (1 MiB x 2) with every thread's uncaught exceptions, the launch log (`bin/desk-relay` points stderr at it before any package import, truncated over 256 KiB; closed to /dev/null once logging runs), `serve`: the channel socket and `RelayConnector` until SIGTERM, then the link retired and the socket closed |
| `llm_switchboard/desk/relay_cli.py` | Mac command adapter: `desk relay` runs the relay in the foreground; `desk relay-install [--unload]` dispatches to the launchd installer and reports the result. Both handlers import their Mac runtime only when called |
| `llm_switchboard/desk/relay_launchd.py` | Mac relay: the launchd job `dev.llm-switchboard.desk-relay` (the plist from `DeskConfig.relay_argv`, output to /dev/null), `desk relay-install` (checks first: macOS, the link key, the checkout's interpreter; v1's `host_launchd.bootstrap`) and `--unload` (bootout of its label only, the plist deleted, done only once `launchctl print` no longer finds the label and `relay.lock` is free, else exit 1 after 5 s); every launchctl call and the LaunchAgents directory behind `Launchd`, which tests replace |
| `llm_switchboard/desk/checkout_build.py` | Mac relay: the hello's `relay_build`, the checkout's HEAD as 12 hex digits read from git's files (worktrees and packed refs included), never by running git; '' when unknown |
| `llm_switchboard/desk/mac_machine.py` | Mac relay: the link hello's `machine`, a SHA-256 derivation of the hardware UUID (`gethostuuid` through `ctypes`, written as `ioreg` shows it) so the raw UUID never leaves the Mac |
| `llm_switchboard/desk/rate_log.py` | At most one log line a minute per key (the relay's repeated codes and refusals) |
| `llm_switchboard/desk/session_identity.py` | Shared session evidence: the bounded registry file reader (optionally requiring the opened file to postdate process start) and the native installer executable path rule |
| `llm_switchboard/desk/peer_credentials.py` | A Unix socket peer's uid on Linux (`SO_PEERCRED`) and macOS (`LOCAL_PEERCRED`), for the Mac link's sockets |
| `llm_switchboard/desk/private_socket.py` | Shared by the hub and relay: binds a 0600 Unix socket in a 0700 directory, replacing a leftover socket only when nothing listens there; `desk/operator.py` also exports `bind_private_socket` and `SocketInUse` |
| `llm_switchboard/desk/static/conversation_vocabulary.js`, `conversation_logic.js`, `conversation_answers.js`, `conversation_timers.js`, `conversation_fetches.js`, `conversation_recognition.js`, `conversation.js`, `conversation_view.js` | Conversation mode on the tablet page: its vocabulary (phases, cues, end reasons, limits, Start's blockers); the pure reducer, which re-exports it; what the hub's answers to its calls establish; its timers, each limit kept as the time it is due, and the one order an outside event is applied in (one that silences before any overdue timer); the controller's fetches, their kinds and own limits, those in flight and the answers an end still listens for; the conversation's one speech recognizer; the controller that owns every mic, sound and send effect, and the gate every status line the hub sends reaches; the Start control and overlay (render only). Node tests in `tests/js/` |
| `llm_switchboard/desk/static/conversation_wake.js` | Acquire and release the conversation’s own bounded screen wake lock. |
| `llm_switchboard/desk/static/conversation_draft.js` | Conversation words: which final results are spoken commands (from `PHRASES`), appending to the draft, whether a draft can be sent, an utterance's expected length; the reducer re-exports them. |
| `llm_switchboard/desk/static/conversation_pause.js` | The reducer's part of the page-wide listening pause: the `paused` phase where every mic opening parks while the flag (sampled into `ev.paused`) is on, pause and resume events, the ten-minute pause limit; pure, called by `conversation_logic.js`. |
| `llm_switchboard/desk/static/conversation_straggler.js` | The grant request a conversation gave up on: left open, its late grant released, Start waiting until it answers or a poll shows a new hub epoch. |
| `llm_switchboard/desk/static/conversation_admission.js`, `conversation_browser.js` | Conversation snapshot and device admission rules; adapter for the browser’s own speech, clock, timers and wake lock. |
| `llm_switchboard/desk/static/page_theme.js` | Tablet theme choice (Auto, Light, Dark), applied before the stylesheet; the Settings button and storage fallback. |
| `llm_switchboard/desk/static/activity_view.js`, `desk/static/stable_dom.js` | Tablet activity chips and poll freshness; keep unchanged target, Play and settings controls by comparing markup |
| `llm_switchboard/desk/static/stop_listener_logic.js`, `stop_listener.js` | Stop-only speech matching and suspension rules; page-wide listener attachment, recognizer release and restart fences. |
| `llm_switchboard/desk/static/end_tone.js` | Drive’s fallback end sound: unlock during the tile tap, reserve sound through the two notes and cancel the actual nodes at every fence. |
| `llm_switchboard/desk/static/drive_logic.js`, `drive_view.js`, `drive.js` | Tablet Drive view: pure switch and tile decisions, render-only tiles and controls, and the view preference, wake lock, reply playback, and ordinary-end close timer. Start and all sends still use the existing conversation controller. |
| `llm_switchboard/desk/static/sound_tracker.js` | The tablet page's own sound as far as it can be known: every utterance it submitted until its end, error or the page's own cancel, when the last one ended, uncertain periods and the overdue watchdog; owned by the conversation controller |
| `llm_switchboard/desk/static/hub_api.js` | The tablet page's one way to the hub: the `api` every call of the page goes through, with the status line reported as it arrives |
| `llm_switchboard/desk/static/page_session.js` | The tablet page's credential: the `desk-page` Web Lock (one live page per browser), the token kept in `localStorage` (memory only when the lock or storage is unavailable), pairing, each load's activation and the `<token>.<activation>` bearer, the session counter that stops an earlier token's loops, the pairing id in Settings |
| `llm_switchboard/desk/static/page_retire.js` | A 412 retires the tablet page: the one-way flag hub_api.js and the loops check, and the one decision, from the four senders' own `unresolved()` and the last snapshot, between one reload and the warning with Reload (`tests/test_desk_page_senders.py` holds every sending call to those four) |
| `llm_switchboard/desk/static/desk_hosts.js`, `link_view.js` | The tablet page's Mac link: the words for host badges, the link and unattributed refusal lines, the Mac hint, the host choice and which enrollment route an edit takes (pure, Node-tested in `tests/js/desk_*.test.js`); the link and refusal lines and the host badge (render only) |
| `llm_switchboard/desk/static/enroll_view.js` | The tablet page's enrollment: the settings list (host badge, enroll or unenroll per host), the Pi sessions that can be enrolled (`GET /desk/api/sessions`, asked on opening Settings and Refresh, only while paired and activated), the typed form's host choice, the Mac sessions asking to join and the Enroll now confirmation every Mac enroll waits for; each edit through `api`, keyed by (host, session_id) |
| `llm_switchboard/desk/static/target_list.js` | The tablet page's Desk target list (render only): one button per target with its badges and activity, kept in place while its markup is unchanged; app.js decides what a tap selects |
| `llm_switchboard/desk/static/listen_pause.js` | The tablet page's listening pause: the one flag and its revision, its `localStorage` choice (a throwing read starts paused, a throwing write keeps the choice in memory and says so), the page-level and overlay Pause listening / Resume listening controls bound to what they showed when pressed, and what a pause closes (every recognizer; replies are still read); the conversation's own side is `conversation_pause.js` |
| `llm_switchboard/desk/static/page_audio.js` | The tablet page's tap-flow sound: automatic reply speech, Play and one-shot Dictate, tracked by and deferring to the conversation controller |
| `llm_switchboard/desk/cli.py` | `llm-switchboard desk <command>`: serve, pair, revoke (offline form in `token_revoke.py`), status, clear, clear-stopped (no offline form), link-authorize, link-revoke and link-fence (their no-hub outcomes under the run lock), sends, voice, commands, qualify-claude (delegated to `desk/qualify_cli.py`), enroll and unenroll (`--host` for a Mac session), ack, flags (`--lines`: one per line, for `claudep --desk`), install-config, relay and relay-install [--unload] (Mac, delegated to `desk/relay_cli.py`) (a light command in `__main__`) |
| `llm_switchboard/listen.py` | Where `serve` listens (localhost + Tailscale, bound once Tailscale is up) and which peers it answers |
| `llm_switchboard/web.py` | FastAPI routes, the root picker and former preview redirects, and the deterministic OpenAPI export; keeps the `App` and `make_app` imports |
| `llm_switchboard/web_app.py` | HTTP-independent picker operations and the composition of local, Codex and Mac session sources |
| `llm_switchboard/http/records.py` | Pydantic projections of the canonical stdlib records; never imported by light paths |
| `llm_switchboard/http/requests.py`, `http/responses.py` | HTTP request and response schemas; the existing domain validators keep the rules |
| `llm_switchboard/http/transport.py` | JSON encoding as before, request guards (JSON-only POST, 16 KiB), error mapping, the POST audit log, escaped-path compatibility |
| `llm_switchboard/http/server.py` | Uvicorn sockets, late Tailscale binding, peer rejection, clean SIGTERM |
| `llm_switchboard/http/lifespan.py` | Starts and stops the supervisor and the search-index child; leaves tmux running |
| `scripts/api_parity/` | Old/new HTTP comparison on isolated fixtures (`python -m scripts.api_parity`) |
| `pyproject.toml`, `uv.lock` | Locked HTTP and development dependencies under uv; system Python only |
| `llm_switchboard/page.py` | The root page (`web/`, built into `web/dist`): guarded file paths, cache headers, SPA fallback outside `/api/`, and `/next/` redirects |
| `web/` | The picker: Vite, React, TypeScript, Mantine; design rules in `docs/design.md`; `npm run build` writes `web/dist` (not tracked), which the service serves at `/` |
| `web/src/api/` | The page's JSON calls (`client.ts`) and the types generated from the server's OpenAPI schema (`schema.d.ts` from `web/openapi.json`, `npm run gen:api`) |
| `web/src/actions/` | Action flows (every POST with its confirms, forms, toasts and undo) behind the `ActionUi` seam in `ui.ts`; no DOM |
| `web/src/search/`, `sessions/`, `folders/`, `hosts/`, `settings/`, `format/` | Pure helpers: query syntax, sort, selection, badges, bulk partitioning, folder choices and saved selection, Mac locks, settings fields, text formatting |
| `web/src/pages/PickerPage.tsx`, `pages/picker/` | The one page (wiring only) and its sections and hooks: polling, filters, selection, keyboard, dialogs and toasts |
| `web/vite.config.ts` | Dev server on 127.0.0.1:5173 proxying `/api` to `SWITCHBOARD_API` (default the Pi's 8777 through an SSH tunnel), read-only unless `SWITCHBOARD_WRITES=1` |
| `llm_switchboard/cli.py` | argparse entry point |
| `tests/fake_codex.py` | In-memory Codex daemon for the unit and browser tests |
| `tests/relay_fixture.py` | The Mac relay's surroundings for tests: an isolated Mac home with a fake libproc reader (`MacHome`, `FakeKernel`) and the hub's end of a link as the relay's channel socket sees it (`FakeUplink`); the hub, the real pump, the relay and the real channel joined for end-to-end tests (`JoinedCase`) |
| `tests/link_peer.py` | The relay's half of the Mac link for tests (`LinkPeer`, throwaway `KeyPair`s, a fake verifier, `LinkHubCase`), written from `link_protocol` alone; reused by the Mac stage |
| `systemd/`, `install.sh` | User unit template and installer |
| `scripts/setup-mac.sh` | Mac setup: key, `host-authorize` over SSH, one push, `.venv`, the `llm-switchboard` link, launchd jobs |
| `scripts/setup-mac-desk.sh` | Mac setup of the desk link, after `setup-mac.sh`: checks first (macOS, the names in `local.env`, both machines' `ssh-keygen -Y`, the Pi's `link-authorize --self-test`), then the link key, `link-authorize` over SSH, `mcp.json`, `relay-install`; `--remove`: `relay-install --unload`, `link-revoke` over SSH, the key files deleted |
| `scripts/check_layout.py`, `scripts/backend_layout/` | Repo-owned read-only layout checker; `.codeshape/config.json` declares its scope |
| `tests/test_settings.py`, `web/src/settings/settingsFields.test.ts` | Settings persistence, CLI, manual-launch isolation, and page field/polling contracts |
| `tests/js/page_session.test.js`, `page_retire.test.js`, `page_retire_rules.test.js`, `page_session_list.test.js`, `page_harness.js`, `tests/test_desk_page_senders.py` | The tablet page's pair-once behavior under Node with a fake Web Lock, `localStorage` and `location.reload` (`page_harness.js`): the lock and the other-tab message, the stored token and memory-only mode, activation, a 412's reload or warning and the rules that keep the page for any unsettled operation, the Settings session list and its Enroll; the structural test that every sending call belongs to one of the four `unresolved()` senders |
| `tests/test_desk_token_store.py`, `test_desk_token_persistence.py`, `test_desk_activation.py`, `test_desk_activation_http.py`, `test_desk_revoke_cli.py`, `test_desk_sessions_route.py` | The hub half of pair once: the token file, pairings across a new `HubState` and a hub restart, activation and the 412 fence, `desk revoke` through the hub and offline, `GET /desk/api/sessions` |
| `tests/test_architecture.py` | Enforced pure-owner imports, Mac/Pi separation, rendered systemd targets and the v1 host-agent and search launchd jobs (the desk relay's launchd target is in `tests/test_desk_relay_launchd.py`), checkout wrapper |

### Pi desk conversation recovery

| Module | Concern |
| --- | --- |
| `llm_switchboard/desk/channel_parent.py`, `desk/linux_process.py`, `desk/launch_options.py` | Freeze one channel attempt's parent and destination; Linux process evidence and launch-option checks, kept independent of the Pi hub and Mac relay. |
| `llm_switchboard/desk/managed_marker.py`, `desk/managed_pane.py` | The bounded managed-launch marker read and read-only proof of a supervisor pane's foreground native process. A recovery proof never reads a warning or presses a key. |
| `llm_switchboard/desk/managed_recovery.py`, `desk/hub_managed.py` | Limit expensive managed proofs and cache expiring suggestions; verify the channel's parent against its kept launch and publish a registration only after checking both enrollments. |

A Pi desk session after a terminal `/clear` is a new destination, not an alias. Its launch stays keyed by the original ID. Pending work and durable locks fence both IDs, including after a hub restart; never move a request, clear a predecessor lock through its successor, or use an activity reading to authorize recovery. A successor Pi lock can persist `launch_id`; the `managed_hello` admission and page's confirmed `dependents` protect the two-id relationship. Before downgrading, resolve all pending work and successor locks by the ordinary writer and clear checks; `link-fence` alone does not check them. Never edit the lock file manually or weaken writer checks. See `docs/voice-desk.md` for the enrollment, dispatch and rollback rules.

### Pi desk terminal commands

| Module | Concern |
| --- | --- |
| `llm_switchboard/name_check.py` | Light `name-check` child: the picker's uniqueness rule with strict target transcript and Codex checks |
| `llm_switchboard/desk/command_rule.py` | Terminal command allow-list, argument rules and expanded step matching (pure) |
| `llm_switchboard/desk/command_protocol.py` | Command frames on the channel socket, including bounded result and proof validation (pure) |
| `llm_switchboard/desk/terminal_status.py` | Read-only `/status` footer extraction from a plain pane capture (pure) |
| `llm_switchboard/desk/qualification.py` | The qualification record `config_dir/qualified-claude.json`: which Claude Code versions passed `desk qualify-claude` for commands and for `model`; exact-version lookup, last 10 kept, fails closed |
| `llm_switchboard/desk/channel_commands.py` | Pi channel command tickets, role keys, step evidence and the local fence; the MCP command tools |
| `llm_switchboard/desk/command_ops.py` | The hub state mixin for command ops, claims, admission, writer accounting and token-owned lookups |
| `llm_switchboard/desk/command_fence.py` | The bounded durable ledger: reserve and settle unresolved commands by parent identity |
| `llm_switchboard/desk/hub_command.py` | Hub command handlers: managed proof, name check, dispatch and settlement, qualification gate and `/status` capture |
| `llm_switchboard/desk/qualify.py` | Pi qualification controller: home preparation, launch, the run under the lock and the record, after teardown |
| `llm_switchboard/desk/qualify_runtime.py` | Qualification's edges: the systemd/tmux/cgroup `Runtime` adapter, `Budget`, `Scope`/`Scopes` ownership and cleanup, `Launch` |
| `llm_switchboard/desk/qualify_checks.py` | Qualification's probes: the `Terminal` driver, screen predicates and each fact's check |
| `llm_switchboard/desk/qualify_channel.py` | The private qualification MCP channel and disposable observer, caller and guard instrumentation, separate from the production hub |
| `llm_switchboard/desk/qualify_cli.py` | Light `desk qualify-claude` entry: flags and interruption handling; the shared run lock held across downgrade checkout changes |
| `llm_switchboard/desk/install_drain.py` | Pre-install proof: classify from `hub.lock`, operator status and the command fence (fresh, pre-command, offline empty fence, command-capable); persist commands off under the free probe or confirm the running hub drained |
| `llm_switchboard/desk/install_cli.py`, `desk/install_probe.py` | `desk install-drain` and `desk install-commands`; after TLS, a disposable enrolled session's argv and both plugin hellos (reusing qualification's scope and teardown), then qualification and enabling commands through the running hub |
| `desk-mod/runner/` | Claude plugin that takes a desk ticket, expands its command, declares each step and runs the built-ins |
| `desk-mod/guard/` | Claude plugin that rechecks runner steps at execution, records outcomes and conditionally allows one model switch |
| `tests/test_desk_mod_plugins.py` | Both sealed plugin roots in the installed engine, plus transport and rule-vector mirror checks |
| `llm_switchboard/desk/static/command_rule.js` | The tablet command allow-list and argument checks, mirrored from `command_rule.py` |
| `llm_switchboard/desk/static/terminal_logic.js` | Pure Review, result and unresolved-operation decisions |
| `llm_switchboard/desk/static/terminal_view.js` | Render-only command result panels |
| `llm_switchboard/desk/static/terminal_commands.js` | Fourth page sender: one POST per command and bounded token-owned lookups, no resend |
| `llm_switchboard/desk/static/command_store.js` | The browser’s bounded unresolved-command records, with memory fallback |
| `desk-mod/runner/hooks/command_rule_cases.json` | Shared rule cases for Python, Node and the runner’s checked TypeScript mirror |
| `llm_switchboard/desk/enrollment.py` | `Enrollment` and the three `DeskSettings` switches; a locked update preserves the other valid values, and every command switch write is synced even when unchanged |

## Contracts

| Path | Caller | Owner |
| --- | --- | --- |
| `bin/llm-switchboard` | Pi systemd, installed CLI link, SSH forced command, Mac desk setup over SSH (`/home/pi/dev/llm-switchboard/bin/llm-switchboard`); runs `.venv/bin/python` when present | `llm_switchboard/__main__.py` |
| `python3 -m llm_switchboard` | Mac launchd (host agent, search index, loopback search), Mac setup, search index child, shell callers | `llm_switchboard/__main__.py` (light host/search dispatch), `cli.py` |
| `llm-switchboard name-check --cwd <cwd> --session <id>` | Desk hub before `/rename`; title on stdin | `llm_switchboard/name_check.py` |
| `systemd/llm-switchboard.service` | `install.sh` template input | `install.sh` |
| `install.sh` | Pi operator installation | `systemd/llm-switchboard.service` and `bin/llm-switchboard` |
| `scripts/setup-mac.sh` | Mac operator setup | `llm_switchboard/host_cli.py`, `host_launchd.py` |
| `scripts/setup-mac-desk.sh [--remove]` | Mac operator | itself; it calls `desk link-authorize --self-test`, `link-authorize <host>` and `link-revoke <host>` on the Pi over SSH, and `desk install-config` and `relay-install [--unload]` on the Mac |
| `scripts/check_layout.py` | Developer checks and unittest bridge | `scripts/backend_layout/cli.py` |
| `python -m llm_switchboard openapi` | `web/` type generation (`npm run gen:api`) and the stale-types test | `llm_switchboard/cli.py`, `web.py` |
| `/`, `/index.html`, `/assets/*`, `/theme.js` | Picker browsers; extensionless client routes also use the index | `llm_switchboard/page.py`, `web/dist` |
| `/next`, `/next/*` | Former preview bookmarks; permanent redirects to the matching root URL | `llm_switchboard/page.py` |
| `python -m scripts.api_parity` | Developer HTTP parity checks | `scripts/api_parity/__main__.py` |
| `bin/desk-channel` | Claude Code, through the pinned `mcp.json` that `desk install-config` writes; its argv is pinned by `DeskConfig.channel_argv` and checked by `desk/peer.py` on the Pi and `desk/peer_mac.py` on the Mac, so moving it breaks enrolled sessions | `llm_switchboard/desk/channel.py` |
| `bin/desk-link` | sshd, through the `authorized_keys` forced command `desk link-authorize` writes; its argv is pinned by `DeskConfig.link_argv`, so moving it breaks the link | `llm_switchboard/desk/link_pump.py` |
| `~/.ssh/llm-switchboard-desk-<host>` (Mac) | The relay and Mac setup; the only identity the desk SSH invocation permits (`relay_ssh` names it in the ssh argv) | `llm_switchboard/desk/relay_link.py` (signs the link proof with it) |
| `config_dir/run/link.sock` (Pi) | `bin/desk-link` (`DeskConfig.link_socket`); 0600 in the 0700 run directory, created by `desk serve` at start | `llm_switchboard/desk/link_hub.py` |
| `config_dir/run/channel.sock` (Mac) | Mac channel servers (`DeskConfig.channel_socket`, the same path the phase 1 channel uses on the Pi); 0600 in the 0700 run directory, bound by the relay | `llm_switchboard/desk/relay_channels.py` |
| `bin/desk-relay` | launchd `dev.llm-switchboard.desk-relay` (`DeskConfig.relay_argv`); moving it breaks the link | `llm_switchboard/desk/relay.py` |
| launchd `dev.llm-switchboard.desk-relay` (Mac) | launchd, from `~/Library/LaunchAgents/dev.llm-switchboard.desk-relay.plist` that `desk relay-install` writes and `--unload` deletes | `llm_switchboard/desk/relay_launchd.py` |
| `config_dir/run/relay.lock` (Mac) | The relay (held for its life); `desk relay-install --unload`'s confirmation probes it | `llm_switchboard/desk/relay.py`, through `desk/run_lock.py` |
| `config_dir/run/hub.lock` (Pi) | `desk serve` (`cli._serve` takes it before constructing the hub and holds it until the process exits; `Hub.serve` requires it); the Mac link's offline decisions | `llm_switchboard/desk/hub.py`, through `desk/run_lock.py` |
| `config_dir/tokens.json` (Pi) | The hub reads it once, at start (a missing file is nobody paired; an unreadable one makes every token-bearing and pairing call 503 until a clean restart or `desk revoke` with no id); the hub writes it when a claim issues a token or a revoke runs; `desk revoke` edits it directly with no hub and the `hub.lock` probe held. Shape `{"version": 1, "tokens": [{"hash", "created"}]}`, at most 4, 0600 in the 0700 directory | `llm_switchboard/desk/token_store.py` (every write through `desk/durable_write.py`) |
| `POST /desk/api/activation`, `POST /desk/api/activate` | The tablet page on every load, with the bare stored token (`Authorization: Bearer <token>`); `activate` answers the page load's activation. Every other `/desk/api/*` route takes `Bearer <token>.<activation>` (412 `stale page` for the stored token alone or a replaced activation) | `llm_switchboard/desk/hub_pairing.py`, `desk/pairing_tokens.py`, `desk/http_server.py` |
| `POST /desk/pair/claim` | The tablet page; answers `{"token": ...}` once, with no `expires_at`; 409 at the cap of 4, 503 when the token file can't be written or read | `llm_switchboard/desk/pairing_tokens.py` |
| Operator op `revoke` and `desk revoke`, `desk status` | The operator CLI. `revoke` answers `{ok, revoked, stored: true}` (the CLI requires `stored`) or, on failure, `{ok: false, error, revoked, settled, stored, in_progress}` (exit 1 not stored or not confirmed by an older hub, which gets stop, offline revoke, start; 4 not settled or unknown, outranking 1); `status` lists `tokens: [{token_id, created}]` and `token_store_error`, never a hash | `llm_switchboard/desk/token_revoke.py`, `desk/hub_pairing.py`, `desk/hub_state.py` |
| `config_dir/enrolled-hosts.json` (Pi) | The hub's `refresh_files`, the enroll and unenroll edits (hub and offline CLI), the picker's Mac rows (`web_app.py`); read and written only under `enrolled.json`'s lock | `llm_switchboard/desk/remote_enrollment.py` |
| `GET /desk/api/sessions` | The paired page's Settings (the activated bearer; never in the long-polled snapshot); answers `{sessions: [{session_id, label, cwd}], error}` with optional `recoveries: [{launch_id, session_id}]` for verified Pi suggestions; 200 with `error` set and an empty kept-session list when the store is unreadable or invalid | `llm_switchboard/desk/session_list.py`, through `Hub.sessions_view` |
| Operator ops `enroll_host`, `unenroll_host`, `clear_stopped` | `llm-switchboard desk enroll --host`, `unenroll --host`, `clear-stopped` (a phase 1 hub answers `unknown op`) | `llm_switchboard/desk/hub_enrollment.py` |
| Operator ops `link_drop` (answer `{readable, signer, link}`), `link_fence` | `llm-switchboard desk link-authorize`, `link-revoke`, `link-fence` (a phase 1 hub answers `unknown op`); never the page | `llm_switchboard/desk/hub_link_ops.py` |
| `config_dir/link-signers` (Pi) | The hub's verifier and signer check (`link_proof.read_signers`); written whole only by `desk link-authorize` and `link-revoke` | `llm_switchboard/desk/link_authorize.py` |
| `authorized_keys` marker `llm-switchboard-desk-link:<host>` | `desk link-authorize`, `link-revoke` (v1's `host-authorize` never touches it) | `llm_switchboard/desk/link_authorize.py` |
| `llm-switchboard desk link-authorize --self-test`, `link-authorize <host>` (key on stdin), `link-revoke <host>` | The Mac's desk setup over ssh; the operator | `llm_switchboard/desk/link_authorize.py` |
| `POST /desk/api/enroll-host`, `/desk/api/unenroll-host` | The desk page (a phase 1 hub answers 404); `/desk/api/enroll` and `/unenroll` refuse a `host` key | `llm_switchboard/desk/hub_enrollment.py`, `desk/http_server.py` |
| `bin/desk-adb-link` | `systemd/llm-switchboard-desk-adb.service` | `llm_switchboard/desk/` (see `docs/voice-desk.md`) |
| `systemd/llm-switchboard-desk.service`, `systemd/llm-switchboard-desk-adb.service` | `install.sh` template inputs | `install.sh` |
| `scripts/desk-ca.sh` | Mac operator, one-off (the desk's local CA) | `docs/voice-desk.md` |
| `scripts/desk-units.sh <repo> <local.env> [--install-commands]` | `install.sh` (reconciles the desk hub, adb link and qualification units; passes the flag so the post-install command checks run only when the hub started with TLS) | `scripts/desk-units.sh` itself; `docs/voice-desk.md` |
| `DeskConfig.mod_flags`, `desk-mod/runner/`, `desk-mod/guard/` | The supervisor appends the pinned plugin directories to enrolled Pi launches; peer and startup checks verify the exact argv suffix. Moving `desk-mod/` breaks those launches. `desk flags --lines` stays four lines for the Mac | `llm_switchboard/desk/config.py`, `desk/launch_options.py` |
| `POST /desk/api/command` | Activated tablet page submits `{ticket, text, op_id}` once; answers an op state with `run_id` and optional results | `llm_switchboard/desk/hub_command.py` |
| `POST /desk/api/command/op` | Activated lookup by `{op_id}`, owned by the original paired token; unseen ids are tombstoned for this run | `llm_switchboard/desk/command_ops.py` |
| `llm-switchboard name-check --cwd <cwd> --session <id>` | Bounded hub child for `/rename`; title on stdin, exit 0 free, 3 taken, 4 if the name cannot be checked | `llm_switchboard/name_check.py` |
| `config_dir/command-unsettled.json` | Hub and install drain; at most 64 unresolved parent/op entries, no arguments or output. Synced before dispatch and before confirming settlement | `llm_switchboard/desk/command_fence.py` |
| `config_dir/command-unsettled.lock` | Exclusive file lock for durable fence changes | `llm_switchboard/desk/command_fence.py` |
| `config_dir/qualified-claude.json` | One result per exact native version, last 10; hub reads, qualification writes only after cleanup | `llm_switchboard/desk/qualification.py` |
| `config_dir/run/qualify.lock` | Excludes manual and daily Pi qualification across cleanup, launch and record update, and downgrade across the checkout change | `llm_switchboard/desk/qualify_cli.py` |
| `systemd/llm-switchboard-desk-qualify.service`, `systemd/llm-switchboard-desk-qualify.timer` | `scripts/desk-units.sh` templates and reconciles the user oneshot and its daily timer with desk TLS; the service runs `desk qualify-claude --if-unqualified` | `scripts/desk-units.sh` |
| `llm-switchboard desk qualify-claude` | Pi operator and timer; exercise the installed runtime in a disposable scope | `llm_switchboard/desk/qualify_cli.py` |
| `llm-switchboard desk commands off\|on` | Hub-only switch for admission; persisted in `desk-settings.json`, reported by `desk status`; off does not cancel outstanding work | `llm_switchboard/desk/hub_command.py` |
| `desk-command-ops:<sha256 of the persisted token>` (localStorage) | The page's unresolved `{op_id, run_id, target_label, generation, sent_at_ms}` records for that pairing, at most 4; no command text or output; memory-only without the Web Lock, a persisted token or storage; unscoped legacy records are ignored | `llm_switchboard/desk/static/command_store.js` |
| `python3 -B -m llm_switchboard desk install-drain` | `install.sh` before `uv sync` and any installed file or unit; the Pi operator from the incoming checkout before an upgrade or downgrade. Exit 0 proved, 1 refused | `llm_switchboard/desk/install_drain.py`, through `install_cli.py` |
| `llm-switchboard desk install-commands` | `scripts/desk-units.sh --install-commands` after starting or restarting the TLS hub. Exit 0 enabled, 1 failed or unconfirmed, 2 off Linux, 3 qualification lock held | `llm_switchboard/desk/install_cli.py`, `install_probe.py`, `qualify.py` |
| `llm-switchboard desk ...` | Operator CLI and the hub unit (`desk serve`) | `llm_switchboard/desk/cli.py` |
| `llm-switchboard desk relay`, `llm-switchboard desk relay-install [--unload]` | Mac operator (`relay` runs in the foreground); `scripts/setup-mac-desk.sh` calls `relay-install [--unload]` through `python -m llm_switchboard` | `llm_switchboard/desk/relay_cli.py` |
| `llm-switchboard desk flags --lines` | `claudep --desk` in the Mac shell config (exactly four lines, put before every other argument) | `llm_switchboard/desk/cli.py` |

The package remains shared by Pi and Mac. Public cross-feature boundaries are
listed in the ownership map; import records from their pure owner rather than
pulling in the runtime. `supervisor.py` and `names.py` retain their former
public imports permanently for callers. The `host_*`, `mac_*`, `codex_*` and
`search_*` families stay flat: they distinguish protocol, transport, storage,
CLI and runtime roles, and their existing public module paths remain supported.
Feature grouping is a separate migration, not a prefix-count requirement.

## Organization checks

`python3 scripts/check_layout.py` scans without importing project code. There
is deliberately no `.codeshape/baseline.json`: all generic layout findings are
advisory, including contract and declared-target findings. Do not create or
update a baseline without Jacob's separate instruction. The focused architecture
tests enforce pure-owner dependencies, the Mac/Pi runtime boundary, and real
launch targets independently. No runtime module imports the checker.

The generic checker currently interprets the systemd template's `@REPO@`
placeholder as a literal missing path; the enforced test renders the template
and checks its actual executable. Prefix-family findings are review candidates,
not exceptions or permission to move supported public modules. The checker
fixture suite is included by `tests/test_backend_layout.py`; its timeout is
180 seconds because it takes about two minutes on the Pi. Node is required;
missing Node fails setup. With an isolated HOME, use
`SESSION_SEARCH_SCRIPTS=/home/pi/scripts` on this Pi to include the installed
cross-repo search oracles. See [verification notes](docs/backend-organization.md).

## User guide

The user-facing guide is a page in the visual-guides repo
(`~/dev/visual-guides/static/guides/llm-switchboard.html`, served at
`LLM_SWITCHBOARD_GUIDE_URL` from `local.env`; clone
`github.com/JakeIwen/visual-guides` if the checkout is missing). It describes
the page, the keep-running states, the search syntax, the details panel, bulk
actions, new sessions, delete/restore, the Codex differences, the CLI and
troubleshooting. Any change to what the user sees or can do (a control, a
badge, a search term, a CLI flag, a state, a refusal message, a path) must
update that guide in the same piece of work: edit the page, bump its Updated
date (the `facts` list and the entry in `static/index.html`), then follow that
repo's AGENTS.md to test, commit, push and deploy. Mention the guide commit in
the report. If the guide can't be updated (no checkout, no network), say so in
the report instead of leaving it silently stale.

## Rules

- Only the supervisor thread starts or kills tmux windows; the web app and
  CLI edit the store and call `wake()` / `request_restart()`.
- Sessions must launch through the `claudepd` bash function, never a copy
  of its flags: Remote Control depends on its settings.
- A session created from the picker has no transcript until Claude Code
  writes one; its store entry carries `cwd`/`title`, and the supervisor starts
  it with `--session-id … --name …` until the transcript exists, then `--resume`.
- Codex sessions are changed only through the daemon's API (codex_client.py),
  never by editing `~/.codex` files: Codex keeps their state in SQLite too.
  Its API is experimental; any Codex failure must leave the Claude side working.
- Never edit a transcript another claude process has open; a running
  process owns its title (rename it by typing `/rename` into our window).
- Session names are unique per folder (case and spacing ignored); every path
  that sets or moves a name goes through `Names.refuse_duplicate` (names.py).
- State names are the `State` enum in `supervisor_state.py` (also exported
  by `supervisor.py`); the page's `STATE` table in
  `web/src/sessions/badges.ts` mirrors them for labels.
- Mac sessions: the Mac pushes; the Pi never connects to it. Rows from a
  host carry metadata only (no prompts, messages or screens; an unnamed
  session's title is its first prompt cut to one line, Jacob's call on
  2026-10-26), and only the
  actions in `ActionKind` can be queued; the Mac re-checks every one. Nothing
  queued through the exchange may start a process or send a prompt there.

  The one exception is the voice desk's link (`docs/voice-desk.md`, "Mac
  link"), accepted by Jacob on 2026-11-23 with full authority. It is the one
  way the Pi's side can send a prompt to a Mac session, and it reaches only
  sessions launched with `claudep --desk` and registered with the Mac's
  running desk relay, which opens the link (the Pi still never connects to
  the Mac). Those sessions run with bypass permissions, so whatever controls
  the Pi's `pi` account can, through the link, make them do anything
  Jacob's account can do on the Mac; the desk's enrollment list, pairing and
  sends switch govern honest use, not that authority. Unloading the Mac's
  desk relay ends the link and is the switch the Mac enforces; `desk
  link-revoke <mac>` withdraws the Mac's credential from the Pi; launching
  without `--desk` keeps a session out of the link's reach. None of them
  recalls an event a session already holds, so none means a session is
  quiet or a lock is safe to clear. The desk writes no prompt or reply text
  to any log, to the host exchange or to the Pi's disk, and adds nothing to
  the exchange's frames. A desk exchange is part of the session's
  transcript on the Mac, which these rules cover like any Mac session's.

  A lock is not evidence of session activity: the activity display must
  never gate a send or clear, and reads each watched host's snapshot with
  one bounded read-only open per poll, never through a `Hosts` method
  that locks or writes.

  A transcript is uploaded to the Pi only through `fork-pi` (mac_uploads.py).
  Search text may reach the Mac's own browser through `host-search` on
  loopback, never the Pi: the HTTPS picker fetches it directly with CORS
  restricted by `LLM_SWITCHBOARD_PAGE_ORIGINS` in the Mac's `local.env`
  (comma-separated full origins; empty allows none).
  The HTTPS picker is Tailscale Serve on the Pi (`sudo tailscale serve --bg
  8777`, persisted by tailscaled; `tailscale serve status`), proxying to
  127.0.0.1:8777. Chrome blocks loopback fetches from plain-http pages, so the
  `http://…:8777` address keeps working but never shows Mac text. The Pi doesn't
  use Tailscale DNS, so test it with `curl --resolve <name>:443:<tailscale ip>`.
- Transcript search indexes only your prompts and the visible replies:
  Claude's through `prompt_text`/`reply_text` (transcripts.py), Codex's from
  its event stream (`user_message`/`agent_message`, or `item_completed`
  items in newer rollouts), never from response items, which repeat them
  among reasoning, tool calls and injected instructions. Subagent rollouts
  are tracked with an empty session id and never indexed. For words in
  prompts and replies, `tests/test_search_oracle.py` checks that the index
  finds the sessions `~/scripts/claudesearch.sh`, `codexsearch.sh` and
  `llmsearch.sh` do, when they are installed (it sets `CLAUDESEARCH_ROOT`
  and `CODEXSEARCH_ROOT`, which make `llmsearch` grep instead of asking the
  index). `llmsearch` reads `search --json` lines and falls back to grep on
  its exit 3 (no index built yet), so keep both stable. A Codex rollout is
  named by its first `session_meta` (forks copy their ancestors' after it),
  a Claude transcript by its file name. Indexing runs only in `serve`'s niced child
  (`search_process.py`) on the Pi and in the `dev.llm-switchboard.search-index`
  launchd job (`index --quiet`, background priority) on the Mac, never in the
  supervisor or a request thread; after changing what is extracted, rebuild:
  stop the indexer (the service; on the Mac, `launchctl bootout` the job, and
  `host-install` loads it again) and delete `transcript-search.sqlite3*`. Each machine indexes and searches only
  its own transcripts: the Mac's index, its text and its search results never
  go to the Pi. The Pi matches Mac sessions by title and folder only
  (`remote_title_matches` in search_api.py); the HTTPS page on the Mac can also
  read its local `host-search` endpoint directly for full-text results.
- Manual resume commands use `claude_command` / `codex_command` from install settings
  (`STATE_DIR/settings.json`, normally `~/.config/llm-switchboard/settings.json`).
  These settings never change the supervisor's `claudepd` launch function. Search
  responses rebuild resume commands from current settings without reindexing.
- The page polls at `poll_seconds` (4s by default), paused while hidden.
  `web/src/pages/picker/useSessions.ts` reuses unchanged row objects;
  `SessionList.tsx` keys rows by session id so React preserves controls and
  focus across polls rather than replacing the list's HTML.
- Machine names (the Pi's SSH alias, the Mac's name, Tailscale names and
  addresses, LAN URLs) live only in the gitignored `local.env`, never in
  tracked files, so the repo can be public. Tests use generic names (`pi`, `mac`,
  `/Users/me`).
