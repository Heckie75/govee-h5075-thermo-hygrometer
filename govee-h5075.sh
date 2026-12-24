#!/usr/bin/env bash

set -euo pipefail

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="${script_dir}/src${PYTHONPATH:+:${PYTHONPATH}}"

exec python3 -m govee_h5075.govee_h5075 "$@"
