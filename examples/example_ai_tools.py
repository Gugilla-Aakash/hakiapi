"""Print schemas from this checkout: pip install -e '.[ai]'. No API calls."""

import json
import os

from hakiapi import GitHubClient


def main() -> None:
    with GitHubClient(token=os.environ.get("GITHUB_TOKEN")) as client:
        include = ["get_user", "get_user_repos"]
        print(
            json.dumps(
                {
                    "openai_responses": client.as_openai_tools(include=include),
                    "openai_chat_completions": client.as_openai_tools(
                        include=include, api="chat_completions"
                    ),
                    "anthropic": client.as_anthropic_tools(include=include),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
