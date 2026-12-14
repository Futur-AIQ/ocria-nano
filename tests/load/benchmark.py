"""Measures the service on this machine: `uv run --group load python -m tests.load.benchmark`.

It starts a separate copy of the service, and deletes it afterwards. Results are printed as Markdown
and stored, with the hardware, in tests/load/results/. Keep the machine idle while it runs.
"""

import argparse
import asyncio
import csv
import json
import os
import platform
import statistics
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from tests.documents import page_lines, scanned_pdf
from tests.stack import JOBS, ROOT, Stack

RESULTS = Path(__file__).parent / "results"
DOCUMENTS, PAGES = 8, 8


@dataclass(frozen=True)
class Setup:
    """`cores` is the processor limit of each container: one for every page read at once."""

    containers: int
    jobs: int
    pages: int
    threads: int

    @property
    def cores(self) -> int:
        return self.jobs * self.pages * self.threads

    def environment(self) -> dict[str, object]:
        return {
            "OCR_WORKER_CONCURRENCY": self.jobs,
            "OCR_PARALLEL_PAGES": self.pages,
            "OCR_THREADS": self.threads,
            "WORKER_CPUS": self.cores,
            "WORKER_MEMORY": f"{4 // self.containers}g",
        }


DEFAULT = Setup(1, 2, 1, 1)  # as in docker-compose.yml
SETUPS = [
    Setup(1, 1, 1, 1),
    DEFAULT,
    Setup(1, 1, 2, 1),
    Setup(1, 1, 1, 2),
    Setup(1, 4, 1, 1),
    Setup(2, 2, 1, 1),
    Setup(1, 2, 2, 1),
    Setup(1, 1, 4, 1),
    Setup(1, 1, 1, 4),
]


async def _submit_all(stack: Stack, key: str, documents: list[bytes]) -> list[str]:
    async with stack.client(key) as client:
        responses = await asyncio.gather(
            *(client.post(JOBS, files={"file": ("scan.pdf", data)}) for data in documents)
        )
    return [response.raise_for_status().json()["job_id"] for response in responses]


async def _exact_lines(stack: Stack, key: str, jobs: dict[str, str]) -> float:
    """The share of lines that were read without any mistake. Spaces do not count."""
    expected, correct = 0, 0
    async with stack.client(key) as client:
        for name, job_id in jobs.items():
            result = await client.get(f"{JOBS}/{job_id}/result", params={"format": "text"})
            found = {"".join(line.split()) for line in result.raise_for_status().text.splitlines()}
            for page in range(1, PAGES + 1):
                lines = ["".join(line.split()) for line in page_lines(name, page)]
                expected += len(lines)
                correct += sum(line in found for line in lines)
    return correct / expected


def measure_throughput(stack: Stack, setup: Setup, documents: dict[str, bytes]) -> dict[str, float]:
    """Pages per second for a queue that is already full, with the model already loaded."""
    stack.restart_workers(setup.containers, **setup.environment())
    key = stack.new_key()
    asyncio.run(_submit_all(stack, key, [scanned_pdf("0", 1)] * setup.containers * setup.jobs * 3))
    stack.wait_until_idle()
    before = sum(worker["cpu_seconds"] for worker in stack.usage("worker"))

    ids = asyncio.run(_submit_all(stack, key, list(documents.values())))
    stack.wait_until_idle()
    after = stack.usage("worker")
    [jobs] = stack.query(
        "select count(*) filter (where status = 'COMPLETED' and attempts = 1) completed,"  # noqa: S608
        " sum(page_count) pages, avg(processing_duration) per_document,"
        " extract(epoch from max(completed_at) - min(started_at)) seconds"
        f" from ocr_jobs where id in ({', '.join(f"'{job_id}'" for job_id in ids)})"
    )
    if jobs["completed"] != len(documents):
        raise RuntimeError(f"{setup}: only {jobs['completed']} jobs completed at the first attempt")
    cpu_seconds = sum(worker["cpu_seconds"] for worker in after) - before
    return {
        "pages_per_second": jobs["pages"] / jobs["seconds"],
        "seconds_per_document": jobs["per_document"],
        "cores_used": cpu_seconds / jobs["seconds"],
        "cpu_seconds_per_page": cpu_seconds / jobs["pages"],
        "peak_memory_mb": sum(worker["peak_memory_mb"] for worker in after),
        "exact_lines": asyncio.run(
            _exact_lines(stack, key, dict(zip(documents, ids, strict=True)))
        ),
    }


def compare_setups(stack: Stack, rounds: int) -> list[dict]:
    documents = {str(n): scanned_pdf(str(n), PAGES) for n in range(1, DOCUMENTS + 1)}
    runs: dict[Setup, list[dict[str, float]]] = {setup: [] for setup in SETUPS}
    for number in range(rounds):
        # Every second round backwards, so that a machine that slows down does not favour the first.
        for setup in SETUPS if number % 2 == 0 else reversed(SETUPS):
            runs[setup].append(measure_throughput(stack, setup, documents))
            print(number + 1, setup, runs[setup][-1], file=sys.stderr, flush=True)
    return [{**asdict(setup), "cores": setup.cores, "runs": runs[setup]} for setup in SETUPS]


def load_test(stack: Stack, user: str, users: int, seconds: int) -> dict:
    """A Locust run, after a warm-up with the same load that is not counted."""
    key = stack.new_key()
    before = {service: stack.usage(service) for service in ("api", "worker")}
    with tempfile.TemporaryDirectory() as folder:
        process = subprocess.run(  # noqa: S603
            [
                *(sys.executable, "-m", "locust", "-f", "tests/load/locustfile.py", user),
                *("--headless", "--host", stack.url, "--users", str(users)),
                *("--spawn-rate", str(users), "--run-time", f"{seconds}s", "--stop-timeout", "120"),
                *("--csv", f"{folder}/run", "--only-summary"),
            ],
            cwd=ROOT,
            env={**os.environ, "OCR_API_KEY": key, "PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
            check=False,
        )
        if process.returncode not in (0, 1):  # 1: some requests failed, which the report shows
            raise RuntimeError(process.stderr[-2000:])
        with open(f"{folder}/run_stats.csv") as file:
            rows = [row for row in csv.DictReader(file) if row["Name"] != "Aggregated"]
    stack.wait_until_idle()
    [served] = stack.query(  # the jobs of this test's client, which is the newest
        "select count(*) jobs, sum(page_count) pages,"
        " extract(epoch from max(completed_at) - min(started_at)) seconds from ocr_jobs"
        " where client_id = (select client_id from api_keys order by created_at desc limit 1)"
    )
    usage = {}
    for service, values in before.items():
        after = stack.usage(service)
        cpu = sum(v["cpu_seconds"] for v in after) - sum(v["cpu_seconds"] for v in values)
        usage[service] = {
            "cores_used": cpu / served["seconds"],
            "peak_memory_mb": sum(v["peak_memory_mb"] for v in after),
        }
    return {
        "user": user,
        "users": users,
        "seconds": seconds,
        "jobs_per_second": served["jobs"] / served["seconds"],
        "pages_per_second": served["pages"] / served["seconds"],
        "usage": usage,
        "requests": [
            {
                "name": row["Name"],
                "count": int(row["Request Count"]),
                "failures": int(row["Failure Count"]),
                "per_second": float(row["Requests/s"]),
                "average_ms": float(row["Average Response Time"]),
                "p50_ms": float(row["50%"]),
                "p95_ms": float(row["95%"]),
                "p99_ms": float(row["99%"]),
            }
            for row in rows
        ],
    }


def _command(*command: str) -> str:
    try:
        return subprocess.run(  # noqa: S603
            command, capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def hardware() -> dict[str, str]:
    if sys.platform == "darwin":
        processor = _command("sysctl", "-n", "machdep.cpu.brand_string")
        power = _command("pmset", "-g", "batt").partition("\n")[0]
    else:
        lines = Path("/proc/cpuinfo").read_text().splitlines()
        processor = next((x.split(":")[1].strip() for x in lines if "model name" in x), "unknown")
        power = "unknown"
    others = _command("docker", "ps", "--format", "{{.Names}}").splitlines()
    return {
        "date": datetime.now(UTC).isoformat(timespec="seconds"),
        "processor": processor,
        "architecture": platform.machine(),
        "system": platform.platform(),
        "docker": _command(
            "docker",
            "info",
            "--format",
            "{{.ServerVersion}}, {{.NCPU}} processors, {{.MemTotal}} bytes of memory",
        ),
        "power": power,
        "other_containers": str(len(others)),
    }


def _median_and_range(values: list[float], digits: int = 2) -> str:
    median, low, high = (
        f"{value:.{digits}f}" for value in (statistics.median(values), min(values), max(values))
    )
    return f"{median} ({low}-{high})"


def as_markdown(report: dict) -> str:
    lines = [f"- {name}: {value}" for name, value in report["hardware"].items()]
    if setups := report.get("setups"):
        lines += [
            "",
            "| Containers x jobs x pages x threads | Cores | Pages per second "
            "| Seconds per document | Processor seconds per page | Peak memory, MB | Exact lines |",
            "|---|---|---|---|---|---|---|",
        ]
        for setup in setups:
            runs = {name: [run[name] for run in setup["runs"]] for name in setup["runs"][0]}
            lines.append(
                f"| {setup['containers']} x {setup['jobs']} x {setup['pages']} "
                f"x {setup['threads']} "
                f"| {setup['cores'] * setup['containers']} "
                f"| {_median_and_range(runs['pages_per_second'])} "
                f"| {_median_and_range(runs['seconds_per_document'], 1)} "
                f"| {_median_and_range(runs['cpu_seconds_per_page'])} "
                f"| {max(runs['peak_memory_mb']):.0f} | {min(runs['exact_lines']):.1%} |"
            )
    for load in report.get("loads", []):
        usage = ", ".join(
            f"{service} {value['cores_used']:.2f} cores, peak {value['peak_memory_mb']:.0f} MB"
            for service, value in load["usage"].items()
        )
        lines += [
            "",
            f"{load['user']}, {load['users']} users, {load['seconds']} s: "
            f"{load['jobs_per_second']:.2f} jobs and "
            f"{load['pages_per_second']:.2f} pages per second; "
            f"{usage}",
            "",
            "| | Count | Failed | Per second | Average, ms | P50 | P95 | P99 |",
            "|---|---|---|---|---|---|---|---|",
            *(
                f"| {r['name']} | {r['count']} | {r['failures']} | {r['per_second']:.1f} "
                f"| {r['average_ms']:.0f} | {r['p50_ms']:.0f} | {r['p95_ms']:.0f} "
                f"| {r['p99_ms']:.0f} |"
                for r in load["requests"]
            ),
        ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure the service on this machine.")
    parser.add_argument("part", choices=("setups", "load", "all"), nargs="?", default="all")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--seconds", type=int, default=120, help="length of each load test")
    options = parser.parse_args()

    report: dict = {"hardware": hardware()}
    stack = Stack()
    try:
        stack.compose("build")
        stack.up()
        if options.part in ("setups", "all"):
            report["setups"] = compare_setups(stack, options.rounds)
        if options.part in ("load", "all"):
            report["loads"] = []
            # Every setting, because the comparison above has changed them.
            stack.restart_workers(DEFAULT.containers, **DEFAULT.environment())
            report["load_setup"] = asdict(DEFAULT)
            for user, counts in (("ScanUser", (1, 2, 10)), ("TableUser", (10, 50, 200))):
                for users in counts:
                    load_test(stack, user, users, 10)  # loads the model and fills the caches
                    report["loads"].append(load_test(stack, user, users, options.seconds))
                    print(as_markdown({"hardware": {}, "loads": report["loads"][-1:]}), flush=True)
    finally:
        stack.down()
    RESULTS.mkdir(exist_ok=True)
    name = f"{report['hardware']['date'][:19].replace(':', '')}-{options.part}.json"
    (RESULTS / name).write_text(json.dumps(report, indent=1) + "\n")
    print(as_markdown(report))


if __name__ == "__main__":
    main()
