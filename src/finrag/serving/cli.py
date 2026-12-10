"""Trusted local ingestion, index maintenance and real query CLI."""

import argparse
import json
import signal
from datetime import date
from pathlib import Path
from threading import Event

from finrag.agent.planner import Request
from finrag.core.config import ROOT, settings
from finrag.core.files import atomic_json
from finrag.core.models import Filing
from finrag.ingestion.publish import ingest_html
from finrag.serving.runtime import load_config, query, resources, safe_failure


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", type=Path, default=ROOT / "configs/serving.json")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    a = sub.add_parser("conversation-db", help="explicit conversation schema setup/inspection")
    a.add_argument("--action", choices=["plan", "setup", "inspect"], default="plan")
    a.add_argument("--live", action="store_true", help="select the separate live namespace")
    a = sub.add_parser("download", help="fetch pinned SEC source manifests/HTML")
    a.add_argument("--refresh-manifest", action="store_true")
    a = sub.add_parser("ann")
    a.add_argument("--kind", choices=["hnsw", "ivfflat"], default="hnsw")
    a.add_argument("--lists", type=int, default=32)
    a = sub.add_parser("ingest")
    a.add_argument("--html", type=Path, required=True)
    a.add_argument("--metadata", type=Path, required=True, help="JSON {filing:{...},company:{...}}")
    a = sub.add_parser("aliases", help="trusted metadata-only alias registration")
    a.add_argument("--metadata", type=Path, required=True, help="JSON {ticker:[aliases]}")
    a = sub.add_parser("segment-metadata", help="refresh business names from a published filing")
    a.add_argument("--document-id", required=True)
    a.add_argument("--html", type=Path, required=True)
    a = sub.add_parser("financial-backfill", help="publish verified annual facts from local filings")
    a.add_argument("--document-id", action="append", help="published filing ID; repeat to select several")
    a.add_argument("--archive", type=Path, default=ROOT / "data/raw")
    a = sub.add_parser("financial-query", help="execute a typed financial tool call without a model")
    a.add_argument("--task", type=Path, required=True, help="JSON tool call")
    a.add_argument("--as-of", type=date.fromisoformat, required=True)
    a.add_argument("--report-id", action="append", default=[])
    a = sub.add_parser("query")
    a.add_argument("question")
    a.add_argument("--as-of", required=True)
    a.add_argument("--reading-context", default="")
    a.add_argument("--retrieve-only", action="store_true")
    a = sub.add_parser("serve")
    a.add_argument("--port", type=int, default=8000)
    modes = a.add_mutually_exclusive_group()
    modes.add_argument(
        "--conversation-mock",
        action="store_true",
        help="offline-only conversation UI; paid query endpoints disabled",
    )
    modes.add_argument(
        "--conversation-live", action="store_true", help="enable paid localhost conversation turns"
    )
    a.add_argument(
        "--conversation-memory", choices=("window", "summary"),
        help="attach an experimental memory policy to live conversation turns",
    )
    a.add_argument("--financial-workflow", choices=("tools", "supervisor"),
                   help="enable an opt-in financial workflow for live conversations")
    args = p.parse_args()
    if args.command == "serve" and (args.conversation_memory or args.financial_workflow) and not args.conversation_live:
        p.error("conversation memory and financial workflows require --conversation-live")
    try:
        if args.command == "conversation-db":
            from finrag.serving.conversation_api import LIVE_SCHEMA
            from finrag.serving.conversations import ConversationRepository

            repo = ConversationRepository(
                settings().database_url.get_secret_value(),
                LIVE_SCHEMA if args.live else "finrag_conversations",
            )
            try:
                result = (
                    repo.inspect()
                    if args.action == "inspect"
                    else repo.setup(dry_run=args.action == "plan")
                )
                print(json.dumps(result, indent=2))
            finally:
                repo.close()
            return
        cfg = load_config(args.config)
        if args.command == "serve":
            import uvicorn

            from finrag.serving.api import create_app

            factory = None
            if args.conversation_mock or args.conversation_live:
                from finrag.serving.conversation_api import live_factory, offline_factory

                dsn = settings().database_url.get_secret_value()
                factory = (
                    live_factory(dsn, ROOT / "logs/conversations/live", cfg,
                                 memory_policy=args.conversation_memory,
                                 financial_workflow=args.financial_workflow)
                    if args.conversation_live
                    else offline_factory(dsn, ROOT / "logs/conversations")
                )
            uvicorn.run(
                create_app(
                    cfg, conversation_factory=factory, conversation_live=args.conversation_live
                ),
                host="127.0.0.1",
                port=args.port,
                access_log=False,
            )
            return
        if args.command == "query":
            cancel = Event()
            previous = signal.signal(signal.SIGINT, lambda *_: cancel.set())
            try:
                data = query(
                    Request(
                        question=args.question,
                        as_of=args.as_of,
                        reading_context=args.reading_context,
                    ),
                    cfg,
                    do_generate=not args.retrieve_only,
                    cancelled=cancel.is_set,
                )
            finally:
                signal.signal(signal.SIGINT, previous)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            if data["status"] == "error":
                raise SystemExit(1)
            return
        if args.command == "download":
            from finrag.ingestion.acquire import acquire

            acquire(ROOT, settings().sec_user_agent, refresh_manifest=args.refresh_manifest)
            return
        with resources(cfg, models=args.command == "ingest") as (store, _llm, embedder, _ce):
            if args.command == "financial-backfill":
                from finrag.financial.store import publish_facts

                published = []
                with store.connection.transaction():
                    catalog = store.catalog()
                    for ident in args.document_id or sorted(catalog.by_id):
                        filing = catalog.by_id[ident]
                        path = (args.archive / f"{filing.id}.html").resolve()
                        if not path.is_relative_to(args.archive.resolve()):
                            raise ValueError("financial_archive_path")
                        with path.open("rb") as source:
                            raw = source.read(cfg.max_raw_bytes + 1)
                        if len(raw) > cfg.max_raw_bytes:
                            raise ValueError("financial_archive_limit")
                        count = publish_facts(store, filing, raw, catalog)
                        published.append({"document_id": filing.id, "financial_facts": count})
                for item in published:
                    print(json.dumps(item), flush=True)
            elif args.command == "financial-query":
                from finrag.financial.store import read_facts
                from finrag.financial.tools import ToolCall, execute_tool

                task = ToolCall.model_validate_json(args.task.read_text())
                facts = read_facts(store, task, args.as_of, args.report_id)
                print(execute_tool(task, facts, args.as_of, args.report_id).model_dump_json())
            elif args.command == "init":
                store.initialize()
            elif args.command == "ann":
                store.build_ann(args.kind, args.lists)
            elif args.command == "ingest":
                row = json.loads(args.metadata.read_text())
                result = ingest_html(
                    args.html, Filing(**row["filing"]), store, embedder, row.get("company")
                )
                print(json.dumps(result))
            elif args.command == "aliases":
                for ticker, aliases in json.loads(args.metadata.read_text()).items():
                    print(json.dumps(store.register_aliases(ticker, aliases), ensure_ascii=False))
            elif args.command == "segment-metadata":
                with args.html.open("rb") as source:
                    raw = source.read(cfg.max_raw_bytes + 1)
                registered = store.refresh_segment_labels(args.document_id, raw)
                print(json.dumps(registered, ensure_ascii=False))
        print(json.dumps({"status": "ok", "command": args.command, "namespace": cfg.namespace}))
    except Exception as exc:  # noqa: BLE001 — never print DB/provider bodies
        data = {"status": "error", "error": safe_failure(exc)}
        atomic_json(ROOT / "logs/serving_cli_error.json", data)
        print(json.dumps(data))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
