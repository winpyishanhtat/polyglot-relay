"""Full Raft (common/raft_log.py): the job table replicated through a log committed by a majority."""

import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import hermetic  # noqa: F401  (no real API keys or deployment settings leak into the run)

from common import raft_log
from common.protocol import decode_stream, encode, recv_one
from common.raft_log import RaftNode
from test_broker_server import wait_for

ROOT = Path(__file__).resolve().parents[1]


class Machine:
    """A tiny state machine: a set of keys, with every applied entry recorded in order."""

    def __init__(self):
        self.keys, self.applied = set(), []

    def apply(self, data):
        self.applied.append(json.dumps(data, sort_keys=True))
        for key in data.get("add", []):
            self.keys.add(key)
        for key in data.get("done", []):
            self.keys.discard(key)

    def snapshot(self):
        return sorted(self.keys)

    def restore(self, state):
        self.keys = set(state or [])


class Network:
    def __init__(self, ids, timeout=0.05, directory=None):
        self.ids = list(ids)
        self.cut: set[frozenset] = set()
        self.down: set[int] = set()
        self.directory = directory
        self.timeout = timeout
        self.machines = {i: Machine() for i in self.ids}
        self.nodes = {i: self.make(i) for i in self.ids}

    def make(self, node_id):
        state = os.path.join(self.directory, f"raft-{node_id}.json") if self.directory else None
        machine = self.machines[node_id]
        return RaftNode(node_id, self.ids, self.request_from(node_id), lambda leader: None, self.timeout,
                        apply=machine.apply, snapshot_state=machine.snapshot, restore_state=machine.restore, state_path=state)

    def restart(self, node_id):
        self.machines[node_id] = Machine()
        self.nodes[node_id] = self.make(node_id)

    def request_from(self, source):
        def request(target, message):
            if target in self.down or source in self.down or frozenset((source, target)) in self.cut:
                return None
            node = self.nodes[target]
            kind = message["type"]
            if kind == "vote_request":
                return node.handle_vote_request(json.loads(json.dumps(message)))
            if kind == "append_entries":
                return node.handle_append(json.loads(json.dumps(message)))
            if kind == "install_snapshot":
                return node.handle_install_snapshot(json.loads(json.dumps(message)))
            return None
        return request

    def partition(self, *groups):
        self.cut = {frozenset((a, b)) for g in groups for h in groups if g is not h for a in g for b in h}

    def heal(self):
        self.cut = set()

    def leader(self):
        leaders = [i for i, n in self.nodes.items() if n.role == "leader" and i not in self.down]
        return leaders[0] if len(leaders) == 1 else None

    def elect(self, node_id):
        self.nodes[node_id].start()
        assert self.nodes[node_id].role == "leader", f"{node_id} was not elected"
        return self.nodes[node_id]

    def tick_all(self, rounds=3):
        for _ in range(rounds):
            for i, node in self.nodes.items():
                if i not in self.down and node.role == "leader":
                    node.leader_tick()


class LogReplicationTests(unittest.TestCase):
    def test_an_entry_is_committed_by_a_majority_and_applied_everywhere(self):
        net = Network([1, 2, 3])
        leader = net.elect(1)
        index = leader.propose({"add": ["c1/th"]})
        leader.replicate()
        self.assertTrue(leader.wait_committed(index, 1))
        net.tick_all()                                           # followers learn the new commit index
        for node_id in (1, 2, 3):
            self.assertEqual(net.machines[node_id].keys, {"c1/th"}, node_id)

    def test_with_only_a_minority_reachable_nothing_is_committed(self):
        net = Network([1, 2, 3])
        leader = net.elect(1)
        net.partition({1}, {2, 3})
        index = leader.propose({"add": ["lost"]})
        leader.replicate()
        self.assertFalse(leader.wait_committed(index, 0.2))
        self.assertNotIn("lost", net.machines[1].keys)           # never applied anywhere

    def test_a_deposed_leaders_uncommitted_entries_are_overwritten(self):
        net = Network([1, 2, 3])
        old = net.elect(1)
        net.tick_all()
        net.partition({1}, {2, 3})
        old.propose({"add": ["never"]})
        old.replicate()
        new = net.elect(2)
        index = new.propose({"add": ["kept"]})
        new.replicate()
        self.assertTrue(new.wait_committed(index, 1))
        net.heal()
        net.tick_all(5)                                          # broker 1 steps down and its log is repaired
        self.assertEqual(net.nodes[1].role, "follower")
        for node_id in (1, 2, 3):
            self.assertEqual(net.machines[node_id].keys, {"kept"}, node_id)
            self.assertNotIn('"never"', "".join(net.machines[node_id].applied))

    def test_a_follower_that_was_away_catches_up(self):
        net = Network([1, 2, 3])
        leader = net.elect(1)
        net.down = {3}
        for n in range(30):
            leader.propose({"add": [f"k{n}"]})
            leader.replicate()
        net.down = set()
        net.tick_all(4)
        self.assertEqual(net.machines[3].keys, {f"k{n}" for n in range(30)})
        self.assertEqual(net.nodes[3].last_index(), net.nodes[1].last_index())

    def test_a_candidate_with_a_stale_log_cannot_win(self):
        net = Network([1, 2, 3])
        leader = net.elect(1)
        net.down = {3}
        index = leader.propose({"add": ["x"]})
        leader.replicate()
        self.assertTrue(leader.wait_committed(index, 1))         # committed on 1 and 2 only
        net.down = {1}
        net.nodes[3].start()                                     # 3 missed the entry: 2 refuses to vote for it
        self.assertNotEqual(net.nodes[3].role, "leader")
        net.elect(2)                                             # 2 has the entry and can win
        self.assertIn("x", net.machines[2].keys | set(net.nodes[2].entry_at(i)["data"]["add"][0]
                                                     for i in range(1, net.nodes[2].last_index() + 1)
                                                     if net.nodes[2].entry_at(i)["data"]))

    def test_a_follower_far_behind_receives_a_snapshot(self):
        with mock.patch.object(raft_log, "SNAPSHOT_EVERY", 10):
            net = Network([1, 2, 3])
            leader = net.elect(1)
            net.down = {3}
            for n in range(40):
                leader.propose({"add": [f"k{n}"], "done": [f"k{n - 5}"] if n >= 5 else []})
                leader.replicate()
            self.assertGreater(leader.snapshot_index, 0)        # the leader compacted its log
            net.down = set()
            net.tick_all(4)
        self.assertEqual(net.machines[3].keys, net.machines[1].keys)
        self.assertEqual(net.machines[1].keys, {f"k{n}" for n in range(35, 40)})
        self.assertGreater(net.nodes[3].snapshot_index, 0)

    def test_a_restarted_broker_comes_back_with_its_log_and_snapshot(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with mock.patch.object(raft_log, "SNAPSHOT_EVERY", 5):
            net = Network([1, 2, 3], directory=directory.name)
            leader = net.elect(1)
            for n in range(12):
                leader.propose({"add": [f"k{n}"]})
                leader.replicate()
            net.tick_all()
            before = (net.nodes[2].last_index(), set(net.machines[2].keys))
            net.restart(2)
        self.assertEqual(net.nodes[2].last_index(), before[0])
        self.assertTrue(net.machines[2].keys <= before[1])       # the snapshot's state is back at once
        net.tick_all(3)                                          # and the rest is applied as it is committed again
        self.assertEqual(net.machines[2].keys, before[1])

    def test_a_torn_last_line_of_the_log_is_ignored(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        net = Network([1, 2, 3], directory=directory.name)
        leader = net.elect(1)
        leader.propose({"add": ["a"]})
        leader.replicate()
        with open(os.path.join(directory.name, "raft-1.json.log"), "a", encoding="utf-8") as handle:
            handle.write('{"index": 99, "ter')
        net.restart(1)
        self.assertEqual(net.nodes[1].last_index(), 2)          # the empty election entry and "a"

    def test_entries_of_an_old_term_are_only_committed_through_one_of_the_current_term(self):
        net = Network([1, 2, 3])
        net.elect(1)
        self.assertEqual(net.nodes[1].entry_at(1)["data"], None)     # the leader's own first entry is empty
        self.assertEqual(net.nodes[1].entry_at(1)["term"], net.nodes[1].term)


    def test_an_old_terms_entry_on_a_majority_is_not_committed_until_one_of_the_new_term_is(self):
        # Raft's Figure 8: a leader may not count replicas of an entry from an earlier term towards
        # committing it; only its own term's entry, once on a majority, commits everything before it.
        with mock.patch.object(raft_log, "MAX_ENTRIES_PER_MESSAGE", 1):
            net = Network([1, 2, 3, 4, 5])
            leader = net.elect(1)
            net.tick_all(3)
            net.partition({1, 2}, {3, 4, 5})
            old = leader.propose({"add": ["A"]})
            leader.leader_tick()                                 # "A" reaches broker 2 only
            net.heal()
            net.elect(1)                                         # re-elected in a new term, "A" still uncommitted
            self.assertEqual(leader.commit_index, old - 1)
            for _ in range(6):
                before = leader.commit_index
                leader.leader_tick()
                if leader.commit_index != before:
                    self.assertEqual(leader.term_at(leader.commit_index), leader.term,
                                     "committed an earlier term's entry by counting its replicas")
            self.assertGreater(leader.commit_index, old)


def lone_node():
    machine = Machine()
    node = RaftNode(9, [9, 8, 7], lambda target, message: None, lambda leader: None, 0.05,
                    apply=machine.apply, snapshot_state=machine.snapshot, restore_state=machine.restore)
    return node, machine


class FollowerRuleTests(unittest.TestCase):
    def setUp(self):
        self.node, self.machine = lone_node()
        reply = self.node.handle_append({"type": "append_entries", "term": 1, "leader_id": 8, "prev_index": 0, "prev_term": 0,
                                         "entries": [{"index": 1, "term": 1, "data": None},
                                                     {"index": 2, "term": 1, "data": {"add": ["stale"]}}], "commit": 1})
        self.assertTrue(reply["success"])

    def test_entries_are_refused_when_the_previous_entry_has_another_term(self):
        reply = self.node.handle_append({"type": "append_entries", "term": 2, "leader_id": 7, "prev_index": 2, "prev_term": 2,
                                         "entries": [{"index": 3, "term": 2, "data": {"add": ["new"]}}], "commit": 0})
        self.assertFalse(reply["success"])
        self.assertEqual(self.node.last_index(), 2)

    def test_the_commit_index_never_passes_what_matches_the_leader(self):
        # The leader's index 2 is a different entry; it has only confirmed index 1 so far.
        reply = self.node.handle_append({"type": "append_entries", "term": 2, "leader_id": 7, "prev_index": 1, "prev_term": 1,
                                         "entries": [], "commit": 2})
        self.assertTrue(reply["success"])
        self.assertEqual(self.node.commit_index, 1)
        self.assertNotIn("stale", self.machine.keys)


class SafetyTests(unittest.TestCase):
    def test_every_broker_applies_the_same_entry_at_every_index_whatever_happens(self):
        rng = random.Random(11)
        with mock.patch.object(raft_log, "SNAPSHOT_EVERY", 25):
            net = Network([1, 2, 3, 4, 5], timeout=0.0)
            committed_somewhere: dict[int, str] = {}
            for step in range(500):
                action = rng.random()
                if action < 0.12:
                    ids = list(net.ids)
                    rng.shuffle(ids)
                    cut = rng.randint(1, 4)
                    net.partition(set(ids[:cut]), set(ids[cut:]))
                elif action < 0.22:
                    net.heal()
                elif action < 0.32:
                    net.nodes[rng.choice(net.ids)].start()
                elif action < 0.7:
                    node = net.nodes[rng.choice(net.ids)]
                    if node.role == "leader":
                        node.propose({"add": [f"s{step}"]})
                else:
                    node = net.nodes[rng.choice(net.ids)]
                    node.leader_tick()
                for node_id, node in net.nodes.items():
                    for index in range(node.snapshot_index + 1, node.commit_index + 1):
                        data = json.dumps(node.entry_at(index)["data"], sort_keys=True)
                        known = committed_somewhere.setdefault(index, data)
                        self.assertEqual(known, data, f"index {index} differs on broker {node_id} at step {step}")
            self.assertGreater(len(committed_somewhere), 20, "too little was committed to be a meaningful test")
        # Brokers that applied the same number of entries hold the same table.
        net.heal()
        leader = next((n for n in net.nodes.values() if n.role == "leader"), None) or net.elect(max(net.ids))
        for _ in range(6):
            leader.leader_tick()
        tables = {tuple(sorted(m.keys)) for m in net.machines.values()}
        self.assertEqual(len(tables), 1)


class RealRaftLogClusterTests(unittest.TestCase):
    """Three brokers in Raft mode with no job journal: a job survives the leader dying through the log alone."""

    PORTS = (17851, 17852, 17853)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.env = {**os.environ, "POLYGLOT_ELECTION": "raft", "POLYGLOT_BROKER_COUNT": "3", "POLYGLOT_JOB_JOURNAL": "",
                    "POLYGLOT_HEARTBEAT_INTERVAL": "0.2", "POLYGLOT_HEARTBEAT_TIMEOUT": "0.8",
                    "POLYGLOT_ELECTION_TIMEOUT": "0.2", "POLYGLOT_CONNECT_TIMEOUT": "0.3", "POLYGLOT_REPLAY_DELAY": "0.3",
                    "POLYGLOT_RAFT_STATE": os.path.join(self.directory.name, "raft-{id}.json"),
                    **{f"POLYGLOT_BROKER_{n}_HOST": "127.0.0.1" for n in (1, 2, 3)},
                    **{f"POLYGLOT_BROKER_{n}_PORT": str(p) for n, p in zip((1, 2, 3), self.PORTS)}}
        self.processes = {n: self.launch(["broker.py", "--id", str(n)]) for n in (1, 2, 3)}
        self.addCleanup(self.stop_all)

    def launch(self, args):
        return subprocess.Popen([sys.executable, *args], cwd=ROOT, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def stop_all(self):
        for process in self.processes.values():
            if process.poll() is None:
                process.terminate()
        for process in self.processes.values():
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()

    def telemetry(self, port):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
                sock.settimeout(1)
                sock.sendall(encode({"type": "heartbeat", "sender_id": "dashboard", "role": "broker"}))
                return recv_one(sock)
        except OSError:
            return None

    def leader(self):
        for n, port in zip((1, 2, 3), self.PORTS):
            if self.processes[n].poll() is None:
                reply = self.telemetry(port)
                if reply and reply.get("is_leader"):
                    return n, port, reply
        return None

    def test_a_chunk_is_acknowledged_only_once_committed_and_survives_the_leader_dying(self):
        self.assertTrue(wait_for(lambda: self.leader() is not None, 20), "no leader")
        leader_id, port, _ = self.leader()
        with socket.create_connection(("127.0.0.1", port), timeout=3) as stt:
            stt.settimeout(5)
            stt.sendall(encode({"type": "register", "role": "stt", "worker_id": "stt-test"}))
            self.assertTrue(recv_one(stt)["accepted"])
            stt.sendall(encode({"type": "transcript_chunk", "chunk_id": "raft-c1", "text": "hello", "source_lang": "en",
                                "targets": ["th"], "ack_id": "a1"}))
            ack = recv_one(stt)
        self.assertEqual((ack["type"], ack["ack_id"]), ("chunk_ack", "a1"))
        raft = self.leader()[2]["raft"]
        self.assertGreaterEqual(raft["commit"], 2)                 # the election entry and the job
        self.processes[leader_id].terminate()                      # the leader dies with the Thai job waiting
        self.processes[leader_id].wait(timeout=5)
        self.assertTrue(wait_for(lambda: (self.leader() or (leader_id,))[0] != leader_id, 20), "no new leader")
        new_id, new_port, _ = self.leader()
        self.assertTrue(wait_for(lambda: (self.telemetry(new_port) or {}).get("waiting", {}).get("th") == 1, 10),
                        "the new leader did not take over the job from the log")
        self.processes["worker"] = self.launch(["translator_worker.py", "--lang", "th", "--mock"])
        completed = lambda: any(c["outcome"] == "completed" and c["lang"] == "th" for c in (self.telemetry(new_port) or {}).get("counters", []))  # noqa: E731
        self.assertTrue(wait_for(completed, 20), "the job was not delivered after the failover")

    def test_without_a_majority_a_chunk_is_not_acknowledged(self):
        self.assertTrue(wait_for(lambda: self.leader() is not None, 20), "no leader")
        leader_id, port, _ = self.leader()
        with socket.create_connection(("127.0.0.1", port), timeout=3) as stt:
            stt.settimeout(8)
            stt.sendall(encode({"type": "register", "role": "stt", "worker_id": "stt-test"}))
            self.assertTrue(recv_one(stt)["accepted"])
            for n in (1, 2, 3):
                if n != leader_id:
                    self.processes[n].terminate()
                    self.processes[n].wait(timeout=5)
            stt.sendall(encode({"type": "transcript_chunk", "chunk_id": "raft-c2", "text": "x", "source_lang": "en",
                                "targets": ["th"], "ack_id": "a2"}))
            try:
                answer = recv_one(stt)
            except (OSError, ConnectionError):
                answer = None
        self.assertTrue(answer is None or answer.get("type") != "chunk_ack", answer)


if __name__ == "__main__":
    unittest.main()
