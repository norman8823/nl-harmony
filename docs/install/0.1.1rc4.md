# Install Harmony 0.1.1rc4

[Release notes](https://github.com/norman8823/nl-harmony/releases/tag/v0.1.1rc4)

Harmony runs on macOS and Linux. You need Python 3.11 or later, Git, and a local project.
Download the wheel and checksum into a new temporary directory:

```sh
download_dir="$(mktemp -d)"
cd "$download_dir"
wheel=harmony_nlh-0.1.1rc4-py3-none-any.whl
curl -fLsS -O "https://github.com/norman8823/nl-harmony/releases/download/v0.1.1rc4/$wheel"
curl -fLsS -O "https://github.com/norman8823/nl-harmony/releases/download/v0.1.1rc4/SHA256SUMS"
shasum -a 256 -c SHA256SUMS
```

Continue only if verification reports OK. The expected wheel SHA-256 is `9f46cbbadd57eabf0112d920e2657bcd150622bd2a670cbd82f76ba895edfbfc`.

Choose a new environment path and replace `/path/to/your/project` with your project:

```sh
env_dir="$HOME/.local/share/harmony/0.1.1rc4/venv"
test ! -e "$env_dir" &&
  python3 -m venv "$env_dir" &&
  "$env_dir/bin/python" -m pip install --no-deps "$wheel" &&
  "$env_dir/bin/nlh" --version &&
  "$env_dir/bin/harmony" --project /path/to/your/project --port 0
```

Confirm that the version is `nlh 0.1.1rc4` and open the URL printed by Companion.
Use Companion Setup to connect an authenticated coding CLI if you want managed execution.
Ask before changing any user-level integration or starting a managed run.

## Upgrade an existing installation

Stop the existing Companion. After checking the downloaded wheel, run
`-m pip install --no-deps --upgrade "$wheel"` with the existing Harmony environment's
Python, then check `nlh --version` from that environment. Restart Companion with the same
project and configuration. Keep your repository and its workflow state.
