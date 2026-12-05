#!/bin/sh
set -eu
umask 077
python -m bron.seed
exec "$@"
