#!/usr/bin/env python3
"""Build a cleaned Portugal free-to-air IPTV playlist.

Fetches public M3U sources, keeps official FTA / public TV streams, tests each
URL with a real GET (not HEAD), and writes a well-formed M3U of working
channels plus a failure log and summary. Radio stations are omitted unless
you pass --include-radio.

portugal.m3u is the playlist; index.m3u is the copy served to players. The
restreams the filter rejects are written to output/block_targets.* as targets
for testing a firewall; see firewall_test.py.

Re-run anytime:

    python build_portugal_playlist.py
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import ipaddress
import json
import re
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / "cache"
OUTPUT_DIR = ROOT / "output"

SOURCES = [
    {
        "id": "m3upt",
        "name": "M3UPT",
        "url": "https://raw.githubusercontent.com/LITUATUI/M3UPT/main/M3U/M3UPT.m3u",
        "priority": 100,
        "portugal_only": False,  # filtered with M3UPT group rules
    },
    {
        "id": "freetv",
        "name": "Free-TV Portugal",
        "url": "https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_portugal.m3u8",
        "priority": 80,
        "portugal_only": True,
    },
    {
        "id": "iptv-org",
        "name": "iptv-org PT",
        "url": "https://iptv-org.github.io/iptv/countries/pt.m3u",
        "priority": 60,
        "portugal_only": True,
    },
    {
        "id": "dearbulut",
        "name": "DearBulut Portuguese",
        "url": "https://dearbulut.github.io/iptv/playlists/language/por.m3u",
        "priority": 40,
        "portugal_only": True,
    },
]

EPG_URL = (
    "https://raw.githubusercontent.com/LITUATUI/M3UPT/main/EPG/epg-m3upt.xml.xz"
)

DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:162.0) Gecko/20100101 Firefox/162.0"
)
# RTP's CDN returns HTTP 204 empty mpegurl to VLC's built-in User-Agent.
RTP_VLC_UA = DEFAULT_UA
RTP_ORIGIN = "https://www.rtp.pt"
RTP_CDN_HOST = "streaming-live.rtp.pt"
PLAYER_ACCEPT = (
    "application/vnd.apple.mpegurl, application/x-mpegURL, application/dash+xml, "
    "audio/mpegurl, application/octet-stream, */*"
)

# Longest-first URL fragments → RTP Play /direto/ slug (Referer).
RTP_PLAY_SLUGS = (
    ("antena1acores", "antena1acores"),
    ("antena1madeira", "antena1madeira"),
    ("antena3madeira", "antena3madeira"),
    ("antena1fado", "antena1fado"),
    ("antena2jazzin", "antena2jazzin"),
    ("antena2opera", "antena2opera"),
    ("antena180", "antena1"),
    ("antena280", "antena2"),
    ("antena380", "antena3"),
    ("rtpacores", "rtpacores"),
    ("rtpmadeira", "rtmadeira"),
    ("rtpafrica", "rtpafrica"),
    ("rtpmem", "rtpmemoria"),
    ("lusitania", "lusitania"),
    ("rdpint", "rtpinternacional"),
    ("rdpafrica", "rtpafrica"),
    ("zigzag", "zigzag"),
    ("rtp1", "rtp1"),
    ("rtp2", "rtp2"),
    ("rtpn", "rtpnoticias"),
    ("rtpi", "rtpinternacional"),
)

SKIP_M3UPT_GROUPS = {
    "beachcam",
    "drm test",
    "eixo do mal",
    "pcnelid",
    "iegcqt",
    "100 ou mais",
    "o planeta vivo",
}

# Pay-TV / premium brands and typical unauthorized restream names.
PREMIUM_RE = re.compile(
    r"""
    \b(
        sport\s*tv | sporttv |
        eleven(\s*sports)? |
        dazn |
        bein(\s*sports)? |
        eurosport |
        benfica\s*tv | \bbtv\b |
        sporting\s*tv | sportingtv |
        tvcine | tv\s*cine |
        hbo | cinemax |
        axn |
        disney |
        star\s*(movies|channel|comedy|crime|life|hits) |
        hollywood |
        sic\s*(mulher|radical|caras) |
        fox(\s*movies|\s*crime)? |
        canal\s*hollywood
    )\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Official FAST sports feeds in M3UPT whose tvg-id is not .pt (skipped by country filter).
# Benfica TV / Sport TV / Sporting TV are pay-TV and stay out.
M3UPT_SPORTS_IDS = frozenset({"fifaplus.uk", "fueltv.at"})

SPORTS_RE = re.compile(
    r"canal\s*11|porto\s*canal|\bfifa\s*\+|\bfuel\s*tv\b",
    re.IGNORECASE,
)

NEWS_RE = re.compile(
    r"not[ií]cias|\bnews\b|cnn|euronews|\bartv\b|rtp\s*3\b",
    re.IGNORECASE,
)

# Tagged .pt in some lists but not Portugal-focused FTA.
DROP_NAME_RE = re.compile(
    r"""
    venice\s*classic |
    nostalgia\s*fm |
    \btve\s*24h\b |
    mana\s+(church|cirkev|[eé]glise|iglesia|tserkov) |
    tv\s*man[aá]\s+(english|espanhol|espa[nñ]ol|russkiy|brasil|mo[cç]ambique) |
    \bdocubox\b
    """,
    re.IGNORECASE | re.VERBOSE,
)

ID_ALIASES = {
    "rtpinternacional.pt": "rtpmundo.pt",
    "rtp3.pt": "rtpnoticias.pt",
}

EXTINF_ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')

# Filter rejects that a firewall is expected to block. They never enter a
# playlist; they are written out as targets for testing such a firewall.
BLOCK_TARGET_REASONS = ("premium", "unauthorized_restream")
IPV4_HOST_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")


@dataclass
class Channel:
    name: str
    url: str
    source: str
    priority: int
    tvg_id: str = ""
    tvg_logo: str = ""
    group_title: str = ""
    extra_attrs: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    kodi_props: list[str] = field(default_factory=list)
    vlc_opts: list[str] = field(default_factory=list)

    def metadata_score(self) -> tuple:
        clean_name = 1 if not re.search(r"\(\d{3,4}p\)", self.name) else 0
        return (
            self.priority,
            1 if self.tvg_logo else 0,
            1 if self.tvg_id else 0,
            1 if self.headers else 0,
            clean_name,
            len(self.name),
        )


def log(msg: str) -> None:
    print(msg, flush=True)


def fetch_text(url: str, dest: Path, timeout: int = 30) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = Request(
        url,
        headers={"User-Agent": DEFAULT_UA, "Accept": "*/*"},
        method="GET",
    )
    with urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        data = resp.read()
    dest.write_bytes(data)
    return data.decode("utf-8", errors="replace")


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    return ctx


def parse_m3u(text: str, source: str, priority: int) -> list[Channel]:
    lines = text.splitlines()
    channels: list[Channel] = []
    i = 0
    pending_headers: dict[str, str] = {}
    pending_vlc: list[str] = []
    pending_kodi: list[str] = []
    pending_inf: str | None = None

    def flush(url: str) -> None:
        nonlocal pending_inf, pending_headers, pending_vlc, pending_kodi
        if not pending_inf or not url:
            pending_inf = None
            pending_headers = {}
            pending_vlc = []
            pending_kodi = []
            return
        ch = channel_from_extinf(
            pending_inf, url, source, priority, pending_headers, pending_vlc, pending_kodi
        )
        if ch:
            channels.append(ch)
        pending_inf = None
        pending_headers = {}
        pending_vlc = []
        pending_kodi = []

    while i < len(lines):
        raw = lines[i].rstrip()
        line = raw.strip()
        if line.startswith("#EXTINF"):
            if pending_inf:
                pending_inf = None
                pending_headers = {}
                pending_vlc = []
                pending_kodi = []
            pending_inf = line
        elif line.startswith("#EXTVLCOPT:"):
            key, val = parse_extopt(line[len("#EXTVLCOPT:") :])
            pending_vlc.append(line)
            header = vlc_to_header(key, val)
            if header:
                pending_headers[header[0]] = header[1]
        elif line.startswith("#KODIPROP:"):
            pending_kodi.append(line)
        elif line.startswith("#"):
            pass
        elif line:
            flush(line)
        i += 1
    return channels


def parse_extopt(body: str) -> tuple[str, str]:
    key, _, val = body.partition("=")
    return key.strip().lower(), val.strip().strip('"')


def vlc_to_header(key: str, val: str) -> tuple[str, str] | None:
    mapping = {
        "http-user-agent": "User-Agent",
        "http-origin": "Origin",
        "http-referrer": "Referer",
        "http-referer": "Referer",
    }
    header = mapping.get(key)
    if not header or not val:
        return None
    return header, val.strip().strip('"')


def is_rtp_cdn(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host == RTP_CDN_HOST or host.endswith("." + RTP_CDN_HOST)


def rtp_play_referer(url: str) -> str:
    path = urlparse(url).path.lower()
    for fragment, slug in RTP_PLAY_SLUGS:
        if fragment in path:
            return f"{RTP_ORIGIN}/play/direto/{slug}"
    return f"{RTP_ORIGIN}/play/"


def ensure_rtp_player_headers(ch: Channel) -> Channel:
    """Force a browser UA on RTP CDN URLs. VLC's default UA gets HTTP 204."""
    if not is_rtp_cdn(ch.url):
        return ch
    headers = dict(ch.headers)
    headers["User-Agent"] = RTP_VLC_UA
    headers["Origin"] = RTP_ORIGIN
    headers["Referer"] = rtp_play_referer(ch.url)
    vlc_opts = [
        f"#EXTVLCOPT:http-user-agent={RTP_VLC_UA}",
        f"#EXTVLCOPT:http-origin={RTP_ORIGIN}",
        f"#EXTVLCOPT:http-referrer={headers['Referer']}",
    ]
    return replace(ch, headers=headers, vlc_opts=vlc_opts)


def vlc_opt_lines(ch: Channel) -> list[str]:
    """Emit EXTVLCOPT without quotes so VLC does not send quoted User-Agent."""
    ch = ensure_rtp_player_headers(ch)
    lines: list[str] = []
    ua = (ch.headers.get("User-Agent") or "").strip().strip('"')
    origin = (ch.headers.get("Origin") or "").strip().strip('"')
    referer = (ch.headers.get("Referer") or "").strip().strip('"')
    if ua:
        lines.append(f"#EXTVLCOPT:http-user-agent={ua}")
    if origin:
        lines.append(f"#EXTVLCOPT:http-origin={origin}")
    if referer:
        lines.append(f"#EXTVLCOPT:http-referrer={referer}")
    if lines:
        return lines
    cleaned: list[str] = []
    for raw in ch.vlc_opts:
        if not raw.startswith("#EXTVLCOPT:"):
            cleaned.append(raw)
            continue
        key, _, val = raw[len("#EXTVLCOPT:") :].partition("=")
        cleaned.append(f"#EXTVLCOPT:{key.strip()}={val.strip().strip(chr(34))}")
    return cleaned


def channel_from_extinf(
    inf: str,
    url: str,
    source: str,
    priority: int,
    headers: dict[str, str],
    vlc_opts: list[str],
    kodi_props: list[str],
) -> Channel | None:
    attrs = dict(EXTINF_ATTR_RE.findall(inf))
    # The display name is what follows the LAST comma: attribute values such as
    # a user-agent can contain commas of their own.
    name = inf.rsplit(",", 1)[-1].strip() if "," in inf else attrs.get("tvg-name", "")
    name = clean_name(name)
    if not name or not url.startswith(("http://", "https://")):
        return None
    extra = {
        k: v
        for k, v in attrs.items()
        if k not in {"tvg-id", "tvg-logo", "group-title", "tvg-name", "http-user-agent"}
    }
    merged_headers = dict(headers)
    if attrs.get("http-user-agent"):
        merged_headers["User-Agent"] = attrs["http-user-agent"]
    return Channel(
        name=name,
        url=url.strip(),
        source=source,
        priority=priority,
        tvg_id=attrs.get("tvg-id", "").strip(),
        tvg_logo=attrs.get("tvg-logo", "").strip(),
        group_title=attrs.get("group-title", "").strip(),
        extra_attrs=extra,
        headers=merged_headers,
        kodi_props=list(kodi_props),
        vlc_opts=list(vlc_opts),
    )


def clean_name(name: str) -> str:
    name = re.sub(r"\s*[\(（]\d{3,4}p[\)）]", "", name)
    name = re.sub(r"\s*\[(?:Not 24/7|Geo-blocked)\]", "", name, flags=re.I)
    name = re.sub(r"\s*[ⒼⓈⓎ]", "", name)
    name = re.sub(r"\bRTP(\d)\b", r"RTP \1", name)
    name = re.sub(r"\s{2,}", " ", name)
    return name.strip()


def tvg_country(tvg_id: str) -> str:
    if not tvg_id:
        return ""
    core = tvg_id.split("@", 1)[0]
    if "." not in core:
        return ""
    return core.rsplit(".", 1)[-1].lower()


def host_is_ip(host: str) -> bool:
    host = host.split("%")[0]
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return bool(IPV4_HOST_RE.match(host))


def is_unauthorized_restream(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = parsed.path.lower()
    if not host:
        return True
    if host_is_ip(host):
        return True
    if any(x in host for x in ("dyndns.", "duckdns.", "no-ip.", "zapto.", "serveftp.")):
        return True
    if re.search(r"/play/a[\w-]+/?$", path):
        return True
    if re.search(r"/live/\d+/", path) and re.search(r":\d{2,5}$", parsed.netloc):
        return True
    return False


def is_premium(ch: Channel) -> bool:
    blob = f"{ch.name} {ch.tvg_id} {ch.group_title}"
    return bool(PREMIUM_RE.search(blob))


def is_youtube(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"youtube.com", "www.youtube.com", "youtu.be", "www.youtu.be"}


def is_radio(ch: Channel) -> bool:
    group = ch.group_title.strip().lower()
    if group in {"rádios", "radios", "radio", "portugal radio"}:
        return True
    blob = f"{ch.name} {ch.tvg_id}"
    if re.search(r"r[aá]dio", blob, re.I):
        return True
    if "/liveradio/" in ch.url.lower():
        return True
    if re.search(r"\b(onfm|on\s*fm|avfm|batida\.fm)\b", blob, re.I):
        return True
    return False


def keep_channel(
    ch: Channel,
    source_id: str,
    include_beachcams: bool,
    include_radio: bool = False,
) -> tuple[bool, str]:
    if is_youtube(ch.url):
        return False, "youtube"
    if not include_radio and is_radio(ch):
        return False, "radio"
    if is_premium(ch):
        return False, "premium"
    # A DRM #KODIPROP only ever belongs to an encrypted feed: never publish the key.
    if any("drm" in prop.lower() for prop in ch.kodi_props):
        return False, "drm"
    if is_unauthorized_restream(ch.url):
        return False, "unauthorized_restream"

    group = ch.group_title.strip().lower()
    country = tvg_country(ch.tvg_id)
    tagged_not_pt = bool(DROP_NAME_RE.search(ch.name))

    if source_id == "m3upt":
        if group in SKIP_M3UPT_GROUPS and not (
            include_beachcams and group == "beachcam"
        ):
            return False, f"skipped_group:{ch.group_title}"
        if group == "rádios" or group == "radios":
            if tagged_not_pt:
                return False, "not_portugal"
            return include_radio, "ok" if include_radio else "radio"
        if group == "fallback":
            if "euronews" in ch.name.lower() and "pt" in ch.name.lower():
                return True, "ok"
            return False, "fallback_non_pt"
        if group == "tv":
            if country == "pt" and not tagged_not_pt:
                return True, "ok"
            if "euronews" in ch.name.lower() and re.search(r"\bpt\b", ch.name, re.I):
                return True, "ok"
            if normalize_id(ch.tvg_id) in M3UPT_SPORTS_IDS:
                if re.search(r"fuel\s*tv\s*br", ch.name, re.I):
                    return False, "not_portugal"
                return True, "ok"
            return False, "not_portugal"
        if include_beachcams and group == "beachcam":
            return True, "ok"
        return False, f"skipped_group:{ch.group_title}"

    # iptv-org / DearBulut / Free-TV: Portugal-tagged only
    if country and country != "pt":
        return False, "not_portugal"
    if tagged_not_pt:
        return False, "not_portugal"
    if country == "pt":
        return True, "ok"
    if "portugal" in f"{ch.group_title} {ch.name}".lower():
        return True, "ok"
    return False, "not_portugal"


def classify_group(ch: Channel) -> str:
    orig = ch.group_title.strip().lower()
    blob = f"{ch.name} {ch.tvg_id}"
    if orig in {"rádios", "radios", "portugal radio"} or re.match(
        r"r[aá]dio\b", ch.name, re.I
    ):
        return "Portugal Radio"
    if orig in {"portugal news"} or NEWS_RE.search(blob):
        return "Portugal News"
    if orig in {"beachcam", "portugal beachcam"}:
        return "Portugal Beachcam"
    if orig in {"portugal sports", "sports"} or SPORTS_RE.search(blob):
        return "Portugal Sports"
    return "Portugal TV"


def merge_by_url(channels: Iterable[Channel]) -> list[Channel]:
    best: dict[str, Channel] = {}
    for ch in channels:
        key = ch.url.strip()
        current = best.get(key)
        if current is None or ch.metadata_score() > current.metadata_score():
            best[key] = ch
    return list(best.values())


def rtp_variant_urls(url: str) -> list[str]:
    """Official RTP paths change; try a few public HLS/DASH aliases."""
    if "streaming-live.rtp.pt" not in url:
        return []
    candidates = [url]
    swaps = [
        ("manifest.mpd", "playlist.m3u8"),
        ("rtpClean2HD.smil", "rtp2.smil"),
        ("rtp2HD.smil", "rtp2.smil"),
        ("/liverepeater/smil:", "/liverepeater/"),
    ]
    for base in list(candidates):
        for old, new in swaps:
            if old in base:
                candidates.append(base.replace(old, new, 1))
    out: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        if candidate not in seen and candidate != url:
            seen.add(candidate)
            out.append(candidate)
    return out


def expand_official_variants(channels: list[Channel]) -> list[Channel]:
    seen = {ch.url for ch in channels}
    extra: list[Channel] = []
    for ch in channels:
        for url in rtp_variant_urls(ch.url):
            if url in seen:
                continue
            seen.add(url)
            extra.append(replace(ch, url=url, source=f"{ch.source}+variant"))
    return channels + extra


def normalize_id(tvg_id: str) -> str:
    core = tvg_id.split("@", 1)[0].strip().lower()
    return ID_ALIASES.get(core, core)


def canonical_name(name: str) -> str:
    n = name.casefold()
    n = n.translate(str.maketrans("áàâãäéêíóôõúüç", "aaaaaeeiooouuc"))
    n = re.sub(r"\b(hd|sd)\b", " ", n)
    n = re.sub(r"[^a-z0-9]+", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def channel_key(ch: Channel) -> str:
    if ch.tvg_id:
        return "id:" + normalize_id(ch.tvg_id)
    return "name:" + canonical_name(ch.name)


@dataclass
class CheckResult:
    ok: bool
    reason: str
    status: int | None = None
    content_type: str = ""
    kind: str = ""


def maybe_decompress(body: bytes) -> bytes:
    if body[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(body)
        except OSError:
            return body
    return body


def classify_body(body: bytes, content_type: str, url: str) -> str:
    body = maybe_decompress(body)
    ctype = content_type.lower()
    text = body.decode("utf-8", errors="replace").lstrip("\ufeff").lstrip()
    lower = text.lower()
    if lower.startswith("<!doctype html") or lower.startswith("<html"):
        return "html"
    if "#extm3u" in lower[:2048]:
        return "hls"
    if "<mpd" in lower[:4096] or "application/dash+xml" in ctype:
        return "dash"
    if "mpegurl" in ctype or "application/vnd.apple.mpegurl" in ctype:
        return "hls"
    if url.lower().split("?", 1)[0].endswith(".mpd"):
        if lower.startswith("<?xml") or "<mpd" in lower:
            return "dash"
    if url.lower().split("?", 1)[0].endswith(".m3u8") and "#ext" in lower[:2048]:
        return "hls"
    if body[:1] == b"\x47" and (len(body) < 4 or body[188:189] in (b"", b"\x47")):
        return "mpegts"
    if any(
        x in ctype
        for x in (
            "audio/",
            "application/flv",
            "video/x-flv",
            "application/ogg",
            "icy-",
        )
    ):
        return "audio"
    if body[:3] == b"ID3" or body[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio"
    if "application/octet-stream" in ctype and (".m3u8" in url.lower() or ".mpd" in url.lower()):
        if "#extm3u" in lower or "<mpd" in lower:
            return "hls" if "#extm3u" in lower else "dash"
    return "unknown"


PASS_KINDS = {"hls", "dash", "mpegts", "audio"}


def http_get(
    url: str, headers: dict[str, str], timeout: float, limit: int = 16384
) -> tuple[int, str, bytes, str]:
    req = Request(url, headers=headers, method="GET")
    with urlopen(req, timeout=timeout, context=_ssl_context()) as resp:
        status = getattr(resp, "status", 200) or 200
        ctype = resp.headers.get("Content-Type", "")
        body = maybe_decompress(resp.read(limit))
        return status, ctype, body, resp.geturl()


def _follow(
    url: str, headers: dict[str, str], timeout: float, limit: int = 16384
) -> tuple[int, str, bytes, str] | str:
    """GET one part of a stream. On failure a short reason replaces the tuple."""
    try:
        return http_get(url, headers, timeout, limit)
    except HTTPError as exc:
        return f"http_{exc.code}"
    except Exception as exc:  # noqa: BLE001 - whatever stops us here stops the player too
        return type(exc).__name__


def _as_text(body: bytes) -> str:
    return maybe_decompress(body).decode("utf-8", errors="replace").lstrip("\ufeff").lstrip()


def _hls_uris(text: str) -> list[str]:
    """The URI lines of an HLS manifest: everything that is not a tag."""
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


# Key tags that name a DRM system. Plain AES-128 (no KEYFORMAT) plays fine in VLC.
HLS_DRM_RE = re.compile(r'#EXT-X-(?:SESSION-)?KEY:[^\n]*(SAMPLE-AES|KEYFORMAT="(com\.apple|urn:uuid))')


def hls_dead_reason(body: bytes, url: str, headers: dict[str, str], timeout: float) -> str:
    """Why an HLS manifest would not play, or '' when it would.

    A live manifest is no proof of life: a stale master still lists variants
    and segments that are long gone (Red Bull TV, Real Madrid TV), so follow it
    one variant and one segment deep.
    """
    text = _as_text(body)
    if HLS_DRM_RE.search(text):
        return "drm"
    if "#EXT-X-STREAM-INF" in text:
        variants = _hls_uris(text)
        if not variants:
            return "hls_no_variants"
        # A master may list a dozen renditions; give up only if two of them fail.
        reason: tuple[str, str] | str = "hls_no_variants"
        for variant in dict.fromkeys((variants[len(variants) // 2], variants[-1])):
            reason = _variant_dead_reason(urljoin(url, variant), headers, timeout)
            if isinstance(reason, tuple):
                break
        if not isinstance(reason, tuple):
            return reason
        text, url = reason
    media = re.search(r'#EXT-X-MAP:[^\n]*URI="([^"]+)"', text)
    if media:
        segment = media.group(1)
    else:
        uris = _hls_uris(text)
        if not uris:
            # Low-latency HLS offers no whole segment to try.
            return "" if "#EXT-X-PART" in text else "hls_no_segments"
        # The newest segment of a sliding live window is the one still served,
        # unless the read limit cut the last line short.
        segment = uris[-1] if text.endswith("\n") or len(uris) == 1 else uris[-2]
    return _media_dead_reason("hls_segment", urljoin(url, segment), headers, timeout)


def _variant_dead_reason(variant: str, headers: dict[str, str], timeout: float) -> tuple[str, str] | str:
    """Fetch one variant playlist; returns (text, final url), else the reason it failed."""
    # A long live window lists hundreds of segments: read the whole playlist.
    got = _follow(variant, headers, timeout, limit=1_000_000)
    if isinstance(got, str):
        return f"hls_variant_{got}"
    status, _ctype, vbody, vurl = got
    if status not in (200, 206):
        return f"hls_variant_http_{status}"
    text = _as_text(vbody)
    if "#extm3u" not in text[:2048].lower():
        return "hls_variant_not_hls"
    if HLS_DRM_RE.search(text):
        return "drm"
    return text, vurl or variant


def _media_dead_reason(label: str, url: str, headers: dict[str, str], timeout: float) -> str:
    """Check that a segment or media file is actually served."""
    got = _follow(url, {**headers, "Range": "bytes=0-"}, timeout)
    if isinstance(got, str):
        return f"{label}_{got}"
    status, _ctype, sbody, _surl = got
    if status not in (200, 206):
        return f"{label}_http_{status}"
    if not sbody:
        return f"{label}_empty"
    return ""


def dash_dead_reason(body: bytes, url: str, headers: dict[str, str], timeout: float) -> str:
    """Same question for an MPD; the first representation BaseURL is followed when there is one."""
    text = _as_text(body)
    if "<ContentProtection" in text:
        return "drm"
    base = re.search(r"<Representation[^>]*>.*?<BaseURL>([^<]+)</BaseURL>", text, re.S)
    if not base:
        return ""  # segment templates are left to the player
    return _media_dead_reason("dash_base", urljoin(url, base.group(1).strip()), headers, timeout)


def stream_dead_reason(
    kind: str, body: bytes, url: str, headers: dict[str, str], timeout: float
) -> str:
    if kind == "hls":
        return hls_dead_reason(body, url, headers, timeout)
    if kind == "dash":
        return dash_dead_reason(body, url, headers, timeout)
    return ""


def check_stream(ch: Channel, timeout: float) -> CheckResult:
    ch = ensure_rtp_player_headers(ch)
    headers = {
        "User-Agent": ch.headers.get("User-Agent", DEFAULT_UA),
        "Accept": PLAYER_ACCEPT,
        "Accept-Encoding": "identity",
        "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.5",
        "Connection": "close",
    }
    if "Origin" in ch.headers:
        headers["Origin"] = ch.headers["Origin"]
    if "Referer" in ch.headers:
        headers["Referer"] = ch.headers["Referer"]

    try:
        status, ctype, body, final_url = http_get(ch.url, headers, timeout)
    except HTTPError as exc:
        return CheckResult(False, f"http_{exc.code}", status=exc.code)
    except TimeoutError:
        return CheckResult(False, "timeout")
    except URLError as exc:
        reason = str(getattr(exc, "reason", exc))
        lowered = reason.lower()
        if "timed out" in lowered or "timeout" in lowered:
            return CheckResult(False, "timeout")
        if "ssl" in lowered or "certificate" in lowered:
            return CheckResult(False, f"ssl:{reason[:80]}")
        return CheckResult(False, f"network:{reason[:80]}")
    except Exception as exc:  # noqa: BLE001 - we want every probe failure logged
        return CheckResult(False, f"error:{type(exc).__name__}:{str(exc)[:80]}")

    if status not in (200, 206):
        return CheckResult(False, f"http_{status}", status=status, content_type=ctype)

    kind = classify_body(body, ctype, final_url or ch.url)
    if kind in PASS_KINDS:
        dead = stream_dead_reason(kind, body, final_url or ch.url, headers, timeout)
        if dead:
            return CheckResult(False, dead, status=status, content_type=ctype, kind=kind)
        return CheckResult(True, "ok", status=status, content_type=ctype, kind=kind)
    if kind == "html":
        return CheckResult(False, "html_body", status=status, content_type=ctype, kind=kind)
    return CheckResult(
        False,
        f"not_hls_dash:{ctype[:40] or 'no_content_type'}",
        status=status,
        content_type=ctype,
        kind=kind,
    )


def _result_score(ch: Channel, result: CheckResult) -> tuple:
    kind_rank = {"hls": 3, "dash": 2, "mpegts": 1, "audio": 1, "": 0}
    return (
        kind_rank.get(result.kind, 0),
        1 if ch.headers.get("User-Agent") else 0,
        0 if ch.kodi_props else 1,
        ch.priority,
        1 if ch.tvg_logo else 0,
        1 if "m3u8" in ch.url.lower() else 0,
        0 if "+variant" in ch.source else 1,
    )


def _fold_best(
    pairs: list[tuple[Channel, CheckResult]], key_fn
) -> list[tuple[Channel, CheckResult]]:
    best: dict[str, tuple[Channel, CheckResult]] = {}
    for ch, result in pairs:
        key = key_fn(ch)
        current = best.get(key)
        if current is None or _result_score(ch, result) > _result_score(*current):
            best[key] = (ch, result)
    return list(best.values())


def pick_best_per_channel(working: list[tuple[Channel, CheckResult]]) -> list[tuple[Channel, CheckResult]]:
    by_id = _fold_best(working, channel_key)
    return _fold_best(by_id, lambda ch: canonical_name(ch.name))


def write_m3u(path: Path, channels: list[tuple[Channel, CheckResult]]) -> None:
    grouped: dict[str, list[tuple[Channel, CheckResult]]] = {
        "Portugal TV": [],
        "Portugal Sports": [],
        "Portugal News": [],
        "Portugal Radio": [],
        "Portugal Beachcam": [],
    }
    for ch, result in channels:
        grouped.setdefault(classify_group(ch), []).append((ch, result))

    order = [
        "Portugal TV",
        "Portugal Sports",
        "Portugal News",
        "Portugal Radio",
        "Portugal Beachcam",
    ]
    lines = [
        f'#EXTM3U url-tvg="{EPG_URL}"',
        f"# Generated by build_portugal_playlist.py on {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        "# Free public official streams only. Not for premium or unauthorized restreams.",
        "",
    ]
    for group in order:
        items = grouped.get(group) or []
        items.sort(key=lambda pair: pair[0].name.casefold())
        if not items:
            continue
        lines.append(f"# {group}")
        for ch, _result in items:
            attr_parts = [f'group-title="{group}"']
            if ch.tvg_id:
                attr_parts.append(f'tvg-id="{ch.tvg_id.split("@", 1)[0]}"')
            if ch.tvg_logo:
                attr_parts.append(f'tvg-logo="{ch.tvg_logo}"')
            for key in ("tvg-chno", "tvg-language", "tvg-country"):
                if ch.extra_attrs.get(key):
                    attr_parts.append(f'{key}="{ch.extra_attrs[key]}"')
            ch = ensure_rtp_player_headers(ch)
            lines.append(f'#EXTINF:-1 {" ".join(attr_parts)},{ch.name}')
            for opt in vlc_opt_lines(ch):
                lines.append(opt)
            for prop in ch.kodi_props:
                lines.append(prop)
            lines.append(ch.url)
            lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def write_block_targets(stem: Path, targets: list[tuple[Channel, str]]) -> None:
    """Write the filter's piracy rejects as reachability-test targets.

    <stem>.tsv holds one rejected URL per line with its reason; <stem>.hosts is
    the bare host list that firewalls and DNS filters import. They are targets
    to test a firewall with, not a playlist.
    """
    rows = sorted(
        {
            (reason, ch.name.replace("\t", " "), urlparse(ch.url).hostname or "", ch.url.strip())
            for ch, reason in targets
        }
    )
    Path(f"{stem}.tsv").write_text(
        "\n".join(["reason\tname\thost\turl"] + ["\t".join(row) for row in rows]) + "\n",
        encoding="utf-8",
    )
    hosts = sorted({row[2] for row in rows if row[2]})
    Path(f"{stem}.hosts").write_text("\n".join(hosts) + "\n", encoding="utf-8")
    log(f"Block-test targets: {len(rows)} rejected URLs on {len(hosts)} hosts -> {stem}.tsv / {stem}.hosts")


def write_failures(path: Path, rows: list[tuple[Channel, CheckResult]]) -> None:
    lines = ["name\tsource\treason\turl"]
    rows_sorted = sorted(rows, key=lambda pair: (pair[1].reason, pair[0].name.casefold()))
    for ch, result in rows_sorted:
        lines.append(f"{ch.name}\t{ch.source}\t{result.reason}\t{ch.url}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def write_summary(
    path: Path,
    *,
    fetched: dict[str, int],
    kept: int,
    unique: int,
    tested: int,
    working: list[tuple[Channel, CheckResult]],
    failed: list[tuple[Channel, CheckResult]],
    elapsed: float,
) -> str:
    group_counts: dict[str, int] = {}
    for ch, _ in working:
        g = classify_group(ch)
        group_counts[g] = group_counts.get(g, 0) + 1
    fail_reasons: dict[str, int] = {}
    for _ch, result in failed:
        fail_reasons[result.reason] = fail_reasons.get(result.reason, 0) + 1

    working_keys = {channel_key(ch) for ch, _ in working} | {
        canonical_name(ch.name) for ch, _ in working
    }
    notable = []
    for ch, result in failed:
        if PREMIUM_RE.search(ch.name):
            continue
        if channel_key(ch) in working_keys or canonical_name(ch.name) in working_keys:
            continue
        notable.append((ch, result))
    notable.sort(
        key=lambda pair: (
            -pair[0].priority,
            pair[0].name.casefold(),
        )
    )

    lines = [
        "Portugal free IPTV playlist summary",
        f"Generated: {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}",
        f"Elapsed: {elapsed:.1f}s",
        "",
        "Sources fetched:",
    ]
    for src in SOURCES:
        lines.append(f"  - {src['name']}: {fetched.get(src['id'], 0)} entries")
    lines += [
        "",
        f"Kept after FTA / Portugal filter: {kept}",
        f"Unique stream URLs: {unique}",
        f"Tested: {tested}",
        f"Working: {len(working)}",
        f"Failed: {len(failed)}",
        "",
        "Working by group:",
    ]
    for group, count in group_counts.items():
        lines.append(f"  - {group}: {count}")
    lines += ["", "Failure reasons:"]
    for reason, count in sorted(fail_reasons.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"  - {reason}: {count}")
    lines += ["", "Top channels that failed:"]
    seen_names: set[str] = set()
    shown = 0
    for ch, result in notable:
        if ch.name in seen_names:
            continue
        seen_names.add(ch.name)
        lines.append(f"  - {ch.name} [{ch.source}] {result.reason}")
        shown += 1
        if shown >= 20:
            break
    text = "\n".join(lines) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return text


def probe_all(
    channels: list[Channel], timeout: float, concurrency: int
) -> tuple[list[tuple[Channel, CheckResult]], list[tuple[Channel, CheckResult]]]:
    working: list[tuple[Channel, CheckResult]] = []
    failed: list[tuple[Channel, CheckResult]] = []
    total = len(channels)
    done = 0
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {pool.submit(check_stream, ch, timeout): ch for ch in channels}
        for fut in as_completed(futures):
            ch = futures[fut]
            result = fut.result()
            done += 1
            if result.ok:
                working.append((ch, result))
                mark = "OK"
            else:
                failed.append((ch, result))
                mark = "FAIL"
            if done % 10 == 0 or done == total:
                log(f"  [{done}/{total}] {mark} {ch.name} ({result.reason})")
    working.sort(key=lambda pair: pair[0].name.casefold())
    failed.sort(key=lambda pair: pair[0].name.casefold())
    return working, failed


def published_urls(path: Path) -> set[str]:
    """Stream URLs of the playlist a previous build left behind."""
    if not path.exists():
        return set()
    text = path.read_text(encoding="utf-8")
    return {line.strip() for line in text.splitlines() if line.startswith(("http://", "https://"))}


def rtp_blackouts(
    failed: list[tuple[Channel, CheckResult]], published: set[str], chosen: set[str]
) -> list[tuple[Channel, CheckResult]]:
    """Published RTP addresses that RTP is currently refusing with HTTP 204.

    RTP's servers answer "204, retry" for hours while a channel is blacked out
    or off air, then serve the same address again. Dropping it would only lose
    the channel until the next refresh, so it keeps its place. Remove it from
    portugal.m3u to drop it for good.
    """
    kept: list[tuple[Channel, CheckResult]] = []
    for ch, result in failed:
        url = ch.url.strip()
        key = channel_key(ch)
        if url in published and key not in chosen and is_rtp_cdn(url) and result.reason == "http_204":
            chosen.add(key)
            kept.append((ch, result))
    return kept


def build(args: argparse.Namespace) -> int:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    started = time.time()

    fetched_counts: dict[str, int] = {}
    kept: list[Channel] = []
    skipped: dict[str, int] = {}
    block_targets: list[tuple[Channel, str]] = []

    for src in SOURCES:
        dest = CACHE_DIR / f"{src['id']}.m3u"
        log(f"Fetching {src['name']}...")
        try:
            text = fetch_text(src["url"], dest, timeout=30)
        except Exception as exc:  # noqa: BLE001
            log(f"  FAILED to fetch {src['name']}: {exc}")
            fetched_counts[src["id"]] = 0
            continue
        parsed = parse_m3u(text, src["id"], src["priority"])
        fetched_counts[src["id"]] = len(parsed)
        log(f"  {len(parsed)} entries")
        for ch in parsed:
            ok, reason = keep_channel(ch, src["id"], args.include_beachcams, args.include_radio)
            if ok:
                if normalize_id(ch.tvg_id) == "fifaplus.uk":
                    ch = replace(ch, name="FIFA+ Português")
                kept.append(ch)
            else:
                skipped[reason] = skipped.get(reason, 0) + 1
                if reason in BLOCK_TARGET_REASONS:
                    block_targets.append((ch, reason))

    unique = [
        ensure_rtp_player_headers(ch) for ch in expand_official_variants(merge_by_url(kept))
    ]
    log(f"Kept {len(kept)} FTA/Portugal entries, {len(unique)} unique URLs")
    if skipped:
        log("Filter skips: " + ", ".join(f"{k}={v}" for k, v in sorted(skipped.items())))
    write_block_targets(OUTPUT_DIR / "block_targets", block_targets)

    log(f"Testing {len(unique)} streams (timeout={args.timeout}s, concurrency={args.concurrency})...")
    working, failed = probe_all(unique, timeout=args.timeout, concurrency=args.concurrency)
    selected = pick_best_per_channel(working)
    dropped_alts = len(working) - len(selected)
    if dropped_alts:
        log(f"Dropped {dropped_alts} duplicate working URL(s) for the same channel")
    blacked_out = rtp_blackouts(
        failed, published_urls(ROOT / "portugal.m3u"), {channel_key(ch) for ch, _ in selected}
    )
    if blacked_out:
        log("RTP is refusing these right now; kept from the previous playlist: "
            + ", ".join(ch.name for ch, _ in blacked_out))
    selected.extend(blacked_out)

    playlist_path = OUTPUT_DIR / "portugal.m3u"
    failures_path = OUTPUT_DIR / "failures.log"
    summary_path = OUTPUT_DIR / "summary.txt"
    write_m3u(playlist_path, selected)
    playlist_text = playlist_path.read_text(encoding="utf-8")
    (ROOT / "portugal.m3u").write_text(playlist_text, encoding="utf-8")
    (ROOT / "index.m3u").write_text(playlist_text, encoding="utf-8")
    write_failures(failures_path, failed)
    summary = write_summary(
        summary_path,
        fetched=fetched_counts,
        kept=len(kept),
        unique=len(unique),
        tested=len(unique),
        working=selected,
        failed=failed,
        elapsed=time.time() - started,
    )
    meta = {
        "playlist": str(playlist_path),
        "working": len(selected),
        "rtp_blackouts_kept": len(blacked_out),
        "failed": len(failed),
        "unique": len(unique),
    }
    (OUTPUT_DIR / "run.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    log("")
    log(summary)
    log(f"Wrote {playlist_path}")
    log(f"Wrote {failures_path}")
    log(f"Wrote {summary_path}")
    log(f"Published copy: {ROOT / 'index.m3u'}")
    return 0 if selected else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Build a cleaned Portugal FTA IPTV playlist")
    p.add_argument("--timeout", type=float, default=9.0, help="Per-stream GET timeout in seconds")
    p.add_argument("--concurrency", type=int, default=16, help="Parallel stream checks")
    p.add_argument(
        "--include-beachcams",
        action="store_true",
        help="Include M3UPT beach webcam streams",
    )
    p.add_argument(
        "--include-radio",
        action="store_true",
        help="Include radio streams (omitted by default)",
    )
    return p.parse_args(argv)


def main() -> int:
    return build(parse_args())


if __name__ == "__main__":
    sys.exit(main())
