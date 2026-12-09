# ytmd: YouTube Music downloader

`ytmd` downloads albums, artists, playlists, and single tracks from
[YouTube Music](https://music.youtube.com/) into a local music library.
It is a tool for personal use.

## Library layout

The script uses the same layout as `~/music`:

```
~/music/
  <Artist>/
    <Album> (<Year>)/
      01 - <Title>.mp3
      01 - <Title>.lrc      # synced lyrics, if available
      cover.jpg
    <Single> (Single) (<Year>)/
    Без альбома/            # tracks without an album
  Various Artists/
    <Playlist>/
```

The script finds existing folders with a loose name match. Case, punctuation,
and the suffixes `(2015)`, `(Single)`, `(Сингл)` are ignored.
It finds an existing track by its title or by its track number.

## What the script does for each track

1. If the track file does not exist, the script downloads it (MP3, 320 kbps, ID3v2.3).
2. It fills the empty tags: title, artist, album, album artist, year, track number, genre.
   It does not change tags that already have values (use `--overwrite-tags` for that).
3. It takes the album, album artist, year, and genre from the other files in the same folder.
   Thus a new track does not split an album in the player.
4. If the artist has no genre in the folder, it takes the most common genre of
   the artist's other files. YouTube Music does not supply genres.
5. It saves `cover.jpg` (1200x1200) and embeds the cover, if the file has none.
6. It finds lyrics: first in [LRCLIB](https://lrclib.net) (synced and plain),
   then in YouTube Music (plain). It embeds plain lyrics in the file (`USLT`)
   and writes synced lyrics to a `.lrc` file next to the track.

## Installation

Requirements: Python 3.10 or later, `ffmpeg`, and Node.js or Deno.
yt-dlp needs a JavaScript runtime for YouTube.

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

Optional: link the launcher into your `PATH`.

```bash
ln -s "$PWD/ytmd" ~/.local/bin/ytmd
```

## Usage

```bash
ytmd "https://music.youtube.com/channel/UCweAx0TIRdAylp6G1nviqbQ"
```

```bash
ytmd "https://music.youtube.com/playlist?list=OLAK5uy_..."
```

Supported URLs:

| URL | Result |
|---|---|
| `/channel/UC...` | all albums and singles of the artist |
| `/browse/MPREb_...` or `/playlist?list=OLAK5uy_...` | one album |
| `/watch?v=...` | one track, in the folder of its album |
| `/playlist?list=PL...` | a user playlist, in `Various Artists/<Playlist>/` |

Useful options:

- `-n`, `--dry-run`: show what the script would do. It changes no files.
- `--no-download`: do not download; only fill tags, cover, and lyrics of existing files.
- `--only albums` or `--only singles`: for artist URLs.
- `-c opus` or `-c m4a`: keep the original stream without re-encoding.
- `--genre "Doom Metal"`: set the genre explicitly.
- `--overwrite-tags`: replace existing tags with the YouTube Music data.
- `--cookies-from-browser chrome`: use your browser login. This gives Premium
  quality and access to age-restricted tracks.
- `--no-cookies`: do not use cookies, even if the config file sets them.
- `-o DIR`: use another library directory (default: `~/music`).

## YouTube Premium and the config file

Without a login, YouTube Music gives about 130 kbps (Opus 251 or AAC 140).
With YouTube Premium cookies, it gives about 256 kbps (AAC 141 or Opus 774).

To use your login every time, put default options into `~/.config/ytmd/config`.
Write one or more options per line. Lines that start with `#` are comments.

```
# ~/.config/ytmd/config
--cookies-from-browser chrome
```

Command-line options override the config file. Use `--no-config` to ignore it.
On Linux, Chrome and Brave encrypt cookies with a key in the system keyring.
The `secretstorage` package (in `requirements.txt`) reads that key.

Caution: YouTube can limit an account that downloads a lot.
For large downloads, such as a full discography, add `--sleep 5`.

The output is colored in a terminal. Set `NO_COLOR=1` to disable color,
or `FORCE_COLOR=1` to keep color in a pipe (for example, `| less -R`).

If some tracks fail, run the same command again. The script skips the existing files.

## Notes

- YouTube supplies only lossy audio. The MP3 file is a re-encode of it.
  It matches the library format, but it does not improve quality.
  Use `-c m4a` (AAC) or `-c opus` to keep the original stream without re-encoding.
  With Premium, `-c m4a` gives AAC 256 kbps, which most players support.
- If YouTube changes its site and downloads stop, update yt-dlp:

```bash
.venv/bin/pip install -U "yt-dlp[default]"
```

## Disclaimer

Use this tool only for content that you have the right to download.
Respect the YouTube Terms of Service and the copyright laws of your country.

## License

MIT. See [LICENSE](LICENSE).
