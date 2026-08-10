## Variables needed in the including Makefile
# install_host: The host where the application is to be installed on
# app_name: The name of the application to be installed
# instance_name: The name of the instance to be installed, this is generally the main FQDN used and will be used in naming the systemd units and for variabled data paths
# nginx_server_name: The server_name in the nginx file. This controls for what virtual host this site shall be served.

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
	python3 -m pip download -r requirements.txt -d dist/packages
	touch dist/transitive_dependencies

# Create the .whl package (and dist/build file used for make to know when to rebuild)
.PHONY: build
build: dist/build
dist/build : $(python_sources) pyproject.toml MANIFEST.in dist/transitive_dependencies
	. venv/bin/activate
#	cd $(app_name) && ./manage.py compilescss ; cd -
	cd $(app_name) && python3 manage.py collectstatic --no-input ; cd - # --ignore=*.scss
	python3 -m pip wheel . -w dist/packages
	touch dist/build

# Does the initial preparation and installation on server
.PHONY: prepare
prepare: dist/prepared
dist/prepared : dist/build
	ssh $(install_host) rm -rf $(tmp_dir)
	ssh $(install_host) mkdir $(tmp_dir)
	scp nginx.conf $(app_name)*@.* $(install_host):$(tmp_dir)
	ssh $(install_host) "sudo bash -s $(app_name) $(instance_name) $(nginx_server_name) $(CLOBBER_NGINX_CONF) $(CLOBBER_SYSTEMD_CONF)" < sepideploy/deploy_prepare.sh
	date > dist/prepared

# Install the package and transitive dependencies on the target machine, then restart
.PHONY: update
update: dist/prepared dist/build
	rsync -r dist/packages $(install_host):$(tmp_dir)/
	ssh $(install_host) "sudo bash -s $(app_name) $(instance_name) $(pip_args)" < sepideploy/deploy_update.sh
	$(MAKE) restart

# Restart the application service
.PHONY: restart
restart:
	ssh $(install_host) "sudo systemctl restart $(app_name)@$(instance_name).service"

.PHONY: manage
manage:
	ssh $(install_host) \
	"sudo -u www-data DJANGO_CONFIGURATION=Prod DJANGO_INSTANCE=$(instance_name) /usr/local/share/django/$(app_name)/venv/bin/$(app_name)-manage $(COMMAND)"

.PHONY: upload-var
upload-var:
	scp -r media db $(install_host):$(tmp_dir)

## ── Backup & restore ─────────────────────────────────────────────────────────
remote_var_dir=/var/local/django/$(instance_name)
remote_backup_dir=$(remote_var_dir)/backups
local_backup_dir=dist/backups

# Create a timestamped backup of db + media on the server.
# Stops the service before archiving; always restarts it on exit (even on error).
# Note: if the service was already stopped, stop returning non-zero is ignored (|| true).
.PHONY: backup
backup:
	set -e
	ssh $(install_host) 'sudo systemctl stop $(app_name)@$(instance_name).service || true'
	trap 'ssh $(install_host) "sudo systemctl start $(app_name)@$(instance_name).service"' EXIT
	ssh $(install_host) 'sudo mkdir -p $(remote_backup_dir) && ts=$$(date +%Y%m%d_%H%M%S) && fname=backup_$(instance_name)_$${ts}.tar.gz && sudo tar -czf $(remote_backup_dir)/$$fname -C $(remote_var_dir) db media && echo "==> Backup: $(remote_backup_dir)/$$fname"'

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

# Restore a backup into the local dev environment (replaces db/ and media/).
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
	echo "WARNING: This will replace your local db/ and media/ with: $$_bk"
	printf 'Type "restore $(instance_name)" to confirm: '
	read _confirm
	test "$$_confirm" = "restore $(instance_name)" || { echo "Aborted."; exit 1; }
	tar -xzf $(local_backup_dir)/$$_bk -C .
	echo "==> Restored from $$_bk"

# Push local db/ and media/ to the server (DESTRUCTIVE: overwrites production data).
# Takes a server-side backup first, then stops the service, uploads via tmp dir,
# fixes ownership, and always restarts on exit.
# Asks for confirmation before proceeding.
.PHONY: push-to-server
push-to-server:
	set -e
	echo "WARNING: This will OVERWRITE $(instance_name) production data on $(install_host)"
	echo "with your local db/ and media/ directories. This cannot be undone."
	printf 'Type "overwrite $(instance_name)" to confirm: '
	read _confirm
	test "$$_confirm" = "overwrite $(instance_name)" || { echo "Aborted."; exit 1; }
	echo "==> Taking server-side backup before overwriting..."
	$(MAKE) backup
	ssh $(install_host) 'sudo systemctl stop $(app_name)@$(instance_name).service || true'
	trap 'ssh $(install_host) "sudo systemctl start $(app_name)@$(instance_name).service"' EXIT
	ssh $(install_host) 'mkdir -p $(tmp_dir)/db $(tmp_dir)/media'
	rsync -av db/ $(install_host):$(tmp_dir)/db/
	rsync -av media/ $(install_host):$(tmp_dir)/media/
	ssh $(install_host) 'sudo rsync -a $(tmp_dir)/db/ $(remote_var_dir)/db/ && sudo rsync -a $(tmp_dir)/media/ $(remote_var_dir)/media/ && sudo chown -R www-data:www-data $(remote_var_dir)/db $(remote_var_dir)/media && rm -rf $(tmp_dir)'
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
