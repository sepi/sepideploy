# sepideploy

Reusable `make`-based deploy tooling for Django apps packaged as a wheel and
installed on a server behind nginx + systemd + gunicorn.

Intended to be pulled into a consuming project as a git subtree at
`sepideploy/`, with a project-specific root `Makefile` that sets a few
variables and includes `sepideploy/makefile.inc`.

## Usage

In the consuming project's root `Makefile`:

```make
install_host=some.host
app_name=my_app
instance_name=my_app.example.com
nginx_server_name=example.com # used as nginx's server_name

# Use to install from the wheels transferred to the server instead of
# downloading them again. Can cause problems if server/local Python
# versions differ.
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
- A root `nginx.conf` template using `${app_name}`, `${instance_name}`,
  `${server_name}` and `${python_version}` placeholders (substituted via
  `envsubst`).
- Templated systemd units named `<app_name>@.service` / `<app_name>@.timer`
  in the project root (instantiated with `instance_name` at deploy time).
  Any number of `.service`/`.timer` units are picked up automatically.
- A `requirements.txt` for `make transitive_dependencies` to vendor wheels
  from.

## Make targets

- `build` — collects static files, builds the wheel and downloads its
  transitive dependencies into `dist/packages`.
- `prepare` — first-time server setup: uploads `nginx.conf` and the systemd
  units, creates instance directories, sets up the nginx site and a venv.
  Safe to re-run; existing nginx/systemd config files are not overwritten
  unless `CLOBBER_NGINX_CONF=1` / `CLOBBER_SYSTEMD_CONF=1` is passed.
- `update` — installs the built wheel + dependencies into the server venv
  and restarts the main service.
- `restart` — restarts `<app_name>@<instance_name>.service`.
- `manage` — runs a Django management command on the server, e.g.
  `make manage COMMAND=migrate`.
- `upload-var` — uploads local `db`/`media` to the server's tmp dir.

## Backup & restore

- `backup` — stops the service, tars up `db/` + `media/` on the server into
  a timestamped archive, restarts the service.
- `list-backups` — lists archives available on the server.
- `download-backup` — downloads a backup locally (latest by default, or
  `BACKUP=<filename>`).
- `restore-local` — extracts a local backup over the local `db/`/`media/`
  (asks for confirmation).
- `push-to-server` — overwrites the server's `db/`/`media/` with local
  copies, taking a server-side backup first (asks for confirmation).
- `backup-and-download`, `pull-and-restore-local` — convenience compounds
  of the above.

## Timers

`prepare` only `enable`s service/timer units, it never starts them. Firing
a timer at prepare-time could hit a half-installed app (code isn't in the
venv yet, migrations haven't run on a first deploy). Starting a timer is a
deliberate step left to the admin, e.g. `ssh $(install_host) sudo systemctl
start <name>.timer`.
