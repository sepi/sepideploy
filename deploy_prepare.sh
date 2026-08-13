#!/bin/bash
shopt -s nullglob

app_name=$1
instance_name=$2
server_name=$3
clobber_nginx=$4
clobber_systemd=$5
share_root=$6
etc_root=$7
var_root=$8
https_proxy=$9
no_proxy=${10}
shift 10
var_dirs=("$@")

# -n (no-clobber) unless the caller explicitly asked to overwrite. Kept
# separate so re-pushing an nginx.conf tweak can't also silently overwrite
# a running timer's unit file (daemon-reload on a changed .timer definition
# recomputes its next elapse - harmless for nginx, not for an active timer).
nginx_mv_flags=-n
[[ "$clobber_nginx" == "1" ]] && nginx_mv_flags=
systemd_mv_flags=-n
[[ "$clobber_systemd" == "1" ]] && systemd_mv_flags=

echo deploy_prepare $app_name, $instance_name, $server_name, clobber_nginx=$clobber_nginx, clobber_systemd=$clobber_systemd

tmp_dir=/tmp/${app_name}_${instance_name}

export app_name instance_name server_name
export python_version=$(python3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')")

# prepare application
echo "prepare application $app_name"
mkdir -p ${share_root}/${app_name}
# Whatever *.service/*.timer units the app shipped (main service, plus any
# companion units like periodic jobs) - no need to know their names here,
# each unit's own RuntimeDirectory=/socket path is set up by systemd itself.
service_units=(${tmp_dir}/*.service)
timer_units=(${tmp_dir}/*.timer)
(( ${#service_units[@]} )) && mv ${systemd_mv_flags} "${service_units[@]}" /etc/systemd/system/
(( ${#timer_units[@]} )) && mv ${systemd_mv_flags} "${timer_units[@]}" /etc/systemd/system/

# prepare instance
echo "prepare instance $instance_name"
mkdir -p ${etc_root}/${instance_name}
chgrp -R www-data ${etc_root}/${instance_name}
chmod -R g+r,o-rwx ${etc_root}/${instance_name}
# Available to `update`'s pip install (via deploy_update.sh) and, if a unit
# opts in with EnvironmentFile=-<etc_root>/%i/environment, to the app itself.
if [[ -n "$https_proxy" || -n "$no_proxy" ]]; then
	env_file=${etc_root}/${instance_name}/environment
	: > "$env_file"
	[[ -n "$https_proxy" ]] && printf 'https_proxy=%s\nHTTPS_PROXY=%s\n' "$https_proxy" "$https_proxy" >> "$env_file"
	[[ -n "$no_proxy" ]] && printf 'no_proxy=%s\nNO_PROXY=%s\n' "$no_proxy" "$no_proxy" >> "$env_file"
	chgrp www-data "$env_file"
	chmod 640 "$env_file"
fi
mkdir -p ${var_root}/${instance_name}
for d in "${var_dirs[@]}"; do
	mkdir -p ${var_root}/${instance_name}/${d}
done
chgrp -R www-data ${var_root}/${instance_name}
chmod -R g+rwx,o-rwx ${var_root}/${instance_name}

# nginx is only configured if the app shipped an nginx.conf (i.e. it's a web app).
if [[ -f ${tmp_dir}/nginx.conf ]]; then
	envsubst '$instance_name $app_name $server_name $python_version' < ${tmp_dir}/nginx.conf > ${tmp_dir}/nginx.conf.subst
	mv ${nginx_mv_flags} ${tmp_dir}/nginx.conf.subst /etc/nginx/sites-available/${instance_name}
	[[ ! -e /etc/nginx/sites-enabled/${instance_name} ]] && ln -s /etc/nginx/sites-{available,enabled}/${instance_name}
fi

systemctl daemon-reload
# Enable only, don't start: at this point `make update` hasn't installed the
# code into the venv yet (and on a first deploy, migrations haven't run
# either), so anything triggered now - service or timer - would run against
# a half-set-up app. Starting is a separate, deliberate step (`make restart`
# for the main service).
for unit in "${service_units[@]}" "${timer_units[@]}"; do
	unit_name="$(basename "$unit")"
	# $unit is the tmp_dir path the array was populated with before the mv
	# above relocated the file - check the [Install] section at its actual
	# on-disk location now, not the since-vacated tmp_dir path.
	# Units without an [Install] section aren't meant to be enabled (e.g. a
	# oneshot .service that's only ever triggered by its companion .timer) -
	# skip them instead of letting systemctl fail noisily.
	grep -q '^\[Install\]' "/etc/systemd/system/$unit_name" || continue
	# Bare template units (name@.service / name@.timer) must be enabled with
	# an instance, or systemd rejects the WantedBy= target as belonging to
	# "a non-template unit".
	[[ "$unit_name" == *@.* ]] && unit_name="${unit_name/@./@${instance_name}.}"
	systemctl enable "$unit_name"
done
cd ${share_root}/${app_name} && sudo python3 -m venv venv
