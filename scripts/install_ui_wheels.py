"""Provision the three hash-verified UI dependencies for development and CI."""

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

from install_dsw_wheel import SHA256 as DSW_SHA256, WHEEL as DSW_WHEEL, download


WHEELS = (
    (DSW_WHEEL, DSW_SHA256, 'dynamic-settings-widget', '1.2.0', 'VOICE_STT_DSW_WHEEL_URL'),
    ('dynamic_icon_engine-0.2.0-py3-none-any.whl',
     'a78dafa5c2a73cb771adbd273dc715176fc9b4e7d9bd6b95d3672ebdaf9c3216',
     'dynamic-icon-engine', '0.2.0', 'VOICE_STT_ICON_ENGINE_WHEEL_URL'),
    ('floating_overlay_widget-0.1.1-py3-none-any.whl',
     'a19700dfa15571d7f35e42b6c7b913f5f766b1cbd242ab4a6e1858ff0e88bd90',
     'floating-overlay-widget', '0.1.1', 'VOICE_STT_OVERLAY_WHEEL_URL'),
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
