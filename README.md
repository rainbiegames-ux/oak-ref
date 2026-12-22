# Portugal free IPTV playlist

Reusable builder for a cleaned, health-checked M3U of **free public Portugal** TV, news, and sports streams. Radio stations are omitted by default (pass `--include-radio`).

Sources (re-fetched on every run):

- [M3UPT](https://raw.githubusercontent.com/LITUATUI/M3UPT/main/M3U/M3UPT.m3u) — official public Portuguese streams
- [Free-TV Portugal](https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/playlist_portugal.m3u8)
- [iptv-org `pt.m3u`](https://iptv-org.github.io/iptv/countries/pt.m3u)
- [DearBulut Portuguese](https://dearbulut.github.io/iptv/playlists/language/por.m3u) — Portugal-tagged entries only

The script **does not** keep premium brands (Sport TV, AXN, Disney, Star, etc.) or typical unauthorized restreams (raw IPs, dyndns, Xtream-style `/play/a…` URLs). VOD dumps and beach webcams from M3UPT are skipped unless you pass `--include-beachcams`.

## Refresh the list

Python 3.10+ (standard library only):

```bash
python build_portugal_playlist.py
```

Options:

```bash
python build_portugal_playlist.py --timeout 9 --concurrency 16
python build_portugal_playlist.py --include-beachcams
python build_portugal_playlist.py --include-radio
```

## Output

| File | What it is |
| --- | --- |
| `output/portugal.m3u` → `portugal.m3u`, `index.m3u` | Working Portugal streams only (`#EXTM3U`, `tvg-id`, `tvg-logo`, groups) |
| `output/failures.log` | Channels that failed, with reason |
| `output/summary.txt` | Counts and top failures |
| `cache/` | Last fetched source playlists |

The playlist is Portugal only. The Portuguese-language lists out there (iptv-org's `languages/por.m3u` and its mirrors) add no Portugal channel: their Portugal-tagged entries are already covered by the sources above, and the rest is mostly Brazil. Encrypted feeds (anything carrying a DRM key) are never published.

Stream checks use a real **GET** (not HEAD) with an 8–10s timeout and require HLS (`#EXTM3U` / `.m3u8`), DASH (`MPD`), MPEG-TS, or a valid audio stream. A live manifest is not proof of life, so HLS is followed one variant playlist and one segment deep (DASH to its first media file): a stale manifest whose streams are gone does not count as working, and DRM-encrypted feeds are rejected. RTP's servers answer `204` for hours at a time when a channel is blacked out or off air, so an RTP address that was in the previous playlist keeps its place through that; remove it from `portugal.m3u` to drop it for good.

## Firewall test

Every run also writes out the streams the filter rejected as piracy (paid-channel restreams and unauthorized restreams). They never enter a playlist; they are targets for testing a firewall that is meant to block them.

| File | What it is |
| --- | --- |
| `output/block_targets.tsv` | Rejected URLs with reason, name and host |
| `output/block_hosts.txt` | The same hosts, one per line, for firewall / DNS-filter import |

They come only from what the filter rejects in the sources above; nothing is added from elsewhere, and whether they still stream is never checked — a block test does not need that.

`firewall_test.py` measures what a firewall does with them, using the legitimate playlist as the control:

```bash
python firewall_test.py scan --targets output/block_targets.tsv --out piracy-inside.json
python firewall_test.py scan --playlist index.m3u --out legit-inside.json
# repeat both commands from outside the firewall (for example on a phone hotspot) with *-outside.json names
python firewall_test.py compare --piracy piracy-inside.json piracy-outside.json --legit legit-inside.json legit-outside.json
```

A pirate target counts as blocked only if it answers from outside and not from inside, and the report says which layer stopped it (DNS, TCP, TLS). Targets that are dead from outside too carry no verdict. Any legitimate stream that stops answering from inside is a false positive.

## VLC

**Local file:** Media → Open File → `portugal.m3u` or `index.m3u` (this folder), or `output/portugal.m3u`.

**Network stream on your LAN:** host the file with **Threadfin** on Unraid (Apps → Threadfin), add this playlist, then paste Threadfin’s M3U URL into Media → Open Network Stream.

RTP live HLS (`streaming-live.rtp.pt`) returns HTTP 204 to VLC’s built-in User-Agent. Playlist entries include `#EXTVLCOPT:http-user-agent` with a Firefox string. VLC sends these values verbatim, so they must stay unquoted, and VLC keeps the options captured when an item was first added — after regenerating the playlist, clear VLC’s playlist view and open the file again. If RTP still fails, set the user agent globally: Tools → Preferences → Show settings: All → Input / Codecs → HTTP(S) → User agent → `Mozilla/5.0 (X11; Linux x86_64; rv:162.0) Gecko/20100101 Firefox/162.0` → Save, then Media → Open Network Stream again (or restart VLC).

**Sports:** Canal 11 (FPF), Porto Canal, FIFA+ Português, and Fuel TV are official free streams. **Benfica TV, Sporting TV, Sport TV, and DAZN are pay-TV** — there is no public HLS, and pirate restreams are not added. Benfica TV is sold only by the club itself (its BTV online subscription) and by the Portuguese operators; Liga Portugal / BTV matches need one of those. Some Taça and Seleção games air on RTP.

Some RTP/SIC/TVI streams are geo-restricted to Portugal. SIC’s main `sic.live.impresa.pt` feed often returns 403 from outside PT; SIC Alta Definição is included when it passes.

Every free official Portuguese stream is already in the list; the three source lists were checked channel by channel against the iptv-org channel register. A channel that is absent is absent for a reason: it is paid (Benfica TV, Sport TV, Sporting TV, DAZN), locked to Portuguese IPs (SIC and SIC Notícias answer 403 to every request from abroad), delivered only through YouTube (most local channels, which an M3U playlist cannot play), or unavailable at the source (RTP Memória answers 204 and Fama TV's server returns 500, from the links on their own websites).

This playlist is a text index of **free public official streams** only. It is not a restream host.

**Publishing:** `git push` this repo's `main` to `github.com/rainbiegames-ux/oak-ref`. The raw URL served to players is `.../oak-ref/main/index.m3u`, a copy of `portugal.m3u` written by the build.
