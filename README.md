<picture>
  <source media="(prefers-color-scheme: light)" srcset="assets/hero-dia.svg">
  <img src="assets/hero-noche.svg" width="100%" alt="Shorts Forge">
</picture>

[Español](README.es.md)

**Write a shot list, get a vertical video.**

Time your captions and sound before recording a voiceover.

[Watch Orbit with sound (MP4, 9 s)](examples/orbit.mp4) · [Shot list](examples/orbit.md) · [Captions](examples/orbit.ass)

In an active Python 3.12 virtual environment, run these commands from the project root. You need no API key for either example.

```sh
python -m pip install -r requirements-dev.txt
python main.py demo
```

![Orbit. A rocket lifts off, clears the clouds and reaches a planet as each word lights up](assets/orbit.gif)

Open `out/orbit.mp4`. The demo also writes `out/orbit.ass`. Running it again replaces both files.

## Change the cut

Edit [orbit.json](examples/orbit.json) and rerun the demo. For Markdown, write one line per shot, such as `- 3 | climb | Leave the clouds behind.` Choose `launch`, `climb` or `orbit`.

```sh
python main.py demo examples/orbit.md --out out/cut.mp4
```

The demo accepts 1–30 shots of 1–30 seconds each. Keep to five words per second and 24 characters per word. It rounds to 24 fps and splits each shot evenly between words. The imageio-ffmpeg wheel supplies FFmpeg.

## Last Train

[Watch the silent short (MP4, 6 s)](examples/last-train.mp4) · [Edit the beat sheet](examples/last-train.json)

![Platform seven at 23:58. The words slide and punch into frame as the doors close](assets/last-train.gif)

This time the type carries the story. At 120 BPM, two beats hold a title for one second. Install FFmpeg with libass and FFprobe on PATH. Choose a new output directory for each run.

```sh
python main.py kinetic --spec examples/last-train.json --out out/last-train
```

Open `out/last-train/film.mp4`. Inspect `qa.json` for frame count, duration and decode checks.

## How it works

<picture>
  <source media="(prefers-color-scheme: light)" srcset="assets/flow-dia.svg">
  <img src="assets/flow-noche.svg" alt="Shot list to timeline to MP4 and ASS subtitles">
</picture>

| Stage | What you control |
|---|---|
| [Script](story_engine.py) | Supply the demo shots yourself or configure a writing provider and edit the [story world](canon.json). |
| [Trends](trends_engine.py) | Choose a country for Google Trends RSS. The default topic filter screens out tragedy, crime and politics before scripting. |
| [Voice](audio.py) | Try local Windows SAPI or eSpeak NG. Production options include [ElevenLabs](tts_engine.py) and [Edge TTS](tts_edge.py). |
| [Captions](subtitle_builder.py) | Turn word timings into editable ASS subtitles. |
| [Kinetic type](kinetic.py) | Set colors and beats. Slide a line in, punch it up or hold it still. |
| [Audio](audio_assembler.py) | Join an intro to narration and offset subtitle timing. The [demo](audio.py) synthesizes launch effects. |
| [Assembly](compositor.py) | Combine footage, captions and audio into the finished video. |
| [YouTube](youtube_uploader.py) | Preview metadata and visibility before you authorize a live client. |

## Before you publish

The Spanish production CLI reads [example jobs](jobs.example.json). Its upload command only previews entries in `output/`. The demos write to `out/`, so an empty upload list is normal.

The Python uploader defaults to a dry run and private visibility. A preview client refuses a live override on a single call. Live uploads require a separately configured client and credentials. A preview spends no YouTube quota. The client stops on HTTP 4xx errors, including quota refusals.

If the connection drops after sending a video, check YouTube before trying again. The [upload log](tests/test_upload_safety.py) records an uncertain result as `submission_unknown` and blocks a duplicate attempt even after a restart.

Review sensitive material yourself. The script filter drops audience names when a name or comment suggests a minor. It cannot review the finished video. External providers can incur charges. Keep [credentials](.env.example) local.

## Check the plan, upload preview and tests

If you edited `examples/orbit.json`, save your version elsewhere and restore the original before running pytest. The tests compare its shots and timings with `examples/orbit.md`.

```sh
python main.py run --dry-run
python main.py upload --list
python -m pytest -q
```

[Security](SECURITY.md) · [Contributing](CONTRIBUTING.md) · [MIT](LICENSE)
