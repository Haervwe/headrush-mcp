import asyncio
import json

import httpx
import pytest

from headrush_mcp import server
from headrush_mcp import tone3000 as integration
from headrush_mcp.client import BLOCKS, FILES, TONE3000, HeadRushClient, HeadRushError

_TONE_URL = "https://www.tone3000.com/tones/twin-123"
_DOWNLOAD_URL = "https://www.tone3000.com/api/v1/models/9/download/boost.nam?private=example"
_FOLDER = "Neural Amp Modeler/Tone 3000"
_STEM = "CrunchXBoost [TONE3000 9]"


class TonePedal:
    def __init__(self):
        self.files = []
        self.downloads = []
        self.fetches = []
        self.logged_in = True
        self.install = True
        self.timed_out = False
        self.download_error = None

    def __call__(self, request):
        path = request.url.path.removeprefix("/api/v1")
        if path == f"/object-properties{TONE3000}":
            return httpx.Response(200, json={"isLoggedIn": self.logged_in})
        if path == f"/object-properties{BLOCKS}":
            return httpx.Response(200, json={"ModuleTypes": ["Neural Amp Modeler"]})
        args = json.loads(request.content)["arguments"]
        if path == f"/object-method{TONE3000}/fetchModels":
            query = json.loads(args[0])
            self.fetches.append(query)
            models = {
                1: [{"id": 8, "name": "Clean", "url": "https://www.tone3000.com/api/v1/models/8/download/clean.nam"}],
                2: [{"id": 9, "name": "Crunch/Boost", "url": _DOWNLOAD_URL}],
            }
            models = models[query["architecture"]] + [
                {"id": 10, "name": "IR", "url": "https://www.tone3000.com/api/v1/models/10/download/ir.wav"},
                {"id": 11, "name": "Offsite", "url": "https://example.com/other.nam"},
            ]
            return self.reply(json.dumps({"success": True, "result": models}))
        if path == f"/object-method{TONE3000}/downloadModelToDevice":
            self.downloads.append(args)
            if self.download_error is not None:
                return httpx.Response(self.download_error)
            if self.install:
                self.files.append(f"{args[2]}.nam")
            if self.timed_out:
                raise httpx.ReadTimeout("no response", request=request)
            return self.reply(json.dumps({"success": True}))
        if path == f"/object-method{FILES}/ls":
            if args == [_FOLDER, 9]:
                return self.reply(self.files)
            if args == ["Neural Amp Modeler", 0]:
                return self.reply(["Tone 3000"])
            assert args in (["Neural Amp Modeler", 9], [_FOLDER, 0])
            return self.reply([])
        pytest.fail(f"Unexpected operation {request.method} {path}")

    @staticmethod
    def reply(value):
        return httpx.Response(200, json={"methodReturnValue": value})


@pytest.fixture
def pedal(monkeypatch):
    pedal = TonePedal()
    client = HeadRushClient(allow_writes=True, transport=httpx.MockTransport(pedal))
    try:
        monkeypatch.setattr(server, "client", client)
        monkeypatch.setattr(server, "tone3000", integration.Tone3000(client))
        monkeypatch.setattr(integration, "_VERIFY_SECONDS", 0)
        yield pedal
    finally:
        client.close()


def test_list_requires_a_model_selection_and_hides_download_urls(pedal):
    result = asyncio.run(server.mcp.call_tool("list_tone3000_models", {"tone_url": _TONE_URL}))
    assert "Crunch/Boost" in str(result)
    assert _DOWNLOAD_URL not in str(result)
    assert server.list_tone3000_models(_TONE_URL) == {
        "tone_id": 123,
        "models": [
            {"model_id": 9, "name": "Crunch/Boost", "architecture": 2},
            {"model_id": 8, "name": "Clean", "architecture": 1},
        ],
    }
    assert {tuple(query.items()) for query in pedal.fetches} == {
        (("toneId", 123), ("architecture", 2)),
        (("toneId", 123), ("architecture", 1)),
    }
    assert pedal.downloads == []


def test_selected_model_is_verified_and_searchable(pedal):
    args = {"tone_url": _TONE_URL, "model_id": 9}
    result = asyncio.run(server.mcp.call_tool("download_tone3000_model", args))
    path = f"{_FOLDER}/{_STEM}.nam"
    assert path in str(result)
    assert "confirmed" in str(result)
    assert pedal.downloads == [[9, _DOWNLOAD_URL, _STEM]]
    assert server.find_models(query="CrunchXBoost", kind="nam")["results"][0]["file"] == path


@pytest.mark.parametrize("timed_out", [False, True])
def test_unconfirmed_download_checks_again_without_resubmitting(pedal, timed_out):
    pedal.install = False
    pedal.timed_out = timed_out
    outcome = server.download_tone3000_model(_TONE_URL, 9)
    assert outcome["status"] == ("request_unconfirmed" if timed_out else "started_unconfirmed")
    assert "path" not in outcome
    pedal.files.append("crunchxboost [tone3000 9].NAM")
    result = server.download_tone3000_model(_TONE_URL, 9)
    assert result["status"] == "confirmed"
    assert result["path"] == f"{_FOLDER}/crunchxboost [tone3000 9].NAM"
    assert len(pedal.downloads) == 1


def test_existing_file_is_not_overwritten(pedal):
    pedal.files.append(f"{_STEM.upper()}.NAM")
    with pytest.raises(HeadRushError, match="already exists"):
        server.download_tone3000_model(_TONE_URL, 9)
    assert pedal.downloads == []


@pytest.mark.parametrize("status", [400, 429])
def test_rejected_request_does_not_leave_pending_download(pedal, status):
    pedal.download_error = status
    with pytest.raises(HeadRushError, match=f"HTTP {status}"):
        server.download_tone3000_model(_TONE_URL, 9)

    pedal.download_error = None
    assert server.download_tone3000_model(_TONE_URL, 9)["status"] == "confirmed"
    assert len(pedal.downloads) == 2


def test_unrelated_same_name_never_confirms_and_explicit_retry_can_recover(pedal):
    pedal.install = False
    pedal.timed_out = True
    assert server.download_tone3000_model(_TONE_URL, 9)["status"] == "request_unconfirmed"

    pedal.files.extend(["CrunchXBoost.nam", "CrunchXBoost [TONE3000 8].nam"])
    assert server.download_tone3000_model(_TONE_URL, 9)["status"] == "request_unconfirmed"
    assert len(pedal.downloads) == 1

    pedal.install = True
    pedal.timed_out = False
    result = server.download_tone3000_model(_TONE_URL, 9, retry_unconfirmed=True)
    assert result["path"] == f"{_FOLDER}/{_STEM}.nam"
    assert pedal.downloads == [[9, _DOWNLOAD_URL, _STEM]] * 2


def test_explicit_retry_checks_for_the_previous_file_first(pedal):
    pedal.install = False
    assert server.download_tone3000_model(_TONE_URL, 9)["status"] == "started_unconfirmed"

    pedal.files.append(f"{_STEM}.nam")
    assert server.download_tone3000_model(_TONE_URL, 9, retry_unconfirmed=True)["status"] == "confirmed"
    assert len(pedal.downloads) == 1


def test_rejects_missing_login_invalid_selection_and_disabled_writes(pedal):
    with pytest.raises(HeadRushError, match="not listed"):
        server.download_tone3000_model(_TONE_URL, 12)
    server.client.allow_writes = False
    with pytest.raises(HeadRushError, match="Writes are disabled"):
        server.download_tone3000_model(_TONE_URL, 9)
    pedal.logged_in = False
    with pytest.raises(HeadRushError, match="Sign in"):
        server.list_tone3000_models(_TONE_URL)
    with pytest.raises(HeadRushError, match="tone link"):
        server.list_tone3000_models("https://example.com/tones/twin-123")
    assert pedal.downloads == []
