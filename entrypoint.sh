#!/bin/sh
set -e
mkdir -p "${STORAGE_LOCAL_ROOT:-/data/documents}"
chown -R appuser:appuser "${STORAGE_LOCAL_ROOT:-/data/documents}"
exec gosu appuser "$@"
