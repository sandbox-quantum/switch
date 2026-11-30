/**
 * Says the request is Switch Console's, to every server, managed or not
 * (CHOO-4627). The server reports where what it does came from — Console, its
 * web dashboard, an agent, a messaging app — in its own product telemetry, and
 * this is how it tells Console's requests from the rest (`telemetry/
 * attribution.py` in core). A fixed value: it names the app and nothing about
 * the person or the machine, unlike the identity headers in `./console-identity`. It is ordinary
 * traffic to the user's own server, not something this app reports.
 */
export const CLIENT_HEADER = 'X-Switch-Client';
export const CLIENT_HEADER_VALUE = 'console';
export const CLIENT_HEADERS: Readonly<Record<string, string>> = Object.freeze({
  [CLIENT_HEADER]: CLIENT_HEADER_VALUE,
});
