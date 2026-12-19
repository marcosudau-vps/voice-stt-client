"""Install the qualified DSW wheel or verify its availability on public PyPI."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

VERSION = "2.1.0"
WHEEL = f"dynamic_settings_widget-{VERSION}-py3-none-any.whl"
SHA256 = "189eeb75ffacae20b4060db9bf7e8c774120c2715a222eb3e46df35ce20ccc4e"
PYPI = f"https://pypi.org/pypi/dynamic-settings-widget/{VERSION}/json"


def public_wheel_url() -> str:
    """Exact public PyPI file URL. Raises LookupError when the qualified DSW
    wheel is not published; HTTP/URL errors propagate for network failures."""
    try:
        with urlopen(PYPI, timeout=20) as response:
            files = json.load(response)["urls"]
    except HTTPError as error:
        raise ConnectionError(f"public PyPI request failed with HTTP {error.code}") from error
    except URLError as error:
        raise ConnectionError("public PyPI is unreachable") from error
    for item in files:
        if (item["filename"] == WHEEL and not item["yanked"]
                and item["digests"]["sha256"] == SHA256):
            return item["url"]
    raise LookupError("Public PyPI does not offer the qualified DSW 2.1.0 wheel.")


def download(url: str) -> bytes:
    endpoint = urlsplit(url)
    if endpoint.scheme != "https" or not endpoint.hostname:
        raise ValueError("The DSW wheel URL must use HTTPS.")
    with urlopen(url, timeout=45) as response:
        if urlsplit(response.geturl()).scheme != "https":
            raise ValueError("The DSW wheel download redirected away from HTTPS.")
        return response.read()


def verify(content: bytes) -> None:
    if hashlib.sha256(content).hexdigest() != SHA256:
        raise ValueError("DSW wheel SHA-256 differs from the qualified input.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--wheel", type=Path)
    source.add_argument("--public-check", action="store_true")
    args = parser.parse_args()
    try:
        if args.wheel:
            content = args.wheel.read_bytes()
        else:
            private = None if args.public_check else os.environ.get("VOICE_STT_DSW_WHEEL_URL")
            content = download(private or public_wheel_url())
        verify(content)
        if not args.public_check:
            with tempfile.TemporaryDirectory(prefix="voice-stt-dsw-wheelhouse-") as folder:
                local_wheel = Path(folder) / WHEEL
                local_wheel.write_bytes(content)
                subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "--force-reinstall",
                                str(local_wheel)], check=True)
        print(f"Verified {WHEEL} SHA-256 {SHA256}")
        return 0
    except HTTPError as error:
        print(f"DSW 2.1.0 delivery failed with HTTP {error.code}.", file=sys.stderr)
    except (URLError, OSError, ConnectionError) as error:
        # Never print secret URLs; the kind of failure is enough to act on.
        print(f"Could not access the selected DSW 2.1.0 wheel ({type(error).__name__}).", file=sys.stderr)
    except LookupError as error:
        print(f"{error}", file=sys.stderr)
    except ValueError:
        print("The selected DSW 2.1.0 wheel does not match the qualified input.", file=sys.stderr)
    except subprocess.CalledProcessError:
        print("pip could not install the verified DSW wheel.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
