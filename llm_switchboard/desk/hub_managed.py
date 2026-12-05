"""Pi-local managed admission: proof outside policy locks, publication under a fresh policy view."""

from .model import HOST
from .peer import PeerRefused
from ..session_id import is_session_id


class HubManaged:
    def _candidate_needed(self, root, session_id):
        """Raise on ineligible or unknown ownership; True only while B has no owner."""
        if not self.state.recovery_root_enrolled(root):
            raise PeerRefused('managed launch is not exclusively enrolled on the Pi')
        if self.enrolled_on_two_hosts(session_id) or self.remote_owner(session_id) not in (None, HOST):
            raise PeerRefused('current session has another owner')
        return not self.enrolled_on_pi(session_id)

    def _managed_admission(self, pid, message, register):
        session_id = message['session_id']
        root = message.get('launch_id')
        if (set(message) != {'v', 'type', 'launch_id', 'session_id'} or
                not isinstance(root, str) or not is_session_id(root) or root == session_id):
            raise PeerRefused('bad managed hello')
        candidate = self._candidate_needed(root, session_id)
        identity = self._peer.corroborate_peer(pid, session_id, self.config, launch_id=root)
        with self.recoveries.proof_slot(identity, candidate):
            self.recoveries.prove(identity)
            with self._policy_files(), self._policy_lock:
                self.refresh_files()
                still_candidate = self._candidate_needed(root, session_id)
                if reason := self._peer.recheck_process(identity, self.config):
                    raise PeerRefused(reason)
                # An enroll during observation does not promote that observation into
                # admission: the next attempt proves both enrolled ids from scratch.
                if candidate != still_candidate:
                    raise PeerRefused('managed enrollment changed; retry')
                if not candidate:
                    generation = register(identity)
                    self.recoveries.forget(identity)
                    return generation
                self.recoveries.observe(identity)
        raise PeerRefused('current session needs Pi enrollment')

    def _recovery_rows(self):
        if not self.recoveries.identities():
            return []
        with self._policy_files(), self._policy_lock:
            self.refresh_files()
            rows = []
            for identity in self.recoveries.identities():
                root, sid = identity.launch_id, identity.session_id
                try:
                    current = self._candidate_needed(root, sid) and not self._peer.recheck_process(identity, self.config)
                except PeerRefused:
                    current = False
                if current:
                    rows.append({'launch_id': root, 'session_id': sid})
                else:
                    self.recoveries.forget(identity)
            return rows
