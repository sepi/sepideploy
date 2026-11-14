# sepideploy 3.0: instance isolation

Status: partial draft. Builds on 2.0.

## Hardening drop-in

`prepare` installs, for every unit template `<unit>@.service` the app ships,
`<systemd_root>/<unit>@.service.d/10-sepideploy.conf`:

```ini
[Service]
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
RestrictNamespaces=yes
LockPersonality=yes
SystemCallFilter=@system-service
CapabilityBoundingSet=
UMask=0027
TemporaryFileSystem=<var_root> <etc_root>
BindPaths=<var_root>/%i
BindReadOnlyPaths=<etc_root>/%i
ReadWritePaths=<var_root>/%i
```

- An instance sees only its own state and config.
- Apps override single directives with their own drop-in, sorting after
  `10-sepideploy.conf` (e.g. `20-app.conf`); admins with drop-ins in
  `/etc/systemd/system/`, which take precedence.
- Command `security [--instance X]`: `systemd-analyze security` for the
  instance's units.

## Resources

- Units run in `Slice=<app_name>.slice`.
- Per instance limits from `<etc_root>/<instance>/limits` (`MemoryMax=`,
  `CPUQuota=`, `TasksMax=`), installed as a per-instance drop-in
  `<systemd_root>/<unit>@<instance>.service.d/20-limits.conf`.

## Open

- User per instance instead of `www-data` (`User=` from the instance name, or
  `DynamicUser=yes` with `StateDirectory=`). Requires: PostgreSQL role and
  authentication per user; snapshot `restore` setting that owner; nginx read
  access to `static` and media via a shared group.
- Secrets through `LoadCredential=` instead of a group-readable `.env`.
- `MemoryDenyWriteExecute=` and narrower `SystemCallFilter=`: to be tested per
  app (native libraries such as GDAL).
- Isolating the nginx side (per-instance `alias` roots only).
