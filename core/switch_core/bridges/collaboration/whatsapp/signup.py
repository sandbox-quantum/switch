"""The page a business connects its WhatsApp number to Switch on.

Meta's Embedded Signup runs in a popup that its JavaScript SDK opens, and only
on a domain listed with the app. Neither Switch Console's window nor every
dashboard can be one, so the install's authorize URL is this page, on the
public messaging origin: the dashboard opens it in a tab, Console in the system
browser, and both then watch for the new connection as they do for every other
platform.

The page loads Meta's SDK, opens the signup when the person clicks, and pairs
the code the SDK hands back with the account and number Meta reports from the
same attempt (`WA_EMBEDDED_SIGNUP`). It posts the three to this module, with
the install state it was opened with, and the state is what authenticates the
post: signed by this deployment, naming the tenant, and spent on use.
"""

from __future__ import annotations

import html
import logging

from fastapi import APIRouter, Query, Response
from pydantic import BaseModel
from starlette.responses import HTMLResponse, JSONResponse

from switch_core.bridges.collaboration.install import MessagingInstallError
from switch_core.bridges.collaboration.install_service import (
    InstallPlatformMismatch,
    MessagingInstallService,
)
from switch_core.bridges.collaboration.install_state import InstallStateError
from switch_core.bridges.collaboration.whatsapp.client import GRAPH_API_VERSION
from switch_core.bridges.collaboration.whatsapp.install import (
    SIGNUP_PATH,
    WhatsAppAppInstaller,
)
from switch_core.db.stores.messaging_install_store import (
    MessagingInstallClaimedError,
    MessagingInstallStateError,
)

logger = logging.getLogger(__name__)

SCRIPT_PATH = f"{SIGNUP_PATH}.js"

#: Meta's SDK, from the one place Meta serves it.
_SDK_URL = "https://connect.facebook.net/en_US/sdk.js"

_UNRECOGNISED = (
    "This signup link is not one Switch recognises. Start again from Switch, "
    "under Messaging apps."
)

#: The SDK's script, the frames and popup it opens and the calls it makes are
#: all Meta's, and nothing else is allowed. FedCM is switched off for the page
#: as well as in `FB.init`, so the SDK takes the popup it has always used. The
#: referrer is cut to the origin, because the page's URL carries the state.
_PAGE_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; "
        "script-src 'self' https://connect.facebook.net; "
        "style-src 'unsafe-inline'; "
        "img-src data: https://*.facebook.com https://*.fbcdn.net; "
        "frame-src https://*.facebook.com; "
        "connect-src 'self' https://*.facebook.com https://*.facebook.net; "
        "form-action 'none'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "Cross-Origin-Opener-Policy": "same-origin-allow-popups",
    "Permissions-Policy": "identity-credentials-get=()",
    "Referrer-Policy": "strict-origin",
    "X-Frame-Options": "DENY",
    "Cache-Control": "no-store",
}

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect WhatsApp to Switch</title>
<style>
 body {{ font: 16px/1.5 system-ui, sans-serif; margin: 4rem auto; max-width: 34rem;
        padding: 0 1rem; color: #1a1a1a; }}
 h1 {{ font-size: 1.25rem; }}
 p {{ color: #444; }}
 button {{ font: inherit; padding: .6rem 1.2rem; border: 0; border-radius: .4rem;
          background: #1a7f4b; color: #fff; cursor: pointer; }}
 button:disabled {{ background: #9bb8a8; cursor: default; }}
</style></head>
<body>
<main id="signup" data-app-id="{app_id}" data-configuration-id="{configuration_id}"
      data-graph-version="{graph_version}" data-state="{state}" data-submit="{submit}">
<h1>Connect WhatsApp to Switch</h1>
<p id="status">Click Connect WhatsApp. In the Meta window that opens, sign in,
choose or create the WhatsApp Business account and phone number to use with
Switch, and finish.</p>
<p><button id="connect" type="button" disabled>Connect WhatsApp</button></p>
</main>
<script src="{script}"></script>
<script async defer crossorigin="anonymous" src="{sdk}"></script>
</body></html>
"""

_NOTICE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>{title}</title>
<style>
 body {{ font: 16px/1.5 system-ui, sans-serif; margin: 4rem auto; max-width: 34rem;
        padding: 0 1rem; color: #1a1a1a; }}
 h1 {{ font-size: 1.25rem; }}
 p {{ color: #444; }}
</style></head>
<body><h1>{title}</h1><p>{detail}</p></body></html>
"""

#: The page's behaviour. Served as a file of its own rather than inline, so
#: the page's policy allows scripts from this origin and Meta's and no other.
_SCRIPT = r"""(function () {
  'use strict';
  var root = document.getElementById('signup');
  var button = document.getElementById('connect');
  var status = document.getElementById('status');
  var config = root.dataset;
  var META_ORIGIN = /^https:\/\/([a-z0-9-]+\.)*facebook\.com$/;
  // One attempt at a time: each click starts afresh, and a code is only ever
  // sent with the account and number Meta reported in the same attempt.
  var attempt = null;

  function say(text) { status.textContent = text; }

  function retry(text) {
    attempt = null;
    say(text);
    button.disabled = false;
  }

  function submit(current) {
    attempt = null;
    say('Connecting your number to Switch…');
    fetch(config.submit, {
      method: 'POST',
      credentials: 'omit',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        state: config.state,
        code: current.code,
        waba_id: current.wabaId,
        phone_number_id: current.phoneNumberId
      })
    }).then(function (response) {
      return response.json().catch(function () { return {}; }).then(function (body) {
        if (response.ok) {
          say(body.message || 'WhatsApp is connected to Switch. You can close this tab.');
          button.hidden = true;
          window.close();
          return;
        }
        say(body.message || 'Switch could not connect the number. Start ' +
            'again from Switch, under Messaging apps.');
      });
    }, function () {
      say('Switch could not be reached to finish connecting. Start again from ' +
          'Switch, under Messaging apps.');
    });
  }

  function submitIfReady(current) {
    if (current === attempt && current.code && current.wabaId) submit(current);
  }

  window.addEventListener('message', function (event) {
    if (!attempt || !META_ORIGIN.test(event.origin)) return;
    var data;
    try { data = JSON.parse(event.data); } catch (e) { return; }
    if (!data || data.type !== 'WA_EMBEDDED_SIGNUP') return;
    var current = attempt;
    if (data.event === 'FINISH') {
      var info = data.data || {};
      current.wabaId = String(info.waba_id || '');
      current.phoneNumberId = String(info.phone_number_id || '');
      if (!current.wabaId || !current.phoneNumberId) {
        retry('Meta did not say which account and number were chosen. Click ' +
              'Connect WhatsApp to try again.');
        return;
      }
      submitIfReady(current);
    } else if (data.event === 'CANCEL') {
      retry('Connecting was cancelled. Click Connect WhatsApp to try again.');
    } else if (data.event === 'ERROR') {
      var message = (data.data && data.data.error_message) || 'an error';
      retry('Meta reported ' + message + '. Click Connect WhatsApp to try again.');
    } else if (data.event && data.event.indexOf('FINISH') === 0) {
      retry('Switch connects a number to the Cloud API only, not one that ' +
            'stays on the WhatsApp Business app. Click Connect WhatsApp and ' +
            'choose a number for the Cloud API.');
    }
  });

  function start() {
    var current = { code: null, wabaId: null, phoneNumberId: null };
    attempt = current;
    button.disabled = true;
    say('Finish connecting in the Meta window.');
    window.FB.login(function (response) {
      if (current !== attempt) return;
      var code = response && response.authResponse && response.authResponse.code;
      if (code) {
        current.code = code;
        submitIfReady(current);
        return;
      }
      // What Meta reports of the attempt can arrive after this, and says
      // more; wait for it before saying the window closed.
      window.setTimeout(function () {
        if (current !== attempt) return;
        retry(current.wabaId
          ? 'The Meta window was closed on its last screen, which hands ' +
            'Switch nothing. Click Connect WhatsApp again and choose Finish ' +
            'at the end.'
          : 'The Meta window closed before WhatsApp was connected. Click ' +
            'Connect WhatsApp to try again.');
      }, 1500);
    }, {
      config_id: config.configurationId,
      response_type: 'code',
      override_default_response_type: true,
      extras: { setup: {} }
    });
  }

  window.fbAsyncInit = function () {
    window.FB.init({
      appId: config.appId,
      version: config.graphVersion,
      xfbml: false,
      fedCM: false
    });
    button.disabled = false;
    button.addEventListener('click', start);
  };

  window.setTimeout(function () {
    if (!window.FB) {
      say('Meta’s sign-in could not be loaded. Check that nothing in this ' +
          'browser blocks facebook.com, then reload the page.');
    }
  }, 15000);
})();
"""


class SignupCompletion(BaseModel):
    state: str
    code: str
    waba_id: str
    phone_number_id: str


def _notice(*, title: str, detail: str, status: int) -> HTMLResponse:
    return HTMLResponse(
        _NOTICE.format(title=html.escape(title), detail=html.escape(detail)),
        status_code=status,
        headers=_PAGE_HEADERS,
    )


def _answer(message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"message": message}, status_code=status, headers={"Cache-Control": "no-store"}
    )


def create_whatsapp_signup_router(
    service: MessagingInstallService, installer: WhatsAppAppInstaller
) -> APIRouter:
    router = APIRouter()

    @router.get(SIGNUP_PATH)
    async def signup_page(state: str | None = Query(default=None)) -> Response:
        if not state:
            return _notice(
                title="Connect WhatsApp to Switch", detail=_UNRECOGNISED, status=400
            )
        try:
            service.check_state(platform=installer.platform, state_token=state)
        except (InstallStateError, InstallPlatformMismatch) as failure:
            logger.warning("Refused a WhatsApp signup page: %s", failure)
            return _notice(
                title="Connect WhatsApp to Switch", detail=_UNRECOGNISED, status=400
            )
        return HTMLResponse(
            _PAGE.format(
                app_id=html.escape(installer.app_id),
                configuration_id=html.escape(installer.configuration_id),
                graph_version=html.escape(GRAPH_API_VERSION),
                state=html.escape(state),
                submit=html.escape(SIGNUP_PATH),
                script=html.escape(SCRIPT_PATH),
                sdk=html.escape(_SDK_URL),
            ),
            headers=_PAGE_HEADERS,
        )

    @router.get(SCRIPT_PATH)
    async def signup_script() -> Response:
        return Response(
            _SCRIPT,
            media_type="text/javascript",
            headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"},
        )

    @router.post(SIGNUP_PATH)
    async def finish_signup(completion: SignupCompletion) -> Response:
        try:
            await service.complete_with(
                platform=installer.platform,
                state_token=completion.state,
                redeem=lambda: installer.redeem_signup(
                    code=completion.code,
                    waba_id=completion.waba_id,
                    phone_number_id=completion.phone_number_id,
                ),
            )
        except (InstallStateError, InstallPlatformMismatch) as failure:
            logger.warning("Refused a WhatsApp signup: %s", failure)
            return _answer(_UNRECOGNISED, 400)
        except MessagingInstallStateError as failure:
            return _answer(str(failure), 400)
        except MessagingInstallClaimedError as failure:
            return _answer(str(failure), 409)
        except MessagingInstallError as failure:
            logger.warning("A WhatsApp signup could not be completed: %s", failure)
            return _answer(str(failure), 400)
        return _answer(
            "Your WhatsApp number is connected to Switch. Go back to Switch to "
            "finish setting it up; you can close this tab.",
            200,
        )

    return router
