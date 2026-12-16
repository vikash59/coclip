# GitHub Copilot Instructions — CoClip

- Stack: Python 3.13 stdlib backend (`coclip.py`), SQLite (`coclip.db` or `COCLIP_DATA_DIR`), vanilla JS/HTML/CSS frontend (`static/`), deployed on Vercel via `Dockerfile.vercel` and Ubuntu WSL via `start_ubuntu_cloudflared.sh`.
- Keep zero external Python runtime dependencies in `coclip.py`.
- Always run `python -m unittest discover -v` after backend or API changes (`test_coclip.py`).
- Preserve security invariants: SHA-256 hashed session tokens in `sessions`, strong password validation, login rate limiting, and pure-Python WebAuthn ES256 signature verification.
- Keep `static/sw.js` cache version bumped when modifying frontend HTML/JS/CSS assets.
