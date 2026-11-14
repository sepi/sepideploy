# sepideploy

A deployment tool for Python web apps (Django, gunicorn, nginx, systemd) on a
bare Linux server: immutable releases, several instances side by side, a var
data snapshot before every switch, and every command executed on the server
shown beforehand and stored afterwards as a plain shell script.

- `SPEC-2.0.md`: what it does and how (the design).
- `MIGRATION-1.x.md`: moving an app from sepideploy 1.x (the Makefile and
  git subtree) to 2.0.
- `SPEC-3.0.md`: a partial draft of instance isolation.

## Install

sepideploy is a development dependency of the app, never a runtime one:

```sh
venv/bin/pip install -e ~/raf/sepideploy          # while working on sepideploy
```

The app configures it in `[tool.sepideploy]` of its `pyproject.toml`, and the
deploy host in a git-ignored `sepideploy.local.toml`:

```toml
install_host = "server.example.org"
```

## Use

```sh
sepideploy -n prepare --instance staging.example.org
sepideploy update --instance staging.example.org
sepideploy status
```

`-n` (`--dry-run`) probes the server (read-only) and prints the plan; nothing
runs. `--script` also prints the probe and the rendered script, in a dry run
or before a real run.

## Tests

```sh
PYTHONPATH=src python3 -m unittest discover -s tests
```
