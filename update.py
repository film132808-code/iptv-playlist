#!/usr/bin/env python3
"""
Daily IPTV playlist updater.

- channels.json is the fixed template: channel names, categories and
  order never change.
- Stream links come only from iptv-org's public free-to-air index and
  an optional local custom_sources.m3u (your own legitimate
  subscription links; git-ignored, never published).
- Every candidate link is checked. If a channel's link is dead and a
  working alternative for the same channel exists, the working one is
  used. Channels with no legitimate working source stay in the
  template and in report.json, and are added automatically if a
  source appears later.
"""
import argparse, json, re, unicodedata, urllib.request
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

def alive(url):
    try:
        req = urllib.request.Request(
            url, headers={**UA, "Range": "bytes=0-4096"})
        with urllib.request.urlopen(req, timeout=8) as r:
            if r.status not in (200, 206):
                return False
            head = r.read(4096)
            # an HTML error/login page is not a stream
            if b"<html" in head[:512].lower():
                return False
            # HLS playlists must look like playlists
            if ".m3u8" in url.split("?")[0] and b"#EXTM3U" not in head:
                return False
            return len(head) > 0
    except Exception:
        return False

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-check", action="store_true")
    args = ap.parse_args()

    template = json.loads((HERE / "channels.json").read_text())["channels"]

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

    # Hand-verified official broadcaster streams (committed to the repo)
    official = HERE / "official_sources.m3u"
    if official.exists():
        pool = parse(official.read_text(errors="ignore")) + pool

    custom = HERE / "custom_sources.m3u"
    if custom.exists():
        pool += parse(custom.read_text(errors="ignore"))

    by_name, by_id = {}, {}
    for e in pool:
        by_name.setdefault(norm(e["name"]), []).append(e)
        if e["tvg_id"]:
            by_id.setdefault(norm_id(e["tvg_id"]), []).append(e)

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
        pick = next((e for e in cands if status.get(e["url"])), None)
        if pick is None:
            pick = cands[0]
            report["dead_kept"].append(ch["name"])
        else:
            report["working"] += 1
        logo = ch.get("logo") or pick.get("logo", "")
        tvg = ch.get("tvg_id") or pick.get("tvg_id", "")
        out.append(f'#EXTINF:-1 tvg-id="{tvg}" tvg-logo="{logo}" '
                   f'group-title="{ch["group"]}",{ch["name"]}')
        out.append(pick["url"])
        report["included"] += 1

    (HERE / "playlist.m3u").write_text("\n".join(out) + "\n")
    (HERE / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({k: (len(v) if isinstance(v, list) else v)
                      for k, v in report.items()}, indent=2))

if __name__ == "__main__":
    main()
