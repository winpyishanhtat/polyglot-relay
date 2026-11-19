"""Full Raft: the brokers' in-flight jobs kept in a replicated log, committed by a majority.

With POLYGLOT_ELECTION=raft the leader no longer mirrors jobs to the standbys best-effort. Every change - jobs
handed out, jobs finished - becomes an entry in a log that the leader sends to the others (AppendEntries). An
entry is committed once a majority of brokers have stored it, and only then is the producer told its chunk is
safe; every broker applies committed entries, in log order, to the same table of unfinished jobs. Raft's rules
make that table identical everywhere:

* log matching: an AppendEntries carries the index and term of the entry before the new ones, and a follower
  that does not have exactly that entry refuses, so the leader walks back until the logs agree and then
  overwrites whatever the follower had beyond that point;
* election restriction: a broker votes only for a candidate whose log is at least as up to date as its own,
  so a new leader always holds every committed entry;
* a leader commits entries of an earlier term only by committing one of its own (it appends an empty entry
  on election).

The log and snapshots are kept on disk next to the election state (POLYGLOT_RAFT_STATE), so a broker that
restarts rejoins with its log. Every SNAPSHOT_EVERY applied entries the table itself is saved and the log before
it dropped; a follower too far behind is sent the snapshot (InstallSnapshot).
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from common.raft import RaftElection

MAX_ENTRIES_PER_MESSAGE = 200
SNAPSHOT_EVERY = 500


class RaftNode(RaftElection):
    mode = "raft"

    def __init__(self, broker_id: int, peer_ids: list[int], request: Callable[[int, dict], dict | None],
                 on_leader_change: Callable[[int | None], None], heartbeat_timeout: float,
                 apply: Callable[[Any], None], snapshot_state: Callable[[], Any], restore_state: Callable[[Any], None],
                 state_path: str | None = None, logger=None) -> None:
        super().__init__(broker_id, peer_ids, request, on_leader_change, heartbeat_timeout, state_path, logger)
        self.apply_entry, self.snapshot_state, self.restore_state = apply, snapshot_state, restore_state
        self.entries: list[dict] = []           # entries after the snapshot: {"index", "term", "data"}
        self.snapshot_index = 0
        self.snapshot_term = 0
        self.commit_index = 0
        self.last_applied = 0
        self.next_index: dict[int, int] = {}
        self.match_index: dict[int, int] = {}
        self._committed = threading.Condition(self._lock)
        self._round_lock = threading.Lock()     # one replication round at a time
        self._apply_lock = threading.Lock()     # committed entries are applied one by one, in order
        self.log_path = state_path + ".log" if state_path else None
        self.snapshot_path = state_path + ".snapshot" if state_path else None
        self._load_log()

    # ---- the log -----------------------------------------------------------------------------------

    def last_index(self) -> int:
        return self.snapshot_index + len(self.entries)

    def term_at(self, index: int) -> int | None:
        if index == self.snapshot_index:
            return self.snapshot_term
        if index < self.snapshot_index or index > self.last_index():
            return None
        return self.entries[index - self.snapshot_index - 1]["term"]

    def entry_at(self, index: int) -> dict:
        return self.entries[index - self.snapshot_index - 1]

    def _load_log(self) -> None:
        if self.snapshot_path and os.path.exists(self.snapshot_path):
            try:
                with open(self.snapshot_path, encoding="utf-8") as handle:
                    saved = json.load(handle)
                self.snapshot_index, self.snapshot_term = int(saved["index"]), int(saved["term"])
                self.restore_state(saved["state"])
                self._snapshot_for_sending = saved["state"]
                self.commit_index = self.last_applied = self.snapshot_index
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.log.warning("Raft snapshot %s unusable (%s); starting from an empty table", self.snapshot_path, exc)
        if self.log_path and os.path.exists(self.log_path):
            with open(self.log_path, encoding="utf-8") as handle:
                for line in handle:
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        break                       # a torn last line: everything before it is intact
                    if entry["index"] == self.last_index() + 1:
                        self.entries.append(entry)
            if self.entries:
                self.log.info("Raft log restored: %s entries after index %s", len(self.entries), self.snapshot_index)

    def _append_to_disk(self, entries: list[dict]) -> None:
        if not self.log_path or not entries:
            return
        with open(self.log_path, "a", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _rewrite_log(self) -> None:
        if not self.log_path:
            return
        temporary = self.log_path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            for entry in self.entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.log_path)

    def _save_snapshot(self, state: Any) -> None:
        if not self.snapshot_path:
            return
        temporary = self.snapshot_path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump({"index": self.snapshot_index, "term": self.snapshot_term, "state": state}, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, self.snapshot_path)

    # ---- election hooks ----------------------------------------------------------------------------

    def _vote_request_extra(self) -> dict:
        last = self.last_index()
        return {"last_log_index": last, "last_log_term": self.term_at(last) or 0}

    def _log_ok(self, message: dict) -> bool:
        """Raft's election restriction: the candidate's log must be at least as up to date as ours."""
        mine = (self.term_at(self.last_index()) or 0, self.last_index())
        theirs = (int(message.get("last_log_term") or 0), int(message.get("last_log_index") or 0))
        return theirs >= mine

    def _became_leader(self) -> None:
        last = self.last_index()
        self.next_index = {peer: last + 1 for peer in self.peers}
        self.match_index = {peer: 0 for peer in self.peers}
        # An empty entry of the new term: committing it commits everything before it (Raft section 5.4.2).
        entry = {"index": last + 1, "term": self.term, "data": None}
        self.entries.append(entry)
        self._append_to_disk([entry])

    # ---- the leader ------------------------------------------------------------------------------

    def propose(self, data: Any) -> int | None:
        """Append `data` to the log; returns its index, or None when this broker is not the leader."""
        with self._lock:
            if self.role != "leader":
                return None
            entry = {"index": self.last_index() + 1, "term": self.term, "data": data}
            self.entries.append(entry)
            self._append_to_disk([entry])
            return entry["index"]

    def wait_committed(self, index: int, timeout: float) -> bool:
        with self._committed:
            self._committed.wait_for(lambda: self.commit_index >= index or self.role != "leader", timeout)
            return self.commit_index >= index

    def leader_tick(self) -> None:
        """Every heartbeat interval, and right after a proposal: replicate, advance the commit, apply."""
        with self._lock:
            if self.role != "leader":
                return
        with self._round_lock:
            self._replication_round()
        self._apply_committed()

    replicate = leader_tick

    def _message_for(self, peer: int) -> dict:
        """Caller holds the lock."""
        next_index = self.next_index.get(peer, self.last_index() + 1)
        if next_index <= self.snapshot_index:
            return {"type": "install_snapshot", "term": self.term, "leader_id": self.broker_id,
                    "index": self.snapshot_index, "last_term": self.snapshot_term, "state": self._snapshot_for_sending}
        previous = next_index - 1
        entries = [self.entry_at(i) for i in range(next_index, min(self.last_index(), next_index + MAX_ENTRIES_PER_MESSAGE - 1) + 1)]
        return {"type": "append_entries", "term": self.term, "leader_id": self.broker_id, "prev_index": previous,
                "prev_term": self.term_at(previous) or 0, "entries": entries, "commit": self.commit_index}

    _snapshot_for_sending: Any = None

    def _replication_round(self) -> None:
        with self._lock:
            if self.role != "leader":
                return
            term = self.term
            messages = {peer: self._message_for(peer) for peer in self.peers}
        replies: dict[int, dict] = {}
        lock = threading.Lock()

        def ask(peer: int) -> None:
            reply = self.request(peer, messages[peer])
            if reply:
                with lock:
                    replies[peer] = reply
        threads = [threading.Thread(target=ask, args=(peer,), daemon=True) for peer in self.peers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        changed = False
        with self._committed:
            if self.term != term or self.role != "leader":
                return
            contacted = 1
            for peer, reply in replies.items():
                their_term = int(reply.get("term", 0))
                if their_term > self.term:
                    self.log.warning("Broker %s saw a newer term %s; stepping down", self.broker_id, their_term)
                    changed = self._step_down(their_term)
                    break
                if their_term != term:
                    continue
                contacted += 1
                if reply.get("success"):
                    matched = int(reply.get("match_index", 0))
                    self.match_index[peer] = max(self.match_index.get(peer, 0), matched)
                    self.next_index[peer] = self.match_index[peer] + 1
                else:
                    sent = messages[peer]
                    hint = int(reply.get("last_index", sent.get("prev_index", 1) - 1))
                    self.next_index[peer] = max(1, min(sent.get("prev_index", 1), hint + 1))
            if not changed:
                if contacted >= self.majority:
                    self._last_majority = time.monotonic()
                elif time.monotonic() - self._last_majority > self.heartbeat_timeout:
                    self.log.warning("Broker %s reached only %s of %s brokers for %.1fs; stepping down so a minority "
                                     "cannot lead", self.broker_id, contacted, self.cluster_size, self.heartbeat_timeout)
                    self.role = "follower"
                    self._last_heard = time.monotonic()
                    changed = self._set_leader(None)
                self._advance_commit()
            self._committed.notify_all()
        if changed:
            self.on_leader_change(self._leader_id)

    def _advance_commit(self) -> None:
        """Caller holds the lock: the highest index stored on a majority, if it is from the current term."""
        for index in range(self.last_index(), self.commit_index, -1):
            if self.term_at(index) != self.term:
                break
            stored = 1 + sum(1 for peer in self.peers if self.match_index.get(peer, 0) >= index)
            if stored >= self.majority:
                self.commit_index = index
                return

    # ---- applying committed entries --------------------------------------------------------------

    def _apply_committed(self) -> None:
        with self._apply_lock:
            while True:
                with self._lock:
                    if self.last_applied >= self.commit_index:
                        break
                    self.last_applied += 1
                    entry = self.entry_at(self.last_applied)
                if entry["data"] is not None:
                    self.apply_entry(entry["data"])
            self._maybe_snapshot()

    def _maybe_snapshot(self) -> None:
        """Caller holds the apply lock."""
        if self.last_applied - self.snapshot_index < SNAPSHOT_EVERY:
            return
        state = self.snapshot_state()
        with self._lock:
            upto = self.last_applied
            term = self.term_at(upto) or 0
            self.entries = [e for e in self.entries if e["index"] > upto]
            self.snapshot_index, self.snapshot_term = upto, term
            self._snapshot_for_sending = state
            self._save_snapshot(state)
            self._rewrite_log()

    # ---- the followers ---------------------------------------------------------------------------

    def _accept_leader(self, term: int, leader: Any) -> bool:
        """Caller holds the lock and has checked term >= self.term. Returns whether the leader changed."""
        if term > self.term:
            self.term, self.voted_for = term, None
            self._save()
        self.role = "follower"
        changed = self._set_leader(leader)
        self._last_heard = time.monotonic()
        self._timeout = self._new_timeout()
        return changed

    def handle_append(self, message: dict) -> dict:
        term, leader = int(message.get("term", 0)), message.get("leader_id")
        changed = False
        with self._committed:
            if term < self.term:
                return {"type": "append_reply", "term": self.term, "success": False, "last_index": self.last_index()}
            changed = self._accept_leader(term, leader)
            previous, previous_term = int(message.get("prev_index", 0)), int(message.get("prev_term", 0))
            if previous > self.last_index():
                reply = {"type": "append_reply", "term": self.term, "success": False, "last_index": self.last_index()}
            elif previous >= self.snapshot_index and self.term_at(previous) != previous_term:
                reply = {"type": "append_reply", "term": self.term, "success": False, "last_index": previous - 1}
            else:
                appended, rewritten = [], False
                for entry in message.get("entries", []):
                    index = int(entry["index"])
                    if index <= self.snapshot_index:
                        continue
                    if index <= self.last_index():
                        if self.term_at(index) == entry["term"]:
                            continue                                   # already have exactly this entry
                        self.entries = self.entries[:index - self.snapshot_index - 1]   # a conflict: drop it and after
                        rewritten = True
                    self.entries.append(entry)
                    appended.append(entry)
                if rewritten:
                    self._rewrite_log()
                else:
                    self._append_to_disk(appended)
                matched = previous + len(message.get("entries", []))
                commit = int(message.get("commit", 0))
                if commit > self.commit_index:
                    self.commit_index = min(commit, matched, self.last_index())
                    self._committed.notify_all()
                reply = {"type": "append_reply", "term": self.term, "success": True, "match_index": max(matched, self.snapshot_index)}
        if changed:
            self.on_leader_change(leader)
        self._apply_committed()
        return reply

    def handle_install_snapshot(self, message: dict) -> dict:
        term, leader = int(message.get("term", 0)), message.get("leader_id")
        with self._apply_lock:
            with self._lock:
                if term < self.term:
                    return {"type": "append_reply", "term": self.term, "success": False, "last_index": self.last_index()}
                changed = self._accept_leader(term, leader)
                index, last_term = int(message["index"]), int(message["last_term"])
                if index <= self.snapshot_index:
                    return {"type": "append_reply", "term": self.term, "success": True, "match_index": self.snapshot_index}
            self.restore_state(message.get("state"))
            with self._lock:
                keep = self.term_at(index) == last_term
                self.entries = [e for e in self.entries if e["index"] > index] if keep else []
                self.snapshot_index, self.snapshot_term = index, last_term
                self.commit_index = max(self.commit_index, index)
                self.last_applied = index
                self._snapshot_for_sending = message.get("state")
                self._save_snapshot(message.get("state"))
                self._rewrite_log()
                reply = {"type": "append_reply", "term": self.term, "success": True, "match_index": index}
        if changed:
            self.on_leader_change(leader)
        return reply

    def status(self) -> dict:
        with self._lock:
            return {"term": self.term, "role": self.role, "commit": self.commit_index, "applied": self.last_applied,
                    "last_index": self.last_index(), "snapshot_index": self.snapshot_index}
