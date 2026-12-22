#!/bin/sh
# The self-check: ./selfcheck.sh preflight | status | all | smoke. See selfcheck/selfcheck.py.
exec python3 -E -s "$(dirname "$0")/selfcheck/selfcheck.py" "$@"
