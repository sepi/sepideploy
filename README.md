# sepideploy

Reusable `make`-based deploy tooling for Python apps packaged as a wheel and
installed on a server behind systemd, with optional nginx + Django support.

Defaults match the original Django/nginx/gunicorn layout this was extracted
from, so existing Django projects work with no configuration changes.
Non-Django, non-web apps (e.g. a periodic sync script run off a systemd
timer) work too, once configured — see "Configuring for non-Django apps"
below.

## Installing into a project

sepideploy is meant to be pulled into a consuming project as a **git
subtree** at `sepideploy/`, with a project-specific root `Makefile` that
sets a few variables and includes `sepideploy/makefile.inc`.

First time, from the consuming project's root:

```sh
git subtree add --prefix=sepideploy /home/rmancini/raf/sepideploy main --squash
```

(Once sepideploy has a shared remote, e.g. on GitLab, use that URL instead
of the local path.)

To pull in later updates to the toolkit itself:

```sh
git subtree pull --prefix=sepideploy /home/rmancini/raf/sepideploy main --squash
```

or, once the project's root `Makefile` includes `sepideploy/makefile.inc`:

```sh
make update-sepideploy
```

`update-sepideploy` runs the same `git subtree pull`, using the
`sepideploy_remote` / `sepideploy_ref` variables (defaulting to the local
checkout above and `main`) — override them in the project's Makefile once a
shared remote exists.

## Usage

In the consuming project's root `Makefile`:

```make
install_host=some.host
app_name=my_app
instance_name=my_app.example.com
nginx_server_name=example.com # used as nginx's server_name, if you have an nginx.conf

# Use to install from the wheels transferred to the server instead of
# downloading them again. Requires transitive_dependencies to have
# fetched wheels actually compatible with the server - see
# pip_download_args below if the server's Python version differs from
# the one used locally to build.
# pip_args=--no-index
pip_args=

include sepideploy/makefile.inc
```

Then bootstrap and deploy with:

```sh
make            # build + prepare + update (first deploy)
make update     # rebuild, reinstall, restart (subsequent deploys)
```

## What it expects from the consuming project

- A `pyproject.toml` that builds `app_name` as an installable wheel.
- A `requirements.txt` for `make transitive_dependencies` to vendor wheels
  from.
- Templated systemd units named `<app_name>@.service` / `<app_name>@.timer`
  in the project root (instantiated with `instance_name` at deploy time).
  Any number of `.service`/`.timer` units are picked up automatically.

Optional, auto-detected — not gated by a flag:

- A root `nginx.conf` template using `${app_name}`, `${instance_name}`,
  `${server_name}` and `${python_version}` placeholders (substituted via
  `envsubst`) — if present, `prepare` ships and configures it as an nginx
  site. If absent, nginx is skipped entirely.
- `app_name/manage.py` — if present, `build` runs Django's `collectstatic`
  first. If absent, it's skipped.

## Configuring for non-Django apps

The default install paths and `manage` target assume the Django layout this
was extracted from. For a plain Python app (no Django, maybe no web
component at all — e.g. a script driven purely by a systemd timer), override
in the consuming Makefile before the `include`:

```make
share_root=/usr/local/share/apps   # venv + wheel install, per app_name
etc_root=/usr/local/etc/apps       # per-instance config
var_root=/var/local/apps           # per-instance state
var_dirs=                          # no db/media to back up — leave empty
```

- `share_root` / `etc_root` / `var_root` default to the Django
  `/usr/local/share/django`, `/usr/local/etc/django`, `/var/local/django`
  paths; override any of them independently.
- `var_dirs` (default `db media`) lists the subdirectories of
  `var_root/instance_name` to create on `prepare` and to snapshot with
  `backup`/`restore-local`/`push-to-server`. Set it to whatever your app
  actually needs persisted, or leave it empty to disable those targets
  (they refuse to run against an empty `var_dirs` rather than silently
  producing an empty backup).
- Simply don't ship `nginx.conf` or `manage.py` to skip the web-specific
  steps (see above).
- `manage` stays Django-specific (`DJANGO_CONFIGURATION` env var +
  `<app_name>-manage` console script under `share_root`); it's just an
  unused target for non-Django apps.

## Proxy support

If the server needs an HTTP(S) proxy to reach PyPI (or anything else),
set `https_proxy` in the consuming Makefile. If some hosts must instead
bypass the proxy (e.g. an internal/direct-access API alongside a
proxy-only one), list them in `no_proxy` (comma-separated) — no code
changes needed, `pip` and any `requests`-based app already honor both
vars automatically:

```make
https_proxy=http://proxy.example.com:8080
no_proxy=internal-api.example.com
```

- `update` exports both before `pip install`.
- `prepare` writes whichever are set to `<etc_root>/<instance_name>/environment`
  (as `https_proxy`/`HTTPS_PROXY` and `no_proxy`/`NO_PROXY`). Nothing consumes
  this file automatically — add `EnvironmentFile=-<etc_root>/%i/environment`
  to a unit that needs them at runtime too (the leading `-` makes it
  optional, so units that don't need it are unaffected). `<etc_root>` isn't
  templated into the unit file automatically — hardcode it to match
  whatever `etc_root` is set to in the Makefile.

## Make targets

- `build` — builds the wheel and downloads its transitive dependencies into
  `dist/packages`; runs Django's `collectstatic` first if `manage.py` is
  present.
- `prepare` — first-time server setup: uploads the systemd units (and
  `nginx.conf`, if present), creates instance directories, sets up the
  nginx site if applicable, and a venv. Safe to re-run; existing
  nginx/systemd config files are not overwritten unless
  `CLOBBER_NGINX_CONF=1` / `CLOBBER_SYSTEMD_CONF=1` is passed.
- `update` — installs the built wheel + dependencies into the server venv
  and restarts the main service.
- `restart` — restarts `<app_name>@<instance_name>.service`.
- `manage` — runs a Django management command on the server, e.g.
  `make manage COMMAND=migrate`.
- `upload-var` — uploads local `var_dirs` to the server's tmp dir.
- `update-sepideploy` — pulls the latest sepideploy toolkit via
  `git subtree pull`.

## Backup & restore

Operates over `var_dirs` (default `db media`); no-ops with an error if
`var_dirs` is empty.

- `backup` — stops the service, tars up `var_dirs` on the server into a
  timestamped archive, restarts the service.
- `list-backups` — lists archives available on the server.
- `download-backup` — downloads a backup locally (latest by default, or
  `BACKUP=<filename>`).
- `restore-local` — extracts a local backup over the local `var_dirs`
  (asks for confirmation).
- `push-to-server` — overwrites the server's `var_dirs` with local copies,
  taking a server-side backup first (asks for confirmation).
- `backup-and-download`, `pull-and-restore-local` — convenience compounds
  of the above.

## Timers

`prepare` only `enable`s service/timer units, it never starts them. Firing
a timer at prepare-time could hit a half-installed app (code isn't in the
venv yet, migrations haven't run on a first deploy). Starting a timer is a
deliberate step left to the admin, e.g. `ssh $(install_host) sudo systemctl
start <name>.timer`.
