#!/usr/bin/env python3
"""Download music from YouTube Music into a local library.

Library layout (same as ~/music):
    <Artist>/<Year> - <Album>/NN - <Title>.mp3
    <Artist>/<Year> - <Single> (Single)/NN - <Title>.mp3
    <Artist>/<Year> - <Album>/cover.jpg

The year is the year of the first release. If an artist has more than one release
in a year, the folders of that year get the full date: "2010-01-03 - <Album>".

Metadata comes from ytmusicapi. Audio comes from yt-dlp.
Lyrics come from LRCLIB (synced) or YouTube Music (plain).
The album sort tag comes from the first release date in MusicBrainz.
For files that already exist, the script only adds missing tags, cover, and lyrics.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shlex
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yt_dlp
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK, TSOA, TXXX,
                         USLT, ID3NoHeaderError)
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from ytmusicapi import YTMusic

CODECS = ("mp3", "opus", "m4a")
# For opus and m4a, take a stream in the same codec, so ffmpeg only copies it.
# With Premium cookies, YouTube Music has Opus 774 and AAC 141 (both about 256 kbps).
FORMATS = {
    "mp3": "bestaudio/best",
    "opus": "bestaudio[acodec=opus]/bestaudio/best",
    "m4a": "bestaudio[ext=m4a]/bestaudio/best",
}
AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".opus", ".ogg"}
COVER_NAMES = ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "front.jpg")
COVER_SIZE = 1200
NO_ALBUM = "Без альбома"
USER_AGENT = "ytmd/1.0 (personal music library tool)"
# Album-level tags. New files copy them from other files in the same folder.
ALBUM_KEYS = ("album", "albumartist", "date", "genre", "albumsort", "mb_releasegroupid")
TAG_KEYS = ("title", "artist", "album", "albumartist", "date", "tracknumber", "genre",
            "albumsort", "mb_releasegroupid")
MB_API = "https://musicbrainz.org/ws/2"
MB_INTERVAL = 1.1  # MusicBrainz allows one request per second
LRCLIB_INTERVAL = 1.0  # seconds between LRCLIB requests
MB_MAX_RELEASE_PAGES = 10  # pages of 100 releases to compare track lengths


# Zero-width spaces, joiners, direction marks, BOM, and soft hyphens. YouTube Music
# titles sometimes contain them. They are not visible, but they break search.
INVISIBLE = re.compile("[\u00ad\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]")


def fix_mojibake(text: str) -> str:
    """'‚Ä¶Fog‚Ä¶' -> '…Fog…'. Repair UTF-8 text that was decoded as Mac Roman or cp1252.

    Normal text does not change: Cyrillic text cannot be encoded to these code pages,
    and normal Latin text with accents is not valid UTF-8 after the encoding.
    """
    if text.isascii():
        return text
    for codepage in ("mac_roman", "cp1252"):
        try:
            fixed = text.encode(codepage).decode("utf-8")
        except UnicodeError:
            continue
        if fixed != text:
            return fixed
    return text


def clean_text(text: str) -> str:
    """Repair mojibake and remove invisible characters."""
    return INVISIBLE.sub("", fix_mojibake(text))


@dataclass
class Track:
    video_id: str
    title: str
    artists: list[str]
    number: int | None = None
    duration: int | None = None

    def __post_init__(self):
        self.title = clean_text(self.title)
        self.artists = [clean_text(a) for a in self.artists]


@dataclass
class Release:
    title: str
    artist: str
    year: str | None
    cover_url: str | None
    tracks: list[Track] = field(default_factory=list)
    kind: str = "Album"
    browse_id: str | None = None
    total: int | None = None  # track count of the full release
    sort: str | None = None  # album sort tag: "YYYY-MM-DD Title"
    mb_genre: str | None = None  # genre from MusicBrainz
    mb_id: str | None = None  # MusicBrainz release group ID

    def __post_init__(self):
        self.title = clean_text(self.title)
        self.artist = clean_text(self.artist)


def _use_color(stream) -> bool:
    """Color only a terminal. NO_COLOR disables color, FORCE_COLOR enables it."""
    if os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return stream.isatty() and os.environ.get("TERM") != "dumb"


class Style:
    """ANSI styles. Each method returns plain text when color is off."""

    CODES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33",
             "blue": "34", "magenta": "35", "cyan": "36"}

    def __init__(self, enabled: bool):
        self.enabled = enabled

    def __call__(self, text: str, *styles: str) -> str:
        if not self.enabled or not styles:
            return text
        codes = ";".join(self.CODES[s] for s in styles)
        return f"\033[{codes}m{text}\033[0m"


OUT = Style(_use_color(sys.stdout))
ERR = Style(_use_color(sys.stderr))


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- URL parsing


def classify(url: str) -> tuple[str, str]:
    """Return (kind, id) for a YouTube Music URL."""
    parsed = urlparse(url.strip())
    query = parse_qs(parsed.query)
    path = parsed.path.rstrip("/")

    if m := re.fullmatch(r"/(?:channel|browse)/(UC[\w-]+)", path):
        return "artist", m.group(1)
    if m := re.fullmatch(r"/browse/(MPREb_[\w-]+)", path):
        return "album", m.group(1)
    if m := re.fullmatch(r"/(@[^/]+)", path):
        return "handle", m.group(1)
    if path == "/watch" and "v" in query:
        return "track", query["v"][0]
    if "list" in query:
        list_id = query["list"][0]
        if list_id.startswith("OLAK5uy_"):
            return "album_playlist", list_id
        return "playlist", list_id
    if parsed.netloc.endswith("youtu.be") and path:
        return "track", path.lstrip("/")
    raise ValueError(f"Unsupported URL: {url}")


def resolve_handle(yt: YTMusic, handle: str) -> tuple[str, str]:
    """Return (kind, id) for a channel handle such as '@Artist'."""
    # ytmusicapi has no public method for this. YouTube Music resolves
    # only its own URLs, so the request always uses music.youtube.com.
    response = yt._send_request("navigation/resolve_url",
                                {"url": f"https://music.youtube.com/{handle}"})
    browse_id = response.get("endpoint", {}).get("browseEndpoint", {}).get("browseId", "")
    if browse_id.startswith("UC"):
        return "artist", browse_id
    if browse_id.startswith("MPREb_"):
        return "album", browse_id
    raise ValueError(f"Cannot find a YouTube Music channel for {handle}")


# ---------------------------------------------------------------- names


def safe_name(name: str, limit: int = 150) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(".")
    # A leading dot hides the file or folder in Linux, and players can skip it.
    name = name.lstrip(". ")
    return name[:limit] or "_"


def norm(text: str) -> str:
    """Normalize a name for loose comparison: case, punctuation, and spaces are ignored."""
    text = unicodedata.normalize("NFKC", clean_text(text)).casefold().replace("ё", "е")
    return re.sub(r"[\W_]+", "", text)


DATED_FOLDER = re.compile(r"^(\d{4})(?:-\d\d-\d\d)? - (.+)$")


def split_dated(name: str) -> tuple[str | None, str]:
    """'2010-01-03 - Title (Live)' -> ('2010', 'Title (Live)'). A name without a date gives None."""
    m = DATED_FOLDER.match(name)
    return (m.group(1), m.group(2)) if m else (None, name)


def strip_folder_suffixes(name: str) -> str:
    """'2017 - Title (Single)' or 'Title (Single) (2017)' -> 'Title'."""
    name = split_dated(name)[1]
    prev = None
    while prev != name:
        prev = name
        name = re.sub(r"\s*\((?:\d{4}|single|сингл|ep|live|reissue \d{4})\)\s*$", "", name,
                      flags=re.I)
    return name


def strip_track_prefix(stem: str) -> tuple[int | None, str]:
    """'03 - Title' -> (3, 'Title')."""
    m = re.match(r"^(\d{1,3})\s*[-.]\s*(.+)$", stem)
    if m:
        return int(m.group(1)), m.group(2)
    return None, stem


def release_folder_title(release: Release) -> str:
    """Folder name without the date: 'Title (Single)'."""
    name = release.title
    if release.kind.lower() == "single":
        name += " (Single)"
    elif release.kind.lower() == "ep":
        name += " (EP)"
    return name


def dated_folder_name(date: str | None, title: str, same_year: int = 0) -> str:
    """Return '<Year> - <Title>', or '<YYYY-MM-DD> - <Title>' if the artist has other
    releases in the same year (same_year > 0). Without a date, return the title only."""
    if not date:
        return safe_name(title)
    return safe_name(f"{date if same_year else date[:4]} - {title}")


def folder_date(folder: Path) -> str:
    """Return the release date 'YYYY-MM-DD' of an album folder.

    The date comes from the album sort tag, then from the folder name. If the tag has
    another year than the folder name, the folder name wins."""
    year = split_dated(folder.name)[0]
    named = re.match(r"^\d{4}-\d\d-\d\d", folder.name)
    for f in sorted(folder.rglob("*")):
        if f.suffix.lower() not in AUDIO_EXTS:
            continue
        try:
            m = re.match(r"^(\d{4})-(\d\d)-(\d\d)", Tags(f).get("albumsort") or "")
        except Exception:  # noqa: BLE001 - a damaged file must not stop the run
            continue
        if m and (not year or m.group(1) == year):
            return m.group(0)
        break
    if named:
        return named.group(0)
    return f"{year}-00-00" if year else ""


def year_folders(artist_dir: Path, year: str) -> list[Path]:
    """Return the album folders of an artist that start with this year."""
    if not artist_dir.is_dir():
        return []
    return sorted(d for d in artist_dir.iterdir()
                  if d.is_dir() and split_dated(d.name)[0] == year)


def arrange_year(artist_dir: Path, year: str, extra: int = 0,
                 dry_run: bool = False) -> list[tuple[Path, str]]:
    """Give the folders of one year the correct date prefix.

    One release in the year gets '2010 - ', more releases get the full date '2010-01-03 - '.
    extra counts releases that do not have a folder yet (a dry run).
    Return the renames as (folder, new name). Rename only if dry_run is false."""
    folders = year_folders(artist_dir, year)
    others = len(folders) + extra - 1
    changes = []
    for folder in folders:
        new = dated_folder_name(folder_date(folder), split_dated(folder.name)[1], others)
        if new == folder.name:
            continue
        changes.append((folder, new))
        if not dry_run and not (artist_dir / new).exists():
            folder.rename(artist_dir / new)
    return changes


# ---------------------------------------------------------------- metadata


def best_cover_url(thumbnails: list[dict] | None) -> str | None:
    if not thumbnails:
        return None
    url = max(thumbnails, key=lambda t: t.get("width", 0))["url"]
    # Google image URLs accept a size suffix: "=w544-h544-l90-rj".
    return re.sub(r"=w\d+-h\d+", f"=w{COVER_SIZE}-h{COVER_SIZE}", url)


def parse_length(text: str | None) -> int | None:
    """'3:45' -> 225."""
    if not text or not re.fullmatch(r"[\d:]+", text):
        return None
    seconds = 0
    for part in text.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds


def artist_names(artists: list[dict] | None) -> list[str]:
    return [a["name"] for a in artists or [] if a.get("name")]


def load_album(yt: YTMusic, browse_id: str) -> Release:
    data = yt.get_album(browse_id)
    album_artists = artist_names(data.get("artists")) or ["Unknown Artist"]
    release = Release(
        title=data["title"],
        artist=", ".join(album_artists),
        year=data.get("year"),
        cover_url=best_cover_url(data.get("thumbnails")),
        kind=data.get("type") or "Album",
        browse_id=browse_id,
    )
    for index, t in enumerate(data.get("tracks", []), start=1):
        if not t.get("videoId"):
            warn(ERR(f"  ! track is not available on YouTube Music: {t.get('title')}", "yellow"))
            continue
        release.tracks.append(Track(
            video_id=t["videoId"],
            title=t["title"],
            artists=artist_names(t.get("artists")) or album_artists,
            number=t.get("trackNumber") or index,
            duration=t.get("duration_seconds"),
        ))
    release.total = data.get("trackCount") or len(release.tracks)
    return release


def artist_release_ids(yt: YTMusic, channel_id: str, sections: list[str]) -> tuple[str, list[str]]:
    data = yt.get_artist(channel_id)
    ids: list[str] = []
    for section in sections:
        block = data.get(section)
        if not block:
            continue
        items = block.get("results", [])
        # The artist page shows only a few items. "params" opens the full list.
        if block.get("browseId") and block.get("params"):
            items = yt.get_artist_albums(block["browseId"], block["params"], limit=None)
        for item in items:
            if item.get("browseId") and item["browseId"] not in ids:
                ids.append(item["browseId"])
    return data.get("name") or channel_id, ids


# ---------------------------------------------------------------- lyrics


@dataclass
class Lyrics:
    plain: str | None = None
    synced: str | None = None  # LRC text with [mm:ss.xx] timestamps
    source: str = ""


def http_json(url: str) -> dict | list | None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


class RateLimiter:
    """Keep a minimum interval between requests to one service.

    Retry when the server is busy (429 or 503). Wait for the Retry-After time,
    or double the wait after each failed attempt.
    """

    RETRY_CODES = (429, 503)

    def __init__(self, interval: float, attempts: int = 6, max_wait: float = 60.0):
        self.interval = interval
        self.attempts = attempts
        self.max_wait = max_wait
        self.last = 0.0

    def get_json(self, url: str) -> dict | list | None:
        delay = self.interval
        for attempt in range(self.attempts):
            wait = self.last + delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                return http_json(url)
            except urllib.error.HTTPError as exc:
                if exc.code not in self.RETRY_CODES or attempt == self.attempts - 1:
                    raise
                retry_after = exc.headers.get("Retry-After", "")
                backoff = min(2.0 ** (attempt + 1), self.max_wait)
                delay = max(float(retry_after) if retry_after.isdigit() else 0, backoff)
            finally:
                self.last = time.monotonic()
        return None


_lrclib = RateLimiter(LRCLIB_INTERVAL)


def lyrics_from_lrclib(artist: str, title: str, album: str, duration: int | None) -> Lyrics | None:
    params = {"artist_name": artist, "track_name": title, "album_name": album}
    if duration:
        params["duration"] = str(duration)
    data = _lrclib.get_json("https://lrclib.net/api/get?" + urllib.parse.urlencode(params))
    if not data:
        # The exact query failed. Search by artist and title, then check the duration.
        found = _lrclib.get_json("https://lrclib.net/api/search?" + urllib.parse.urlencode(
            {"artist_name": artist, "track_name": title})) or []
        found = [d for d in found
                 if not duration or not d.get("duration") or abs(d["duration"] - duration) <= 3]
        found.sort(key=lambda d: bool(d.get("syncedLyrics")), reverse=True)
        data = found[0] if found else None
    if not data or data.get("instrumental"):
        return None
    if not (data.get("plainLyrics") or data.get("syncedLyrics")):
        return None
    return Lyrics(plain=data.get("plainLyrics"), synced=data.get("syncedLyrics"), source="LRCLIB")


def lyrics_from_ytmusic(yt: YTMusic, video_id: str) -> Lyrics | None:
    browse_id = yt.get_watch_playlist(videoId=video_id, limit=1).get("lyrics")
    if not browse_id:
        return None
    data = yt.get_lyrics(browse_id)
    if not data or not data.get("lyrics"):
        return None
    return Lyrics(plain=data["lyrics"], source="YouTube Music")


def find_lyrics(yt: YTMusic, track: Track, album: str) -> Lyrics | None:
    artist = track.artists[0] if track.artists else ""
    for source in (lambda: lyrics_from_lrclib(artist, track.title, album, track.duration),
                   lambda: lyrics_from_ytmusic(yt, track.video_id)):
        try:
            found = source()
        except Exception as exc:  # noqa: BLE001 - a lyrics source is optional
            warn(ERR(f"    ! lyrics lookup error: {exc}", "yellow"))
            continue
        if found:
            if not found.plain and found.synced:
                found.plain = re.sub(r"^\[[^\]]*\]\s?", "", found.synced, flags=re.M)
            return found
    return None


# ---------------------------------------------------------------- MusicBrainz


_mb = RateLimiter(MB_INTERVAL)
_mb_groups_cache: dict[str, list[dict]] = {}
_mb_artists_cache: dict[str, list[str]] = {}
_mb_releases_cache: dict[str, list[dict]] = {}
_mb_genres_cache: dict[str, list[dict]] = {}


def mb_get(path: str, params: dict) -> dict | None:
    """Send one request to the MusicBrainz API and keep its rate limit."""
    return _mb.get_json(f"{MB_API}/{path}?" + urllib.parse.urlencode({**params, "fmt": "json"}))


def lucene_quote(text: str) -> str:
    return '"' + re.sub(r'(["\\])', r"\\\1", text) + '"'


def mb_artist_ids(artist: str) -> list[str]:
    """Return the IDs of MusicBrainz artists with this name or alias, best match first."""
    if artist not in _mb_artists_cache:
        data = mb_get("artist", {"query": f"artist:{lucene_quote(artist)} OR alias:{lucene_quote(artist)}",
                                 "limit": "10"}) or {}
        wanted = norm(artist)
        ids = []
        for a in data.get("artists", []):
            names = [a.get("name", ""), a.get("sort-name", "")]
            names += [x.get("name", "") for x in a.get("aliases") or []]
            if any(norm(n) == wanted for n in names):
                ids.append(a["id"])
        _mb_artists_cache[artist] = ids[:3]
    return _mb_artists_cache[artist]


def mb_artist_groups(artist_id: str) -> list[dict]:
    """Return all release groups of an artist. The browse API is not part of the search load."""
    if artist_id not in _mb_groups_cache:
        groups: list[dict] = []
        while True:
            data = mb_get("release-group", {"artist": artist_id, "limit": "100", "inc": "genres",
                                            "offset": str(len(groups))}) or {}
            page = data.get("release-groups", [])
            groups += page
            if not page or len(groups) >= data.get("release-group-count", 0):
                break
        _mb_groups_cache[artist_id] = groups
    return _mb_groups_cache[artist_id]


def mb_artist_releases(artist_id: str) -> list[dict]:
    """Return all releases (editions) of an artist with their release groups and tracks.

    One request returns up to 100 releases with all track lengths.
    """
    if artist_id not in _mb_releases_cache:
        releases: list[dict] = []
        for _ in range(MB_MAX_RELEASE_PAGES):
            data = mb_get("release", {"artist": artist_id, "limit": "100",
                                      "offset": str(len(releases)),
                                      "inc": "release-groups+media+recordings"}) or {}
            page = data.get("releases", [])
            releases += page
            if not page or len(releases) >= data.get("release-count", 0):
                break
        _mb_releases_cache[artist_id] = releases
    return _mb_releases_cache[artist_id]


def release_lengths(release: dict) -> list[int]:
    """Return the track lengths of a MusicBrainz release in seconds."""
    return [round((t.get("length") or 0) / 1000)
            for m in release.get("media") or [] for t in m.get("tracks") or []]


def same_lengths(a: list[int], b: list[int]) -> bool:
    """True when both track lists have the same size and almost the same lengths."""
    if len(a) != len(b) or not a:
        return False
    close = sum(abs(x - y) <= 3 for x, y in zip(a, b))
    return close >= max(1, round(0.8 * len(a)))


# Ukrainian national transliteration, plus Russian letters.
TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie",
    "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l",
    "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ь": "", "ю": "iu",
    "я": "ia", "ё": "e", "ъ": "", "ы": "y", "э": "e", "'": "", "’": "", "ʼ": "",
})


def translit_keys(text: str) -> set[str]:
    """Return loose Latin keys of a title. Different transliteration styles give the same key."""
    base = unicodedata.normalize("NFKC", text).casefold().translate(TRANSLIT)
    keys = {norm(base)}
    # Common variants: "g" for "г", "i" for "и", "y" for the first letter of "є", "ю", "я", "ї", "й".
    for a, b in (("h", "g"), ("y", "i"), ("ie", "ye"), ("iu", "yu"), ("ia", "ya"), ("kh", "h")):
        keys |= {k.replace(a, b) for k in keys}
    return {k for k in keys if k}


def same_title(a: str, b: str) -> bool:
    return norm(a) == norm(b) or bool(translit_keys(a) & translit_keys(b))


def mb_release_group(release: Release) -> tuple[dict, str, str] | None:
    """Find the MusicBrainz release group of a release.

    Return (group, method, artist ID). The method is "title" (also after transliteration),
    or "tracks" when the titles differ (for example, a translated title)
    and the track lengths match one edition.
    """
    kind = release.kind.casefold()

    def rank(g: dict) -> tuple:
        date = g.get("first-release-date") or ""
        return ((g.get("primary-type") or "").casefold() == kind,
                not g.get("secondary-types"),  # prefer a studio release to a compilation or live
                bool(release.year) and date[:4] == release.year,
                bool(date))

    artist = release.artist
    artist_ids = mb_artist_ids(artist)
    if not artist_ids and ", " in artist:
        artist_ids = mb_artist_ids(artist.split(", ")[0])  # a joint release: use the first artist
    # Several artists can have the same name. The first one with this title wins.
    for artist_id in artist_ids:
        found = [g for g in mb_artist_groups(artist_id) if same_title(g.get("title", ""), release.title)]
        if found:
            return max(found, key=rank), "title", artist_id
    # Compare the track lengths with each edition of the artist's releases.
    lengths = [t.duration or 0 for t in release.tracks]
    if not artist_ids or not all(lengths) or len(lengths) != (release.total or len(lengths)):
        return None
    # The browse result of the release groups also has their genres.
    groups = {g["id"]: g for g in mb_artist_groups(artist_ids[0])}
    found = [groups.get(r["release-group"]["id"], r["release-group"])
             for r in mb_artist_releases(artist_ids[0])
             if r.get("release-group") and same_lengths(lengths, release_lengths(r))]
    if found:
        return max(found, key=rank), "tracks", artist_ids[0]
    return None


def mb_release_group_by_id(mbid: str) -> tuple[dict, str, str | None] | None:
    group = mb_get(f"release-group/{mbid}", {"inc": "genres+artist-credits"})
    if not group:
        return None
    credits = group.get("artist-credit") or [{}]
    return group, "id", (credits[0].get("artist") or {}).get("id")


def mb_artist_genres(artist_id: str) -> list[dict]:
    if artist_id not in _mb_genres_cache:
        _mb_genres_cache[artist_id] = (mb_get(f"artist/{artist_id}", {"inc": "genres"})
                                       or {}).get("genres") or []
    return _mb_genres_cache[artist_id]


def genre_title(name: str) -> str:
    """'atmospheric black metal' -> 'Atmospheric Black Metal', 'post-punk' -> 'Post-Punk'."""
    small = {"and", "of", "the", "n", "in"}
    words = re.split(r"(\s+|-|&|/)", name)
    return "".join(w if i and w in small else w[:1].upper() + w[1:] for i, w in enumerate(words))


def mb_genre(group: dict, artist_id: str | None) -> str | None:
    """Return the main genre: the artist's genre with most votes, else the release genre.

    One genre per artist keeps all albums of the artist in one genre.
    With equal votes, the longer (more specific) name wins.
    """
    genres = (mb_artist_genres(artist_id) if artist_id else []) or group.get("genres") or []
    if not genres:
        return None
    best = max(genres, key=lambda g: (g.get("count", 0), len(g.get("name", ""))))
    return genre_title(best["name"])


def sort_date(date: str | None) -> str | None:
    """'2003' -> '2003-00-00'. Equal length keeps the order when a player ignores punctuation."""
    if not date or not re.match(r"^\d{4}", date):
        return None
    parts = (date.split("-") + ["00", "00"])[:3]
    return "-".join(p.zfill(2) for p in parts)


# ---------------------------------------------------------------- tags


class Tags:
    """A small common interface over ID3, Vorbis comments, and MP4 atoms."""

    ID3_FRAMES = {"title": TIT2, "artist": TPE1, "album": TALB, "albumartist": TPE2,
                  "date": TDRC, "tracknumber": TRCK, "genre": TCON, "albumsort": TSOA}
    MP4_KEYS = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb",
                "albumartist": "aART", "date": "\xa9day", "genre": "\xa9gen", "lyrics": "\xa9lyr",
                "albumsort": "soal"}
    # The same names as MusicBrainz Picard uses.
    ID3_TXXX = {"mb_releasegroupid": "MusicBrainz Release Group Id"}
    MP4_FREEFORM = {"mb_releasegroupid": "----:com.apple.iTunes:MusicBrainz Release Group Id"}
    VORBIS_KEYS = {"mb_releasegroupid": "musicbrainz_releasegroupid"}

    def __init__(self, path: Path):
        self.path = path
        self.kind = path.suffix.lower()
        if self.kind == ".mp3":
            try:
                self.f = ID3(path)
            except ID3NoHeaderError:
                self.f = ID3()
        elif self.kind == ".flac":
            self.f = FLAC(path)
        elif self.kind == ".opus":
            self.f = OggOpus(path)
        elif self.kind == ".ogg":
            self.f = OggVorbis(path)
        elif self.kind == ".m4a":
            self.f = MP4(path)
        else:
            raise ValueError(f"Unsupported file type: {path}")
        self.changed: list[str] = []

    def get(self, key: str) -> str | None:
        f = self.f
        if self.kind == ".mp3":
            if key == "lyrics":
                frames = f.getall("USLT")
                return frames[0].text if frames else None
            if key in self.ID3_TXXX:
                frame = f.get("TXXX:" + self.ID3_TXXX[key])
            else:
                frame = f.get(self.ID3_FRAMES[key].__name__)
            return str(frame.text[0]) if frame and frame.text and str(frame.text[0]).strip() else None
        if self.kind == ".m4a":
            if key == "tracknumber":
                return str(f["trkn"][0][0]) if f.get("trkn") and f["trkn"][0][0] else None
            if key in self.MP4_FREEFORM:
                value = f.get(self.MP4_FREEFORM[key])
                return bytes(value[0]).decode("utf-8", "replace") if value else None
            value = f.get(self.MP4_KEYS[key])
            return str(value[0]) if value and str(value[0]).strip() else None
        key = self.VORBIS_KEYS.get(key, key)
        value = f.get(key) or (f.get("unsyncedlyrics") if key == "lyrics" else None)
        return value[0] if value and value[0].strip() else None

    def set(self, key: str, value: str, total: int | None = None) -> None:
        f = self.f
        if self.kind == ".mp3":
            if key == "lyrics":
                f.delall("USLT")
                f.add(USLT(encoding=3, lang="und", desc="", text=value))
            elif key in self.ID3_TXXX:
                f.add(TXXX(encoding=3, desc=self.ID3_TXXX[key], text=value))
            else:
                if key == "tracknumber" and total:
                    value = f"{value}/{total}"
                f.add(self.ID3_FRAMES[key](encoding=3, text=value))
        elif self.kind == ".m4a":
            if key == "tracknumber":
                f["trkn"] = [(int(value), total or 0)]
            elif key in self.MP4_FREEFORM:
                f[self.MP4_FREEFORM[key]] = [MP4FreeForm(value.encode("utf-8"))]
            else:
                f[self.MP4_KEYS[key]] = [value]
        else:
            f[self.VORBIS_KEYS.get(key, key)] = [value]
            if key == "tracknumber" and total:
                f["tracktotal"] = [str(total)]
        self.changed.append(key)

    def has_cover(self) -> bool:
        f = self.f
        if self.kind == ".mp3":
            return bool(f.getall("APIC"))
        if self.kind == ".m4a":
            return bool(f.get("covr"))
        if self.kind == ".flac":
            return bool(f.pictures)
        return bool(f.get("metadata_block_picture"))

    def set_cover(self, data: bytes) -> None:
        mime = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
        f = self.f
        if self.kind == ".mp3":
            f.delall("APIC")
            f.add(APIC(encoding=3, mime=mime, type=3, desc="", data=data))
        elif self.kind == ".m4a":
            fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
            f["covr"] = [MP4Cover(data, imageformat=fmt)]
        else:
            pic = Picture()
            pic.type = 3  # front cover
            pic.mime = mime
            pic.data = data
            if self.kind == ".flac":
                f.clear_pictures()
                f.add_picture(pic)
            else:
                f["metadata_block_picture"] = [base64.b64encode(pic.write()).decode("ascii")]
        self.changed.append("cover")

    def save(self) -> None:
        if not self.changed:
            return
        if self.kind == ".mp3":
            # ID3v2.3 matches the rest of the library and works in old players.
            self.f.save(self.path, v2_version=3)
        else:
            self.f.save()


# ---------------------------------------------------------------- library


class Library:
    def __init__(self, root: Path):
        self.root = root

    def artist_dir(self, artist: str) -> Path:
        """Return the existing artist folder (loose name match) or a new path."""
        if self.root.is_dir():
            wanted = norm(artist)
            for d in self.root.iterdir():
                if d.is_dir() and norm(d.name) == wanted:
                    return d
        return self.root / safe_name(artist)

    @staticmethod
    def find_release_dir(artist_dir: Path, release: Release) -> Path | None:
        """Return the existing album folder (loose name match) or None."""
        if not artist_dir.is_dir():
            return None
        wanted = norm(release.title)
        candidates = sorted(d for d in artist_dir.iterdir()
                            if d.is_dir() and norm(strip_folder_suffixes(d.name)) == wanted)
        if release.year:
            # The folder year is the first release; YouTube Music often has a reissue year.
            same_year = [d for d in candidates if release.year in d.name]
            candidates = same_year or candidates
        return candidates[0] if candidates else None

    @staticmethod
    def new_release_dir(artist_dir: Path, release: Release) -> Path:
        """Return the path of a new album folder: '<Year> - <Title>' or '<Date> - <Title>'."""
        date = sort_date(release.sort[:10] if release.sort else release.year)
        if release.kind in ("Playlist", "Track"):
            date = None
        others = len(year_folders(artist_dir, date[:4])) if date else 0
        return artist_dir / dated_folder_name(date, release_folder_title(release), others)

    @staticmethod
    def find_track_file(folder: Path, track: Track) -> Path | None:
        if not folder.is_dir():
            return None
        wanted = norm(track.title)
        by_number = None
        for f in sorted(folder.iterdir()):
            if f.suffix.lower() not in AUDIO_EXTS:
                continue
            number, title = strip_track_prefix(f.stem)
            if norm(title) == wanted:
                return f
            if number is not None and number == track.number and by_number is None:
                by_number = f
        return by_number

    @staticmethod
    def find_cover(folder: Path) -> Path | None:
        if not folder.is_dir():
            return None
        names = {f.name.lower(): f for f in folder.iterdir() if f.is_file()}
        for name in COVER_NAMES:
            if name in names:
                return names[name]
        return None

    @staticmethod
    def folder_consensus(folder: Path, skip: Path | None = None) -> dict[str, str]:
        """Return the most common album-level tags of the files in a folder."""
        values: dict[str, Counter[str]] = {k: Counter() for k in ALBUM_KEYS}
        if not folder.is_dir():
            return {}
        for f in folder.iterdir():
            if f == skip or f.suffix.lower() not in AUDIO_EXTS:
                continue
            try:
                tags = Tags(f)
            except Exception:  # noqa: BLE001 - a damaged file must not stop the run
                continue
            for key in ALBUM_KEYS:
                if value := tags.get(key):
                    values[key][value] += 1
        return {k: c.most_common(1)[0][0] for k, c in values.items() if c}

    def artist_genre(self, artist_dir: Path) -> str | None:
        """Return the most common genre of the artist's existing files."""
        if not artist_dir.is_dir():
            return None
        genres: Counter[str] = Counter()
        for f in list(artist_dir.rglob("*"))[:300]:
            if f.suffix.lower() in AUDIO_EXTS:
                try:
                    genre = Tags(f).get("genre")
                except Exception:  # noqa: BLE001 - a damaged file must not stop the run
                    continue
                if genre:
                    genres[genre] += 1
        return genres.most_common(1)[0][0] if genres else None


# ---------------------------------------------------------------- download


class Downloader:
    def __init__(self, args: argparse.Namespace, yt: YTMusic):
        self.args = args
        self.yt = yt
        self.lib = Library(Path(args.output).expanduser())
        self.ext = args.codec

    def ydl_opts(self, outtmpl: str) -> dict:
        pp: dict = {"key": "FFmpegExtractAudio", "preferredcodec": self.ext}
        if self.ext == "mp3":
            pp["preferredquality"] = str(self.args.bitrate)
        opts: dict = {
            "format": FORMATS[self.ext],
            "outtmpl": outtmpl,
            "postprocessors": [pp],
            "quiet": not self.args.verbose,
            "no_warnings": not self.args.verbose,
            "noprogress": not self.args.verbose,
            "retries": 10,
            "fragment_retries": 10,
            "js_runtimes": {"deno": {}, "node": {}},
            "noplaylist": True,
        }
        if self.args.cookies_from_browser:
            opts["cookiesfrombrowser"] = (self.args.cookies_from_browser,)
        if self.args.cookies:
            opts["cookiefile"] = self.args.cookies
        if self.args.sleep:
            opts["sleep_interval"] = self.args.sleep
        return opts

    def fetch_audio(self, video_id: str, stem: Path) -> Path:
        """Download one track. Return the final file path."""
        final = stem.with_name(stem.name + f".{self.ext}")
        stem.parent.mkdir(parents=True, exist_ok=True)
        # "%" in titles must not be read as template fields.
        outtmpl = str(stem).replace("%", "%%") + ".%(ext)s"
        with yt_dlp.YoutubeDL(self.ydl_opts(outtmpl)) as ydl:
            ydl.download([f"https://music.youtube.com/watch?v={video_id}"])
        if not final.exists():
            raise RuntimeError(f"yt-dlp did not produce {final.name}")
        return final

    def get_cover(self, url: str | None, folder: Path) -> bytes | None:
        existing = self.lib.find_cover(folder)
        if existing:
            return existing.read_bytes()
        if not url:
            return None
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
        except OSError as exc:
            warn(ERR(f"  ! cover download failed: {exc}", "yellow"))
            return None
        if not self.args.dry_run:
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "cover.jpg").write_bytes(data)
            log(OUT("  + cover.jpg", "green"))
        return data

    def fix_name(self, path: Path) -> Path:
        """Repair mojibake and remove invisible characters in a name. Return the new path."""
        clean = path.with_name(clean_text(path.name))
        if clean == path or not path.exists():
            return clean if not path.exists() else path
        if clean.exists():
            warn(ERR(f"  ! cannot rename {path.name!r}: {clean.name} exists", "yellow"))
            return path
        if self.args.dry_run:
            log(OUT(f"  would rename {path.name!r} -> {clean.name}", "yellow"))
            return path
        path.rename(clean)
        log(OUT(f"  renamed {path.name!r} -> {clean.name}", "yellow"))
        return clean

    def process_release(self, release: Release) -> None:
        artist_dir = self.fix_name(self.lib.artist_dir(release.artist))
        existing = self.lib.find_release_dir(artist_dir, release)
        total = release.total or len(release.tracks)
        log("\n" + OUT("== ", "bold", "cyan") + OUT(release.artist, "bold", "cyan")
            + OUT(" - ", "cyan") + OUT(release.title, "bold")
            + OUT(f" [{release.kind}, {total} tracks]", "dim"))

        genre = self.args.genre or self.lib.artist_genre(artist_dir)
        if existing:
            folder = self.fix_name(existing)
            self.find_musicbrainz(release, folder, need_genre=not genre)
        else:
            # A new folder name needs the first release date from MusicBrainz.
            self.find_musicbrainz(release, None, need_genre=not genre)
            if release.sort and release.kind not in ("Playlist", "Track"):
                # The year tag is the first release year, as in the folder name.
                release.year = release.sort[:4]
            folder = self.lib.new_release_dir(artist_dir, release)
        log(OUT(f"   {folder}", "dim"))
        genre = genre or release.mb_genre
        cover = None if self.args.no_cover else self.get_cover(release.cover_url, folder)
        failed = 0
        for t in release.tracks:
            number = f"  [{t.number:02d}/{total:02d}] "
            try:
                status = self.process_track(release, t, folder, total, genre, cover)
                log(OUT(number, "dim") + t.title + OUT(" ... ", "dim") + status)
            except Exception as exc:  # noqa: BLE001 - continue with the next track
                failed += 1
                warn(ERR(number, "dim") + t.title + ERR(" ... ", "dim")
                     + ERR("FAILED", "bold", "red") + ERR(f": {exc}", "red"))
        if failed:
            warn(ERR(f"  ! {failed} of {total} tracks failed. Run the command again to retry.",
                     "bold", "red"))
        year = split_dated(folder.name)[0]
        if not existing and year:
            # Other releases of the same year get the full date in the folder name.
            extra = 0 if folder.is_dir() else 1
            for old, new in arrange_year(artist_dir, year, extra, self.args.dry_run):
                verb = "would rename" if self.args.dry_run else "renamed"
                log(OUT(f"  {verb} {old.name!r} -> {new}", "yellow"))

    def find_musicbrainz(self, release: Release, folder: Path | None, need_genre: bool) -> None:
        """Set release.sort (first release date) and release.mb_genre from MusicBrainz.
        folder is None for a new album."""
        if release.kind in ("Playlist", "Track"):
            return
        local = {} if self.args.overwrite_tags or folder is None \
            else self.lib.folder_consensus(folder)
        # A damaged sort tag (mojibake, invisible characters) needs a new lookup.
        need_sort = not local.get("albumsort") or clean_text(local["albumsort"]) != local["albumsort"]
        need_genre = need_genre and not local.get("genre")
        if not need_sort and not need_genre:
            return  # the folder already has the tags; new files copy them
        if self.args.no_musicbrainz:
            date = sort_date(release.year)
            if need_sort and date:
                release.sort = f"{date} {release.title}"
            return
        match = None
        try:
            if local.get("mb_releasegroupid"):
                match = mb_release_group_by_id(local["mb_releasegroupid"])
            else:
                match = mb_release_group(release)
            if match and need_genre:
                release.mb_genre = mb_genre(match[0], match[2])
        except Exception as exc:  # noqa: BLE001 - MusicBrainz is optional
            warn(ERR(f"  ! MusicBrainz lookup error: {exc}", "yellow"))
        if match:
            group, method, _ = match
            release.mb_id = group.get("id")
            line = (OUT("   MusicBrainz: ", "dim")
                    + OUT(group.get("first-release-date") or "no date", "magenta")
                    + OUT(f" \"{group.get('title')}\" ({group.get('primary-type') or '?'}, "
                          f"match by {method}, {group.get('id')})", "dim"))
            if release.mb_genre:
                line += OUT(", genre: ", "dim") + OUT(release.mb_genre, "magenta")
            log(line)
        else:
            log(OUT("   MusicBrainz: not found, the sort tag uses the year", "yellow"))
        if need_sort:
            date = (sort_date(match[0].get("first-release-date")) if match else None) \
                or sort_date(release.year)
            if date:
                release.sort = f"{date} {release.title}"

    def process_track(self, release: Release, t: Track, folder: Path, total: int,
                      genre: str | None, cover: bytes | None) -> str:
        path = self.lib.find_track_file(folder, t)
        downloaded = False
        if path:
            lrc = path.with_suffix(".lrc")
            path = self.fix_name(path)
            if lrc.exists():
                self.fix_name(lrc)
            status = OUT("exists", "blue")
        elif self.args.no_download:
            return OUT("missing (skipped: --no-download)", "yellow")
        elif self.args.dry_run:
            return OUT("would download", "yellow")
        else:
            path = self.fetch_audio(t.video_id, folder / safe_name(f"{t.number:02d} - {t.title}"))
            status = OUT("downloaded", "bold", "green")
            downloaded = True

        overwrite = self.args.overwrite_tags or downloaded
        tags = Tags(path)
        # Other files in the folder define the album tags. Then a player does not split
        # the album when YouTube Music has a different year or spelling.
        local = {} if self.args.overwrite_tags else self.lib.folder_consensus(folder, skip=path)
        wanted = {
            "title": t.title,
            "artist": ", ".join(t.artists),
            "album": release.title,
            "albumartist": release.artist,
            "date": release.year,
            "tracknumber": str(t.number) if t.number else None,
            "genre": genre,
            "albumsort": release.sort,
            "mb_releasegroupid": release.mb_id,
        }
        wanted.update(local)
        if self.args.genre:
            wanted["genre"] = self.args.genre  # an explicit option wins over the folder tags
        for key in TAG_KEYS:
            value = clean_text(wanted[key]) if wanted[key] else None
            current = tags.get(key)
            # A damaged value (mojibake, invisible characters) is replaced by the clean value.
            # An explicit --genre replaces a different genre without --overwrite-tags.
            explicit = key == "genre" and self.args.genre and current != value
            if value and (overwrite or explicit or not current or clean_text(current) != current):
                tags.set(key, value, total if key == "tracknumber" else None)
        if cover and (overwrite or not tags.has_cover()):
            tags.set_cover(cover)

        if not self.args.no_lyrics:
            lrc_path = path.with_suffix(".lrc")
            need_tag = overwrite or not tags.get("lyrics")
            # A file with a lyrics tag was checked before. Look it up again only on request.
            need_lrc = need_tag and not lrc_path.exists()
            if need_tag:
                lyrics = find_lyrics(self.yt, t, release.title)
                if lyrics and lyrics.plain and need_tag:
                    tags.set("lyrics", lyrics.plain)
                if lyrics and lyrics.synced and need_lrc and not self.args.dry_run:
                    lrc_path.write_text(lyrics.synced + "\n", encoding="utf-8")
                    tags.changed.append("lrc")
                if lyrics:
                    status += OUT(", lyrics: ", "dim") + OUT(lyrics.source, "magenta")
                    if lyrics.synced:
                        status += OUT(" (synced)", "bold", "magenta")

        if tags.changed:
            status += OUT(", updated: ", "dim") + OUT(", ".join(dict.fromkeys(tags.changed)), "yellow")
            if not self.args.dry_run:
                tags.save()
        return status

    def process_playlist(self, playlist_id: str) -> None:
        """A user playlist goes to 'Various Artists/<Playlist>/'."""
        url = f"https://music.youtube.com/playlist?list={playlist_id}"
        with yt_dlp.YoutubeDL({"extract_flat": True, "quiet": True}) as ydl:
            info = ydl.extract_info(url, download=False)
        release = Release(title=info.get("title") or playlist_id, artist="Various Artists",
                          year=None, cover_url=None, kind="Playlist")
        entries = [e for e in info.get("entries") or [] if e and e.get("id")]
        for n, e in enumerate(entries, start=1):
            release.tracks.append(Track(
                video_id=e["id"], title=e.get("title") or e["id"],
                artists=[e.get("uploader") or e.get("channel") or "Unknown Artist"],
                number=n, duration=e.get("duration")))
        self.process_release(release)


# ---------------------------------------------------------------- main


def run(url: str, dl: Downloader, args: argparse.Namespace) -> None:
    yt = dl.yt
    kind, ident = classify(url)
    if kind == "handle":
        kind, ident = resolve_handle(yt, ident)
    if kind == "album":
        dl.process_release(load_album(yt, ident))
    elif kind == "album_playlist":
        dl.process_release(load_album(yt, yt.get_album_browse_id(ident)))
    elif kind == "artist":
        sections = {"all": ["albums", "singles"], "albums": ["albums"],
                    "singles": ["singles"]}[args.only]
        name, ids = artist_release_ids(yt, ident, sections)
        log(OUT("Artist: ", "bold") + OUT(name, "bold", "magenta")
            + OUT(f", releases: {len(ids)}", "dim"))
        for browse_id in ids:
            try:
                dl.process_release(load_album(yt, browse_id))
            except Exception as exc:  # noqa: BLE001 - continue with the next release
                warn(ERR(f"ERROR release {browse_id}: {exc}", "bold", "red"))
    elif kind == "track":
        song = yt.get_watch_playlist(videoId=ident, limit=1)["tracks"][0]
        album = song.get("album") or {}
        artists = artist_names(song.get("artists")) or ["Unknown Artist"]
        release = None
        if album.get("id"):
            release = load_album(yt, album["id"])
            release.tracks = [t for t in release.tracks if t.video_id == ident]
        if not release or not release.tracks:
            # No album on YouTube Music: use '<Artist>/Без альбома/'.
            release = Release(title=NO_ALBUM, artist=artists[0], year=None, cover_url=None,
                              kind="Track",
                              tracks=[Track(ident, song["title"], artists, 1,
                                            parse_length(song.get("length")))])
        dl.process_release(release)
    elif kind == "playlist":
        dl.process_playlist(ident)


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "ytmd" / "config"


def config_args(argv: list[str]) -> list[str]:
    """Read default options from the config file. Command-line options come later and win."""
    path = config_path()
    if "--no-config" in argv or not path.is_file():
        return []
    args: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            args.extend(shlex.split(line))
    return args


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download albums, artists, playlists, and tracks from YouTube Music "
                    "into a library with the layout <Artist>/<Year> - <Album>/NN - <Title>.",
        epilog=f"Default options are read from {config_path()}, one or more options per line.")
    parser.add_argument("urls", nargs="+", help="music.youtube.com URLs")
    parser.add_argument("-o", "--output", default="~/music",
                        help="library directory (default: %(default)s)")
    parser.add_argument("-c", "--codec", choices=CODECS, default="mp3",
                        help="audio format (default: %(default)s)")
    parser.add_argument("-b", "--bitrate", type=int, default=320,
                        help="MP3 bitrate in kbps (default: %(default)s)")
    parser.add_argument("--only", choices=("all", "albums", "singles"), default="all",
                        help="for artist URLs: which releases to process (default: %(default)s)")
    parser.add_argument("--genre", help="genre tag; by default the script takes the most common "
                                        "genre from the artist's existing files, "
                                        "else the artist's genre in MusicBrainz; "
                                        "this option also replaces the genre of existing files")
    parser.add_argument("--no-download", action="store_true",
                        help="do not download missing tracks; only fix tags of existing files")
    parser.add_argument("--overwrite-tags", action="store_true",
                        help="replace existing tags; by default only empty tags are filled")
    parser.add_argument("--no-lyrics", action="store_true", help="do not look up lyrics")
    parser.add_argument("--no-cover", action="store_true", help="do not download or embed covers")
    parser.add_argument("--no-musicbrainz", action="store_true",
                        help="do not use MusicBrainz for the album sort tag and the genre")
    parser.add_argument("--cookies-from-browser", metavar="BROWSER",
                        help="use cookies of this browser (firefox, chrome, ...), "
                             "for example for Premium quality or age-restricted tracks")
    parser.add_argument("--cookies", metavar="FILE", help="Netscape cookies.txt file")
    parser.add_argument("--no-cookies", action="store_true",
                        help="do not use cookies, even if the config file sets them")
    parser.add_argument("--no-config", action="store_true", help="ignore the config file")
    parser.add_argument("--sleep", type=float, default=0, help="seconds to wait before each track")
    parser.add_argument("-n", "--dry-run", action="store_true",
                        help="show what the script would do; change no files")
    parser.add_argument("-v", "--verbose", action="store_true", help="show yt-dlp output")
    argv = sys.argv[1:]
    args = parser.parse_args(config_args(argv) + argv)
    if args.no_cookies:
        args.cookies_from_browser = args.cookies = None

    if not shutil.which("ffmpeg"):
        warn(ERR("ffmpeg is not installed.", "bold", "red"))
        return 1

    dl = Downloader(args, YTMusic())
    errors = 0
    for url in args.urls:
        try:
            run(url, dl, args)
        except Exception as exc:  # noqa: BLE001 - continue with the next URL
            errors += 1
            warn(ERR(f"ERROR {url}: {exc}", "bold", "red"))
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
