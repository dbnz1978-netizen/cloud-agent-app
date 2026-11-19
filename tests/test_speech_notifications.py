from __future__ import annotations

import pytest

from app.core.config import DEFAULT_CONFIG
from app.core.speech import SpeechNotifier


class FakeConfig:
    def __init__(self, data=None):
        self.data = data or {"speech": dict(DEFAULT_CONFIG["speech"])}

    def snapshot(self):
        return self.data


def test_speech_defaults_cover_receive_send_and_errors():
    settings = DEFAULT_CONFIG["speech"]
    assert settings["enabled"] is True
    assert settings["receive"] is True
    assert settings["send"] is True
    assert settings["receive_error"] is True
    assert settings["send_error"] is True
    assert settings["processing_error"] is True


def test_speech_notifier_queues_enabled_events_and_ignores_disabled_events(monkeypatch):
    notifier = SpeechNotifier(FakeConfig({"speech": {
        "enabled": True, "receive": True, "send": False, "volume": 70, "rate": 0,
    }}))
    spoken = []
    monkeypatch.setattr(notifier, "_speak", lambda text, volume, rate: spoken.append((text, volume, rate)))
    try:
        notifier.notify("receive", "Получено задание")
        notifier.notify("send", "Результаты отправлены")
        notifier._queue.join()
        assert spoken == [("Получено задание", 70, 0)]
    finally:
        notifier.close()


def test_speech_test_button_can_force_a_sample_when_disabled(monkeypatch):
    notifier = SpeechNotifier(FakeConfig({"speech": {"enabled": False}}))
    spoken = []
    monkeypatch.setattr(notifier, "_speak", lambda text, volume, rate: spoken.append(text))
    try:
        notifier.test()
        notifier._queue.join()
        assert spoken == ["Голосовые уведомления Cloud Agent работают."]
    finally:
        notifier.close()



@pytest.mark.parametrize(
    ("configured_rate", "expected_rate"),
    [(-15, -10), (-10, -10), (-4, -4), (0, 0), (6, 6), (10, 10), (15, 10)],
)
def test_speech_rate_supports_full_windows_range_and_clamps_invalid_values(
    configured_rate, expected_rate, monkeypatch
):
    notifier = SpeechNotifier(FakeConfig({"speech": {
        "enabled": True, "receive": True, "volume": 85, "rate": configured_rate,
    }}))
    spoken = []
    monkeypatch.setattr(notifier, "_speak", lambda text, volume, rate: spoken.append((text, volume, rate)))
    try:
        notifier.notify("receive", "Проверка скорости")
        notifier._queue.join()
        assert spoken == [("Проверка скорости", 85, expected_rate)]
    finally:
        notifier.close()


def test_speech_preview_uses_unsaved_volume_and_speed_even_when_notifications_are_disabled(monkeypatch):
    notifier = SpeechNotifier(FakeConfig({"speech": {
        "enabled": False, "volume": 15, "rate": 0,
    }}))
    spoken = []
    monkeypatch.setattr(notifier, "_speak", lambda text, volume, rate: spoken.append((text, volume, rate)))
    try:
        notifier.test(volume=63, rate=-7)
        notifier._queue.join()
        assert spoken == [("Голосовые уведомления Cloud Agent работают.", 63, -7)]
    finally:
        notifier.close()


def test_existing_config_without_speech_settings_receives_defaults(tmp_path):
    import json
    from app.core.config import ConfigStore

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"cloud_agent": {"poll_seconds": 17}}), encoding="utf-8")
    loaded = ConfigStore(path).snapshot()
    assert loaded["cloud_agent"]["poll_seconds"] == 17
    assert loaded["speech"]["enabled"] is True
    assert loaded["speech"]["receive"] is True
    assert loaded["speech"]["send"] is True
