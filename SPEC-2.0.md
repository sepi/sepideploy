# sepideploy 2.0

sepideploy is a deployment tool for Python web apps (Django, gunicorn, nginx,
systemd) on a bare Linux server. It installs each version of an app once as an
immutable release with its own virtualenv. Several instances of the app, such
as production and staging, run side by side, each with its own configuration,
var data, systemd units and nginx site, and each linked to one release.
Activating a release on an instance first takes a var data snapshot (files and
PostgreSQL databases), then runs the Django migrations, so every instance
switch can be rolled back. Var data snapshots can also be restored, copied to
another instance, downloaded and uploaded. Every instance switch is recorded in
the instance's release history. Every command executed on the remote machine
can be reviewed beforehand as a shell script and is stored afterwards. The tool
is agentless: it runs on the developer's machine and needs nothing on the
server besides ssh, sudo and standard system tools.

Migrating from 1.x is described in `MIGRATION-1.x.md`.

## 1 Concepts

### 1.1 Release

A release is an installed build of the app and its dependencies. It is
identified by a release id derived from git. A release is installed once and
never modified afterwards.

### 1.2 Instance

An instance is one running deployment of the app. It consists of its
configuration, var data, socket, systemd units and nginx site. Each instance
links to exactly one release, its current release. A release may be linked by
any number of instances.

### 1.3 Var data

Var data is an instance's state. It consists of the files in the instance's
`var_dirs` (e.g. `db/`, `media/`) and its databases.

### 1.4 Snapshot

A snapshot is a serialized copy of an instance's var data, stored on the
server. sepideploy takes one before every activation and every restore; the
user can take more at any time.

### 1.5 Release history

Every switch of an instance's current release leaves a link to the release
being replaced, named by the time of the switch. These links form the
instance's release history and are the targets of rollbacks.

### 1.6 App

An app is the Python project that sepideploy deploys: a git repository with a
`pyproject.toml`, pinned dependencies, systemd unit templates and, for web
apps, an nginx snippet. What exactly an app has to provide is listed in 5.5.

## 2 On the server

### 2.1 Roots and layout

All server paths derive from six roots, `app_name`, the instance name and
the release id. The roots follow the FHS: installed software lives in
`/usr/local`, everything that changes while the system runs in `/var`.

| Root           | Default                         | Holds                                                     |
|----------------|---------------------------------|-----------------------------------------------------------|
| `lib_root`     | `/usr/local/lib/django`         | releases and uploads during installs                      |
| `etc_root`     | `/usr/local/etc/django`         | instance configuration                                    |
| `var_root`     | `/var/local/django`             | per instance: release links, records, var data, snapshots |
| `log_root`     | `/var/log/sepideploy`           | scripts that ran                                          |
| `systemd_root` | `/usr/local/lib/systemd/system` | unit files                                                |
| `nginx_root`   | `/etc/nginx`                    | nginx server blocks and snippets                          |

```
<lib_root>/<app_name>/
├── incoming/<id>/              (during install)
└── releases/<id>/
    ├── bin/
    ├── static
    ├── units/
    ├── nginx.conf
    └── RELEASE

<etc_root>/<instance>/
├── .env                        (created by prepare, filled in by the admin)
├── pgpass                      (created by prepare, filled in by the admin: database passwords, 2.8)
└── environment                 (proxy variables, if configured)

<var_root>/<instance>/
├── current-release -> <lib_root>/<app_name>/releases/<id>
├── previous-release-<YYYYMMDDTHHMMSSZ> -> <lib_root>/<app_name>/releases/<id>   (one per switch)
├── databases
├── units
├── <var_dirs>/
└── snapshots/<snapshot id>/
    ├── files/
    ├── db/<alias>.dump
    ├── SNAPSHOT
    └── SHA256SUMS

<log_root>/<app_name>/<script name>.sh

<systemd_root>/<unit>@<instance>.<type>
<nginx_root>/sites-available/<instance>
<nginx_root>/sites-enabled/<instance> -> ../sites-available/<instance>
<nginx_root>/sepideploy/<instance>.conf
```

Others write these paths:

| Path                                                     | Written by                      |
|----------------------------------------------------------|---------------------------------|
| `<etc_root>/<instance>/.env`                             | the admin (created by `prepare`) |
| `<etc_root>/<instance>/pgpass`                           | the admin (created by `prepare`, 2.8) |
| `/etc/systemd/system/<target>.wants/<unit>@<instance>.*` | `systemctl enable`              |
| `/etc/systemd/system/<unit>@<instance>.<type>.d/*.conf`  | the admin (`systemctl edit`)    |
| `/run/<instance>/<instance>.sock`                        | systemd (`RuntimeDirectory=%i`) |

Locally, sepideploy uses `dist/releases/<id>/` (builds), `dist/scripts/`
(rendered scripts), `dist/snapshots/<instance>/` (downloaded snapshots) and
`sepideploy.local.toml` (local configuration).

- Links within a root are relative (e.g. `static`, `sites-enabled/<instance>`).
  Links between roots are absolute (`current-release`, `previous-release-…`),
  so `ls -l` shows directly which release an instance runs, and they keep
  working if a root or one of its parents is itself a link.
- `cleanup` and `status` find an app's instances by scanning
  `<var_root>/*/current-release` for targets below
  `<lib_root>/<app_name>/releases/`.
- Everything sepideploy creates is owned by root, except the `var_dirs`, which
  are owned by `user` (default `www-data`).

Example for `app_name` `my_app`, instance `staging.example.org`, release
`v1.2.0-py311` and the default roots:

```
/usr/local/lib/django/my_app/releases/v1.2.0-py311/bin/gunicorn
/usr/local/lib/django/my_app/releases/v1.2.0-py311/static -> lib/python3.11/site-packages/my_app_static
/var/local/django/staging.example.org/current-release
    -> /usr/local/lib/django/my_app/releases/v1.2.0-py311
/var/local/django/staging.example.org/previous-release-20261112T101500Z
    -> /usr/local/lib/django/my_app/releases/v1.1.0-py311
/var/local/django/staging.example.org/snapshots/20261112T101500Z-pre-v1.2.0-py311/db/default.dump
/usr/local/lib/systemd/system/my_app@staging.example.org.service
/var/log/sepideploy/my_app/20261112T101500Z-activate-staging.example.org.sh
/etc/nginx/sepideploy/staging.example.org.conf
```

### 2.2 Releases

The release id is derived from the git state of the app's repository:

| HEAD                            | Id                          |
|---------------------------------|-----------------------------|
| tagged                          | `<tag>-py<XY>`              |
| untagged, tag in history        | `<last tag>+g<sha>-py<XY>`  |
| no tag in history               | `g<sha>-py<XY>`             |
| dirty tree (`--overwrite` only) | any of the above + `.dirty` |

`<sha>` is the commit's sha, shortened to 12 hex digits, and `<XY>` the
version of the server's `python3`. Release ids are only meaningful if the
dependencies are pinned and tags are never moved.

A release is a venv. All commands except `install` and `cleanup` rely only on
these entries (the release contract):

- `bin/` holds the entry points, e.g. `gunicorn` and `<app_name>-manage`.
- `static` links to `lib/python<X.Y>/site-packages/<app_name>_static`.
- `units/` holds the app's systemd unit templates (see 2.4).
- `nginx.conf` holds the app's nginx snippet, if the app has one (see 2.5).
- `RELEASE` records the id, type, commit sha, tag, app version, Python version
  and install time. It is written last, so a release without `RELEASE` is
  incomplete.

Three rules keep releases reliable:

- A release is built at its final path `releases/<id>` and never moved,
  because venv scripts hard-code the venv's path.
- A release is never modified after install. `install --overwrite` replaces
  it as a whole (see 3.2).
- A release that any instance links as `current-release` is never deleted.

### 2.3 Instances

An instance's directory `<var_root>/<instance>/` holds, besides its var data
and snapshots, its release links and records:

- `current-release` links to the instance's release, with an absolute path.
  It is switched atomically with
  `ln -s <target> current-release.new && mv -T current-release.new current-release`.
- `previous-release-<YYYYMMDDTHHMMSSZ>` (ISO 8601 basic format, UTC) is
  created by every switch and links the release being replaced. An instance's
  first switch creates none. Together, these links are the release history:
  each one records which release ran until when. They are never deleted
  automatically. `cleanup` may delete their releases; the links then dangle
  but still name the release id.
- `databases` lists the instance's databases (see 2.7).
- `units` lists the names of the instance's unit files (see 2.4).

The instance's configuration lives in `<etc_root>/<instance>/`. The admin
writes `.env`. If a proxy is configured, `environment` holds `https_proxy`,
`HTTPS_PROXY`, `no_proxy` and `NO_PROXY`; units that need them opt in with
`EnvironmentFile=-<etc_root>/%i/environment`.

Paths inside unit files and the nginx snippet point through `current-release`.
systemd and nginx therefore follow a switch as soon as a process starts or a
file is opened; a running process keeps its release:

| File          | Path                                                                           |
|---------------|--------------------------------------------------------------------------------|
| unit files    | `ExecStart=<var_root>/%i/current-release/bin/…`                                |
| nginx snippet | `alias <var_root>/<instance>/current-release/static;`                          |
| nginx snippet | `alias <var_root>/<instance>/media;`, socket `/run/<instance>/<instance>.sock` |

### 2.4 systemd units

- Each release carries the app's unit templates in `units/` (see 5.5).
  sepideploy installs no templates. Instead, each instance gets
  instance-specific unit files: the templates of its release, copied unchanged
  to `<systemd_root>/<unit>@<instance>.<type>`. A release's units therefore
  apply only to the instances linking it.
- Unit files are not rendered by sepideploy. They contain the absolute paths
  of the configured roots as plain text, which must therefore match the
  configuration, and use systemd's `%i` for the instance.
- `<systemd_root>` defaults to `/usr/local/lib/systemd/system`, the directory
  of the unit search path meant for locally installed software. This leaves
  `/etc/systemd/system` to the admin: drop-ins there (`systemctl edit`) take
  precedence and survive switches.
- Whether a unit is enabled is the admin's decision. sepideploy enables only
  the main service `<app_name>@<instance>.service`, on an instance's first
  activation. It never enables a timer: timers run jobs that change data or
  send mail, so the admin starts each one explicitly with
  `systemctl enable --now <unit>@<instance>.timer`. `systemctl disable`,
  `enable` and `mask` by the admin persist across switches (see 3.3).

### 2.5 nginx site

An instance's nginx configuration consists of two files with different
owners:

| File                                      | Content                                                   | Owner                         |
|-------------------------------------------|-----------------------------------------------------------|-------------------------------|
| `<nginx_root>/sites-available/<instance>` | the server block: `listen`, `server_name`, TLS, `include` | the instance (admin, certbot) |
| `<nginx_root>/sepideploy/<instance>.conf` | the app's snippet: locations, `proxy_pass`, headers, …    | the release                   |

The server block is created by sepideploy on the instance's first activation,
from a template built into sepideploy, the same for every app and instance:

```nginx
server {
    listen 80;
    listen [::]:80;
    server_name <instance, or its entry in server_names>;
    include <nginx_root>/sepideploy/<instance>.conf;
}
```

A relative link in `sites-enabled/` enables it. After that, sepideploy never
writes it again: it belongs to the instance. The admin runs certbot
(`certbot --nginx`), which adds TLS and a redirect to it, and may add anything
else, e.g. access restrictions for a staging instance. The probe checks that
the `include` is still there and warns if it is not. The activation that
creates the block hints at the certbot command, and PROBE RESULTS marks a
server block without `ssl_certificate` as running without TLS.

The snippet is the repository's `nginx.conf`, carried by each release:

- It contains only directives that are valid inside a server block, such as
  `location`, `proxy_pass` and `client_max_body_size`.
- It contains the absolute paths of the configured roots as plain text. The
  only value substituted is `@instance@`, the instance name. Any other `@…@`
  left in the file stops the build.
- Every switch writes the snippet of the new release, so code and nginx
  configuration always match, also after a rollback. certbot does not touch
  the snippet, since it contains no `server_name`.

While an instance is stopped (during `activate` and `restore-snapshot`), nginx cannot
reach its socket. The snippet should therefore show a maintenance page, with
status 503 so that clients and search engines treat it as temporary:

```nginx
error_page 502 504 =503 /maintenance.html;
location = /maintenance.html {
    root /var/local/django/@instance@/current-release/static/;
    internal;
    add_header Retry-After 120 always;
}
```

The page is part of the app's static files, so it is versioned with the app.
nginx shows it whenever the app does not answer, also after a crash. Apps
without `nginx.conf` get neither file.

### 2.6 Var data and snapshots

An instance's var data consists of `<var_root>/<instance>/<var_dirs>/`, owned
by `user`, and the databases listed in the instance's `databases`.

A snapshot's id is `<YYYYMMDDTHHMMSSZ>-<label>`. The label is given by the
user (default `manual`), or is `pre-<release id>` for snapshots taken by
`activate` and `pre-restore` for those taken by `restore-snapshot`.

A snapshot contains:

- `files/`, a copy of `var_dirs`, made with `rsync --link-dest` against the
  previous snapshot, so unchanged files are hard links;
- `db/<alias>.dump`, a `pg_dump -Fc` of each PostgreSQL database, made as its
  owner (2.8), compressed with zstd if the server's `pg_dump` is version 16
  or later, otherwise with pg_dump's default gzip;
- `SNAPSHOT`, which records the instance, the release linked at the time, the
  label, the time, and for each database alias its name, owner role and
  extensions;
- `SHA256SUMS`, the checksums of the dumps (not of `files/`).

Snapshots are owned by root with mode `0700`. They contain personal data, so
they are transferred only over ssh, and local copies in `dist/snapshots/` are
git-ignored.

### 2.7 Django apps

An app counts as a Django app if its release has `bin/<app_name>-manage`.

- `manage` runs `<release>/bin/<app_name>-manage` as
  `sudo -u <user> env DJANGO_INSTANCE=<instance> <manage_env>`, where
  `manage_env` defaults to `DJANGO_CONFIGURATION=Prod`.
- The `databases` file is derived from the app's `DATABASES` setting, read
  with `manage shell -c`. It records, for each alias:
  - for PostgreSQL (`postgresql` and `postgis` engines): the database name,
    the owner role (`USER`) and the port (`PORT`, default 5432);
  - for SQLite (`sqlite3` and `spatialite` engines): the path; the file itself is covered by `var_dirs`.

  The file is refused if a PostgreSQL `HOST` is not local (empty,
  `localhost`, `127.0.0.1`, `::1`, or a socket directory), if another
  instance's `databases` names the same database, or if sepideploy cannot log
  in to the database as its owner with the instance's `pgpass` (2.8).
- `activate` runs `check` and `migrate`.
- After a restore, sepideploy runs
  `<app_name>-manage post_restore --source <instance>` if the app defines that
  command. An app uses it, for example, to set the `Site` domain to the
  target's and to empty the outgoing mail queue.

Other apps have no activation steps, and their snapshots contain files only.

### 2.8 Database access

sepideploy never connects to PostgreSQL as a superuser. Everything it does
with a database (probing, dumping, restoring) it does as that database's
owner role, the role the app itself uses. So a command for one instance can
reach only that instance's databases: even a mistake, such as a staging
`.env` that names production's database, ends at the login.

- **Credentials:** `<etc_root>/<instance>/pgpass`, a libpq password file
  that `prepare` creates (root, mode `0600`) and the admin fills in, with one
  line per database of the instance:

  ```
  localhost:5432:<database>:<owner role>:<password>
  ```

  The file belongs to the deployment, not to the app: sepideploy never reads
  the app's `.env`. The password is the one in the app's own configuration.
- **Connection:** sepideploy runs the PostgreSQL client tools as root, which
  can read the file, over TCP to `localhost`:
  `sudo env PGPASSFILE=<etc_root>/<instance>/pgpass pg_dump -h localhost -p <port> -U <owner> -d <database> …`.
  PostgreSQL's default password authentication for `localhost` suffices; no
  `pg_hba.conf` entry is needed.
- **Two sources must agree:** the database inventory (from the app's
  settings, 2.7) names the databases, and `pgpass` holds credentials only for
  the instance's own. A database in the inventory without a working `pgpass`
  login is refused while planning, as is a `pgpass` whose mode lets others
  read it (libpq would ignore it); `prepare` corrects the mode.
- **What the owner can do:** dump its database; read its size and installed
  extensions; drop what it owns (`DROP OWNED BY <owner>`) and restore a dump
  as itself. It cannot create or drop databases, roles or extensions; these
  stay with the admin (3.1).
- **Extensions:** created once by the admin as superuser (e.g. PostGIS). The
  extension and its configuration tables (such as `spatial_ref_sys`) are
  owned by the superuser, so a restore neither drops nor recreates them.
- **Limit:** objects in the database owned by a third role survive
  `DROP OWNED BY <owner>` and can make a restore fail on a conflict. Django
  apps do not create such objects.

## 3 Lifecycle

This section follows the order of a first deployment. Each step is a command
(see 5.1); section 4 describes how commands run.

### 3.1 Preparing an instance

`prepare` sets up the directories of an instance:

- It creates `<lib_root>/<app_name>/{releases,incoming}`,
  `<var_root>/<instance>/`, `<log_root>/<app_name>/` and `<systemd_root>`.
- It sets `<etc_root>/<instance>/` to group `<user>`, `g+r`, `o-rwx`.
- If `https_proxy` or `no_proxy` is set, it writes
  `<etc_root>/<instance>/environment` with mode `0640` and group `<user>`.
- It creates the missing `<var_root>/<instance>/<var_dirs>/` and sets group
  `<user>`, `g+rwx`, `o-rwx` on the directories themselves, not on their
  contents.
- It creates `<etc_root>/<instance>/.env` and `<etc_root>/<instance>/pgpass`
  if they are missing, each with a comment header only, and sets their
  rights every time: `.env` `root:<user>` `0640` (the app reads it, no one
  else), `pgpass` `root:root` `0600` (libpq ignores a password file that
  others can read). It never changes their contents.
- For each variable in `env_secrets` (e.g. `DJANGO_SECRET_KEY`) that `.env`
  has no line for, it appends one with a random value
  (`secrets.token_urlsafe(50)`), generated on the server while the script
  runs: the value appears neither in the script nor in its output, every
  instance gets its own, and an existing value is never replaced.

`prepare` can be run any number of times. It never writes unit files or nginx
files. The admin fills in `.env` and `pgpass` (2.8), e.g. with `sudoedit`,
which keeps their rights, and creates the PostgreSQL role, the database and
its extensions, e.g.:

```sh
sudo -u postgres createuser --pwprompt <owner>
sudo -u postgres createdb -O <owner> <database>
sudo -u postgres psql -d <database> -c 'CREATE EXTENSION postgis' \
    -c 'REVOKE CONNECT, TEMPORARY ON DATABASE "<database>" FROM PUBLIC' \
    -c 'REVOKE CREATE ON SCHEMA public FROM PUBLIC'
```

### 3.2 Installing a release

`install [--ref <git ref>] [--overwrite] [--extra-pip-args <args>]` builds a
release locally and installs it on the server, which needs no network access
for it:

1. sepideploy determines the release id (see 2.2). If a complete release with
   the same sha already exists, there is nothing to do. If the existing
   release has a different sha, or the working tree is dirty, the install is
   refused unless `--overwrite` is given.
2. It builds the release locally into `dist/releases/<id>/`, always from
   scratch:
   - it runs `collectstatic`, if `<app_name>/manage.py` exists, and builds the
     app's wheel;
   - it collects a wheel for every entry of `requirements.txt`: wheels that
     exist for the server's Python version and platform are downloaded;
     others, such as git dependencies and packages published only as
     source (named by pip's "No matching distribution found"), are built
     locally, and the build refuses those that do not come out pure Python,
     naming the two ways out: a version with a wheel for the server, or
     running sepideploy from a venv on the server's Python version;
   - it checks that the dependency wheels satisfy each other's
     requirements: pip resolves them for the server's Python and platform
     against only these wheels, installing nothing (`pip install --dry-run
     --no-index`), and names a missing one, such as a setuptools that
     pip-compile left out; a dependency's requirement given as a URL
     (`foo @ git+https://…`) is checked by name only;
   - it copies the unit templates and `nginx.conf`, and refuses other files
     named `*@.service` or `*@.timer` and placeholders other than
     `@instance@`;
   - it writes `BUILD` with the id, the sha and the app version.
3. It uploads the build to `<lib_root>/<app_name>/incoming/<id>/`.
4. On the server, it removes an incomplete `releases/<id>`.
5. With `--overwrite`, it stops the instances linking `<id>` and moves
   `releases/<id>` to `releases/<id>.old`.
6. It creates the venv and installs the uploaded wheels as a fixed set
   (`pip install --no-index --no-deps`). Since `requirements.txt` is fully
   pinned, this set is the complete resolution; pip never follows direct URLs
   in the app's metadata, and no package code runs during the install. It
   then runs `pip check`, links `static` and copies the units and
   `nginx.conf`.
7. It writes `RELEASE`, removes `releases/<id>.old` and `incoming/<id>`, and
   starts the instances stopped in step 5.

If the install fails, `releases/<id>` stays incomplete and `incoming/<id>` is
kept for inspection; with `--overwrite`, `.old` is moved back. `--ref` builds
from the given commit in a temporary worktree. `--overwrite` runs no
migrations; `activate` does that. `extra_pip_args` (or `--extra-pip-args`) is
appended to every pip call.

### 3.3 Activating a release

`activate --release R` switches instance X to the installed release R:

1. If R already is X's current release, there is nothing to do. If R is
   incomplete, the activation is refused.
2. sepideploy runs `check` with R against X's configuration and reads X's
   databases with R (see 2.7). If R has `nginx.conf`, it also tests R's
   snippet: it puts the snippet in place (and, if X has no server block yet,
   the server block too), runs `nginx -t` and restores the previous state,
   without reloading nginx. If any of this fails, it aborts and leaves X
   untouched.
3. It stops X: of X's units and the unit names R would give X, those that are
   active, first the timers, then other services (running jobs), then the
   main service.
4. It takes the snapshot `pre-<R>` (see 3.5).
5. It runs `migrate` with R. If that fails, it restores the snapshot, starts
   X on its current release (if it has one) and aborts.
6. It switches X to R:
   1. it creates `previous-release-<ts>` (except on X's first switch) and
      relinks `current-release`;
   2. it runs `systemctl disable` for every name of X's old and new units
      that is not masked;
   3. it removes X's old unit files, copies R's, writes `<var_root>/X/units`
      and runs `daemon-reload`;
   4. it runs `systemctl enable` for each unit that was enabled before and is
      not masked, and for the main service if it did not exist before. Timers
      that are new to X stay disabled; the summary lists them with the command
      to enable them;
   5. if R has `nginx.conf`, it writes X's snippet from it, creates X's server
      block if X has none (see 2.5), runs `nginx -t` and
      `systemctl reload nginx`.
7. It starts X: first the main service, then X's enabled timers.

`activate` starts only the timers the admin has enabled, so on a new instance,
for example a test copy with production data, no job runs until the admin
enables it. The `pre-<R>` snapshot and the `previous-release-…` link share the
same timestamp.

### 3.4 Rolling back

`rollback [--to <YYYYMMDDTHHMMSSZ>] [--restore]` switches an instance back to
a previous release:

- The target is the release of `previous-release-<to>`, by default of the
  newest `previous-release-…` link. A second rollback without `--to`
  therefore returns to the release just left.
- The target release must be installed. If it was deleted,
  `install --ref <git ref>` rebuilds it first.
- Without `--restore`, sepideploy stops the instance, switches it (as in 3.3
  step 6, including the nginx snippet) and starts it. The var data stays at
  the newer schema.
- With `--restore`, sepideploy runs `restore-snapshot --relink` with the snapshot that
  has the target link's timestamp. That snapshot was taken by the `activate`
  that replaced the target release, so it records that release. If there is
  no such snapshot (links created by `rollback` have none), the rollback is
  refused. All data written since the snapshot is lost; the confirmation
  shows the snapshot's age.

### 3.5 Snapshots

`create-snapshot [--label L] [--stop]` takes a snapshot of an instance:

- It dumps the databases first (`pg_dump -Fc` as each database's owner, 2.8),
  then copies the files, then writes `SHA256SUMS`.
- By default the snapshot is taken while the instance runs; `--stop` stops
  the instance for the duration. Snapshots taken by `activate` and `restore-snapshot`
  are always taken with the instance stopped.
- A live snapshot is refused if `databases` lists SQLite databases.

`restore-snapshot S [--from Y] [--relink]` restores snapshot S of instance Y (by
default the instance itself) into instance X:

1. The restore is destructive, so the user confirms it (see 4.4). It is
   refused, leaving X untouched, if X's `databases` lacks an alias of S, if
   sepideploy cannot log in to one of X's databases as its owner, if one of
   them lacks an extension that S records, or, with `--relink`, if S's
   release is not installed.
2. sepideploy stops X and takes a `pre-restore` snapshot of X.
3. It restores the files with `rsync -a --delete` from `S/files/` and sets
   their owner to `<user>`.
4. For each alias of S, it restores into X's database of that alias, as its
   owner (2.8); the database and its extensions stay:
   - it drops everything the owner owns in it (`DROP OWNED BY <owner>`),
     including tables that a failed migration created;
   - it runs
     `pg_restore --no-owner --no-privileges --exit-on-error -j 4 -L <list>`.
     The list (`pg_restore -l | grep -v …`) leaves out `EXTENSION` and
     `COMMENT … EXTENSION` entries, `COMMENT … SCHEMA public`, and the
     `TABLE DATA` of extension configuration tables such as `spatial_ref_sys`.
5. It runs `post_restore --source Y`, if the app defines it.
6. With `--relink`, it switches X to S's release.
7. It starts X.

`download-snapshot S` saves a snapshot as a tar file to
`dist/snapshots/<instance>/`; `upload-snapshot F` puts one into the instance's
`snapshots/`, refusing an existing id. Both verify the dumps with
`sha256sum -c`.

### 3.6 Cleaning up

`cleanup` removes what is no longer needed:

- It deletes releases that no instance links as `current-release`, keeping
  the newest `keep_releases`.
- It deletes automatic snapshots (`pre-…`) beyond the newest `keep_snapshots`
  per instance. Labelled snapshots are only deleted by hand.
- It deletes leftovers in `incoming/`.
- It keeps all `previous-release-…` links and the scripts in `<log_root>`.

### 3.7 Updating

`update` runs `prepare` and `install`, then `activate` of the release just
installed, then `cleanup`, each `activate` and `cleanup` as a stage of its own
with its own probe. It is the usual command after the first deployment.

## 4 How it runs

### 4.1 Overview

sepideploy runs only on the developer's machine. On the target, the server
given by `install_host`, it runs shell scripts that it rendered itself. It
prefixes each privileged command with an explicit `sudo`. No sepideploy code
is installed on the server.

sepideploy reaches the target in one of two ways:

- Over ssh, as the ssh user, for any host name in `install_host`, including
  `localhost`.
- Directly, without ssh, if `install_host` is `local`. The target is then the
  machine sepideploy runs on, which needs no `sshd`. Everything else is the
  same.

### 4.2 Stages

A command consists of one or more stages. A stage is defined by a probe and
an operation; `install` adds a build step. sepideploy runs every stage with
the same loop:

```python
for stage in command.stages(config, args):
    state = transport.probe(stage.probe)
    build = stage.build(config, state) if stage.build else None   # install only
    plan  = stage.plan(config, state, build)                     # actions + uploads
    confirm_if_needed(plan)
    transport.upload(plan.uploads)
    transport.run(render(plan.actions))
```

1. **Probe:** a read-only script runs on the server and prints, for each of
   its commands, the raw result; sepideploy interprets it locally (4.8). The
   probe is not stored.
2. **Build** (only `install`): sepideploy builds the release locally (see
   3.2). The build comes before planning because the plan needs the app's
   version. It runs only if the release is not installed yet.
3. **Plan:** sepideploy computes, locally and only from the configuration, the
   probe output and the build, a plan (see 4.4).
4. **Confirm:** sepideploy prints the stage's report (see 4.7); if the plan
   contains destructive actions (see 4.4), it then asks for confirmation.
5. **Upload:** the transport copies the plan's uploads to the target.
6. **Run:** the plan is rendered to a script, which is saved to
   `dist/scripts/`, copied to `<log_root>/<app_name>/` and run there:

```
ssh <install_host> bash -s < <probe>
rsync … <src> <install_host>:<dst>
ssh <install_host> 'sudo install -D -m 0644 /dev/stdin <log_root>/<app_name>/<name>.sh \
    && bash <log_root>/<app_name>/<name>.sh' < dist/scripts/<name>.sh
```

The transport is the only part that knows how the target is reached. With
`install_host = "local"`, the same commands run without `ssh <install_host>`.

- A command needs a new stage only where a decision depends on the output of
  an earlier stage, e.g. on `manage` of a release that was just installed.
- Each stage has one timestamp (`<YYYYMMDDTHHMMSSZ>`, UTC), taken when
  planning. It is used for the stage's script name
  (`<timestamp>-<command>-<instance>[-<stage>]`), snapshot ids and
  `previous-release-…` links.
- Two commands are not staged. `manage -- <args>` runs as
  `ssh -t <install_host> sudo -u <user> env … <app_name>-manage <args>`, with
  a terminal when stdin is one (e.g. for `createsuperuser`).
  `download-snapshot` runs `ssh <install_host> sudo tar -c …`.

### 4.3 Scripts

- Every script starts with `#!/bin/bash` and `set -euo pipefail`, then header
  comments with the command, the instance, the time, the probe values used
  and the plan's summary. Each action starts with a comment line.
- It uses absolute paths and no variables; values are inlined and quoted with
  `shlex.quote`.
- Besides plain commands, it uses only: a preflight block at the start, a
  `trap … EXIT` for undo (both derived, see 4.4), `if ! …; then …; exit 1; fi`
  for a fallback, `[ -e … ] || …` (or `sudo test -e … || …`), pipelines, and here-documents with a quoted
  delimiter for file contents.
- Each command states its user: root as `sudo <cmd>`, other users as
  `sudo -u <user> env … <cmd>`, and no prefix only for commands that need no
  privileges.
- Probes follow the same conventions, may also use loops and shell variables,
  and contain only read-only commands (4.8).

### 4.4 The plan

Operations are pure functions `(config, state, build) -> Plan`, where `state`
is the parsed probe output and `build` the result of the build step, if any.
A plan consists of actions and uploads. An action says what happens, in
sepideploy's own terms, with all decisions already made; it contains no
commands. The uploads are the local paths that must be on the target before
the script runs. No code other than the render functions and the stage loop
writes to the file system or runs commands.

Actions are frozen dataclasses. Each action type also declares whether it is
destructive (it can destroy data that no snapshot of this plan keeps), its
undo (what reverses it if a later step fails), and its requirements (the
commands and the disk space it needs on the target):

| Action                                                            | Shown as                                                                               | Destructive           | Undo                                                    |
|-------------------------------------------------------------------|----------------------------------------------------------------------------------------|-----------------------|---------------------------------------------------------|
| `PrepareDirectories(instance)`                                    | prepare instance directories                                                           | no                    |                                                         |
| `PrepareConfigFiles(instance)`                                    | prepare .env and pgpass: create them if missing, set their rights                     | no                    |                                                         |
| `FillSecrets(instance, names)`                                    | fill NAMES in .env with a random value, if it has none                                 | no                    |                                                         |
| `InstallRelease(release, wheels, overwrite, …)`                   | install release R (n wheels); with `overwrite`: reinstall release R                    | with `overwrite`      | restore `.old`, start the stopped instances             |
| `Delete(paths, what)`                                             | delete release R (unused), delete snapshot …, delete upload leftovers in incoming/ (n) | yes, except leftovers |                                                         |
| `SaveDatabaseInventory(instance, databases)`                      | save database inventory (used by snapshots): alias → name                              | no                    |                                                         |
| `NginxConfig(instance, release, …, test_only)`                    | test nginx config of R; update nginx config of R, reload nginx                         | no                    | restores the previous config itself if `nginx -t` fails |
| `StopInstance(instance, units)`                                   | stop instance: n services, n timers; the units beneath                                 | no                    | `StartInstance(instance, units)`                        |
| `StartInstance(instance, units)`                                  | start instance: n services, n timers; the units beneath                                | no                    |                                                         |
| `RestartInstance(instance)`                                       | restart instance                                                                       | no                    |                                                         |
| `TakeSnapshot(instance, id, databases, link_dest, release)`       | take snapshot (n databases, ≈size); its id beneath                                     | no                    |                                                         |
| `RestoreSnapshot(instance, snapshot, databases)`                  | restore snapshot Y/S                                                                   | yes                   | none; the `pre-restore` snapshot is kept                |
| `UnpackSnapshot(instance, id)`                                    | unpack uploaded snapshot S                                                             | no                    |                                                         |
| `MigrateDatabase(instance, release, pending, on_failure)`         | migrate database with R (n pending), the migrations beneath                           | no                    |                                                         |
| `AdaptRestoredData(instance, release, source)`                    | adapt restored data to this instance (`post_restore --source Y`)                       | no                    |                                                         |
| `SwitchRelease(instance, from_, to, timestamp)`                   | switch release A → R; switch to release R (first activation)                           | no                    |                                                         |
| `UpdateUnits(instance, release, old, templates, disable, enable)` | update systemd units (n); enable n services, n timers; the units beneath               | no                    |                                                         |

The "Shown as" texts are the action's summary: written by hand per action
type, one line in the plan's summary and in the script, where it heads the
action's commands. An action may add details, lines shown beneath its
summary (such as the pending migrations or the paths deleted). They name the action in plain words and add what matters
before confirming, such as sizes and pending migrations. The database
inventory is the instance's `databases` file (2.7): the list of its
databases that snapshots and restores work on.

From these declarations, the renderer derives:

- **Confirmation:** a plan with destructive actions is confirmed by typing
  the instance's name (`--yes` skips this). Instances listed in
  `protected_instances` refuse such plans entirely.
- **Undo:** the renderer keeps a stack of the undo actions of the actions
  rendered so far and sets the `trap` to run them in reverse order. When an
  action's effect ends as planned (e.g. `StartInstance(X)` after
  `StopInstance(X)`), its undo is removed from the stack.
- **Preflight:** the script first checks `command -v` for every command
  needed, as root (`sudo sh -c 'command -v …'`), since the commands run with
  `sudo`, whose path includes `/usr/sbin`, and, per file system, the estimated sizes against the available
  space (`df` of the instance's directory, which may be a mount of its own,
  and of `lib_root`). Planning already refuses an estimate that exceeds the
  free space the probe found. A database's dump is estimated as the previous
  snapshot's dump of it plus a quarter, or, without one, as its size in
  PostgreSQL. The estimates come from the probe: database sizes plus `du`
  of `var_dirs` for snapshots, the snapshot's size for restores, twice the
  uploaded build for releases. If any check fails, the script stops before
  its first action.

Besides the render functions, `summary(actions)` prints one line per action:
what happens and why. Quoting and `sudo` prefixes are produced by a handful of
helpers, which all render functions use.

Stages after the first are planned only after the previous stage has run,
from their own probe, so every operation is planned from the actual state of
the target.

### 4.5 Invariants and checks

The design guarantees the following:

- Var data is only changed while the instance is stopped and after a snapshot
  has been taken.
- Nothing is changed before the preflight checks have passed. A script aborts
  on the first failed command (`set -e`), and the undo actions of what it did
  so far run (`trap`); in particular, an instance that it stopped is started
  again.
- Only switching changes which release an instance runs, and only switching
  writes `current-release`, `previous-release-…`, unit files and the nginx
  snippet. After every switch, an instance's unit files and nginx snippet are
  those of its current release.
- Every write on the server comes from a script stored in `<log_root>`,
  except uploads and `manage`. Probes only read.
- Snapshot and restore take the databases from the `databases` file, not from
  the release, so they work even when the linked release is broken.
- The one exception to the first point is `activate --no-snapshot`: it
  migrates without a snapshot, so the migration is destructive (confirmed,
  refused for `protected_instances`) and the plan warns that a failure
  cannot be undone.
- sepideploy connects to a database only as its owner, with the instance's
  own `pgpass` (2.8), never as a superuser: a command for one instance
  cannot read or change another instance's databases.

The operations are written to produce only plans with these properties. The
tests assert them on the actions of every test scenario (see 7.3):

- Every `StopInstance(X)` is followed by a `StartInstance(X)`.
- `RestoreSnapshot(X)` and `MigrateDatabase(X)` come after a `TakeSnapshot(X)` in the
  same stage, and while X is stopped.
- Every path in an action is below one of the six roots.
- Only `SwitchRelease`, `UpdateUnits` and `NginxConfig` change release links,
  unit files and nginx files, and
  only within `activate`, `rollback` and `restore-snapshot --relink`.
- No `Delete` targets a release that an instance links as
  `current-release`.

What depends on the target's state is checked where that state is known:
while planning, from the probe (the refusals of the commands), and while the
script runs, by the commands themselves (`nginx -t`, `pip check`,
`sha256sum -c`, `pg_restore --exit-on-error`, `manage check`, `set -e`).

### 4.6 Dry run

| Mode                 | Probe             | Plan                                                             |
|----------------------|-------------------|------------------------------------------------------------------|
| real                 | run on the target | build, upload, script saved, copied to the target, run           |
| `--dry-run`          | run on the target | build runs; summary and uploads printed; nothing uploaded or run |
| `--dry-run --script` | run on the target | as `--dry-run`, plus the probe and the script printed            |

With `--dry-run`, a stage whose probe needs the result of an earlier stage
(e.g. `activate` in `update` before the release is installed) is printed as
"planned after stage <n>". `manage -- <args>` is printed instead of run.

### 4.7 Output

A stage prints one document, in a fixed order, and asks for confirmation
only at its end, once everything that will run has been shown. Nothing but
the report module prints during a stage.

**Order.** Sections that have nothing to say are left out.

1. **Title:** `◆ sepideploy v<version>`, a double rule, then the mode and
   what runs where, e.g.
   `[DRY RUN] activate: staging.example.org → v2-py311 on server.example.org`.
   In `update`, each stage is a chapter: `update: … (1/3 install)`,
   `(2/3 activate)`, `(3/3 cleanup)`. The version line opens the output only
   once; each later chapter starts with the double rule and its own line.
2. **PROBE:** what the probe reads, one line per query in plain words
   (handwritten per query type, like the actions' summaries), printed
   before it runs. Queries that run the app's code (`manage check`,
   `migrate --plan`, …) are tagged `[runs app code]`.
3. **PROBE SCRIPT** (only with `--script`): the probe as bash, so it is
   shown even when the target cannot be reached. Each query's summary heads
   its commands.
4. **PROBE RESULTS:** the facts the plan rests on, one line per area (release, units,
   databases, snapshots, disk, nginx, django, …), and beneath them where and
   how long the probe ran. A fact that is not as it should be (a missing
   database owner, a failed `manage check`, a server block that does not
   include the snippet) is marked `!`.
5. **BUILD** (only `install`): the local commands of the build, with their
   output.
6. **PLAN:** one line per action, its details beneath it, the downtime window
   (`┌ │ └`, from stopping to starting the instance) and how long it lasts,
   then the uploads. A plan without actions says why there is nothing to do.
7. **ATTENTION:** warnings (`▲ warning:`, something may be wrong), hints
   (`→ hint:`, something you may want to do, such as enabling a timer) and
   notes (`• note:`, a consequence worth knowing, such as "only the code
   goes back").
8. **SCRIPT** (only with `--script`): the script that the plan renders to,
   framed by rules like the probe, unindented so it can be copied.
9. **CONFIRM** (for plans with destructive actions, or with `--confirm-each`): it names what the
   confirmation covers (the destructive actions and, with `--script`, the
   script shown above) and asks for the instance's name. A dry run says that
   a real run will ask; `--yes` and `protected_instances` say what they did.
   With `update --confirm-each`, every stage asks before it runs, after its
   final plan: a stage with destructive actions as above, any other for a
   plain `yes`. Stopping leaves the earlier stages done and the rest not run.
   `--yes` and `--confirm-each` are refused together.

10. **RUN** (only a real run): the uploads, then the script's output, each line
   behind a gutter `│ `. The script echoes each action's summary before its
   commands, so the output reads like the plan.
11. **RESULT:** `✔ DONE`, `✘ FAILED` (with the script's exit code and where it
   is stored; the trap announces each undo step it runs as `↺ undo: …` in
   RUN, or RESULT says that the plan has none), `✘ REFUSED` (a refusal while
   planning, with its reason; nothing ran) or, for a dry run, that nothing was
   uploaded or run.

**Typography.** Each means has one job:

| Means                        | Job                                                         |
|------------------------------|-------------------------------------------------------------|
| bold lines, `═` rule         | the title                                                   |
| UPPERCASE bold, `─` rule     | a section heading                                           |
| indentation 2 / 6            | a section's lines / their details (dimmed)                  |
| `•`                          | an action                                                   |
| `!` (red)                    | a destructive action, or a fact that is not as it should be |
| `┌ │ └` (yellow)             | the downtime window                                         |
| `[runs app code]` (cyan)     | the action runs the app's own code                          |
| `▲ warning:` (yellow)        | something may be wrong                                      |
| `→ hint:` (cyan)             | something you may want to do                                |
| `│ ` (dim), dimmed text       | output of other tools: the build, uploads, the commands of the script on the target; sepideploy's own lines among it (`$ …`, `• …`, `✔`, `↺ undo`) stay normal |
| `✔` / `✘` (green / red)      | the result                                                  |
| `[DRY RUN]` (yellow), `[LIVE]` (red) | the run's mode, first on the line below the title   |

**Color.** sepideploy colors its output only when stdout is a terminal and
`NO_COLOR` is not set; `--color=always|never` overrides this. Color never
carries meaning alone: every color goes with a symbol or with uppercase, so
the plain text says the same.

**Record.** The stored script's header comments are the same document,
from the title to ATTENTION, rendered without color.

### 4.8 Probes

A probe is a list of plain, read-only commands. The server only runs them;
sepideploy interprets their results locally, where the interpretation can be
tested. Nothing a command prints is lost, and nothing missing goes unnoticed.

- **Frames:** every command runs through a small function `q <tag>
  <command…>` defined at the top of the probe. It captures the command's
  stdout and stderr and prints them base64-encoded, with its exit code,
  between `@cmd <tag>` and `@end <tag>`:

  ```
  @cmd sizes.df	df --output=avail -B1 /usr/local/lib/django /var/local/django
  @stdout ICAgICAgQXZhaWwKNzk0NTYzMjEzNDQK…
  @stderr
  @rc 0
  @end sizes.df
  ```

  The probe ends with `@done`. A probe without it, or a command without its
  `@end`, did not finish, and its stage is refused.
- **Commands:** each query renders a few commands, preferably ones that read
  whole sets at once: `find … -printf` with formats sepideploy chooses, `tar
  -c` of the small files it needs (`RELEASE`, `units`, `databases`,
  `SNAPSHOT` records), `df --output`, `du`. Loops remain where the commands
  depend on what is there: one `systemctl is-enabled` and `is-active` per
  unit name, one login per `pgpass` line. Globs inside directories only root
  may read are expanded by root (`sudo find …`, `sudo bash -c '…'`).
- **Interpretation:** each query parses its own results into the state. A
  result is either **found** (exit code 0), **nothing there** (a non-zero
  exit code whose every error line is "No such file or directory"; the probe
  sets `LC_ALL=C` so these messages are reliable), or **failed**. A failed
  result becomes an entry in the state's errors, with the command's stderr.
- **No plan from partial knowledge:** PROBE RESULTS marks every failed result
  with `!` and its error, and a stage whose probe has errors is refused
  before planning. Every area a stage shows has a line: a value, "none", or
  the error; a failed read is never taken as zero or as absent.
- **Read-only:** the commands are on an allowlist checked by the tests (4.3).
  The probe writes only its own temporary directory (`mktemp -d`), removed
  when it exits.

## 5 Reference

### 5.1 Commands

Commands are run as `sepideploy [global options] <command> [--instance X] [options]`
or `python -m sepideploy …`. `--instance` (`-i`) is required, except for `build`, `install`,
`cleanup` and `status`, which concern the whole app; there is no default
instance, so a forgotten `--instance` never means production. Global
options are `-n`/`--dry-run` (4.6), `--script` (prints the probe and the
script, also before a real run) and `--yes` (4.4).

| Command                                                             | Effect                                                                 | See |
|---------------------------------------------------------------------|------------------------------------------------------------------------|-----|
| `prepare`                                                           | directories and permissions                                            | 3.1 |
| `build [--ref <git ref>] [--python 3.X --glibc 2.Y [--machine M]]`  | builds a release locally, as `install` does, and stops                 | 3.2 |
| `install [--ref <git ref>] [--overwrite] [--extra-pip-args <args>]` | builds and installs a release                                          | 3.2 |
| `activate --release R [--no-snapshot]`                              | switches the instance to R, with snapshot and migrations               | 3.3 |
| `rollback [--to <ts>] [--restore]`                                  | switches back to a previous release, optionally restoring its snapshot | 3.4 |
| `create-snapshot [--label L] [--stop]`                              | takes a snapshot                                                       | 3.5 |
| `list-snapshots`                                                    | lists snapshots: id, release, size                                     | 3.5 |
| `restore-snapshot S [--from Y] [--relink]`                          | restores snapshot S (of Y, default the instance)                       | 3.5 |
| `download-snapshot S`, `upload-snapshot F`                          | moves snapshots between server and developer's machine                 | 3.5 |
| `cleanup`                                                           | deletes old releases, snapshots, `incoming/` leftovers                 | 3.6 |
| `update [--confirm-each]`                                           | `prepare` + `install` + `activate` + `cleanup`                         | 3.7 |
| `restart`                                                           | restarts the instance's main service                                   |     |
| `manage -- <args>`                                                  | runs `<app_name>-manage` of the current release against the instance   | 2.7 |
| `status`                                                            | releases; per instance links, units and their state                    |     |

Only these commands are offered; the steps inside them, such as switching a
release or loading a database, are not, because on their own they would break
the invariants of 4.5.

### 5.2 Stages per command

| Command                       | Probe                                                  | Scripts                                         |
|-------------------------------|--------------------------------------------------------|-------------------------------------------------|
| `prepare`, `restart`          | none                                                   | 1                                               |
| `build`                       | Python version and platform; none with `--python`      | none: build only                                |
| `install`                     | Python version and platform, releases                  | build, upload, then 1                           |
| `activate`                    | links, units, `manage` of R, databases, nginx files    | 1                                               |
| `rollback`                    | links, releases, units; `--restore`: as `restore-snapshot` | 1 (`--ref`: install stage first)            |
| `create-snapshot`             | databases, previous snapshot; `--stop`: units          | 1                                               |
| `restore-snapshot`            | `SNAPSHOT`, databases, releases, units, `post_restore` | 1                                               |
| `cleanup`                     | releases, links, snapshots, `incoming/`                | 1                                               |
| `status`, `list-snapshots`    | everything shown                                       | none                                            |
| `upload-snapshot`             | snapshot ids                                           | upload, then 1                                  |
| `update`                      | as `install`; then as `activate`; then as `cleanup`    | 3: `prepare` + `install`; `activate`; `cleanup` |
| `manage`, `download-snapshot` | none                                                   | none (4.2)                                      |

The probe items read: "releases" the `RELEASE` files; "units" `is-enabled` and
`is-active`; "databases" the `databases` file, and per database, logged in as
its owner (2.8), its size and extensions, and the free space; "`manage` of R" `shell -c` (for `DATABASES`), `check` and
`migrate --plan`; "`post_restore`" `manage help --commands`.

### 5.3 Configuration

The configuration lives in `[tool.sepideploy]` in the app's `pyproject.toml`.
`sepideploy.local.toml` (git-ignored) overrides it key by key, for
machine-specific values such as `install_host`.

| Key                       | Default                            | Meaning                                                                                  |
|---------------------------|------------------------------------|------------------------------------------------------------------------------------------|
| `app_name`                | `[project] name`                   |                                                                                          |
| `install_host`            | none                               | the target: an ssh host, or `local` (4.1)                                                |
| `server_names`            | `{}`                               | instance → nginx `server_name` of its new server block, if not the instance's name (2.5) |
| `lib_root` … `nginx_root` | see 2.1                            | the six roots                                                                            |
| `var_dirs`                | `["db", "media"]`                  | var data directories                                                                     |
| `user`                    | `www-data`                         | owner of var data, group of config; as units                                             |
| `manage_env`              | `{"DJANGO_CONFIGURATION": "Prod"}` | environment of `manage`                                                                  |
| `keep_releases`           | `3`                                | see 3.6                                                                                  |
| `keep_snapshots`          | `10`                               | automatic snapshots kept per instance                                                    |
| `protected_instances`     | `[]`                               | instances that refuse destructive plans (4.4)                                            |
| `extra_pip_args`          | `[]`                               | appended to every pip call                                                               |
| `env_secrets`             | `[]`                               | `.env` variables `prepare` fills with a random value, e.g. `["DJANGO_SECRET_KEY"]` (3.1) |
| `https_proxy`, `no_proxy` | none                               | written to the instance's `environment`                                                  |

### 5.4 Files

These files are JSON, except `units`; `SHA256SUMS` is in the format of `sha256sum`.

| File        | Where                      | Fields                                                                |
|-------------|----------------------------|-----------------------------------------------------------------------|
| `RELEASE`   | `releases/<id>/`           | id, type, commit sha, tag, app version, Python version, install time  |
| `BUILD`     | `dist/releases/<id>/`      | id, sha, app version                                                  |
| `databases` | `<var_root>/<instance>/`   | per alias: engine, name and owner role (PostgreSQL) or path (SQLite)  |
| `units`     | `<var_root>/<instance>/`   | unit names, one per line (plain text, not JSON)                       |
| `SNAPSHOT`  | `snapshots/<snapshot id>/` | instance, release id, label, time, per alias: name, owner, extensions |

### 5.5 App contract

An app's repository provides the following. Paths are relative to the
repository root.

| Path                        | Required    | Content                                                                    |
|-----------------------------|-------------|----------------------------------------------------------------------------|
| `pyproject.toml`            | yes         | builds a wheel named `<app_name>`; `[tool.sepideploy]` (5.3)               |
| `requirements.txt`          | yes         | all dependencies, compiled and pinned (e.g. with `pip-compile`), committed |
| `<app_name>@.service`       | yes         | the main service (see below)                                               |
| `<app_name>-<job>@.service` | no          | jobs, e.g. periodic management commands                                    |
| `<app_name>-<job>@.timer`   | no          | timers for the jobs                                                        |
| `nginx.conf`                | web apps    | the nginx snippet (2.5)                                                    |
| `<app_name>/manage.py`      | Django apps | makes `build` run `collectstatic`                                          |

The wheel provides:

- the package `<app_name>_static` with the static files, including
  `maintenance.html` (2.5): `STATIC_ROOT` points into the source tree at
  build time;
- for Django apps, the console script `<app_name>-manage`, which runs
  management commands with the app's settings bootstrapped;
- its server, e.g. `gunicorn` as a dependency in `requirements.txt`;
- its version derived from git, e.g. with setuptools-scm.

The main service unit serves on the socket `/run/%i/%i.sock`
(`RuntimeDirectory=%i`), which the snippet proxies to. It runs as `user` with
`DJANGO_INSTANCE=%i` and the same variables as `manage_env`, written into the
unit file (units are not rendered, 2.4), and starts the server through
`current-release` (2.3).

The app's settings, given `DJANGO_INSTANCE`, read the instance's configuration
from `<etc_root>/<instance>/.env`, keep all var data in the `var_dirs` below
`<var_root>/<instance>/` (e.g. `MEDIA_ROOT` in `media/`), and use only local
PostgreSQL databases (2.7). Optionally, a Django app defines the management
command `post_restore` (2.7).

`dist/` and `sepideploy.local.toml` must be git-ignored. sepideploy itself is
a development dependency of the app (7.1).

## 6 Requirements and limits

### 6.1 Requirements

- The developer's machine needs Python 3.11 or later, git and rsync, and ssh
  unless `install_host` is `local`.
- The server needs bash, GNU coreutils, findutils, grep and tar, rsync, sudo, systemd, nginx (if the app
  has a site), PostgreSQL 13 or later with its client tools, and `python3`
  with `venv`. It needs no network access for installs.
- The user sepideploy runs as on the target must have passwordless `sudo`
  there.
- PostgreSQL must be local and accept password logins over `localhost` (the
  default). sepideploy never connects as a superuser (2.8); the admin creates
  the roles, databases and extensions and writes `pgpass`.

### 6.2 Constraints

- `activate` and `restore-snapshot` stop the instance; there is no zero-downtime
  switch. `install` runs while the instance keeps serving; the downtime of
  `activate` consists of the snapshot, the migrations and the start, and
  nginx shows the maintenance page meanwhile (see 2.5).
- Concurrent runs against the same app on one host are not supported, and
  nothing prevents them.
- Instance names must be unique on a host across all apps that share
  `var_root`, `etc_root` and `nginx_root`.

### 6.3 Out of scope

- Versioning the configuration together with releases.
- Databases other than local PostgreSQL; SQLite only as a file in `var_dirs`.
- Several instances sharing one database.
- Filesystem-level snapshots (btrfs, ZFS, LVM).
- Ephemeral per-branch instances.
- Restoring snapshots into a local development setup.
- Off-host backups.
- Obtaining TLS certificates; the admin runs certbot (2.5).
- Locking.
- Zero-downtime switches.
- Caching of builds and uploads.

## 7 Implementation

### 7.1 Package

- sepideploy is a Python package in its own repository and uses only the
  standard library. It provides the console script `sepideploy` and can also
  be run as `python -m sepideploy`.
- An app installs it only in its local development environment, pinned by
  tag: `sepideploy @ git+<remote>@v<version>` goes into a development
  requirements file (e.g. `requirements-dev.in` → `requirements-dev.txt`),
  never into the app's runtime dependencies, because `requirements.txt` ends
  up on the server. To work on sepideploy itself, install it with
  `pip install -e <checkout>`.
- Everyone who deploys must be able to reach the git remote.

### 7.2 Modules

The package consists of the modules `config`, `actions`, `render`
(scripts), `probe`, `operations`, `report` (the output, 4.7) and `cli`. Each operation is one pure
function (see 4.4), and all paths derive from the six roots.

### 7.3 Tests

- Each operation is tested by feeding it a configuration and probe output and
  asserting on the resulting actions, e.g. that a timer new to the instance
  is not in `UpdateUnits.enable`.
- Each query's interpretation is tested on command results: found, nothing
  there, and failed (4.8).
- Each action type's render function is tested against the expected bash
  lines.
- The invariants of 4.5 are asserted on the actions of every scenario.
- Whole commands run end-to-end against a disposable target: a VM or a
  container with systemd, nginx and PostgreSQL, reached over ssh or, from
  inside it, with `install_host = "local"`.

## 8 Open questions

- `install --ref` runs `collectstatic` in the local `venv/`, which may not
  match the ref's `requirements.txt`. One option is a temporary local venv
  built from the ref's `requirements.txt`.
- `collectstatic` writes into the working tree. The dirty check covers its
  output only if that output is tracked or git-ignored.
- If ssh disconnects during a script, the script is killed and its `trap`
  does not run. One option is to run the stored script with
  `systemd-run --wait`.
- Further release types: a Guix profile, or a venv with its own Python, so
  that releases survive a new Python version of the distribution.
- Letting the server download dependencies itself, for compiled packages that
  cannot be built locally for the server's platform.
- Obtaining certificates automatically with certbot on an instance's first
  activation, if its names resolve to the target.
