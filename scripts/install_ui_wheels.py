"""Provision the two hash-verified UI dependencies for development and CI."""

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
from urllib.request import urlopen

from install_dsw_wheel import SHA256 as DSW_SHA256, VERSION as DSW_VERSION, WHEEL as DSW_WHEEL, download


WHEELS = (
    (DSW_WHEEL, DSW_SHA256, 'dynamic-settings-widget', DSW_VERSION, 'VOICE_STT_DSW_WHEEL_URL'),
    ('dynamic_icon_engine-1.0.0-py3-none-any.whl',
     'eba1cda2196a577b4ad6bcd4b9fd30a0f8cc72b99463e0eae2021e5049497c7c',
     'dynamic-icon-engine', '1.0.0', 'VOICE_STT_ICON_ENGINE_WHEEL_URL'),
)


def public_wheel_url(name, version, filename, digest):
    """Exact public PyPI file URL. Raises LookupError when the qualified
    wheel is not published (missing package/version/file, yanked or hash
    mismatch) and preserves HTTP/URL errors for network failures."""
    try:
        with urlopen(f'https://pypi.org/pypi/{name}/{version}/json', timeout=20) as response:
            files = json.load(response)['urls']
    except HTTPError as error:
        raise ConnectionError(f'public PyPI request failed with HTTP {error.code}') from error
    except URLError as error:
        raise ConnectionError('public PyPI is unreachable') from error
    for item in files:
        if item['filename'] == filename and not item['yanked'] and item['digests']['sha256'] == digest:
            return item['url']
    raise LookupError(f'the qualified wheel {filename} is not published on public PyPI')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--wheelhouse', type=Path, help='install offline from this directory')
    source.add_argument('--public-check', action='store_true', help='verify exact public wheels for release')
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='voice-stt-ui-wheels-') as folder:
        staged = []
        for filename, digest, package, version, variable in WHEELS:
            origin = 'wheelhouse'
            try:
                if args.wheelhouse:
                    content = (args.wheelhouse / filename).read_bytes()
                else:
                    # Empty secrets count as unset (GitHub passes missing
                    # secrets as empty strings); the label must match reality.
                    secret = None if args.public_check else (os.environ.get(variable) or None)
                    # The source kind is named, never the secret URL itself.
                    origin = 'public PyPI' if secret is None else 'the configured wheel URL'
                    content = download(secret or public_wheel_url(package, version, filename, digest))
                if hashlib.sha256(content).hexdigest() != digest:
                    raise ValueError('SHA-256 differs from the qualified wheel')
                if not args.public_check:
                    path = Path(folder) / filename
                    path.write_bytes(content)
                    staged.append(str(path))
            except (OSError, HTTPError, URLError) as error:
                print(f'Could not access {filename} via {origin} ({type(error).__name__}).', file=sys.stderr)
                return 1
            except (LookupError, ValueError) as error:
                print(f'Could not verify {filename} via {origin}: {error}. Expected SHA-256 {digest}.',
                      file=sys.stderr)
                return 1
            print(f'Verified {filename} SHA-256 {digest}')
        if staged:
            return subprocess.run(
                [sys.executable, '-m', 'pip', '--disable-pip-version-check', 'install',
                 '--no-index', '--no-deps', '--force-reinstall', *staged],
                check=False,
            ).returncode
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
