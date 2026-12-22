#!/bin/sh
# Removes the deployment. Run it yourself, in a terminal: it asks you to type the deployment's name.
exec python3 -E -s "$(dirname "$0")/selfcheck/teardown.py" "$@"
