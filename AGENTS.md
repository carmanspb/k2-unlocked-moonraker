# K2 Unlocked Moonraker agent instructions

Moonraker is part of K2 Unlocked. Follow the [main AGENTS.md](https://github.com/carmanspb/k2-unlocked/blob/main/AGENTS.md). Prefer `../k2-unlocked/AGENTS.md` after verifying the sibling's Git remote is `carmanspb/k2-unlocked`. Use GitHub if the local file is unavailable. Report when neither source is accessible.

## Moonraker-specific rules

- Moonraker owns API and backend integration and service controls. Open K2 PRs against `develop` in `carmanspb/k2-unlocked-moonraker`. Follow the [contribution guide](docs/contributing.md) for commit sign-off.
- From the repository root, use a Python 3.10+ virtual environment with Moonraker and its test plugins installed: `python -m pip install -e . 'pytest>=7' 'pytest-asyncio>=0.17.2' 'pytest-timeout>=2.1.0'`. The test fixtures need OpenSSL.
- Run `python -m pytest tests/test_config.py` for a focused config check or `python -m pytest` for the suite. For tests that start Klipper, pass `--klipper-path <checkout>` and, if needed, `--klipper-exec <python>`. See [pytest.ini](pytest.ini) and [conftest.py](tests/conftest.py).
- Use the Flake8 and mypy versions and flags in the [CI workflow](.github/workflows/test_code.yaml).

- Keep `Upstream_Moonraker` as the pristine upstream synchronization branch. Integrate upstream changes through `develop` and promote `develop` to `main` with a merge commit. Follow the [shared release pipeline](https://github.com/carmanspb/k2-unlocked/blob/develop/docs/development/package-releases.md).
