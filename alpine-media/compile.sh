#!/bin/sh
set -eu
python3 -m venv --system-site-packages /tmp/venv
. /tmp/venv/bin/activate
if [ "$APP" = Bazarr ];then pkg=Bazarr/bazarr;entry=Bazarr/bazarr.py;else pkg=sabnzbd/sabnzbd;entry=sabnzbd/SABnzbd.py;fi
python -m compileall -q "$pkg" "$entry"
python -m pip install -q -r "$APP/requirements.txt"
python "$entry" --help >/tmp/help
head -3 /tmp/help
