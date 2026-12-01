# Contributing

Issues and pull requests are welcome.

- Run `.venv/bin/ruff check .`, `.venv/bin/python -m pytest -q` and, for the client,
  `./android/gradlew -p android testDebugUnitTest` before sending a change.
- Keep personal data out of commits: your rooms, tokens, addresses and captures belong in
  `config/`, `cache/` and `out/`, which are git-ignored.
- New presets must be your own work (MIT, like the rest). Say so in the first line of the `.milk`
  file, as the existing ones do, and add them to `vizengine/data/milk/README.md`. Presets from
  other packs are referenced by path and fetched by `scripts/setup.sh`, never committed.
- Do not commit lyrics, song audio, album art or renders of real songs.
