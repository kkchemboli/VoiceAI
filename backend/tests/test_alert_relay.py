from unittest import mock

import pytest
from fastapi.testclient import TestClient

import main

PAYLOAD = {
    "status": "firing",
    "alerts": [
        {
            "status": "firing",
            "labels": {"alertname": "VoiceCallsStuckInFlight", "severity": "critical"},
            "annotations": {"summary": "Outbound call stuck mid-dial", "description": "950s in calling."},
        },
        {"status": "resolved", "labels": {"alertname": "OTelCollectorDown"}, "annotations": {}},
    ],
}


@pytest.fixture
def ziper(monkeypatch):
    # Settings is a frozen dataclass populated from env at import time, so
    # monkeypatch.setenv alone no longer reaches the alert relay; patch the
    # loaded setting (and restore it) instead.
    original = main.settings.default_transfer_number
    object.__setattr__(main.settings, "default_transfer_number", "+919999999999")
    send = mock.AsyncMock(return_value=True)
    monkeypatch.setattr(main, "send_ziper_whatsapp", send)
    yield send
    object.__setattr__(main.settings, "default_transfer_number", original)


def test_alerts_go_to_the_admin_number_in_one_message(ziper):
    r = TestClient(main.app).post("/internal/alerts", json=PAYLOAD)
    assert r.status_code == 200 and r.json() == {"sent": 2}
    number, text = ziper.await_args.args
    assert number == "+919999999999"
    assert text == (
        "[FIRING] VoiceCallsStuckInFlight (critical)\nOutbound call stuck mid-dial\n950s in calling."
        "\n\n[RESOLVED] OTelCollectorDown (-)"
    )


def test_failed_send_returns_502_so_alertmanager_retries(ziper):
    ziper.return_value = False
    assert TestClient(main.app).post("/internal/alerts", json=PAYLOAD).status_code == 502


def test_empty_payload_sends_nothing(ziper):
    assert TestClient(main.app).post("/internal/alerts", json={"alerts": []}).json() == {"sent": 0}
    ziper.assert_not_awaited()
