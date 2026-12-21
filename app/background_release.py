"""A local startup barrier for background work that can contact Wildberries."""
import asyncio
import logging
from pathlib import Path


logger = logging.getLogger(__name__)
POLL_SECONDS = 1.0


def _marker_removed(marker: Path) -> bool:
    try:
        marker.lstat()  # A dangling symlink is still a hold marker.
    except FileNotFoundError:
        return marker.parent.is_dir()
    return False


async def await_initial_release(marker: Path | None) -> None:
    if marker is None:
        return
    logger.info("Проверяется разрешение на запуск фонового сбора WB")
    while True:
        try:
            if await asyncio.to_thread(_marker_removed, marker):
                logger.info("Запуск фонового сбора WB разрешён")
                return
        except OSError:
            # An inaccessible marker or directory does not release the workers.
            pass
        await asyncio.sleep(POLL_SECONDS)


def start_guarded_task(release: asyncio.Task | None, factory, *args) -> asyncio.Task:
    if release is None:
        return asyncio.create_task(factory(*args))

    async def after_release():
        await asyncio.shield(release)
        return await factory(*args)

    return asyncio.create_task(after_release())
