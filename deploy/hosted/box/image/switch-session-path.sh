# A login shell (`bash -lc`, as Codex runs every command) starts from
# /etc/profile's fixed PATH, dropping what the session's host put first on it:
# Switch's `gh` wrapper and the image's provider and controller folders. The
# host names the PATH it built in SWITCH_SESSION_PATH; put it back.
if [ -n "${SWITCH_SESSION_PATH:-}" ]; then
    PATH=$SWITCH_SESSION_PATH
    export PATH
fi
