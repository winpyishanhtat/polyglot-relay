"""Scaling trials: caption throughput and delay with 1, 2, 4 ... workers in every language pool.

    python -m eval.scaling_trials --workers 1,2,4 --trials 3
    python -m eval.scaling_trials --backend libretranslate --libretranslate-url http://localhost:5001

Each run starts its own cluster on this machine (3 brokers, the dashboard, N workers per language), separate from
any relay already running, then drives it with tools/load_test.py in two ways:

* saturation: captions arrive far faster than the pools can translate them; completions per second is the capacity;
* fixed rates: a steady --rates captions per second, to see the delay a listener gets at that load.

--backend simulated (the default) makes every translation take --service-time seconds, standing in for a remote
translation API: it measures how the relay spreads work, not how good or fast any translator is.
--backend libretranslate uses a running LibreTranslate server; Burmese, Khmer and Lao, which it does not have,
are answered at once by mock workers and left out of the figures. Neither backend calls Gemini.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools import load_test  # noqa: E402

BROKER_PORTS = (17701, 17702, 17703)
UI_PORT = 18090
LIBRETRANSLATE_LANGS = ("id", "ms", "th", "vi", "tl")


def slow_worker(service_time: float, arguments: list[str]) -> None:
    """A mock worker whose every translation takes `service_time` seconds."""
    import translator_worker

    instant = translator_worker.Translator.translate

    def translate(self, *args, **kwargs):
        time.sleep(service_time)
        return instant(self, *args, **kwargs)

    translator_worker.Translator.translate = translate
    sys.argv = ["translator_worker.py", *arguments]
    translator_worker.main()


def cluster_environment(data_dir: str, libretranslate_url: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("POLYGLOT_", "GEMINI_")) and key != "GOOGLE_API_KEY"}
    env.update({f"POLYGLOT_BROKER_{n}_PORT": str(port) for n, port in enumerate(BROKER_PORTS, 1)})
    env.update({
        "POLYGLOT_BROKER_COUNT": str(len(BROKER_PORTS)),
        "POLYGLOT_JOB_JOURNAL": os.path.join(data_dir, "jobs-{id}.db"),
        "POLYGLOT_RATE_LIMIT_PER_MINUTE": "0",
        "POLYGLOT_TRANSLATION_CACHE": "0",
        "TRANSLATION_BACKEND": "libretranslate",        # never falls back to a paid service
        "LIBRETRANSLATE_URL": libretranslate_url,
        "NO_PROXY": "localhost,127.0.0.1",
    })
    return env


def worker_commands(backend: str, per_pool: int, service_time: float) -> list[list[str]]:
    commands = []
    for lang in load_test.LANGS:
        if backend == "simulated":
            command = ["-m", "eval.scaling_trials", "--as-worker", str(service_time), "--lang", lang, "--mock"]
            commands += [command] * per_pool
        elif lang in LIBRETRANSLATE_LANGS:
            commands += [["translator_worker.py", "--lang", lang]] * per_pool
        else:
            commands.append(["translator_worker.py", "--lang", lang, "--mock"])
    return commands


class Cluster:
    """The processes of one run. Leaving the `with` block stops all of them."""

    def __init__(self, backend: str, per_pool: int, service_time: float, libretranslate_url: str) -> None:
        self.backend, self.per_pool, self.service_time = backend, per_pool, service_time
        self.libretranslate_url = libretranslate_url
        self.children: list[subprocess.Popen] = []
        self.data = tempfile.TemporaryDirectory(prefix="polyglot-scaling-", ignore_cleanup_errors=True)
        self.relay = load_test.Relay(f"http://127.0.0.1:{UI_PORT}")

    def _start(self, arguments: list[str], env: dict[str, str]) -> None:
        self.children.append(subprocess.Popen([sys.executable, *arguments], cwd=ROOT, env=env,
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))

    def __enter__(self) -> "Cluster":
        for port in (*BROKER_PORTS, UI_PORT):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    raise RuntimeError(f"port {port} is already in use")
        env = cluster_environment(self.data.name, self.libretranslate_url)
        try:
            for number in range(1, len(BROKER_PORTS) + 1):
                self._start(["broker.py", "--id", str(number)], env)
            workers = worker_commands(self.backend, self.per_pool, self.service_time)
            for command in workers:
                self._start(command, env)
            self._start(["web_ui.py", "--port", str(UI_PORT)], env)
            self._wait_for(len(workers))
        except BaseException:
            self.__exit__()
            raise
        return self

    def _wait_for(self, workers: int, timeout: float = 90.0) -> None:
        deadline, seen = time.time() + timeout, 0
        while time.time() < deadline:
            try:
                status, body = self.relay._request("/api/status")
                seen = max((len(b.get("members", [])) for b in body.get("brokers", [])), default=0)
                if status == 200 and seen >= workers:
                    time.sleep(3.0)                     # let the dashboard subscribe and the standbys catch up
                    return
            except OSError:
                pass
            time.sleep(0.5)
        raise RuntimeError(f"only {seen} of {workers} workers registered in {timeout:.0f} s")

    def __exit__(self, *_exc) -> None:
        for child in self.children:
            if child.poll() is None:
                child.terminate()
        for child in self.children:
            child.wait(timeout=10)
        self.children = []
        self.data.cleanup()


def completion_delays(relay: load_test.Relay, report: dict, langs: tuple[str, ...]) -> list[float]:
    """Seconds from a sentence being recorded to its LAST translation, for every complete caption."""
    delays = []
    for room in report["rooms"]:
        for row in relay.history(room, report["marker"]):
            translations = row.get("translations", {})
            if all(lang in translations for lang in langs):
                times = [float(translations[lang].get("timestamp") or row["created_at"]) for lang in langs]
                delays.append(max(0.0, max(times) - float(row["created_at"])))
    return delays


def measure(cluster: Cluster, count: int, rate: float, langs: tuple[str, ...], wait: float) -> dict:
    report = load_test.run(cluster.relay, count, rate, rooms=8, wait=wait, langs=langs)
    delays = completion_delays(cluster.relay, report, langs)
    return {
        "sent": report["sent"], "refused": report["refused"], "complete": report["complete"],
        "missing": len(report["missing"]),
        "offered_per_second": report["send_rate_per_second"],
        "completed_per_second": report["completed_per_second"],
        "delay_median": load_test.percentile(delays, 0.5), "delay_p95": load_test.percentile(delays, 0.95),
    }


def aggregate(runs: list[dict]) -> list[dict]:
    """One row per (phase, workers): the median of the trials, with the lowest and highest."""
    groups: dict[tuple, list[dict]] = {}
    for run in runs:
        groups.setdefault((run["phase"], run["workers"]), []).append(run)
    rows = []
    for (phase, workers), group in sorted(groups.items(), key=lambda item: (item[0][0], item[0][1])):
        row = {"phase": phase, "workers": workers, "trials": len(group),
               "sent": sum(r["sent"] for r in group), "missing": sum(r["missing"] for r in group),
               "refused": sum(r["refused"] for r in group)}
        for key in ("completed_per_second", "delay_median", "delay_p95"):
            values = [r[key] for r in group if r[key] is not None]
            row[key] = ({"median": round(statistics.median(values), 2), "low": round(min(values), 2),
                         "high": round(max(values), 2)} if values else None)
        rows.append(row)
    return rows


def markdown(result: dict) -> str:
    def cell(value):
        return "-" if value is None else f"{value['median']} ({value['low']}-{value['high']})"

    setup = result["setup"]
    service = (f"each translation takes {setup['service_time']} s (simulated)" if setup["backend"] == "simulated"
               else "LibreTranslate on this machine")
    counts = sorted({row["trials"] for row in result["summary"]})    # a run stopped early has fewer than planned
    trials = "-".join(map(str, sorted({counts[0], counts[-1]})))
    lines = [f"Backend: {service}. {trials} trial(s) per row; median (lowest-highest).", "",
             "| Load | Workers per pool | Captions/s completed | Median delay s | 95th pct delay s | Sent | Missing |",
             "|---|---|---|---|---|---|---|"]
    for row in result["summary"]:
        lines.append(f"| {row['phase']} | {row['workers']} | {cell(row['completed_per_second'])} | "
                     f"{cell(row['delay_median'])} | {cell(row['delay_p95'])} | {row['sent']} | {row['missing']} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--as-worker"]:
        slow_worker(float(argv[1]), argv[2:])
        return 0
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend", choices=("simulated", "libretranslate"), default="simulated")
    parser.add_argument("--libretranslate-url", default="http://localhost:5001")
    parser.add_argument("--workers", default="1,2,4", help="workers per language pool, comma separated")
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--service-time", type=float, default=0.5, help="seconds per translation (simulated)")
    parser.add_argument("--rates", default="1,3,6", help="steady loads, captions per second")
    parser.add_argument("--seconds", type=float, default=30.0, help="how long each steady load lasts")
    # A worker holds at most 100 waiting jobs and fails the rest, so a bigger burst would measure that limit.
    parser.add_argument("--burst", type=int, default=100, help="captions in the saturation run")
    parser.add_argument("--burst-rate", type=float, default=30.0)
    parser.add_argument("--wait", type=float, default=300.0, help="seconds to wait for stragglers")
    parser.add_argument("--out", default="results/scaling.json")
    args = parser.parse_args(argv)
    sizes = [int(part) for part in args.workers.split(",")]
    rates = [float(part) for part in args.rates.split(",") if part]
    langs = load_test.LANGS if args.backend == "simulated" else LIBRETRANSLATE_LANGS

    runs: list[dict] = []
    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    for trial in range(1, args.trials + 1):
        for size in (sizes if trial % 2 else sizes[::-1]):       # alternate the order, so drift cancels out
            with Cluster(args.backend, size, args.service_time, args.libretranslate_url) as cluster:
                phases = [("saturation", args.burst, args.burst_rate)]
                phases += [(f"{rate:g}/s", max(1, round(rate * args.seconds)), rate) for rate in rates]
                for phase, count, rate in phases:
                    measured = measure(cluster, count, rate, langs, args.wait)
                    runs.append({"trial": trial, "workers": size, "phase": phase, **measured})
                    print(f"trial {trial}, {size} per pool, {phase}: {measured}", flush=True)
            result = {
                "setup": {"backend": args.backend, "service_time": args.service_time, "trials": args.trials,
                          "languages": list(langs), "brokers": len(BROKER_PORTS), "cpus": os.cpu_count(),
                          "platform": platform.platform(), "python": platform.python_version(),
                          "date": time.strftime("%Y-%m-%d")},
                "summary": aggregate(runs), "runs": runs,
            }
            out.write_text(json.dumps(result, indent=2), encoding="utf-8")
            out.with_suffix(".md").write_text(markdown(result), encoding="utf-8")
    print(markdown(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
