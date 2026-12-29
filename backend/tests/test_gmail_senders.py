from app.core.config import DEFAULT_GMAIL_SENDERS, Settings


def test_an_empty_sender_list_falls_back_to_the_default_not_to_every_sender():
    settings = Settings(gmail_senders="", _env_file=None)

    assert settings.senders == DEFAULT_GMAIL_SENDERS.split(",")
    assert settings.senders


def test_a_configured_list_is_used_as_written():
    assert Settings(gmail_senders=" a@x.test , b@x.test ", _env_file=None).senders == ["a@x.test", "b@x.test"]
