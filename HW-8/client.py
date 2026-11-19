"""Sample HW-3-style GET requests once per second through the HW-8 load balancer."""

import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import closing
from datetime import datetime, timezone
import http.client
import json
import math
from pathlib import Path
from random import Random
from threading import Event
import time
from urllib.parse import urlsplit

from http_contract import FORBIDDEN_COUNTRIES, ZONE_HEADER, ZONE_NAME, country_name, dataset_prefix

ROOT = Path(__file__).resolve().parent
DEFAULT_COUNTRY = "United States"


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def parse_target(url):
    target = urlsplit(url)
    if (target.scheme != "http" or not target.hostname or target.username is not None
            or target.path not in ("", "/") or target.query or target.fragment):
        raise ValueError("Use an HTTP base URL such as http://203.0.113.1:8080.")
    return target.hostname, target.port or 80


def get_file(target, sequence, path, country, timeout, zones=()):
    """Record exactly one HTTP attempt, including failed connections and reads."""
    started = time.monotonic()
    expected = 400 if country_name(country).casefold() in FORBIDDEN_COUNTRIES else 200
    result = dict(sequence=sequence, startedAtUtc=utc_now(), path=path, country=country,
                  expectedStatus=expected, status=None, zone=None, requestId=None,
                  responseDate=None, bytesReceived=0, error=None)
    try:
        with closing(http.client.HTTPConnection(*target, timeout=timeout)) as connection:
            connection.request("GET", path, headers={"X-country": country, "Connection": "close"})
            with connection.getresponse() as response:
                result["status"] = response.status
                result["zone"] = response.getheader(ZONE_HEADER)
                result["requestId"] = response.getheader("X-Request-Id")
                result["responseDate"] = response.getheader("Date")
                body = response.read()
                result["bytesReceived"] = len(body)
        zone = result["zone"]
        if result["status"] != expected:
            result["error"] = f"Expected HTTP {expected}, got {result['status']}."
        elif not zone or not ZONE_NAME.fullmatch(zone) or (zones and zone not in zones):
            result["error"] = f"Unexpected {ZONE_HEADER}: {zone!r}."
        elif not body or (expected == 400 and body.strip() != b"Permission denied."):
            result["error"] = f"Unexpected response body for HTTP {expected}."
    except (OSError, http.client.HTTPException) as error:
        result["error"] = f"{type(error).__name__}: {error}"
    result["completedAtUtc"] = utc_now()
    result["latencyMs"] = round((time.monotonic() - started) * 1000, 2)
    return result


def write_result(result, stream):
    stream.write(json.dumps(result) + "\n")
    stream.flush()
    print(f"{result['startedAtUtc']} #{result['sequence']:03} {result['path']} "
          f"HTTP {result['status'] or '-'} {result['zone'] or '-'} "
          f"{result['latencyMs']:.1f} ms {result['error'] or ''}".rstrip(), flush=True)


def run_samples(args, target, countries, stream, *, stop=None, on_result=None):
    stop = stop if stop is not None else Event()
    rng = Random(args.seed)
    zone_counts = Counter()
    errors = 0

    def record(future):
        nonlocal errors
        result = future.result()
        write_result(result, stream)
        if on_result is not None:
            on_result(result)
        if result["error"]:
            errors += 1
        else:
            zone_counts[result["zone"]] += 1

    # A timed-out connection can still be outstanding when the next slot opens.
    # Put a ceiling on outstanding requests and never queue a burst to catch up.
    worker_count = max(4, math.ceil(args.timeout * 3) + 2)
    next_start = time.monotonic()
    pending = set()
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        for sequence in range(1, args.count + 1):
            while pending and not stop.is_set() and time.monotonic() < next_start:
                done, pending = wait(pending, timeout=max(0, next_start - time.monotonic()),
                                     return_when=FIRST_COMPLETED)
                for future in done:
                    record(future)
            if stop.wait(max(0, next_start - time.monotonic())):
                break
            if len(pending) >= worker_count:
                raise RuntimeError("Too many requests are still outstanding. Check the endpoint.")
            index = rng.randint(0, args.max_index) if args.max_index is not None else args.index
            path = f"/{args.prefix}{index}.html"
            next_start = time.monotonic() + 1
            pending.add(pool.submit(get_file, target, sequence, path, rng.choice(countries),
                                    args.timeout, args.zones))
        for future in as_completed(pending):
            record(future)
    return zone_counts, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url", help="HTTP base URL of the load balancer")
    parser.add_argument("--count", type=int, default=60)
    parser.add_argument("--prefix", default="pages/", type=dataset_prefix)
    file = parser.add_mutually_exclusive_group()
    file.add_argument("--index", type=int, default=0, help="fixed file index (default: 0)")
    file.add_argument("--max-index", type=int, help="draw file indices from 0 through this value")
    parser.add_argument("--country", action="append", help="X-country value, repeat to sample a list")
    parser.add_argument("--seed", type=int, help="seed for random file and country choices")
    parser.add_argument("--timeout", type=float, default=2, help="socket timeout in seconds")
    parser.add_argument("--zones", nargs=2, default=(), help="two allowed zone headers")
    parser.add_argument("--output", type=Path, help="new JSONL file for per-request evidence")
    args = parser.parse_args()

    try:
        target = parse_target(args.url)
    except ValueError as error:
        parser.error(str(error))
    if args.count < 1 or min(args.index, args.max_index if args.max_index is not None else 0) < 0:
        parser.error("Use a positive count and nonnegative file indices.")
    if not 0 < args.timeout <= 30:
        parser.error("Timeout must be greater than 0 and at most 30 seconds.")
    if args.zones and (len(set(args.zones)) != 2 or any(not ZONE_NAME.fullmatch(z) for z in args.zones)):
        parser.error("Specify two different Compute Engine zones.")
    countries = [country_name(value) for value in args.country or [DEFAULT_COUNTRY]]
    for country in countries:
        if not country or not country.isprintable() or any(ord(char) > 255 for char in country):
            parser.error("Each country must contain printable Latin-1 characters.")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output = args.output or ROOT / "evidence" / f"client-{stamp}.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        print(f"Writing request evidence to {output}", flush=True)
        zones, errors = run_samples(args, target, countries, stream)
    print(f"Responses by zone: {dict(sorted(zones.items()))}. Unexpected results: {errors}.")
    return int(bool(errors))


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from error
