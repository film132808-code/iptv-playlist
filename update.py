#!/usr/bin/env python3
"""
Daily IPTV playlist updater.

- channels.json is the fixed template: channel names and categories
  never change on their own; within every category channels are kept
  in A-Z order by name (symbols/numbers first), and new channels must
  be inserted in that A-Z position. Entertainment and Movies have two
  parts: Bangla channels first (A-Z), then the rest (A-Z).
- Stream links come from iptv-org's public free-to-air index,
  official_sources.m3u (hand-verified official streams),
  manual_sources.m3u (links the repo owner adds by hand; checked
  every run, highest priority) and an optional local
  custom_sources.m3u (git-ignored, never published).
- Every candidate link is checked. If a channel's link is dead and a
  working alternative for the same channel exists, the working one is
  used. Channels with no legitimate working source stay in the
  template and in report.json, and are added automatically if a
  source appears later.
"""
import argparse, json, re, sys, unicodedata, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
INDEX_URL = "https://iptv-org.github.io/iptv/index.m3u"
UA = {"User-Agent": "Mozilla/5.0 (compatible; PlaylistUpdater/1.0)"}

def norm(s):
    s = re.sub(r"\(.*?\)|\[.*?\]", "", s or "")
    s = "".join(c for c in unicodedata.normalize("NFKD", s)
                if not unicodedata.combining(c))
    # drop quality tags, flag emoji / symbols, keep letters+digits
    s = re.sub(r"\b(hd|sd|fhd|uhd|4k)\b", "", s.lower())
    return re.sub(r"[^a-z0-9]", "", s)

def sort_key(name):
    """A-Z order within a category: symbols/numbers first, then
    letters, case-insensitive, flags/emoji ignored."""
    s = unicodedata.normalize("NFKD", name or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    s = re.sub(r"^[^\w&]+", "", s)
    s = re.sub(r"[^\w\s&!'\-.]", " ", s)
    s = re.sub(r"\s+", " ", s).strip().replace("&", "\x00")
    return tuple((0, int(p), "") if p.isdigit() else (1, 0, p)
                 for p in re.split(r"(\d+)", s))

# Entertainment and Movies only: Bangla channels sit first (A-Z),
# then the remaining channels (A-Z). Every other category is a
# single A-Z run. This set is the owner's original Bangla block in
# those two groups, plus later Bengali additions (Tolly TV,
# Cine Jomjomat); the name/flag check below also catches future
# Bangla additions in these groups.
BANGLA_FIRST = {
    "🎭 Entertainment": {
        "Aakaash Aath (576p) 🇮🇳", "Ananda TV (720p) 🇧🇩",
        "Asian TV 🇧🇩", "ATN Bangla (720p) 🇧🇩", "ATN Bangla UK 🇧🇩",
        "Bangla TV 🇧🇩", "Bangla Vision (720p) 🇧🇩", "Bijoy TV",
        "Boishakhi TV 🇧🇩", "BTV Chattogram 🇧🇩", "BTV National 🇧🇩",
        "Channel 1", "Channel 9 🇧🇩", "Channel I 🇧🇩",
        "Channel S (Bangladesh) (720p) 🇧🇩", "Colors Bangla 🇮🇳",
        "DD Bangla (576p) 🇮🇳", "Deepto TV 🇧🇩", "Desh TV 🇧🇩",
        "Deshi TV (720p) 🇧🇩", "Ekushey TV (480p) 🇧🇩",
        "Enterr 10 Bangla (720p) 🇮🇳", "Gazi TV (720p) 🇧🇩",
        "Global TV 🇧🇩", "Jalsha Bangla BD",
        "Khushboo Bangla (720p) 🇮🇳", "Maasranga HD BD",
        "Mohona TV 🇧🇩", "My TV (Bangladesh) (480p) 🇧🇩",
        "Nagorik TV 🇧🇩", "Nexus TV (576p) 🇧🇩",
        "NTV (Bangladesh) (720p) 🇧🇩", "NTV Europe 🇧🇩",
        "R Plus (1080p) 🇮🇳", "Rajdhani TV (1080p) 🇧🇩",
        "RTV (Bangladesh) (720p) 🇧🇩", "Rupasi Bangla (720p) 🇮🇳",
        "SA TV", "Star Jalsha HD (720p) 🇮🇳",
        "Sony Aath (1080p) 🇮🇳", "Sun Bangla 🇮🇳",
        "Zee Bangla HD (720p) 🇮🇳",
    },
    "🎬 Movies": {
        "Amar Bangla 🇮🇳", "Amar Bangla Digital 🇮🇳", "Ananda TV",
        "B Prime Bangla 🇮🇳", "Bangla Plus 🇮🇳", "Movie Bangla 🇧🇩",
        "R Plus Gold (1080p) 🇮🇳", "Sonar Bangla (360p) 🇮🇳",
        "ZB Cinema (1080p) 🇮🇳", "Cine Jomjomat (1080p) 🇮🇳",
        "Tolly TV (1080p) 🇮🇳",
    },
}

def bangla_part(channel):
    """0 for the Bangla block of Entertainment/Movies, else 1."""
    names = BANGLA_FIRST.get(channel["group"])
    if names is None:
        return 0
    name = channel["name"]
    if (name in names or "bangla" in name.casefold()
            or "🇧🇩" in name or "(bangladesh)" in name.casefold()):
        return 0
    return 1

def norm_id(s):
    # "Channel9.bd@SD" and "channel9.bd" are the same channel
    return re.sub(r"@.*$", "", (s or "").strip()).lower()

def country_of(tvg_id):
    # country code is the suffix after the last dot: "Channel9.bd" -> "bd"
    base = norm_id(tvg_id)
    return base.rsplit(".", 1)[-1] if "." in base else ""

def fetch(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "ignore")

def parse(text):
    entries, lines = [], text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("#EXTINF"):
            url = next((l.strip() for l in lines[i + 1:i + 4]
                        if l.strip() and not l.startswith("#")), None)
            if not url:
                continue
            attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', line))
            entries.append({
                "name": line.rsplit(",", 1)[-1].strip(),
                "tvg_id": attrs.get("tvg-id", ""),
                "logo": attrs.get("tvg-logo", ""),
                "url": url,
            })
    return entries

def _get(url, limit=65536, range_bytes=None):
    headers = dict(UA)
    if range_bytes:
        headers["Range"] = f"bytes=0-{range_bytes - 1}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=8) as r:
        if r.status not in (200, 206):
            return None
        return r.read(limit)

def alive(url):
    """A stream is working only if real media data comes back.

    For HLS this follows the master playlist to a variant and then
    downloads the start of an actual video segment, so a manifest
    that loads but whose segments are dead does not count.
    """
    try:
        if ".m3u8" not in url.split("?")[0]:
            head = _get(url, 4096, range_bytes=4096)
            return bool(head) and b"<html" not in head[:512].lower()
        manifest = _get(url)
        if not manifest or b"#EXTM3U" not in manifest[:512]:
            return False
        text = manifest.decode("utf-8", "ignore")
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        # master playlist -> follow the first variant
        if "#EXT-X-STREAM-INF" in text:
            variant = next((l for l in lines if not l.startswith("#")), None)
            if not variant:
                return False
            url = urllib.parse.urljoin(url, variant)
            manifest = _get(url)
            if not manifest or b"#EXTM3U" not in manifest[:512]:
                return False
            lines = [l.strip() for l in
                     manifest.decode("utf-8", "ignore").splitlines()
                     if l.strip()]
        segment = next((l for l in lines if not l.startswith("#")), None)
        if not segment:
            return False
        data = _get(urllib.parse.urljoin(url, segment),
                    8192, range_bytes=8192)
        return bool(data) and b"<html" not in data[:512].lower()
    except Exception:
        return False

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-check", action="store_true")
    args = ap.parse_args()

    template = json.loads((HERE / "channels.json").read_text())["channels"]
    # Keep category order, sort A-Z by name inside every category
    # (Entertainment/Movies: Bangla block first, then the rest),
    # so a newly added channel can never break the serial.
    cat_order = {g: i for i, g in
                 enumerate(dict.fromkeys(c["group"] for c in template))}
    template.sort(key=lambda c: (cat_order[c["group"]],
                                 bangla_part(c),
                                 sort_key(c["name"])))

    # Sources come from sources.json: each entry is either a full
    # "url" or a GitHub "repo" + "path" (optional "branch").
    # Only add sources you have the right to redistribute, e.g.
    # broadcasters' public free-to-air playlists such as iptv-org.
    pool = []
    sources_file = HERE / "sources.json"
    entries = []
    if sources_file.exists():
        entries = json.loads(sources_file.read_text()).get("sources", [])
    if not entries:
        entries = [{"name": "iptv-org", "url": INDEX_URL}]
    for entry in entries:
        url = entry.get("url")
        if not url and entry.get("repo") and entry.get("path"):
            branch = entry.get("branch", "main")
            url = ("https://raw.githubusercontent.com/"
                   f"{entry['repo']}/{branch}/{entry['path']}")
        if not url:
            continue
        try:
            got = parse(fetch(url))
            print(f"source {entry.get('name', url)}: {len(got)}")
            pool += got
        except Exception as e:
            print(f"source {entry.get('name', url)}: FAILED ({e})")

    # Priority order for candidate links (first working one wins):
    #   1. manual_sources.m3u  - links the repo owner added by hand
    #   2. official_sources.m3u - hand-verified official streams
    #   3. sources.json playlists (iptv-org public streams)
    #   4. custom_sources.m3u  - local only, git-ignored
    # Manual links are authoritative: the owner added them because
    # they play on their network. A check from a foreign server
    # failing (geo-block / BDIX) must not replace a manual link
    # with a public alternative that may not play for the owner.
    # Among manual links for one channel, a working one wins;
    # if none responds, the first manual link is kept.
    front = []
    for fname in ("manual_sources.m3u", "official_sources.m3u"):
        f = HERE / fname
        if f.exists():
            got = parse(f.read_text(errors="ignore"))
            print(f"{fname}: {len(got)}")
            if fname == "manual_sources.m3u":
                for e in got:
                    e["manual"] = True
            front += got
    pool = front + pool

    custom = HERE / "custom_sources.m3u"
    if custom.exists():
        pool += parse(custom.read_text(errors="ignore"))

    # Curated logos for channels whose sources carry none
    # (verified broadcaster logos, plus name badges in logos/).
    logo_map = {}
    logos_file = HERE / "logos.json"
    if logos_file.exists():
        logo_map = json.loads(logos_file.read_text())

    by_name, by_id = {}, {}
    logo_by_id, logo_by_name = {}, {}
    for e in pool:
        by_name.setdefault(norm(e["name"]), []).append(e)
        if e["tvg_id"]:
            by_id.setdefault(norm_id(e["tvg_id"]), []).append(e)
        if e.get("logo"):
            if e["tvg_id"]:
                logo_by_id.setdefault(norm_id(e["tvg_id"]), e["logo"])
            key = (norm(e["name"]), country_of(e["tvg_id"]))
            logo_by_name.setdefault(key, e["logo"])

    # candidate URLs per template channel (deduped, order preserved).
    # tvg-id matches come first. Name-only matches are accepted only
    # when the country agrees (or is unknown on one side), so e.g.
    # Bangladesh's Channel 9 never gets Australia's Channel 9 stream.
    jobs = []
    for ch in template:
        want_country = country_of(ch.get("tvg_id") or "")
        name_matches = [
            e for e in by_name.get(norm(ch["name"]), [])
            if not want_country or not country_of(e["tvg_id"])
            or country_of(e["tvg_id"]) == want_country
        ]
        cands, seen = [], set()
        for e in by_id.get(norm_id(ch.get("tvg_id") or ""), []) + name_matches:
            if e["url"] not in seen:
                seen.add(e["url"]); cands.append(e)
        jobs.append((ch, cands))

    # check every unique candidate once
    urls = list({e["url"] for _, c in jobs for e in c})
    status = {}
    if args.no_check:
        status = {u: True for u in urls}
    else:
        with ThreadPoolExecutor(max_workers=40) as ex:
            for u, ok in zip(urls, ex.map(alive, urls)):
                status[u] = ok

    out, report = ["#EXTM3U"], {"total_template": len(template),
                                "included": 0, "working": 0,
                                "dead_kept": [], "no_source": []}
    for ch, cands in jobs:
        if not cands:
            report["no_source"].append(ch["name"]); continue
        manual = [e for e in cands if e.get("manual")]
        usable = manual or cands
        pick = next((e for e in usable if status.get(e["url"])), None)
        if pick is None:
            pick = usable[0]
            report["dead_kept"].append(ch["name"])
        else:
            report["working"] += 1
        logo = (ch.get("logo") or logo_map.get(ch["name"], "")
                or pick.get("logo", "")
                or logo_by_id.get(norm_id(ch.get("tvg_id") or ""), "")
                or logo_by_name.get(
                    (norm(ch["name"]),
                     country_of(ch.get("tvg_id") or "")), "")
                or next((e["logo"] for e in cands if e.get("logo")), ""))
        tvg = ch.get("tvg_id") or pick.get("tvg_id", "")
        out.append(f'#EXTINF:-1 tvg-id="{tvg}" tvg-logo="{logo}" '
                   f'group-title="{ch["group"]}",{ch["name"]}')
        out.append(pick["url"])
        report["included"] += 1

    # Safety net: if this build lost more than 15% of the channels
    # the previous build had (source or network outage), keep the
    # old playlist instead of publishing a broken one.
    previous = HERE / "report.json"
    if previous.exists() and not args.no_check:
        try:
            old_included = json.loads(previous.read_text()).get("included", 0)
        except Exception:
            old_included = 0
        if old_included and report["included"] < old_included * 0.85:
            print(f"ABORT: channels {old_included} -> {report['included']} "
                  "(>15% loss), keeping previous playlist",
                  file=sys.stderr)
            sys.exit(1)

    (HERE / "playlist.m3u").write_text("\n".join(out) + "\n")
    (HERE / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({k: (len(v) if isinstance(v, list) else v)
                      for k, v in report.items()}, indent=2))

if __name__ == "__main__":
    main()
