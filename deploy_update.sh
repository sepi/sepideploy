#!/bin/bash

app_name=$1
instance_name=$2
share_root=$3
https_proxy=$4
no_proxy=$5
shift 5
pip_args="$@"

tmp_dir=/tmp/${app_name}_${instance_name}

[[ -n "$https_proxy" ]] && export https_proxy HTTPS_PROXY="$https_proxy"
[[ -n "$no_proxy" ]] && export no_proxy NO_PROXY="$no_proxy"

cd ${share_root}/${app_name}/
source venv/bin/activate
python3 -m pip install ${pip_args} --force-reinstall --find-links ${tmp_dir}/packages ${app_name}
deactivate
