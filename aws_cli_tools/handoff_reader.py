"""Standalone credential_process reader copied into the container mount."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

CREDENTIALS_NAME = "credentials.json"
CREDENTIAL_FIELDS = ("AccessKeyId", "SecretAccessKey", "SessionToken")


class CredentialError(ValueError):
    pass


def parse_credentials(raw):
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or type(data.get("Version")) is not int or data["Version"] != 1:
            raise ValueError
        credentials = {key: data[key] for key in CREDENTIAL_FIELDS}
        if any(not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value)
               for value in credentials.values()):
            raise ValueError
        expires = datetime.fromisoformat(data["Expiration"])
        if expires.utcoffset() is None:
            raise ValueError
    except (KeyError, ValueError, TypeError, OverflowError):
        raise CredentialError("Invalid temporary credential response.") from None
    if expires <= datetime.now(UTC):
        raise CredentialError("Temporary credentials have expired.")
    return {"Version": 1, **credentials, "Expiration": expires.isoformat()}, expires


def main():
    try:
        credentials, _ = parse_credentials(Path(__file__).with_name(CREDENTIALS_NAME).read_bytes())
    except (OSError, CredentialError):
        print("AWS handoff credentials are unavailable or expired. Refresh on the Mac.", file=sys.stderr)
        return 1
    print(json.dumps(credentials))
    return 0


if __name__ == "__main__":
    sys.exit(main())
