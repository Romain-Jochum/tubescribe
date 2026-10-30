# Tubescribe

[![CI](https://github.com/Romain-Jochum/tubescribe/actions/workflows/ci.yml/badge.svg)](https://github.com/Romain-Jochum/tubescribe/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Platform: macOS](https://img.shields.io/badge/platform-macOS-lightgrey.svg)
![Safari userscript](https://img.shields.io/badge/Safari-userscript-0fb5ee.svg)

**Download any YouTube video at the definition you pick, and get a Markdown transcript of it, from a button inside the YouTube player.**

Tubescribe adds a download button to YouTube's player in Safari. The button and its menu look like the player's own Settings controls. Choose the definition, see the file size, pick a transcription model and click **Download**. [yt-dlp](https://github.com/yt-dlp/yt-dlp) fetches the video on your Mac. If you want a transcript, a local [TypeWhisper](https://github.com/TypeWhisper/typewhisper-mac) model such as Parakeet writes it to a `.md` file next to the video.

<p align="center">
  <img src="docs/screenshots/menu.png" alt="The Tubescribe menu open in the YouTube player, next to the native Settings gear" width="620">
</p>

## Contents

- [Features](#features)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Usage](#usage)
- [Configuration](#configuration)
- [Limitations](#limitations)
- [Troubleshooting](#troubleshooting)
- [Uninstall](#uninstall)
- [Security](#security)
- [Development](#development)
- [Legal](#legal)
- [License](#license)

## Features

- **Looks native.** The button is a copy of the player's Settings button, and the menu uses YouTube's own menu styles, toggles and sub-menus.
- **Any definition.** The menu offers Audio (M4A), 2160p (4K), 1440p, 1080p, 720p, 480p, 360p, 240p or 144p, but only the definitions the current video actually has.
- **File size before you download.** Each option shows its estimated size in MB or GB, to one decimal.
- **Transcripts as Markdown.** You can choose any TypeWhisper model; local models such as Parakeet are the default. Unloaded models load on demand. Choose auto-detect, English or French, or translate to English.
- **Nothing runs while idle.** macOS starts the helper when you click and it quits a minute after its last job. There's no Terminal window to keep open and no background process.
- **Jobs survive closing Safari.** The work runs outside the browser. Reopen YouTube and the menu shows the job's progress or its result.
- **Live progress** in the menu: download percentage, merge, transcription.

## How it works

Tubescribe has two parts that work together.

| Part | Runs in | Job |
| :-- | :-- | :-- |
| [`tubescribe.user.js`](tubescribe.user.js) | Safari, through the [Userscripts](https://github.com/quoid/userscripts) extension | Draws the button and menu. Reads the available definitions and file sizes from the YouTube page. Sends the download request and shows progress. |
| [`helper/tubescribe.py`](helper/tubescribe.py) | macOS, as an on-demand launchd agent (Python standard library only) | Runs yt-dlp and ffmpeg, sends the audio to TypeWhisper, writes the Markdown transcript. |

1. The one-time `install` command registers a launchd agent. macOS then owns the listening socket on `127.0.0.1:8977`, and no helper process exists yet.
2. When you open the menu or click **Download**, the userscript connects to that socket and macOS starts the helper in about 0.1 s.
3. The helper runs yt-dlp, which downloads the streams and merges them into an MP4 or M4A file in `~/Downloads`. If **Transcribe** is on, the helper extracts the audio with ffmpeg, sends it to TypeWhisper's local API and writes `<title> [<video id>].md` next to the media file.
4. The userscript asks for the job's progress every second. The helper saves each finished job, so the result is still there after a Safari restart.
5. Sixty seconds after the last job and the last request, the helper exits.

> [!NOTE]
> The userscript can't talk to TypeWhisper directly, because TypeWhisper refuses requests from web pages, and Safari marks userscript requests as coming from youtube.com. The helper therefore proxies the model list and the transcription.

## Requirements

| Requirement | Why | Install |
| :-- | :-- | :-- |
| macOS | launchd agent, Safari | Tested on macOS 26 on Apple silicon |
| Safari with [Userscripts](https://apps.apple.com/app/userscripts/id1463298887) by quoid | Runs the userscript | Mac App Store (free) |
| [uv](https://docs.astral.sh/uv/) | Finds or downloads Python 3.12 for the helper | `brew install uv` |
| [yt-dlp](https://github.com/yt-dlp/yt-dlp) | Downloads the streams | `brew install yt-dlp` |
| [ffmpeg](https://ffmpeg.org/) | Merges video and audio, extracts audio | `brew install ffmpeg` |
| [Node.js](https://nodejs.org/) | JavaScript runtime yt-dlp needs for YouTube | `brew install node` |
| [TypeWhisper](https://github.com/TypeWhisper/typewhisper-mac) 1.8 or later, *optional* | Transcription, with its local HTTP API on port 8978 | Download from the TypeWhisper site |

You only need TypeWhisper for transcripts. Downloads work without it.

## Installation

> [!IMPORTANT]
> The agent runs the helper from the folder you clone into. Choose a permanent location; if you move the folder later, run the `install` command again.

1. **Install the tools.**

   ```sh
   brew install uv yt-dlp ffmpeg node
   ```

2. **Clone this repository and register the helper.**

   ```sh
   git clone https://github.com/Romain-Jochum/tubescribe.git ~/tubescribe
   cd ~/tubescribe
   uv run --no-project --python 3.12 helper/tubescribe.py install
   ```

   This writes `~/Library/LaunchAgents/io.github.romain-jochum.tubescribe.plist` and registers it with launchd. Nothing starts until the first request.

3. **Install the userscript.**
   1. Install **Userscripts** from the Mac App Store, then turn it on in Safari → Settings → Extensions.
   2. Open the Userscripts app and look at which scripts folder it uses.
   3. Copy [`tubescribe.user.js`](tubescribe.user.js) into that folder.
   4. On youtube.com, click the Userscripts toolbar icon and choose **Always Allow on This Website**.

4. **Set up TypeWhisper** (optional). Open TypeWhisper and turn on its local API server on port 8978. Download at least one model, for example Parakeet.

5. **Reload a YouTube video.** A download arrow appears to the left of the Settings gear.

## Usage

1. Open a video on `youtube.com/watch` and click the download arrow.
2. Check the settings. The menu remembers your last choices.

   | Row | Choices |
   | :-- | :-- |
   | **Definition** | Audio (M4A) or a video definition, each with its estimated size |
   | **Transcribe (.md)** | On or off |
   | **Model** | Any TypeWhisper model; the default is the model selected in TypeWhisper |
   | **Language** | Auto-detect, English, French, Translate → English |

3. Click **Download**. The row shows `Downloading 42%`, then `Processing…`, `Transcribing…` and finally `Saved + .md ✓`. Hover over the row to see the file paths, or the error if the job failed.
4. Find the files in `~/Downloads`:
   - `Video title [videoid].mp4`, or `.m4a` for audio only
   - `Video title [videoid].md`, which holds the title, link, channel, upload date, duration, the model used, and the transcript (with timestamps when the engine provides them)

You can close the tab or quit Safari; the job keeps going.

## Configuration

Set these variables when you run `install`; the agent keeps them.

| Variable | Default | Effect |
| :-- | :-- | :-- |
| `TUBESCRIBE_OUT_DIR` | `~/Downloads` | Folder for videos and transcripts |
| `TUBESCRIBE_TYPEWHISPER` | `http://127.0.0.1:8978` | TypeWhisper API address |
| `TUBESCRIBE_PORT` | `8977` | Helper port. If you change it, also change `HELPER` at the top of the userscript. |

```sh
TUBESCRIBE_OUT_DIR=~/Movies/YouTube uv run --no-project --python 3.12 helper/tubescribe.py install
```

## Limitations

> [!WARNING]
> YouTube changes often. When downloads start failing, update yt-dlp first: `brew upgrade yt-dlp`.

**Platform**

- **macOS and Safari only.** The helper relies on launchd, and the userscript was written and tested for Safari with quoid's Userscripts. Other browsers and script managers have not been tested.
- **Fixed tool locations.** The agent stores the folders of `yt-dlp`, `ffmpeg` and `node` at install time. If one of them moves, for example after a Node upgrade through nvm, run `install` again.

**Videos**

- **Only `youtube.com/watch` pages.** There is no button on Shorts, embedded players, `youtube-nocookie.com` or `music.youtube.com`, and no playlist downloads.
- **No signed-in content.** The helper does not pass your browser cookies to yt-dlp, so members-only, private and age-restricted videos fail. Live streams that are still running are not supported.
- **High definitions use VP9 or AV1.** YouTube serves 1440p and 2160p only in those codecs, so those MP4 files play in Safari and VLC but may not play in QuickTime Player. 1080p and below use H.264.
- **Sizes are estimates.** They add up the stream sizes YouTube's page reports for the streams the helper will pick; on one test video the estimate was within 0.2 %. If YouTube changes its page format, the menu may offer only Audio, and the download itself still works.

**Transcription**

- **TypeWhisper must be running** when the transcription step starts.
- **256 MiB upload limit,** which is TypeWhisper's own limit. That is about 4 hours of audio.
- **Translation depends on the engine.** Translate → English works only with engines that support it; Parakeet reports `supports_translation: false`.
- **Only two fixed languages.** Besides auto-detect, the menu offers English and French. Other languages need a one-line change to `LANGUAGES` in the userscript.

**Jobs**

- **No cancel button.** To stop a running job, run `launchctl kickstart -k gui/$(id -u)/io.github.romain-jochum.tubescribe`.
- **One job per menu.** You can start jobs in several tabs, but each menu shows only the last job it started.

## Troubleshooting

| Symptom | Fix |
| :-- | :-- |
| **No button in the player** | Check that Userscripts may run on youtube.com and that the page is a `/watch` page, then reload the page. |
| **Two download buttons** | An old copy of the script is still in the Userscripts folder. Remove it. |
| **"Helper not reachable"** | Run the `install` command. To check the agent: `launchctl print gui/$(id -u)/io.github.romain-jochum.tubescribe` |
| **Model shows "Unavailable"** | Hover over the row to read the error. Usually TypeWhisper is closed or its API server is off. |
| **"yt-dlp failed: …"** | Run `brew upgrade yt-dlp`. Members-only, private and age-restricted videos can't be downloaded (see [Limitations](#limitations)). |
| **Anything else** | Read the log: `tail -50 ~/Library/Logs/tubescribe.log` |

## Uninstall

```sh
cd ~/tubescribe
uv run --no-project --python 3.12 helper/tubescribe.py uninstall
rm -rf ~/Library/Caches/tubescribe ~/Library/Logs/tubescribe.log
```

Then delete `tubescribe.user.js` from your Userscripts folder.

## Security

- **Local only.** The helper accepts connections only on `127.0.0.1`.
- **Host check.** It answers only requests whose `Host` header is `127.0.0.1` or `localhost`, which blocks DNS rebinding.
- **Custom header.** Every request must carry `X-Tubescribe: 1`. A web page can't send a custom header to another origin without a CORS preflight, and the helper never answers one, so other websites can't drive it.
- **Strict input.** The helper checks the video id, the definition, the language and the model against strict patterns. It passes them to yt-dlp as an argument list, never through a shell.
- **No credentials.** Tubescribe stores no tokens, and it never reads your browser cookies.

## Development

```text
tubescribe.user.js      userscript: player button, menu, page parsing, job polling
helper/tubescribe.py    helper: launchd socket activation, HTTP API, yt-dlp, ffmpeg, TypeWhisper
tests/                  unit tests for both parts
```

```sh
PYTHONPATH=helper uv run --no-project --python 3.12 python -m unittest discover -s tests
uvx ruff check helper tests && uvx ruff format --check helper tests
node --check tubescribe.user.js && node --test tests/*.test.js
```

The helper's HTTP API, which every request reaches with the `X-Tubescribe: 1` header:

| Method and path | Purpose |
| :-- | :-- |
| `GET /health` | Liveness check, output folder |
| `GET /models` | TypeWhisper models, whatever their load status |
| `POST /jobs` | Start a job: `{"video_id", "mode", "transcribe", "model", "language"}` |
| `GET /jobs/<id>` | Job state, progress, file paths, error |

## Legal

Tubescribe is for personal use with content you have the right to download. Downloading from YouTube may break YouTube's Terms of Service, and copyright law applies to what you download. You are responsible for how you use this tool. Tubescribe is not affiliated with YouTube, Google or TypeWhisper.

## License

[MIT](LICENSE) © 2026 Romain Jochum
