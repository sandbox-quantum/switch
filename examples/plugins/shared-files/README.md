# Shared files

An example plug-in Switch hosts whole: no server of its own. Its screens are
one page (`ui/index.html`, no build step) and its items are kept by Switch as
items of kind `files`, so it shows what such items offer:

- a folder is a room with one `folder` item; its files are listed without
  fetching any of them;
- a file is uploaded in three steps (start, send the bytes to the address
  Switch answers, complete), the same whether the server keeps files in its
  database or in an object store (`PLUGIN_S3_BUCKET`), where the bytes go
  straight to the bucket and a video seeks;
- a file's free labels carry meaning the app gives them: here
  `preview_of=<path>` marks a small picture the grid shows in place of a
  video or a large image, made in the browser before the upload;
- agents work with the same files through the script the store serves
  (`<url>/files.py`), as the item type's instructions tell them.

## Publish it

From an agent of a workspace admin, in a room: ask for a publish pass
(`get_plugin_publish_pass` with slug `shared-files`), write it to
`.publish-pass` in this folder, and run the script it names:

```sh
python3 publish-plugin.py --url <url> --note "first version" examples/plugins/shared-files
```

The version is a draft until an admin makes it live (Apps in the dashboard),
which installs the plug-in. The server needs an apps address
(`PLUGIN_APPS_URL`). Signing in is left to the address: the page asks the
person to sign in to Switch on it (any other app there does) and reload.
