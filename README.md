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
| `output/portugal.m3u` | Working streams only (`#EXTM3U`, `tvg-id`, `tvg-logo`, groups) |
| `output/failures.log` | Channels that failed, with reason |
| `output/summary.txt` | Counts and top failures |
| `cache/` | Last fetched source playlists |

Stream checks use a real **GET** (not HEAD), 8–10s timeout, and require HLS (`#EXTM3U` / `.m3u8`), DASH (`MPD`), MPEG-TS, or a valid audio stream.

## VLC

**Local file:** Media → Open File → `portugal.m3u` (this folder) or `output/portugal.m3u`.

**Network stream on your LAN:** host the file with **Threadfin** on Unraid (Apps → Threadfin), add this playlist, then paste Threadfin’s M3U URL into Media → Open Network Stream.

RTP live HLS (`streaming-live.rtp.pt`) returns HTTP 204 to VLC’s built-in User-Agent. Playlist entries include `#EXTVLCOPT:http-user-agent` with a Firefox string. VLC sends these values verbatim, so they must stay unquoted, and VLC keeps the options captured when an item was first added — after regenerating the playlist, clear VLC’s playlist view and open the file again. If RTP still fails, set the user agent globally: Tools → Preferences → Show settings: All → Input / Codecs → HTTP(S) → User agent → `Mozilla/5.0 (X11; Linux x86_64; rv:162.0) Gecko/20100101 Firefox/162.0` → Save, then Media → Open Network Stream again (or restart VLC).

**Sports:** Canal 11 (FPF), Porto Canal, FIFA+ Português, and Fuel TV are official free streams. **Benfica TV, Sporting TV, Sport TV, and DAZN are pay-TV** — there is no public HLS, and pirate restreams are not added. Liga Portugal / BTV matches need a BTV or operator subscription. Some Taça and Seleção games air on RTP.

Some RTP/SIC/TVI streams are geo-restricted to Portugal. SIC’s main `sic.live.impresa.pt` feed often returns 403 from outside PT; SIC Alta Definição is included when it passes.

This playlist is a text index of **free public official streams** only. It is not a restream host.

**Publishing:** `git push` this repo's `main` to `github.com/rainbiegames-ux/oak-ref`. The raw URL served to players (`.../oak-ref/main/index.m3u`) is `index.m3u`, a copy of `portugal.m3u` written by the build.
