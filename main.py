"""
Unified Entrypoint for Standalone 1TamilMV Recently Added Auto-Bot
===================================================================
Runs FastAPI health-check server ($PORT) + cbgram multi-client watcher together.
"""

import asyncio
import logging

from cbgram import Client
from fastapi import FastAPI
import uvicorn

from config import WatcherConfig, load_config
from watcher import TamilMVWatcherService, register_watcher_handlers

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("tamilmv.main")

app = FastAPI(title="1TamilMV Auto-Bot", version="1.0.0")
_WATCHER_REF: TamilMVWatcherService | None = None


@app.get("/")
def health():
    return {"status": "ok", "service": "1tamilmv-autobot"}


@app.get("/status")
def status():
    if _WATCHER_REF is None:
        return {"status": "starting"}
    return {
        "status": "paused" if _WATCHER_REF.paused else "running",
        "active_tasks": len(_WATCHER_REF.board.active_tasks),
        "priority_queued": len(_WATCHER_REF.board.priority_queue_titles),
        "backfill_queued": len(_WATCHER_REF.board.backfill_queue_titles),
        "completed_uploads": _WATCHER_REF.board.completed_uploads,
        "processed_topics": len(_WATCHER_REF.state.processed_tids),
    }


def _create_main_client(config: WatcherConfig) -> Client:
    kwargs: dict = {
        "name": config.session_name,
        "api_id": config.api_id,
        "api_hash": config.api_hash,
        "workdir": str(config.workdir),
        "in_memory": config.in_memory,
    }
    if config.session_string:
        kwargs["session_string"] = config.session_string
    elif config.bot_token:
        kwargs["bot_token"] = config.bot_token
    return Client(**kwargs)


async def run_service(config: WatcherConfig) -> None:
    global _WATCHER_REF
    extra_clients: list[Client] = []
    main_client: Client | None = None
    watcher: TamilMVWatcherService | None = None

    if config.is_configured:
        if config.premium_session_string:
            p_client = Client(
                name=f"{config.session_name}_premium",
                api_id=config.api_id,
                api_hash=config.api_hash,
                session_string=config.premium_session_string,
                workdir=str(config.workdir),
                in_memory=True,
                no_updates=True,
            )
            try:
                await p_client.start()
                config.premium_client = p_client
                config.premium_clients.append(p_client)
                extra_clients.append(p_client)
                logger.info("Premium uploader session connected.")
            except Exception as exc:
                logger.warning("Failed starting PREMIUM_SESSION_STRING: %s", exc)

        for idx, tok in enumerate(config.extra_bot_tokens, start=2):
            bc = Client(
                name=f"{config.session_name}_bot_{idx}",
                api_id=config.api_id,
                api_hash=config.api_hash,
                bot_token=tok,
                workdir=str(config.workdir),
                in_memory=True,
                no_updates=True,
            )
            try:
                await bc.start()
                config.upload_clients.append(bc)
                extra_clients.append(bc)
                logger.info("Extra upload bot #%d connected.", idx)
            except Exception as exc:
                logger.warning("Failed starting extra bot #%d: %s", idx, exc)

        for idx, sstr in enumerate(config.extra_session_strings, start=2):
            sc = Client(
                name=f"{config.session_name}_sess_{idx}",
                api_id=config.api_id,
                api_hash=config.api_hash,
                session_string=sstr,
                workdir=str(config.workdir),
                in_memory=True,
                no_updates=True,
            )
            try:
                await sc.start()
                config.premium_clients.append(sc)
                if config.premium_client is None:
                    config.premium_client = sc
                extra_clients.append(sc)
            except Exception as exc:
                logger.warning("Failed starting extra session #%d: %s", idx, exc)

        main_client = _create_main_client(config)
        await main_client.start()
        config.upload_clients.insert(0, main_client)
        me = await main_client.get_me()
        logger.info("1TamilMV Auto-Bot connected as @%s (id=%s)", me.username, me.id)

        watcher = TamilMVWatcherService(main_client, config)
        _WATCHER_REF = watcher
        register_watcher_handlers(main_client, watcher)
        await watcher.start()
    else:
        logger.warning("Telegram credentials missing (API_ID / API_HASH / BOT_TOKEN); running health server only.")

    try:
        uv_cfg = uvicorn.Config(app, host=config.host, port=config.port, log_level="info")
        await uvicorn.Server(uv_cfg).serve()
    finally:
        if watcher is not None:
            await watcher.stop()
        if main_client is not None:
            try:
                await main_client.stop()
            except Exception:
                pass
        for ex in extra_clients:
            try:
                await ex.stop()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        asyncio.run(run_service(load_config()))
    except KeyboardInterrupt:
        logger.info("Shutdown requested.")
