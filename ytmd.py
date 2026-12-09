#!/usr/bin/env python3
"""Download music from YouTube Music into a local library.

Library layout (same as ~/music):
    <Artist>/<Album> (<Year>)/NN - <Title>.mp3
    <Artist>/<Single> (Single) (<Year>)/NN - <Title>.mp3
    <Artist>/<Album> (<Year>)/cover.jpg

Metadata comes from ytmusicapi. Audio comes from yt-dlp.
Lyrics come from LRCLIB (synced) or YouTube Music (plain).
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
from mutagen.id3 import (APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK, USLT,
                         ID3NoHeaderError)
from mutagen.mp4 import MP4, MP4Cover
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
ALBUM_KEYS = ("album", "albumartist", "date", "genre")
TAG_KEYS = ("title", "artist", "album", "albumartist", "date", "tracknumber", "genre")


@dataclass
class Track:
    video_id: str
    title: str
    artists: list[str]
    number: int | None = None
    duration: int | None = None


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


# ---------------------------------------------------------------- names


def safe_name(name: str, limit: int = 150) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip().rstrip(".")
    return name[:limit] or "_"


def norm(text: str) -> str:
    """Normalize a name for loose comparison: case, punctuation, and spaces are ignored."""
    text = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    return re.sub(r"[\W_]+", "", text)


def strip_folder_suffixes(name: str) -> str:
    """'Title (Single) (2017)' -> 'Title'."""
    prev = None
    while prev != name:
        prev = name
        name = re.sub(r"\s*\((?:\d{4}|single|сингл|ep|live)\)\s*$", "", name, flags=re.I)
    return name


def strip_track_prefix(stem: str) -> tuple[int | None, str]:
    """'03 - Title' -> (3, 'Title')."""
    m = re.match(r"^(\d{1,3})\s*[-.]\s*(.+)$", stem)
    if m:
        return int(m.group(1)), m.group(2)
    return None, stem


def release_folder_name(release: Release) -> str:
    name = release.title
    if release.kind.lower() == "single":
        name += " (Single)"
    elif release.kind.lower() == "ep":
        name += " (EP)"
    if release.year:
        name += f" ({release.year})"
    return safe_name(name)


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


def lyrics_from_lrclib(artist: str, title: str, album: str, duration: int | None) -> Lyrics | None:
    params = {"artist_name": artist, "track_name": title, "album_name": album}
    if duration:
        params["duration"] = str(duration)
    data = http_json("https://lrclib.net/api/get?" + urllib.parse.urlencode(params))
    if not data:
        # The exact query failed. Search by artist and title, then check the duration.
        found = http_json("https://lrclib.net/api/search?" + urllib.parse.urlencode(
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


# ---------------------------------------------------------------- tags


class Tags:
    """A small common interface over ID3, Vorbis comments, and MP4 atoms."""

    ID3_FRAMES = {"title": TIT2, "artist": TPE1, "album": TALB, "albumartist": TPE2,
                  "date": TDRC, "tracknumber": TRCK, "genre": TCON}
    MP4_KEYS = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb",
                "albumartist": "aART", "date": "\xa9day", "genre": "\xa9gen", "lyrics": "\xa9lyr"}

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
            frame = f.get(self.ID3_FRAMES[key].__name__)
            return str(frame.text[0]) if frame and frame.text and str(frame.text[0]).strip() else None
        if self.kind == ".m4a":
            if key == "tracknumber":
                return str(f["trkn"][0][0]) if f.get("trkn") and f["trkn"][0][0] else None
            value = f.get(self.MP4_KEYS[key])
            return str(value[0]) if value and str(value[0]).strip() else None
        value = f.get(key) or (f.get("unsyncedlyrics") if key == "lyrics" else None)
        return value[0] if value and value[0].strip() else None

    def set(self, key: str, value: str, total: int | None = None) -> None:
        f = self.f
        if self.kind == ".mp3":
            if key == "lyrics":
                f.delall("USLT")
                f.add(USLT(encoding=3, lang="und", desc="", text=value))
            else:
                if key == "tracknumber" and total:
                    value = f"{value}/{total}"
                f.add(self.ID3_FRAMES[key](encoding=3, text=value))
        elif self.kind == ".m4a":
            if key == "tracknumber":
                f["trkn"] = [(int(value), total or 0)]
            else:
                f[self.MP4_KEYS[key]] = [value]
        else:
            f[key] = [value]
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
    def release_dir(artist_dir: Path, release: Release) -> Path:
        """Return the existing album folder (loose name match) or a new path."""
        if artist_dir.is_dir():
            wanted = norm(release.title)
            candidates = [d for d in artist_dir.iterdir()
                          if d.is_dir() and norm(strip_folder_suffixes(d.name)) == wanted]
            if release.year:
                same_year = [d for d in candidates if f"({release.year})" in d.name]
                candidates = same_year or candidates
            if candidates:
                return candidates[0]
        return artist_dir / release_folder_name(release)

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

    def process_release(self, release: Release) -> None:
        artist_dir = self.lib.artist_dir(release.artist)
        folder = self.lib.release_dir(artist_dir, release)
        total = release.total or len(release.tracks)
        log("\n" + OUT("== ", "bold", "cyan") + OUT(release.artist, "bold", "cyan")
            + OUT(" - ", "cyan") + OUT(release.title, "bold")
            + OUT(f" [{release.kind}, {total} tracks]", "dim"))
        log(OUT(f"   {folder}", "dim"))

        genre = self.args.genre or self.lib.artist_genre(artist_dir)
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

    def process_track(self, release: Release, t: Track, folder: Path, total: int,
                      genre: str | None, cover: bytes | None) -> str:
        path = self.lib.find_track_file(folder, t)
        downloaded = False
        if path:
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
        }
        wanted.update(local)
        if self.args.genre:
            wanted["genre"] = self.args.genre  # an explicit option wins over the folder tags
        for key in TAG_KEYS:
            value = wanted[key]
            if value and (overwrite or not tags.get(key)):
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
                    "into a library with the layout <Artist>/<Album> (<Year>)/NN - <Title>.",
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
                                        "genre from the artist's existing files")
    parser.add_argument("--no-download", action="store_true",
                        help="do not download missing tracks; only fix tags of existing files")
    parser.add_argument("--overwrite-tags", action="store_true",
                        help="replace existing tags; by default only empty tags are filled")
    parser.add_argument("--no-lyrics", action="store_true", help="do not look up lyrics")
    parser.add_argument("--no-cover", action="store_true", help="do not download or embed covers")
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
