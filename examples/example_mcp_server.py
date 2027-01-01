"""Run GitHub tools from this checkout: pip install -e '.[mcp]'.

Local: python examples/example_mcp_server.py
HTTP:  python examples/example_mcp_server.py --transport streamable-http
GITHUB_TOKEN is optional for public GitHub endpoints.
"""

import argparse
import os

from hakiapi import GitHubClient


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--transport", choices=["stdio", "streamable-http"], default="stdio"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    with GitHubClient(token=os.environ.get("GITHUB_TOKEN")) as client:
        server = client.to_mcp_server(
            "GitHub",
            include=["get_user", "get_user_repos", "get_all_user_repos"],
            max_items=1000,
            host=args.host,
            port=args.port,
        )
        server.run(transport=args.transport)


if __name__ == "__main__":
    main()
