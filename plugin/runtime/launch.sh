#!/bin/sh
# ZIP extractors do not consistently preserve executable permission bits.
runtime_directory=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
runtime_executable="$runtime_directory/bin/budgetrail-runtime"

if [ ! -x "$runtime_executable" ]; then
    chmod u+x "$runtime_executable" || exit 126
fi

exec "$runtime_executable" "$@"
