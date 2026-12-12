from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from kitefin.auth import SessionAuthManager, WebAuthConfig
from kitefin.engine import KitefinEngine
from kitefin.llm import LLMBackend, OllamaLLM, OpenAICompatibleLLM
from kitefin.models import AgentConfig, BrowserProfile, CaptureConfig, RunRequest
from kitefin.politeness import PolitenessConfig
from kitefin.profiles import ProfileStore, open_profile_session


def _build_llm_from_env() -> LLMBackend | None:
    provider = os.getenv("KITEFIN_LLM_PROVIDER", "").strip().lower()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    if provider == "ollama" or (not openai_key and os.getenv("OLLAMA_MODEL")):
        return OllamaLLM(
            model=os.getenv("OLLAMA_MODEL", "qwen3:8b"),
            base_url=os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
        )
    if openai_key:
        return OpenAICompatibleLLM(
            api_key=openai_key,
            model=os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            base_url=os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        )
    return None


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(prog="kitefin", description="Kitefin self-hosted autonomous web agent CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    run_cmd = sub.add_parser("run", help="Execute a single web extraction or automation run")
    run_cmd.add_argument("url", help="Target URL")
    run_cmd.add_argument("goal", help="Natural-language extraction/automation goal")
    run_cmd.add_argument("--profile", choices=["lite", "stealth"], default="lite")
    run_cmd.add_argument("--max-steps", type=int, default=12)
    run_cmd.add_argument("--paginate", action="store_true", help="Automatically follow Next / Load More pagination")
    run_cmd.add_argument("--infinite-scroll", action="store_true", help="Auto-scroll to load infinite-scroll feeds")
    run_cmd.add_argument("--max-pages", type=int, default=10, help="Maximum pages to visit when paginating or crawling")
    run_cmd.add_argument("--crawl-depth", type=int, default=1, help="Multi-hop BFS link crawl depth (0-5)")
    run_cmd.add_argument("--respect-robots", action="store_true", help="Respect target site robots.txt & Crawl-delay")
    run_cmd.add_argument("--delay", type=float, default=0.0, help="Minimum delay in seconds between requests per host")
    run_cmd.add_argument("--jitter", type=float, default=0.0, help="Random jitter in seconds added to per-host delay")
    run_cmd.add_argument("--use-sitemap", action="store_true", help="Discover pages via robots.txt / sitemap.xml")
    run_cmd.add_argument("--profile-id", help="Attach a saved persistent browser profile ID")
    run_cmd.add_argument("--storage-dir", default=os.getenv("KITEFIN_STORAGE_DIR"))
    run_cmd.add_argument("--no-browser", action="store_true", help="Use lightweight HTTP runtime instead of Playwright")
    run_cmd.add_argument("--capture-html", action="store_true")
    run_cmd.add_argument("--capture-screenshots", action="store_true")
    run_cmd.add_argument("--schema", help="Path to a JSON file containing output_schema")

    serve_cmd = sub.add_parser("serve", help="Start the self-hosted Kitefin Web Playground + REST/SSE API server")
    serve_cmd.add_argument("--host", default="0.0.0.0")
    serve_cmd.add_argument("--port", type=int, default=int(os.getenv("PORT", "8100")))
    serve_cmd.add_argument("--public-base-url", default=os.getenv("KITEFIN_PUBLIC_BASE_URL"))
    serve_cmd.add_argument("--storage-dir", default=os.getenv("KITEFIN_STORAGE_DIR"))
    serve_cmd.add_argument("--api-key", default=os.getenv("KITEFIN_API_KEY"))
    serve_cmd.add_argument("--web-username", default=os.getenv("KITEFIN_WEB_USERNAME", "admin"))
    serve_cmd.add_argument("--web-password", default=os.getenv("KITEFIN_WEB_PASSWORD", ""))
    serve_cmd.add_argument("--session-secret", default=os.getenv("KITEFIN_SESSION_SECRET", ""))
    serve_cmd.add_argument(
        "--cookie-secure",
        action="store_true",
        default=os.getenv("KITEFIN_COOKIE_SECURE", "").lower() in {"1", "true", "yes"},
    )
    serve_cmd.add_argument("--max-concurrency", type=int, default=4)
    serve_cmd.add_argument("--respect-robots", action="store_true")
    serve_cmd.add_argument("--delay", type=float, default=0.0)
    serve_cmd.add_argument("--jitter", type=float, default=0.0)
    serve_cmd.add_argument("--no-browser", action="store_true")

    prof_cmd = sub.add_parser("profile", help="Manage persistent browser session profiles (human-in-the-loop sign-in)")
    prof_cmd.add_argument("--storage-dir", default=os.getenv("KITEFIN_STORAGE_DIR") or ".kitefin_data")
    prof_sub = prof_cmd.add_subparsers(dest="profile_action", required=True)
    prof_sub.add_parser("list", help="List saved profiles")
    prof_create = prof_sub.add_parser("create", help="Create a new persistent profile")
    prof_create.add_argument("name")
    prof_create.add_argument("--description")
    prof_open = prof_sub.add_parser("open", help="Open a visible browser window to sign in / verify and save session state")
    prof_open.add_argument("profile_id")
    prof_open.add_argument("url")
    prof_del = prof_sub.add_parser("delete", help="Delete a saved profile")
    prof_del.add_argument("profile_id")

    args = parser.parse_args(argv)

    if args.command == "run":
        output_schema = None
        if args.schema:
            with open(args.schema, encoding="utf-8") as handle:
                output_schema = json.load(handle)

        engine = KitefinEngine(
            llm=_build_llm_from_env(),
            storage_dir=args.storage_dir,
            politeness_config=PolitenessConfig(
                respect_robots_txt=args.respect_robots,
                min_delay_seconds=args.delay,
                jitter_seconds=args.jitter,
            ),
            use_browser=not args.no_browser,
        )
        req = RunRequest(
            url=args.url,
            goal=args.goal,
            output_schema=output_schema,
            browser_profile=BrowserProfile(args.profile),
            use_profile=bool(args.profile_id),
            profile_id=args.profile_id,
            agent_config=AgentConfig(
                max_steps=args.max_steps,
                paginate=args.paginate,
                infinite_scroll=args.infinite_scroll,
                max_pages=args.max_pages,
                crawl_depth=args.crawl_depth,
                respect_robots_txt=args.respect_robots,
                min_delay_seconds=args.delay,
                jitter_seconds=args.jitter,
                use_sitemap=args.use_sitemap,
            ),
            capture_config=CaptureConfig(html=args.capture_html, screenshots=args.capture_screenshots),
        )
        record = asyncio.run(engine.run(req))
        print(record.model_dump_json(indent=2))
        return 0 if record.status == "COMPLETED" else 1

    if args.command == "serve":
        import uvicorn
        from kitefin.server import create_app

        public_url = args.public_base_url or f"http://localhost:{args.port}"
        engine = KitefinEngine(
            llm=_build_llm_from_env(),
            storage_dir=args.storage_dir,
            politeness_config=PolitenessConfig(
                respect_robots_txt=args.respect_robots,
                min_delay_seconds=args.delay,
                jitter_seconds=args.jitter,
            ),
            max_concurrency=args.max_concurrency,
            use_browser=not args.no_browser,
            public_base_url=public_url,
        )
        auth_kwargs: dict[str, object] = {
            "username": args.web_username,
            "password": args.web_password,
            "cookie_secure": args.cookie_secure,
        }
        if args.session_secret:
            auth_kwargs["session_secret"] = args.session_secret
        app = create_app(
            engine,
            api_key=args.api_key or None,
            auth_config=WebAuthConfig(**auth_kwargs),
        )
        uvicorn.run(app, host=args.host, port=args.port)
        return 0

    if args.command == "profile":
        store = ProfileStore(storage_dir=args.storage_dir)
        if args.profile_action == "list":
            print(json.dumps([p.model_dump(mode="json") for p in store.list_profiles()], indent=2))
            return 0
        if args.profile_action == "create":
            prof = store.create_profile(args.name, description=args.description)
            print(prof.model_dump_json(indent=2))
            return 0
        if args.profile_action == "open":
            prof = asyncio.run(open_profile_session(store, args.profile_id, args.url, headless=False))
            print(prof.model_dump_json(indent=2))
            return 0
        if args.profile_action == "delete":
            store.delete_profile(args.profile_id)
            print(json.dumps({"deleted": args.profile_id}))
            return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
