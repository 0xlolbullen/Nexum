"""Load test a running Nexum instance with concurrent virtual users.

    uv run python scripts/loadtest.py --base-url http://127.0.0.1:8000 --users 10 --duration 30

Every virtual user signs in through the web form (CSRF token included) and then cycles
through the page mix. The report lists latency percentiles per path and the overall
throughput. The exit code is 1 when the error rate or the p95 latency exceeds the given
limits, so the script can gate a deployment. Only httpx from the project's dependencies
is used.
"""

from __future__ import annotations

import argparse
import re
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field

import httpx

DEFAULT_PATHS = [
    "/dashboard",
    "/schedule",
    "/employees",
    "/approvals",
    "/automations",
    "/reports",
    "/payroll",
    "/api/v1/dashboard/admin",
    "/api/v1/employees",
]
CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


@dataclass
class Sample:
    path: str
    status: int
    seconds: float


@dataclass
class Results:
    samples: list[Sample] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, sample: Sample) -> None:
        with self.lock:
            self.samples.append(sample)

    def fail(self, message: str) -> None:
        with self.lock:
            self.failures.append(message)


def sign_in(client: httpx.Client, email: str, password: str) -> None:
    page = client.get("/login")
    page.raise_for_status()
    match = CSRF_RE.search(page.text)
    if match is None:
        raise RuntimeError("no CSRF token on the login page")
    response = client.post(
        "/login", data={"email": email, "password": password, "csrf_token": match.group(1)}
    )
    location = response.headers.get("location", "")
    if response.status_code != 303 or location.startswith("/login"):
        raise RuntimeError(f"login failed for {email}: HTTP {response.status_code}")


def virtual_user(
    args: argparse.Namespace, paths: list[str], deadline: float, results: Results, offset: int
) -> None:
    try:
        with httpx.Client(
            base_url=args.base_url, timeout=args.timeout, follow_redirects=False
        ) as client:
            sign_in(client, args.email, args.password)
            index = offset
            while time.monotonic() < deadline:
                path = paths[index % len(paths)]
                index += 1
                started = time.perf_counter()
                try:
                    status = client.get(path).status_code
                except httpx.HTTPError as exc:
                    status = 599
                    results.fail(f"{path}: {type(exc).__name__}")
                results.add(Sample(path, status, time.perf_counter() - started))
    except Exception as exc:  # report this user's problem and keep the others running
        results.fail(f"virtual user {offset}: {exc}")


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = round(pct / 100 * (len(ordered) - 1))
    return ordered[max(0, min(len(ordered) - 1, rank))]


def report(results: Results, elapsed: float, args: argparse.Namespace) -> int:
    by_path: dict[str, list[Sample]] = {}
    for sample in results.samples:
        by_path.setdefault(sample.path, []).append(sample)
    header = (
        f"{'path':<28}{'count':>7}{'errors':>8}{'p50 ms':>9}{'p95 ms':>9}{'p99 ms':>9}{'max ms':>9}"
    )
    print(header)
    for path, samples in sorted(by_path.items()):
        latencies = [s.seconds * 1000 for s in samples]
        errors = sum(1 for s in samples if s.status >= 400)
        columns = (
            f"{len(samples):>7}{errors:>8}{percentile(latencies, 50):>9.1f}"
            f"{percentile(latencies, 95):>9.1f}{percentile(latencies, 99):>9.1f}"
            f"{max(latencies):>9.1f}"
        )
        print(f"{path:<28}{columns}")
    total = len(results.samples)
    errors = sum(1 for s in results.samples if s.status >= 400)
    latencies = [s.seconds * 1000 for s in results.samples]
    rps = total / elapsed if elapsed else 0.0
    error_rate = errors / total * 100 if total else 100.0
    p95 = percentile(latencies, 95)
    print(
        f"\n{total} requests in {elapsed:.1f}s: {rps:.1f} req/s, "
        f"p50 {percentile(latencies, 50):.1f} ms, p95 {p95:.1f} ms, "
        f"errors {errors} ({error_rate:.2f}%)"
    )
    for message in results.failures[:10]:
        print(f"  ! {message}")
    ok = error_rate <= args.max_error_rate and (args.max_p95_ms is None or p95 <= args.max_p95_ms)
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--email", default="admin@nexum.local")
    parser.add_argument("--password", default="demo1234")
    parser.add_argument("--users", type=int, default=10, help="concurrent virtual users")
    parser.add_argument("--duration", type=float, default=30, help="seconds to run")
    parser.add_argument("--paths", default=",".join(DEFAULT_PATHS), help="comma-separated paths")
    parser.add_argument("--timeout", type=float, default=30, help="per-request timeout (s)")
    parser.add_argument(
        "--max-error-rate", type=float, default=1.0, help="percent of failed requests allowed"
    )
    parser.add_argument("--max-p95-ms", type=float, default=None, help="fail above this p95")
    args = parser.parse_args(argv)
    paths = [p.strip() for p in args.paths.split(",") if p.strip()]
    results = Results()
    started = time.monotonic()
    deadline = started + args.duration
    threads = [
        threading.Thread(target=virtual_user, args=(args, paths, deadline, results, i), daemon=True)
        for i in range(args.users)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return report(results, time.monotonic() - started, args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
