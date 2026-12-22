# Portugal free IPTV playlist

Reusable builder for a cleaned, health-checked M3U of **free public Portugal** TV, news, and radio streams.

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
```

## Output

| File | What it is |
| --- | --- |
| `output/portugal.m3u` | Working streams only (`#EXTM3U`, `tvg-id`, `tvg-logo`, groups) |
| `output/failures.log` | Channels that failed, with reason |
| `output/summary.txt` | Counts and top failures |
| `cache/` | Last fetched source playlists |

Stream checks use a real **GET** (not HEAD), 8–10s timeout, and require HLS (`#EXTM3U` / `.m3u8`), DASH (`MPD`), MPEG-TS, or a valid audio stream.

## VLC (Open Network Stream)

Paste this URL:

```
https://raw.githubusercontent.com/batalabs/portugal-fta-playlist/main/portugal.m3u
```

GitHub Pages (same file):

```
https://batalabs.github.io/portugal-fta-playlist/portugal.m3u
```

Some RTP/SIC/TVI streams are geo-restricted to Portugal. SIC’s main `sic.live.impresa.pt` feed often returns 403 from outside PT; SIC Alta Definição is included when it passes.

This playlist is a text index of **free public official streams** only. It is not a restream host.
