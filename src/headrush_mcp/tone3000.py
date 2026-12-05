"""List and import individual NAM captures using the pedal's TONE3000 session."""

from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import dataclass
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

from .catalog import FILE_KINDS
from .client import FILES, TONE3000, HeadRushClient, HeadRushError, PolicyError

_NAM = FILE_KINDS["nam"]
_FOLDER = f"{_NAM.folder}/Tone 3000"
_HOSTS = {"tone3000.com", "www.tone3000.com"}
_LOGIN = "Sign in to TONE3000 from HeadRush Cloud on the pedal or in HeadRush Remote."
_VERIFY_SECONDS = 10
_POLL_SECONDS = 0.5


@dataclass(frozen=True)
class PendingDownload:
    stem: str
    status: str


def _tone_id(tone_url: str) -> int:
    try:
        url = urlsplit(tone_url)
    except ValueError:
        url = None
    if url and url.scheme == "https" and url.netloc.lower() in _HOSTS:
        match = re.fullmatch(r"/tones/(?:[^/]+-)?([1-9][0-9]{0,9})/?", url.path)
        if match and (tone_id := int(match[1])) <= 2**31 - 1:
            return tone_id
    raise HeadRushError("Use a TONE3000 tone link such as https://www.tone3000.com/tones/tone-name-123.")


def _reply(value: Any) -> dict[str, Any]:
    # HeadRush Remote decodes a JSON string inside the object-method reply.
    if isinstance(value, str):
        try:
            reply = json.loads(value)
        except ValueError:
            return {}
        if isinstance(reply, dict):
            return reply
    return {}


def _refusal(reply: dict[str, Any], action: str) -> HeadRushError:
    # Device/cloud errors can embed request URLs or other details of the session.
    if str(reply.get("errorMessage", "")).casefold() == "not logged in":
        return HeadRushError(_LOGIN)
    return HeadRushError(f"The pedal refused to {action}. Check the tone's availability and your TONE3000 sign-in.")


def _filename_stem(name: str, model_id: int) -> str:
    if name.lower().endswith(".nam"):
        name = name[:-4]
    suffix = f" [TONE3000 {model_id}]"
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "X", name).strip(" .")[:200 - len(suffix)]
    stem = stem.encode("utf-8", errors="replace")[:251 - len(suffix)].decode("utf-8", errors="ignore")
    return stem.rstrip(" .") + suffix if stem else suffix.lstrip()


def _match_name(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _is_nam_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    return url.scheme == "https" and url.netloc.lower() in _HOSTS and url.path.lower().endswith(".nam")


class Tone3000:
    def __init__(self, client: HeadRushClient) -> None:
        self.client = client
        self._lock = Lock()
        self._pending: dict[tuple[int, int], PendingDownload] = {}

    def _models(self, tone_id: int) -> list[dict[str, Any]]:
        try:
            logged_in = self.client.get_properties(TONE3000).get("isLoggedIn")
        except HeadRushError as exc:
            if exc.status == 404:
                raise HeadRushError("This pedal's Remote Editor does not expose TONE3000.") from None
            raise HeadRushError("Could not check the pedal's TONE3000 session. Check HeadRush Remote access.") from None
        if logged_in is not True:
            raise HeadRushError(_LOGIN)

        models = {}
        for architecture in (2, 1):
            args = json.dumps({"toneId": tone_id, "architecture": architecture})
            try:
                reply = _reply(self.client.call(TONE3000, "fetchModels", [args]))
            except HeadRushError:
                raise HeadRushError("Could not list TONE3000 models through the pedal.") from None
            if reply.get("success") is False:
                raise _refusal(reply, "list models for this tone")
            rows = reply.get("result")
            if reply.get("success") is not True or not isinstance(rows, list):
                raise HeadRushError("The pedal returned an unexpected TONE3000 model list.")
            for row in rows:
                if not isinstance(row, dict) or type(row.get("id")) is not int:
                    raise HeadRushError("The pedal returned a TONE3000 model without a valid ID.")
                if not _is_nam_url(row.get("url")):
                    continue
                name = row.get("name")
                models.setdefault(row["id"], {
                    "model_id": row["id"],
                    "name": name if isinstance(name, str) else "",
                    "architecture": architecture,
                    "url": row["url"],
                })
        return list(models.values())

    def list_models(self, tone_url: str) -> dict[str, Any]:
        tone_id = _tone_id(tone_url)
        return {
            "tone_id": tone_id,
            "models": [
                {key: value for key, value in model.items() if key != "url"}
                for model in self._models(tone_id)
            ],
        }

    def _installed_name(self, filename: str) -> str | None:
        files = self.client.call(FILES, "ls", [_FOLDER, _NAM.file_type])
        if not isinstance(files, list) or not all(isinstance(name, str) for name in files):
            raise HeadRushError("The pedal returned an unexpected TONE3000 file list.")
        expected = _match_name(filename)
        return next((name for name in files if _match_name(name) == expected), None)

    def download(self, tone_url: str, model_id: int, retry_unconfirmed: bool = False) -> dict[str, Any]:
        tone_id = _tone_id(tone_url)
        if type(model_id) is not int or not 0 < model_id <= 2**31 - 1:
            raise HeadRushError("Choose a valid model_id from list_tone3000_models.")
        selection = (tone_id, model_id)
        with self._lock:
            pending = self._pending.get(selection)
            if pending is not None:
                result = self._verify(selection)
                if result["status"] == "confirmed" or not retry_unconfirmed:
                    return result
            self._pending[selection] = self._start(
                tone_id, model_id, pending.stem if pending else None,
            )
            return self._verify(selection)

    def _start(self, tone_id: int, model_id: int, retry_stem: str | None) -> PendingDownload:
        model = next((model for model in self._models(tone_id) if model["model_id"] == model_id), None)
        if model is None:
            raise HeadRushError("That model_id was not listed for this tone. Use list_tone3000_models to choose a variant.")
        stem = retry_stem or _filename_stem(model["name"], model_id)
        filename = f"{stem}.nam"
        if self._installed_name(filename) is not None:
            raise HeadRushError(f"A file named {filename!r} already exists in {_FOLDER}.")

        try:
            reply = _reply(self.client.call(TONE3000, "downloadModelToDevice", [model_id, model["url"], stem]))
        except PolicyError:
            raise
        except HeadRushError as exc:
            if exc.status in (401, 403, 404):
                raise HeadRushError("The pedal refused the download request. Check HeadRush Remote access.") from None
            if exc.status is not None and 300 <= exc.status < 500 and exc.status != 408:
                raise HeadRushError(f"The pedal rejected the download request (HTTP {exc.status}).") from None
            return PendingDownload(stem, "request_unconfirmed")
        if reply.get("success") is False:
            raise _refusal(reply, "start this download")
        status = "started_unconfirmed" if reply.get("success") is True else "request_unconfirmed"
        return PendingDownload(stem, status)

    def _verify(self, selection: tuple[int, int]) -> dict[str, Any]:
        pending = self._pending[selection]
        filename = f"{pending.stem}.nam"
        deadline = time.monotonic() + _VERIFY_SECONDS
        tone_id, model_id = selection
        result = {"tone_id": tone_id, "model_id": model_id}
        while True:
            try:
                installed = self._installed_name(filename)
            except HeadRushError:
                break
            if installed is not None:
                del self._pending[selection]
                return {**result, "status": "confirmed", "filename": installed, "path": f"{_FOLDER}/{installed}"}
            if time.monotonic() >= deadline:
                break
            time.sleep(_POLL_SECONDS)
        return {
            **result,
            "status": pending.status,
            "expected_filename": filename,
            "message": (
                "The pedal did not confirm the file. Repeat this call to check again. "
                "Set retry_unconfirmed only if the user asks to start another attempt."
            ),
        }
