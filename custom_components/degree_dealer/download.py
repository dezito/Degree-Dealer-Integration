"""The files an administrator downloads from a notification: the debug file (debug_export.py) and the history as CSV
(history_export.py).

An export writes to its own folder in the configuration folder. The link in the notification is signed with the session
of the administrator who pressed, and the view serves only files with the export's own names, to an administrator or
that link.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import timedelta
from http import HTTPStatus

from aiohttp import web

from homeassistant.components.http import KEY_HASS_USER, HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.helpers.http import KEY_HASS

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

KEEP_FILES = 5  # exports kept per entry
LINK_VALID = timedelta(hours=1)


def file_prefix(entry_id: str) -> str:
    """The start of the entry's file names (a part of the entry id, so two entries keep their own files)."""
    return f"{DOMAIN}_{re.sub(r'[^0-9a-z]', '', entry_id.lower())[:8] or 'entry'}_"


def remove_files(folder: str, prefix: str, pattern: re.Pattern[str]) -> None:
    """Remove every file of an entry that an export wrote (blocking)."""
    if not os.path.isdir(folder):
        return
    for file in os.listdir(folder):
        name = file[:-4] if file.endswith(".tmp") else file
        if file.startswith(prefix) and pattern.match(name):
            os.remove(os.path.join(folder, file))
    if not os.listdir(folder):
        os.rmdir(folder)


def session_token(hass: HomeAssistant) -> str | None:
    """The refresh token of the administrator who pressed in the UI (websocket) or through the REST API; None for an
    automation, whose link Home Assistant would sign with its read-only content user (refused by the view), and for an
    automation a user who is not an administrator set off (its task carries that user's connection)."""
    from homeassistant.components import websocket_api
    from homeassistant.components.http import KEY_HASS_REFRESH_TOKEN_ID
    from homeassistant.helpers.http import current_request

    token_id = None
    if (connection := websocket_api.current_connection.get()) is not None and connection.refresh_token_id:
        token_id = connection.refresh_token_id
    elif (request := current_request.get()) is not None and KEY_HASS_REFRESH_TOKEN_ID in request:
        token_id = request[KEY_HASS_REFRESH_TOKEN_ID]
    token = hass.auth.async_get_refresh_token(token_id) if token_id else None
    return token_id if token is not None and token.user.is_admin else None


def signed_link(hass: HomeAssistant, path: str) -> str | None:
    """Link to the file signed with the session of who pressed, valid for LINK_VALID; None without one."""
    try:
        from homeassistant.components.http.auth import async_sign_path

        if (token := session_token(hass)) is None:
            return None
        return async_sign_path(hass, path, LINK_VALID, refresh_token_id=token)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("No download link for %s: %s", path, err)
        return None


class FileDownloadView(HomeAssistantView):
    """Download of an export's file for an administrator (logged in, or the signed link of the notification)."""

    requires_auth = True
    pattern: re.Pattern[str]  # the names of the export's own files: nothing else is served
    content_type: str

    def folder(self, hass: HomeAssistant) -> str:
        raise NotImplementedError

    async def get(self, request: web.Request, name: str) -> web.StreamResponse:
        hass: HomeAssistant = request.app[KEY_HASS]
        user = request.get(KEY_HASS_USER)
        if user is None or not user.is_admin:
            return web.Response(status=HTTPStatus.UNAUTHORIZED)
        if not self.pattern.fullmatch(name):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        path = os.path.join(self.folder(hass), name)
        if not await hass.async_add_executor_job(os.path.isfile, path):
            return web.Response(status=HTTPStatus.NOT_FOUND)
        return web.FileResponse(
            path,
            headers={
                "Content-Disposition": f'attachment; filename="{name}"',
                "Content-Type": self.content_type,
                "Cache-Control": "no-store",
            },
        )
