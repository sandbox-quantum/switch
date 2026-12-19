"""Apps: web apps people use beside the dashboard, installed per workspace.

An app owns kinds of room (`chats.ROOM_KIND_KEY`) that only its actions
make, names the plugins its rooms keep items in, and is served at URLs that
Switch's sign-in and Origin check accept. An action is a version 2 template
stored with the app, run with the caller's inputs by a person
(`POST /gateway/apps/{slug}/actions/{name}`) or, where the action allows
it, by an agent (`run_app_action`).
"""
