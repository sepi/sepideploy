## Variables needed in the including Makefile
# install_host: The host where the application is to be installed on
# app_name: The name of the application to be installed
# instance_name: The name of the instance to be installed, this is generally the main FQDN used and will be used in naming the systemd units and for variabled data paths
# nginx_server_name: The server_name in the nginx file. This controls for what virtual host this site shall be served.
#
## Optional overrides (defaults match the original Django layout)
# share_root: where the app's venv + wheel install live, per app_name (default /usr/local/share/django)
# etc_root:   where per-instance config lives (default /usr/local/etc/django)
# var_root:   where per-instance state lives (default /var/local/django)
# var_dirs:   subdirectories of var_root/instance_name to create and to back up/restore (default: db media)
# https_proxy: if set, exported for `pip install` during `update`, and written
#              to etc_root/instance_name/environment on the server so the app's
#              own systemd unit(s) can pick it up too via
#              EnvironmentFile=-<etc_root>/%i/environment (opt-in per unit).
# no_proxy:    same mechanism as https_proxy, for hosts that must bypass the
#              proxy (comma-separated). Honored automatically by pip and by
#              `requests`-based apps alongside https_proxy - no code changes
#              needed on the app side.
# pip_args:          extra flags for `pip install` on the server during `update`
#                    (e.g. --no-index, to only ever use the wheels already
#                    shipped via transitive_dependencies/rsync).
# pip_download_args: extra flags for `pip download` during `transitive_dependencies`.
#                    Needed when the server's Python differs from the one used
#                    locally to build, e.g. to fetch cp312 wheels without a
#                    local 3.12 interpreter:
#                      pip_download_args=--python-version 3.12 --implementation cp \
#                        --abi cp312 --platform manylinux2014_x86_64 --only-binary=:all:
#
## Optional web layer (nginx + Django collectstatic)
# Auto-detected, not flag-gated: a root nginx.conf triggers nginx site setup in
# `prepare`; an app_name/manage.py triggers `collectstatic` in `build`. Non-Django,
# non-web apps (e.g. a periodic sync script) simply don't ship either file.

share_root ?= /usr/local/share/django
etc_root ?= /usr/local/etc/django
var_root ?= /var/local/django
var_dirs ?= db media
https_proxy ?=
no_proxy ?=
pip_download_args ?=

# Where `update-sepideploy` pulls from. Override in the including Makefile
# once sepideploy has a shared remote; defaults to the local checkout used
# to bootstrap this toolkit.
sepideploy_remote ?= $(HOME)/raf/sepideploy
sepideploy_ref ?= main

tmp_dir=/tmp/$(app_name)_$(instance_name)
python_sources := $(shell find $(app_name) -type f -name '*.py' -o -name '*.html' -o -name '*.css' -o -name '*.js')

CLOBBER_NGINX_CONF ?= 0
CLOBBER_SYSTEMD_CONF ?= 0

.ONESHELL:

.PHONY: all
all:
	make build prepare update

# Download transitive dependencies of our package and put in
# dist/transitive_dependencies. This allows shipping the package with
# all dependencies and avoids any downloads during install on target
.PHONY: transitive_dependencies
transitive_dependencies: dist/transitive_dependencies
dist/transitive_dependencies: requirements.txt
	rm -r dist/packages
	mkdir -p dist/packages
	. venv/bin/activate
	python3 -m pip download $(pip_download_args) -r requirements.txt -d dist/packages
	touch dist/transitive_dependencies

# Create the .whl package (and dist/build file used for make to know when to rebuild)
# collectstatic only runs if the project looks like a Django app (has manage.py).
# Old wheels of the app itself are removed first: update installs the app by
# name from dist/packages, and pip would pick the highest version there. pip's
# in-tree build/ dir is removed too, or files deleted from the source keep
# being shipped.
.PHONY: build
build: dist/build
dist/build : $(python_sources) pyproject.toml MANIFEST.in dist/transitive_dependencies dist/version
	. venv/bin/activate
	if [ -f $(app_name)/manage.py ]; then
		cd $(app_name) && python3 manage.py collectstatic --no-input
		cd -
	fi
	rm -rf build
	rm -f dist/packages/$(subst -,_,$(app_name))-*.whl
	python3 -m pip wheel . -w dist/packages
	touch dist/build

# git's description of HEAD; rewritten only when it changes, so tagging a
# commit triggers a rebuild for apps that take their version from git
# (e.g. setuptools-scm) without rebuilding on every make run.
.PHONY: FORCE
FORCE:
dist/version: FORCE
	mkdir -p dist
	v=$$(git describe --tags --always --dirty 2>/dev/null || echo unknown)
	[ "$$(cat $@ 2>/dev/null)" = "$$v" ] || echo "$$v" > $@

# Does the initial preparation and installation on server
# nginx.conf is only shipped/configured if the project has one.
.PHONY: prepare
prepare: dist/prepared
dist/prepared : dist/build
	ssh $(install_host) rm -rf $(tmp_dir)
	ssh $(install_host) mkdir $(tmp_dir)
	if [ -f nginx.conf ]; then
		scp nginx.conf $(install_host):$(tmp_dir)/
	fi
	scp $(app_name)*@.* $(install_host):$(tmp_dir)/
	ssh $(install_host) "sudo bash -s '$(app_name)' '$(instance_name)' '$(nginx_server_name)' '$(CLOBBER_NGINX_CONF)' '$(CLOBBER_SYSTEMD_CONF)' '$(share_root)' '$(etc_root)' '$(var_root)' '$(https_proxy)' '$(no_proxy)' $(var_dirs)" < sepideploy/deploy_prepare.sh
	date > dist/prepared

# Install the package and transitive dependencies on the target machine, then restart
.PHONY: update
update: dist/prepared dist/build
	rsync -r --delete dist/packages $(install_host):$(tmp_dir)/
	ssh $(install_host) "sudo bash -s '$(app_name)' '$(instance_name)' '$(share_root)' '$(https_proxy)' '$(no_proxy)' $(pip_args)" < sepideploy/deploy_update.sh
	$(MAKE) restart

# Restart the application service
.PHONY: restart
restart:
	ssh $(install_host) "sudo systemctl restart $(app_name)@$(instance_name).service"

.PHONY: manage
manage:
	ssh $(install_host) \
	"sudo -u www-data DJANGO_CONFIGURATION=Prod DJANGO_INSTANCE=$(instance_name) $(share_root)/$(app_name)/venv/bin/$(app_name)-manage $(COMMAND)"

.PHONY: upload-var
upload-var:
	scp -r $(var_dirs) $(install_host):$(tmp_dir)

# Pull in the latest sepideploy toolkit (this file + deploy scripts), which
# was installed into this repo as a git subtree at sepideploy/.
.PHONY: update-sepideploy
update-sepideploy:
	git subtree pull --prefix=sepideploy $(sepideploy_remote) $(sepideploy_ref) --squash

## ── Backup & restore ─────────────────────────────────────────────────────────
# Operates over $(var_dirs) (default: db media). Set var_dirs = <your dirs> in
# the including Makefile, or leave empty to disable these targets entirely.
remote_var_dir=$(var_root)/$(instance_name)
remote_backup_dir=$(remote_var_dir)/backups
local_backup_dir=dist/backups

# Create a timestamped backup of var_dirs on the server.
# Stops the service before archiving; always restarts it on exit (even on error).
# Note: if the service was already stopped, stop returning non-zero is ignored (|| true).
.PHONY: backup
backup:
	set -e
	[ -n "$(var_dirs)" ] || { echo "var_dirs is empty; nothing to back up. Set var_dirs in your Makefile."; exit 1; }
	ssh $(install_host) 'sudo systemctl stop $(app_name)@$(instance_name).service || true'
	trap 'ssh $(install_host) "sudo systemctl start $(app_name)@$(instance_name).service"' EXIT
	ssh $(install_host) 'sudo mkdir -p $(remote_backup_dir) && ts=$$(date +%Y%m%d_%H%M%S) && fname=backup_$(instance_name)_$${ts}.tar.gz && sudo tar -czf $(remote_backup_dir)/$$fname -C $(remote_var_dir) $(var_dirs) && echo "==> Backup: $(remote_backup_dir)/$$fname"'

# List backups available on the server.
.PHONY: list-backups
list-backups:
	ssh $(install_host) 'sudo ls -lht $(remote_backup_dir)/ 2>/dev/null || echo "No backups found."'

# Download a backup from the server to $(local_backup_dir)/.
# Downloads the latest backup by default; use BACKUP=<filename> to pick a specific one.
.PHONY: download-backup
download-backup:
	set -e
	mkdir -p $(local_backup_dir)
	_bk="$(BACKUP)"
	if [ -z "$$_bk" ]; then
		_bk=$$(ssh $(install_host) 'sudo ls -t $(remote_backup_dir)/ 2>/dev/null | head -1')
	fi
	test -n "$$_bk" || { echo "No backups found on server. Run 'make backup' first."; exit 1; }
	echo "==> Downloading $$_bk"
	ssh $(install_host) "sudo cat $(remote_backup_dir)/$$_bk" > $(local_backup_dir)/$$_bk.tmp
	mv $(local_backup_dir)/$$_bk.tmp $(local_backup_dir)/$$_bk
	echo "==> Saved to $(local_backup_dir)/$$_bk"

# Restore a backup into the local dev environment (replaces var_dirs).
# Defaults to the latest file in $(local_backup_dir)/; use BACKUP=<filename> to pick one.
# Asks for confirmation before overwriting local data.
.PHONY: restore-local
restore-local:
	set -e
	_bk="$(BACKUP)"
	if [ -z "$$_bk" ]; then
		_bk=$$(ls -t $(local_backup_dir)/ 2>/dev/null | head -1)
	fi
	test -n "$$_bk" || { echo "No local backup found in $(local_backup_dir)/. Run 'make download-backup' first."; exit 1; }
	echo "WARNING: This will replace your local $(var_dirs) with: $$_bk"
	printf 'Type "restore $(instance_name)" to confirm: '
	read _confirm
	test "$$_confirm" = "restore $(instance_name)" || { echo "Aborted."; exit 1; }
	tar -xzf $(local_backup_dir)/$$_bk -C .
	echo "==> Restored from $$_bk"

# Push local var_dirs to the server (DESTRUCTIVE: overwrites production data).
# Takes a server-side backup first, then stops the service, uploads via tmp dir,
# fixes ownership, and always restarts on exit.
# Asks for confirmation before proceeding.
.PHONY: push-to-server
push-to-server:
	set -e
	[ -n "$(var_dirs)" ] || { echo "var_dirs is empty; nothing to push. Set var_dirs in your Makefile."; exit 1; }
	echo "WARNING: This will OVERWRITE $(instance_name) production data on $(install_host)"
	echo "with your local $(var_dirs) directories. This cannot be undone."
	printf 'Type "overwrite $(instance_name)" to confirm: '
	read _confirm
	test "$$_confirm" = "overwrite $(instance_name)" || { echo "Aborted."; exit 1; }
	echo "==> Taking server-side backup before overwriting..."
	$(MAKE) backup
	ssh $(install_host) 'sudo systemctl stop $(app_name)@$(instance_name).service || true'
	trap 'ssh $(install_host) "sudo systemctl start $(app_name)@$(instance_name).service"' EXIT
	ssh $(install_host) 'mkdir -p $(foreach d,$(var_dirs),$(tmp_dir)/$(d))'
	for d in $(var_dirs); do rsync -av $$d/ $(install_host):$(tmp_dir)/$$d/; done
	ssh $(install_host) 'for d in $(var_dirs); do sudo rsync -a $(tmp_dir)/$$d/ $(remote_var_dir)/$$d/ && sudo chown -R www-data:www-data $(remote_var_dir)/$$d; done; rm -rf $(tmp_dir)'
	echo "==> Done"

# Compound: backup on server then download it locally.
.PHONY: backup-and-download
backup-and-download:
	$(MAKE) backup
	$(MAKE) download-backup

# Compound: download the latest server backup and restore it into the local dev environment.
.PHONY: pull-and-restore-local
pull-and-restore-local:
	$(MAKE) download-backup
	$(MAKE) restore-local
