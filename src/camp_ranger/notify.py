from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping, Any

import httpx


TWILIO_API_BASE = "https://api.twilio.com/2010-04-01"


class NotifierConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class TwilioSmsConfig:
    account_sid: str
    auth_token: str
    from_number: str
    to_number: str

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "TwilioSmsConfig":
        env = os.environ if env is None else env
        to_number = env.get("ALERT_TO") or env.get("TWILIO_TO")
        values = {
            "TWILIO_ACCOUNT_SID": env.get("TWILIO_ACCOUNT_SID"),
            "TWILIO_AUTH_TOKEN": env.get("TWILIO_AUTH_TOKEN"),
            "TWILIO_FROM": env.get("TWILIO_FROM"),
            "ALERT_TO": to_number,
        }
        missing = [name for name, value in values.items() if not value]
        if missing:
            raise NotifierConfigError(
                "missing Twilio environment variable(s): " + ", ".join(missing)
            )
        return cls(
            account_sid=str(values["TWILIO_ACCOUNT_SID"]),
            auth_token=str(values["TWILIO_AUTH_TOKEN"]),
            from_number=str(values["TWILIO_FROM"]),
            to_number=str(values["ALERT_TO"]),
        )


class TwilioSmsNotifier:
    def __init__(self, config: TwilioSmsConfig) -> None:
        self.config = config

    @classmethod
    def from_env(cls) -> "TwilioSmsNotifier":
        return cls(TwilioSmsConfig.from_env())

    def send(self, body: str) -> dict[str, Any]:
        url = (
            f"{TWILIO_API_BASE}/Accounts/"
            f"{self.config.account_sid}/Messages.json"
        )
        with httpx.Client(timeout=httpx.Timeout(30.0)) as client:
            response = client.post(
                url,
                auth=(self.config.account_sid, self.config.auth_token),
                data={
                    "From": self.config.from_number,
                    "To": self.config.to_number,
                    "Body": body,
                },
            )
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError("unexpected Twilio response")
        return data
