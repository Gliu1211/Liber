"""Prints a test chat, to read it before it's used (§12, ADR 0032). It's free and works offline:

    uv run python -m liber.evals.compare --show release_walkthrough --seed 1

The same command will run the test, in a later step.
"""

import argparse
import sys

from liber.evals.compare.chats import Template, definitions
from liber.evals.compare.templates import TEMPLATES


def shown(template: Template, seed: int, full: bool) -> str:
    """The user's side of the chat, with each check under the turn from which on it can be asked."""
    chat = template.chat(seed)
    documents = dict(chat.files)
    for tool in chat.tools:
        documents |= {f"{tool.name} {argument}": result for argument, result in tool.results.items()}
    lines = [
        f"{template.name}, seed {seed}: {template.kind}, {template.shape}",
        "",
        f"System prompt: {chat.system}",
        "",
    ]
    lines += [f"Tools: {', '.join(tool['name'] for tool in definitions(chat))}", ""]
    for number, third in enumerate(chat.thirds, start=1):
        lines += [f"=== Third {number} of 3 ===", ""]
        for turn in third:
            lines += [f"User: {turn.says}", ""]
            for check in turn.checks:
                lines += [f"    [{check.name}] {check.question.splitlines()[0]}", f"    Right: {check.right}", ""]
    lines += ["=== What the tools return ===", ""]
    for name, text in documents.items():
        lines += [f"--- {name}", "", text] if full else [f"{name}: {len(text):,} characters"]
    return "\n".join(lines)


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m liber.evals.compare", description=(__doc__ or "").split(" (§")[0])
    parser.add_argument("--show", required=True, metavar="TEMPLATE", choices=[template.name for template in TEMPLATES])
    parser.add_argument("--seed", type=int, default=1, help="which of its chats (default: %(default)s)")
    parser.add_argument("--full", action="store_true", help="with the files and the results of the tools")
    options = parser.parse_args(arguments)
    [template] = [template for template in TEMPLATES if template.name == options.show]
    print(shown(template, options.seed, options.full))
    return 0


if __name__ == "__main__":
    sys.exit(main())
