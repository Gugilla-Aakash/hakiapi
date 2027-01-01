"""Check a built wheel in isolated sync-only and async virtual environments.

Usage: python scripts/check_installation.py dist/hakiapi-*.whl
For offline verification, add --wheelhouse /path/to/downloaded/wheels.
"""

import argparse
import os
import subprocess
import tempfile
import venv
from pathlib import Path

SYNC_CHECK = """
import importlib.util
from importlib.metadata import version
from importlib.resources import files
import hakiapi
from hakiapi.core import paginator
from hakiapi.core.oauth import GoogleOAuthFlow
assert importlib.util.find_spec('httpx') is None
assert hakiapi.__version__ == version('hakiapi')
assert files('hakiapi').joinpath('py.typed').is_file()
assert 'AsyncBaseAPIClient' not in hakiapi.__all__
try:
    from hakiapi import AsyncBaseAPIClient
except ImportError as exc:
    assert 'async' in str(exc)
else:
    raise AssertionError('Async import should require the optional dependency')
with hakiapi.BaseAPIClient('https://example.test') as client:
    assert client.session.get_adapter('https://').max_retries.total == 3
print('Sync-only wheel installation passed')
"""

ASYNC_CHECK = """
import asyncio
import httpx
from hakiapi import AsyncBaseAPIClient
from hakiapi.core.paginator import async_paginate
async def main():
    async with AsyncBaseAPIClient('https://example.test/v1') as client:
        await client.client.aclose()
        client.client = httpx.AsyncClient(
            base_url=client.base_url,
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={'items': [1, 2]})
            ),
        )
        assert [item async for item in async_paginate(client, 'items')] == [1, 2]
asyncio.run(main())
print('Async wheel installation passed')
"""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    parser.add_argument("--wheelhouse", type=Path)
    args = parser.parse_args()
    wheel = args.wheel.resolve(strict=True)
    if wheel.suffix != ".whl":
        parser.error("wheel must be a built .whl file")
    install_options = []
    if args.wheelhouse:
        install_options = [
            "--no-index",
            "--find-links",
            str(args.wheelhouse.resolve(strict=True)),
        ]
    with tempfile.TemporaryDirectory(prefix="hakiapi-install-") as directory:
        root = Path(directory)
        for extra, check in (("", SYNC_CHECK), ("async", ASYNC_CHECK)):
            env = root / (extra or "sync")
            venv.EnvBuilder(with_pip=True).create(env)
            python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            requirement = str(wheel) + (f"[{extra}]" if extra else "")
            subprocess.run(
                [str(python), "-m", "pip", "install", *install_options, requirement],
                cwd=root,
                check=True,
            )
            subprocess.run([str(python), "-m", "pip", "check"], cwd=root, check=True)
            # -I plus a temporary cwd prevents the source checkout or PYTHONPATH
            # from hiding missing files/dependencies in the installed wheel.
            subprocess.run([str(python), "-I", "-c", check], cwd=root, check=True)


if __name__ == "__main__":
    main()
