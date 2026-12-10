# ytmd: YouTube Music downloader

`ytmd` downloads albums, artists, playlists, and tracks from
[YouTube Music](https://music.youtube.com/) into a local music library.

```
~/music/<Artist>/<Year> - <Album>/01 - <Title>.mp3
```

The year is the year of the first release (from MusicBrainz). If an artist has more than one
release in a year, the folders of that year get the full date, for example
`2010-01-03 - <Album>`. Then sorting by name gives the chronological order.
The script renames the other folders of the year when it adds a new release.

For each track, the script:

- downloads the file if it does not exist (MP3 320 kbps by default);
- fills empty tags and keeps them the same as the other files of the album;
- takes the genre from the library or from MusicBrainz;
- saves `cover.jpg` and embeds the cover;
- adds lyrics from LRCLIB or YouTube Music (synced lyrics go to a `.lrc` file);
- writes the album sort tag `<release date> <album>`, so players sort albums by date;
- removes invisible characters (such as zero-width spaces) from names and tags.

The script finds existing folders and tracks with a loose name match.
If you run it again, it skips the existing files.

## Installation

Requirements: Python 3.10 or later, `ffmpeg`, and Node.js or Deno.

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
ln -s "$PWD/ytmd" ~/.local/bin/ytmd
```

## Usage

```bash
ytmd "https://music.youtube.com/channel/UCweAx0TIRdAylp6G1nviqbQ"
```

The script accepts artist (`/channel/`, `/@handle`), album (`/browse/MPREb_`, `OLAK5uy_`),
track (`/watch?v=`), and playlist (`/playlist?list=PL`) URLs.

Main options:

- `-n`: show what the script would do, without changes.
- `--no-download`: only update tags, cover, and lyrics of existing files.
- `-c m4a` or `-c opus`: keep the original stream without re-encoding.
- `--genre "Doom Metal"`: set the genre. The option also replaces the genre of existing files.
- `--overwrite-tags`: replace existing tags.
- `--cookies-from-browser chrome`: use your login (Premium quality, about 256 kbps).
- `-o DIR`: use another library directory (default: `~/music`).

Run `ytmd --help` for all options.

## Config file

Put default options into `~/.config/ytmd/config`, for example:

```
--cookies-from-browser chrome
```

Command-line options override the config file. `--no-config` ignores it.

Caution: YouTube can limit an account that downloads a lot.
For a full discography, add `--sleep 5`.

## Notes

- YouTube supplies only lossy audio. MP3 is a re-encode and does not improve quality.
- If downloads stop, update yt-dlp: `.venv/bin/pip install -U "yt-dlp[default]"`.
- Use this tool only for content that you have the right to download.

## License

MIT. See [LICENSE](LICENSE).
