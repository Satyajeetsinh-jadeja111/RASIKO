import logging
from unittest.mock import patch

import requests

from apps.accounts.sms import send_sms


def test_sms_request_error_does_not_log_phone_otp_or_provider_url(caplog):
    phone = "9876543210"
    otp = "482916"
    api_key = "synthetic-sms-key-not-real"
    provider_detail = f"https://msg91.invalid/otp?mobile={phone}&otp={otp}&authkey={api_key}"
    config = {"provider": "msg91", "template_id": "synthetic-template", "api_key": api_key}

    with patch("apps.accounts.sms.requests.post", side_effect=requests.RequestException(provider_detail)):
        with caplog.at_level(logging.WARNING, logger="apps.accounts.sms"):
            assert not send_sms(phone, "Your code is 482916", otp=otp, config=config)

    assert phone not in caplog.text
    assert otp not in caplog.text
    assert api_key not in caplog.text
    assert provider_detail not in caplog.text
    assert "RequestException" in caplog.text
