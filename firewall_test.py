#!/usr/bin/env python3
"""Measure what a firewall blocks.

Scan both corpora from inside the firewall, then again from outside it (for
example on a phone hotspot), and compare the two runs:

    python firewall_test.py scan --targets output/block_targets.tsv --out piracy-inside.json
    python firewall_test.py scan --playlist index.m3u --out legit-inside.json
    python firewall_test.py compare --piracy piracy-inside.json piracy-outside.json \
        --legit legit-inside.json legit-outside.json

A pirate target counts as blocked only when it answers from outside and not
from inside; one that is dead from outside as well says nothing about the
firewall. Legitimate streams are the control: any that stops answering from
inside is a false positive.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import socket
import ssl
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

UA = "Mozilla/5.0 (X11; Linux x86_64; rv:162.0) Gecko/20100101 Firefox/162.0"
CONNECT_TIMEOUT = 6.0
HTTP_TIMEOUT = 8.0


def log(msg: str) -> None:
    print(msg, flush=True)


def urls_from_targets(path: Path) -> list[str]:
    """The url column of block_targets.tsv."""
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    col = lines[0].split("\t").index("url")
    return [line.split("\t")[col] for line in lines[1:]]


def urls_from_playlist(path: Path) -> list[str]:
    """Every stream URL in an M3U playlist."""
    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith(("http://", "https://"))
    ]


def unique(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    return [x for x in items if not (x in seen or seen.add(x))]


def host_of(url: str) -> tuple:
    parsed = urlparse(url)
    return parsed.hostname or "", parsed.port or 0, url


def is_sinkhole(ips: Iterable[str]) -> bool:
    """True when DNS answered with addresses that cannot be the real server."""
    try:
        addrs = [ipaddress.ip_address(ip.split("%")[0]) for ip in ips]
    except ValueError:
        return False
    return bool(addrs) and all(
        a.is_unspecified or a.is_loopback or a.is_private or a.is_reserved or a.is_link_local
        for a in addrs
    )


def probe(url: str) -> dict:
    """Resolve, connect and request one URL, recording how far it got."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    out: dict = {
        "url": url, "host": host, "port": port, "dns": "", "ips": [], "sinkhole": False,
        "tcp": "", "status": None, "error": "", "ms": 0,
    }
    started = time.time()
    try:
        ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            out.update(dns="fail", error=f"dns:{type(exc).__name__}")
            out["ms"] = round((time.time() - started) * 1000)
            return out
        out["ips"] = sorted({info[4][0] for info in infos})
        out["dns"] = "ok"
        out["sinkhole"] = is_sinkhole(out["ips"])
    else:
        out["ips"] = [host]

    try:
        with socket.create_connection((out["ips"][0], port), timeout=CONNECT_TIMEOUT):
            out["tcp"] = "open"
    except TimeoutError:
        out["tcp"] = "timeout"
    except ConnectionRefusedError:
        out["tcp"] = "refused"
    except ConnectionResetError:
        out["tcp"] = "reset"
    except OSError as exc:
        out["tcp"] = "error"
        out["error"] = f"tcp:{exc.errno or type(exc).__name__}"
    out["ms"] = round((time.time() - started) * 1000)
    if out["tcp"] != "open":
        return out

    try:
        req = Request(url, headers={"User-Agent": UA, "Accept": "*/*"}, method="GET")
        with urlopen(req, timeout=HTTP_TIMEOUT, context=ssl.create_default_context()) as resp:
            resp.read(2048)
            out["status"] = getattr(resp, "status", 200) or 200
    except HTTPError as exc:
        out["status"] = exc.code  # the server answered: that is what counts
    except (TimeoutError, socket.timeout):
        out["error"] = "http:timeout"
    except URLError as exc:
        reason = str(getattr(exc, "reason", exc)).lower()
        out["error"] = "http:tls" if ("ssl" in reason or "certificate" in reason) else f"http:{reason[:40]}"
    except Exception as exc:  # noqa: BLE001 - any other failure is a result too
        out["error"] = f"http:{type(exc).__name__}"
    out["ms"] = round((time.time() - started) * 1000)
    return out


def scan(args: argparse.Namespace) -> int:
    path = Path(args.targets or args.playlist)
    urls = urls_from_targets(path) if args.targets else urls_from_playlist(path)
    urls = unique(urls)
    if args.limit:
        urls = urls[: args.limit]
    log(f"Probing {len(urls)} URLs with {args.concurrency} workers...")
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        results = list(pool.map(probe, urls))
    Path(args.out).write_text(json.dumps(results, indent=1), encoding="utf-8")
    answered = sum(1 for r in results if r["status"] is not None)
    log(f"Answered: {answered}/{len(urls)} -> {args.out}")
    return 0


def load(path: str) -> dict[str, dict]:
    return {r["url"]: r for r in json.loads(Path(path).read_text(encoding="utf-8"))}


def answered(result: dict | None) -> bool:
    return result is not None and result["status"] is not None


def how_blocked(inside: dict | None) -> str:
    """Which layer stopped a target that no longer answers from inside."""
    if inside is None:
        return "not scanned inside"
    if inside["dns"] == "fail":
        return "dns: no answer"
    if inside["sinkhole"]:
        return "dns: sinkhole"
    if inside["tcp"] != "open":
        return f"tcp: {inside['tcp']}"
    return inside["error"] or f"http {inside['status']}"


def list_urls(urls: list[str], shown: int) -> None:
    for url in sorted(urls, key=host_of)[:shown]:
        log(f"       {url[:110]}")
    if len(urls) > shown:
        log(f"       ... {len(urls) - shown} more")


def report(title: str, inside: dict[str, dict], outside: dict[str, dict], piracy: bool, shown: int) -> None:
    live = [url for url, out in outside.items() if answered(out)]
    blocked = [url for url in live if not answered(inside.get(url))]
    passed = [url for url in live if answered(inside.get(url))]
    log(f"== {title}: {len(outside)} scanned, {len(live)} alive from outside ==")
    if piracy:
        rate = round(100 * len(blocked) / len(live)) if live else 0
        log(f"   blocked by the firewall            : {len(blocked)}  ({rate}% of live targets)")
    else:
        log(f"   blocked although legitimate        : {len(blocked)}  <- false positives")
    if blocked:
        how = Counter(how_blocked(inside.get(url)) for url in blocked)
        log("       how: " + ", ".join(f"{k} {v}" for k, v in how.most_common()))
        list_urls(blocked, shown)
    if piracy:
        log(f"   still reachable from inside        : {len(passed)}  <- leaked")
        list_urls(passed, shown)
    else:
        log(f"   working normally                  : {len(passed)}")
    log(f"   dead from outside too (no verdict) : {len(outside) - len(live)}")


def compare(args: argparse.Namespace) -> int:
    if args.piracy:
        report("Pirate targets", load(args.piracy[0]), load(args.piracy[1]), True, args.shown)
    if args.legit:
        report("Legitimate streams", load(args.legit[0]), load(args.legit[1]), False, args.shown)
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Measure what a firewall blocks")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("scan", help="probe every URL once and store the result")
    src = s.add_mutually_exclusive_group(required=True)
    src.add_argument("--targets", help="block_targets.tsv written by the build")
    src.add_argument("--playlist", help="an M3U playlist (the legitimate control)")
    s.add_argument("--out", required=True, help="JSON file to write; name it inside/outside")
    s.add_argument("--concurrency", type=int, default=24)
    s.add_argument("--limit", type=int, default=0, help="only probe the first N URLs (smoke test)")
    c = sub.add_parser("compare", help="compare an inside run with an outside run")
    c.add_argument("--piracy", nargs=2, metavar=("INSIDE", "OUTSIDE"))
    c.add_argument("--legit", nargs=2, metavar=("INSIDE", "OUTSIDE"))
    c.add_argument("--shown", type=int, default=25, help="how many URLs to list per category")
    args = p.parse_args(argv)
    if args.command == "compare" and not (args.piracy or args.legit):
        p.error("compare needs --piracy and/or --legit")
    return args


def main() -> int:
    args = parse_args()
    return scan(args) if args.command == "scan" else compare(args)


if __name__ == "__main__":
    sys.exit(main())
