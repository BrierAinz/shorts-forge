# Contributing

Use Python 3.12 in a fresh virtual environment. Run these commands from the project root.

```sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

Add a failing regression test before fixing a bug. Keep tests offline and use temporary directories for generated files. For new scenes, check contrast, caption timing and sound with a short synthetic script. Include the origin and licensing of any new assets.

Set KINETIC_SMOKE=1 with FFmpeg and FFprobe on PATH to include the encoder checks.
