# Notes for Claude

- **Always deliver to `main`:** after committing and pushing a change on the working branch, open a
  pull request into `main` and merge it, unless the user says otherwise. The owner downloads the bot
  from `main`.
- The project is the Rust Console Edition Discord bot in `rce-discord-bot/` (Python, discord.py,
  aiohttp web interface). Run `python -m pytest -q` inside that folder before pushing.
- The bot UI, code comments and README are in English.
- **Always check the Android apps too** (`rce-discord-bot/android/`): every new feature or change must also work in
  (or be added to) the RCE Panel app (`app/`, native screens + the full panel in `WebActivity`) and, where players
  see it, the RCE Companion app (`companion/`). Raise `versionCode`/`versionName` in both `build.gradle` files when
  app code changes. The signed APKs in `android/dist/` (and `dist/versions.json`) can only be rebuilt with the signing
  key, which is never committed.
