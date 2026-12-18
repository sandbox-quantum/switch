#!/usr/bin/env bash
# Stands in for a new release that moved the store on: while it runs, writes a
# row and a higher schema number into its store through SQLite in WAL mode, as
# the running controller's own connection would. Runs on the host as the user.
#   wal-poke.sh write | read
set -euo pipefail
db=$(ls -d ~/.local/state/switch/agent-controller/server-*/workspace-controllers/*/workspace-*/controller.db | head -1)
case "$1" in
write) node --no-warnings -e '
  const { DatabaseSync } = require("node:sqlite");
  const db = new DatabaseSync(process.argv[1]);
  db.exec("PRAGMA busy_timeout = 5000");
  const before = db.prepare("PRAGMA user_version").get().user_version;
  db.exec(`INSERT OR REPLACE INTO meta (key, value) VALUES (\x27written_by_new_release\x27, \x27yes\x27)`);
  db.exec(`PRAGMA user_version = ${before + 1}`);
  console.log(JSON.stringify({ journal: db.prepare("PRAGMA journal_mode").get().journal_mode, before, after: before + 1 }));
  db.close();' "$db"
  ls -la "$db"* ;;
read) node --no-warnings -e '
  const { DatabaseSync } = require("node:sqlite");
  const db = new DatabaseSync(process.argv[1], { readOnly: true });
  console.log(JSON.stringify({
    user_version: db.prepare("PRAGMA user_version").get().user_version,
    integrity: db.prepare("PRAGMA integrity_check").get().integrity_check,
    written_by_new_release: db.prepare(`SELECT value FROM meta WHERE key = \x27written_by_new_release\x27`).get() ?? null,
    update_attempt: JSON.parse(db.prepare(`SELECT value FROM meta WHERE key = \x27update_attempt\x27`).get()?.value ?? "null"),
  }));
  db.close();' "$db"
  ls -la "$(dirname "$db")" | grep -E 'controller.db|reverted|restoring|pre-update' ;;
esac
