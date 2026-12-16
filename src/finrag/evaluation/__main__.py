"""One entry point for datasets, saved-answer scoring and explicitly paid evaluation runs."""

import argparse
import runpy
import sys

from finrag.core.config import ROOT


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    for name, help_text in {
        "quality": "Audit cohorts or score saved receipts offline",
        "conversation-live": "Preflight or explicitly run the scoped conversation benchmark",
        "conversation-stages": "Diagnose saved conversational traces and export review packets",
        "conversation-replay": "Compare fixed financial prefixes and local source receipts offline",
        "conversation-memory-ab": "Compare layered conversation memory using fixed receipts",
        "conversation-memory-acceptance": "Prepare, score or explicitly run the reviewed memory pair",
        "financial-workers": "Run an offline financial tool and supervisor comparison",
        "conversations": "Run synthetic conversation contracts on disposable PostgreSQL; no providers",
        "run": "Run query-only cases through the live engine; uncached calls may cost money",
        "validate-set": "Validate an accepted dataset without DB or providers",
        "diagnose": "Analyze saved traces and imported judgments without providers",
        "compare": "Compare paired offline diagnostic reports without providers",
        "prepare-judge": "Build offline judge packets from saved traces and references",
        "export-judge": "Export human/LLM judge prompts; no API calls",
        "score": "Validate imported verdicts and score saved answers; no API calls",
    }.items():
        subs.add_parser(name, help=help_text, add_help=False)
    data = subs.add_parser(
        "check-data", help="Validate released compound / draft intent datasets offline"
    )
    data.add_argument("--dataset", choices=["compound", "intents", "all"], default="all")
    subs.add_parser("build-intents", help="Rebuild the unfrozen intent draft; no API calls")
    args, rest = parser.parse_known_args()
    if args.command == "quality":
        from finrag.evaluation.quality import main as quality

        quality(rest)
        return
    if args.command == "conversation-live":
        from finrag.evaluation.conversation_live import main as conversation_live

        conversation_live(rest)
        return
    if args.command == "conversation-stages":
        from finrag.evaluation.conversation_stages import main as conversation_stages

        conversation_stages(rest)
        return
    if args.command == "conversation-replay":
        from finrag.evaluation.conversation_replay import main as replay

        replay(rest)
        return
    if args.command == "conversation-memory-ab":
        from finrag.evaluation.conversation_memory_ab import main as memory_ab

        memory_ab(rest)
        return
    if args.command == "conversation-memory-acceptance":
        from finrag.evaluation.conversation_memory_acceptance import main as memory_acceptance

        memory_acceptance(rest)
        return
    if args.command == "conversations":
        from finrag.evaluation.conversations import main as conversations

        conversations(rest)
        return
    if args.command == "financial-workers":
        from finrag.evaluation.financial_workers import main as financial_workers

        financial_workers(rest)
        return
    if args.command in ("check-data", "build-intents"):
        if rest:
            parser.error("unrecognized arguments: " + " ".join(rest))
        if args.command == "build-intents":
            builders = [("build_golden_v3.py", False)]
        elif args.dataset == "compound":
            builders = [("build_golden_v2.py", True)]
        elif args.dataset == "intents":
            builders = [("build_golden_v3.py", True)]
        else:
            builders = [("build_golden_v2.py", True), ("build_golden_v3.py", True)]
        for name, check in builders:
            sys.argv = [name, *(["--check"] if check else [])]
            runpy.run_path(str(ROOT / "scripts" / name), run_name="__main__")
        return
    if args.command in ("validate-set", "diagnose", "compare"):
        from finrag.evaluation.benchmark import main as benchmark

        sys.argv = ["evaluation", args.command, *rest]
        benchmark()
    elif args.command == "run":
        from finrag.evaluation.run import main as run

        sys.argv = ["evaluation run", *rest]
        run()
    else:
        from finrag.evaluation.answers import main as answers

        command = "prepare" if args.command == "prepare-judge" else args.command
        sys.argv = ["evaluation", command, *rest]
        answers()


if __name__ == "__main__":
    main()
