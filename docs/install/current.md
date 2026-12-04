# Install Harmony 0.1.1rc3

[Release notes](https://github.com/norman8823/nl-harmony/releases/tag/v0.1.1rc3)

Harmony runs on macOS and Linux. You need Python 3.11 or later, Git, and a local project.
Download the wheel and checksum into a new temporary directory:

```sh
download_dir="$(mktemp -d)"
cd "$download_dir"
wheel=harmony_nlh-0.1.1rc3-py3-none-any.whl
curl -fLsS -O "https://github.com/norman8823/nl-harmony/releases/download/v0.1.1rc3/$wheel"
curl -fLsS -O "https://github.com/norman8823/nl-harmony/releases/download/v0.1.1rc3/SHA256SUMS"
shasum -a 256 -c SHA256SUMS
```

Continue only if verification reports OK. The expected wheel SHA-256 is `8a6cb1f5cb12711c51e52b0755b49751059c95030620a0af915375785f8958df`.

Choose a new environment path and replace `/path/to/your/project` with your project:

```sh
env_dir="$HOME/.local/share/harmony/0.1.1rc3/venv"
test ! -e "$env_dir" &&
  python3 -m venv "$env_dir" &&
  "$env_dir/bin/python" -m pip install --no-deps "$wheel" &&
  "$env_dir/bin/nlh" --version &&
  "$env_dir/bin/harmony" --project /path/to/your/project --port 0
```

Confirm that the version is `nlh 0.1.1rc3` and open the URL printed by Companion.
Use Companion Setup to connect an authenticated coding CLI if you want managed execution.
Ask before changing any user-level integration or starting a managed run.

## Upgrade an existing installation

Stop the existing Companion. After checking the downloaded wheel, run
`-m pip install --no-deps --upgrade "$wheel"` with the existing Harmony environment's
Python, then check `nlh --version` from that environment. Restart Companion with the same
project and configuration. Keep your repository and its workflow state.
