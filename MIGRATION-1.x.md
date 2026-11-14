# Migrating from sepideploy 1.x to 2.0

This document complements `SPEC-2.0.md`. Section numbers refer to the spec.

## Steps

For each app:

1. Move the Makefile variables into `[tool.sepideploy]` and
   `sepideploy.local.toml`, and add `sepideploy` to the development
   requirements. The `sepideploy/` subtree and the Makefile's
   `include sepideploy/makefile.inc` stay as long as 1.x instances remain (see
   step 6).
2. Change the unit files in the repository to reference
   `<var_root>/%i/current-release`. Reduce `nginx.conf` to a snippet (see
   2.5): drop the `server` and `upstream` blocks, proxy directly to
   `unix:/run/@instance@/@instance@.sock`, use `current-release/static`
   instead of the venv path, the plain root paths instead of `${app_name}`,
   and `@instance@` instead of `${instance_name}`.

Then for each instance, one at a time:

3. Run `prepare`, then write `<etc_root>/<instance>/pgpass` (SPEC 2.8) with
   the database name, owner role and password the instance's `.env`
   already uses. 1.x needed no such file; 2.0 refuses to snapshot or
   restore without it.
4. `activate` a new release. To keep the running code instead, create the
   release `legacy` by hand (see below), then run `activate --release legacy`.
5. The instance already has a server block from 1.x, so step 4 keeps it and
   the probe warns that the `include` is missing. Edit the existing site by
   hand: replace its locations and the `upstream` with
   `include <nginx_root>/sepideploy/<instance>.conf;`, keeping certbot's TLS
   lines, then run `nginx -t` and `systemctl reload nginx`.

Finally, once no instance runs on 1.x or links `legacy`:

6. Delete the 1.x templates `/etc/systemd/system/<app_name>@.*` and
   `<app_name>-*@.*`, and the 1.x venv
   `/usr/local/share/django/<app_name>/venv`. In the repository, run
   `git rm -r sepideploy` and drop the Makefile's `include`.

## The `legacy` release

A `legacy` release keeps an instance on the code its 1.x venv runs. It is
created by hand as `<lib_root>/<app_name>/releases/legacy/` with:

- `bin -> /usr/local/share/django/<app_name>/venv/bin`;
- `static -> /usr/local/share/django/<app_name>/venv/lib/python<X.Y>/site-packages/<app_name>_static`;
- `units/` and `nginx.conf` from the repository (after step 2);
- `RELEASE` with `{"id": "legacy", "type": "legacy"}` and no commit sha.

`cleanup` deletes it like any other release (`rm -rf`); the 1.x venv stays
until step 6.

## Running 1.x and 2.0 side by side

Instance-specific unit files take precedence over the 1.x templates, so 1.x
and 2.0 instances of an app can run side by side on one host:

- 1.x instances keep using the templates and `venv/`, and 1.x `make update`
  keeps working for them.
- 2.0 instances use their own unit files and releases. With 1.x they share
  only their `<var_root>/<instance>/` directory, which holds the same var data
  and now also the 2.0 release links and records.
- Activation stops the active units of an instance by name, including units
  running from the 1.x templates, and disables units by name before writing
  the instance's unit files. Links enabled earlier from the 1.x templates are
  therefore replaced, and their enabled state is kept.
- 1.x `prepare` touches only the templates, the nginx site and the
  `<var_root>/<instance>/` permissions of its own `instance_name`. Once an
  instance is migrated, no 1.x command may be run for it again: 1.x `prepare`
  would make 2.0's records group-writable for `www-data`.
- The 1.x subtree `sepideploy/` and the 2.0 package share a name. Use the
  console script `sepideploy`, which imports the installed package; the
  subtree has no `__init__.py`.

This relies on how systemd resolves a unit `<unit>@X.<type>`:

| Exists in the unit search path | Used                                       |
|--------------------------------|--------------------------------------------|
| `<unit>@X.<type>`              | that file; the template is ignored         |
| only `<unit>@.<type>`          | the template, instantiated with `%i` = `X` |
| neither                        | none: the unit does not exist              |

Specifiers (`%i`, `%I`, …) resolve in instance-specific files just as in
templates. That systemd prefers an instance-specific file in
`<systemd_root>` over a template of the same unit in `/etc/systemd/system`
must be verified per host with `systemctl cat <unit>@<instance>.service`. If
it does not hold, `systemd_root` must be `/etc/systemd/system` until the 1.x
templates are deleted.

## Replaced 1.x targets

| 1.x target                     | 2.0 command                   |
|--------------------------------|-------------------------------|
| `all`, `update`                | `update`                      |
| `prepare`, `restart`, `manage` | same name                     |
| `backup`, `list-backups`       | `create-snapshot`, `list-snapshots` |
| `download-backup`              | `download-snapshot`           |
| `push-to-server`, `upload-var` | `upload-snapshot` + `restore-snapshot` |
| `restore-local`                | out of scope (6.3)            |
| `update-sepideploy`            | pin a new version (7.1)       |
