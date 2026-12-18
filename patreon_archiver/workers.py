"""Worker orchestration for asynchronous post processing."""

from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING
import asyncio
import logging

from .constants import MEDIA_POST_TYPES
from .typing import (
    IMAGES_PROCESSED,
    OTHERS_PROCESSED,
    PODCASTS_PROCESSED,
    POSTS_HANDLED,
    YT_DLP_STATUS,
)
from .utils import get_all_posts, save_images, save_other, save_podcast

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet

    from niquests import AsyncSession
    from yt_dlp_utils.aio import AsyncYoutubeDL

    from .typing import OnMessage, PostsData, Stats, YTDLPState

__all__ = ('WorkerAbort', 'image_worker', 'other_worker', 'podcast_worker', 'producer',
           'run_workers', 'yt_dlp_worker')

log = logging.getLogger(__name__)


class WorkerAbort(Exception):
    """Worker-level abort signal for graceful CLI handling."""


def _set_first_exception(first_exception: list[BaseException], error: BaseException,
                         stop_event: asyncio.Event) -> None:
    """
    Set the first fatal exception and trigger shutdown.

    Parameters
    ----------
    first_exception : list[BaseException]
        Mutable container for the first observed fatal exception.
    error : BaseException
        The exception to store.
    stop_event : asyncio.Event
        Event signalling that the pipeline should stop.
    """
    if not stop_event.is_set():
        first_exception.append(error)
        stop_event.set()


async def _route_post(post: PostsData,
                      media_post_types: AbstractSet[str],
                      seen_uris: set[str],
                      image_queue: asyncio.Queue[PostsData | None],
                      other_queue: asyncio.Queue[PostsData | None],
                      podcast_queue: asyncio.Queue[PostsData | None],
                      yt_dlp_queue: asyncio.Queue[str | None],
                      *,
                      on_message: OnMessage | None = None,
                      stats: Stats | None = None,
                      yt_dlp_state: YTDLPState | None = None) -> None:
    """
    Classify a single post and enqueue it onto the appropriate queue.

    Parameters
    ----------
    post : PostsData
        The post to classify and enqueue.
    media_post_types : collections.abc.Set[str]
        Post types that should be handled by yt-dlp.
    seen_uris : set[str]
        URIs already queued for yt-dlp, used to skip duplicates.
    image_queue : asyncio.Queue[PostsData | None]
        Queue receiving image posts.
    other_queue : asyncio.Queue[PostsData | None]
        Queue receiving unsupported post types.
    podcast_queue : asyncio.Queue[PostsData | None]
        Queue receiving podcast posts for native processing.
    yt_dlp_queue : asyncio.Queue[str | None]
        Queue receiving media URLs for yt-dlp.
    on_message : OnMessage | None
        Optional callback that receives progress text updates.
    stats : Stats | None
        Optional live statistics object updated as posts are routed.
    yt_dlp_state : YTDLPState | None
        Optional yt-dlp progress state whose ``total_uris`` counter is incremented each time a URI
        is enqueued for yt-dlp.
    """
    if stats is not None:
        stats.increment(POSTS_HANDLED)
    match post['attributes']['post_type']:
        case t if t in media_post_types:
            uri = post['attributes']['url']
            if uri in seen_uris:
                return
            seen_uris.add(uri)
            log.debug('Queuing URI: %s', uri)
            await yt_dlp_queue.put(uri)
            if yt_dlp_state is not None:
                yt_dlp_state.total_uris += 1
                if stats is not None:
                    stats[YT_DLP_STATUS] = yt_dlp_state.render()
            if on_message is not None:
                on_message(f'Queued yt-dlp URI from post {post["id"]}.')
        case 'image_file':
            await image_queue.put(post)
            if on_message is not None:
                on_message(f'Queued image post {post["id"]}.')
        case 'podcast':
            await podcast_queue.put(post)
            if on_message is not None:
                on_message(f'Queued podcast post {post["id"]}.')
        case _:
            await other_queue.put(post)
            if on_message is not None:
                on_message(f'Queued other post {post["id"]}.')


async def producer(campaign_id: str,
                   image_queue: asyncio.Queue[PostsData | None],
                   other_queue: asyncio.Queue[PostsData | None],
                   podcast_queue: asyncio.Queue[PostsData | None],
                   session: AsyncSession,
                   stop_event: asyncio.Event,
                   *,
                   on_cleanup: OnMessage | None = None,
                   on_message: OnMessage | None = None,
                   stats: Stats | None = None,
                   use_yt_dlp_for_podcasts: bool,
                   yt_dlp_queue: asyncio.Queue[str | None],
                   yt_dlp_state: YTDLPState | None = None) -> None:
    """
    Produce classified work items from Patreon posts.

    Parameters
    ----------
    campaign_id : str
        Campaign ID to fetch posts for.
    image_queue : asyncio.Queue[PostsData | None]
        Queue receiving image posts.
    other_queue : asyncio.Queue[PostsData | None]
        Queue receiving unsupported post types.
    podcast_queue : asyncio.Queue[PostsData | None]
        Queue receiving podcast posts for native processing.
    session : AsyncSession
        Session used to fetch Patreon posts.
    stop_event : asyncio.Event
        Event indicating that workers should stop.
    on_cleanup : OnMessage | None
        Optional callback that receives cleanup status updates.
    on_message : OnMessage | None
        Optional callback that receives progress text updates.
    stats : Stats | None
        Optional live statistics object updated as posts are routed.
    use_yt_dlp_for_podcasts : bool
        If ``True``, route podcast URLs to yt-dlp.
    yt_dlp_queue : asyncio.Queue[str | None]
        Queue receiving media URLs for yt-dlp.
    yt_dlp_state : YTDLPState | None
        Optional yt-dlp progress state whose ``total_uris`` counter the producer
        increments each time a URI is enqueued for yt-dlp.
    """
    media_post_types = set(MEDIA_POST_TYPES) | ({'podcast'} if use_yt_dlp_for_podcasts else set())
    seen_uris: set[str] = set()
    try:
        async for post in get_all_posts(campaign_id, session, on_message=on_message):
            if stop_event.is_set():
                break
            await _route_post(post,
                              media_post_types,
                              seen_uris,
                              image_queue,
                              other_queue,
                              podcast_queue,
                              yt_dlp_queue,
                              on_message=on_message,
                              stats=stats,
                              yt_dlp_state=yt_dlp_state)
    finally:
        await yt_dlp_queue.put(None)
        if on_cleanup is not None:
            on_cleanup('Queued yt-dlp worker shutdown sentinel.')
        await image_queue.put(None)
        if on_cleanup is not None:
            on_cleanup('Queued image worker shutdown sentinel.')
        await podcast_queue.put(None)
        if on_cleanup is not None:
            on_cleanup('Queued podcast worker shutdown sentinel.')
        await other_queue.put(None)
        if on_cleanup is not None:
            on_cleanup('Queued other worker shutdown sentinel.')


async def yt_dlp_worker(*,
                        fail: bool,
                        first_exception: list[BaseException],
                        idle_event: asyncio.Event | None = None,
                        on_cleanup: OnMessage | None = None,
                        on_message: OnMessage | None = None,
                        stats: Stats | None = None,
                        stop_event: asyncio.Event,
                        ydl: AsyncYoutubeDL,
                        yt_dlp_queue: asyncio.Queue[str | None],
                        yt_dlp_state: YTDLPState | None = None) -> None:
    """
    Process yt-dlp URIs one download at a time.

    Parameters
    ----------
    fail : bool
        Whether to stop on the first yt-dlp failure.
    first_exception : list[BaseException]
        Mutable container for the first observed fatal exception.
    idle_event : asyncio.Event | None
        Optional event that is set whenever the worker is not executing a
        ``ydl.download`` call and cleared while one is in progress. Starts set.
    on_cleanup : OnMessage | None
        Optional callback that receives cleanup status updates.
    on_message : OnMessage | None
        Optional callback that receives progress text updates.
    stats : Stats | None
        Optional live statistics object updated with the current yt-dlp URI.
    stop_event : asyncio.Event
        Event indicating that workers should stop.
    ydl : AsyncYoutubeDL
        Configured yt-dlp wrapper returned by :func:`~yt_dlp_utils.aio.get_configured_yt_dlp`.
    yt_dlp_queue : asyncio.Queue[str | None]
        Queue containing URIs for yt-dlp to handle.
    yt_dlp_state : YTDLPState | None
        Optional yt-dlp progress state updated with the current URI and index.
    """
    if idle_event is not None:
        idle_event.set()
    while not stop_event.is_set():
        uri = await yt_dlp_queue.get()
        if uri is None:
            yt_dlp_queue.task_done()
            if on_cleanup is not None:
                on_cleanup('yt-dlp worker exited.')
            return
        if idle_event is not None:
            idle_event.clear()
        if yt_dlp_state is not None:
            yt_dlp_state.current_uri = uri
            yt_dlp_state.current_index += 1
            if stats is not None:
                stats[YT_DLP_STATUS] = yt_dlp_state.render()
        if on_message is not None:
            on_message(f'Downloading {uri} with yt-dlp...')
        try:
            return_code = await ydl.download((uri,))
            if return_code != 0 and fail:
                log.error('yt-dlp returned error code %d.', return_code)
                _set_first_exception(first_exception, WorkerAbort(), stop_event)
        except Exception:
            if fail:
                _set_first_exception(first_exception, WorkerAbort(), stop_event)
                log.exception('yt-dlp failure.')
        finally:
            if yt_dlp_state is not None:
                yt_dlp_state.current_uri = None
                if stats is not None:
                    stats[YT_DLP_STATUS] = yt_dlp_state.render()
            if idle_event is not None:
                idle_event.set()
            yt_dlp_queue.task_done()


async def image_worker(image_queue: asyncio.Queue[PostsData | None],
                       first_exception: list[BaseException],
                       session: AsyncSession,
                       stop_event: asyncio.Event,
                       *,
                       on_cleanup: OnMessage | None = None,
                       on_message: OnMessage | None = None,
                       stats: Stats | None = None) -> None:
    """
    Save image posts sequentially.

    Parameters
    ----------
    image_queue : asyncio.Queue[PostsData | None]
        Queue containing image post payloads.
    first_exception : list[BaseException]
        Mutable container for the first observed fatal exception.
    session : AsyncSession
        Session used for image downloads.
    stop_event : asyncio.Event
        Event indicating that workers should stop.
    on_cleanup : OnMessage | None
        Optional callback that receives cleanup status updates.
    on_message : OnMessage | None
        Optional callback that receives progress text updates.
    stats : Stats | None
        Optional live statistics object updated after each saved image post.
    """
    while not stop_event.is_set():
        post = await image_queue.get()
        if post is None:
            image_queue.task_done()
            if on_cleanup is not None:
                on_cleanup('Image worker exited.')
            return
        try:
            await save_images(session, post, on_message=on_message)
            if stats is not None:
                stats.increment(IMAGES_PROCESSED)
        except Exception as error:  # ruff:ignore[catch-exception-or-base-exception]
            _set_first_exception(first_exception, error, stop_event)
            return
        finally:
            image_queue.task_done()


async def podcast_worker(first_exception: list[BaseException],
                         podcast_queue: asyncio.Queue[PostsData | None],
                         session: AsyncSession,
                         stop_event: asyncio.Event,
                         *,
                         on_cleanup: OnMessage | None = None,
                         on_message: OnMessage | None = None,
                         stats: Stats | None = None) -> None:
    """
    Save podcast posts sequentially.

    Parameters
    ----------
    first_exception : list[BaseException]
        Mutable container for the first observed fatal exception.
    podcast_queue : asyncio.Queue[PostsData | None]
        Queue containing podcast post payloads.
    session : AsyncSession
        Session used for podcast downloads.
    stop_event : asyncio.Event
        Event indicating that workers should stop.
    on_cleanup : OnMessage | None
        Optional callback that receives cleanup status updates.
    on_message : OnMessage | None
        Optional callback that receives progress text updates.
    stats : Stats | None
        Optional live statistics object updated after each saved podcast post.
    """
    while not stop_event.is_set():
        post = await podcast_queue.get()
        if post is None:
            podcast_queue.task_done()
            if on_cleanup is not None:
                on_cleanup('Podcast worker exited.')
            return
        try:
            await save_podcast(session, post, on_message=on_message)
            if stats is not None:
                stats.increment(PODCASTS_PROCESSED)
        except Exception as error:  # ruff:ignore[catch-exception-or-base-exception]
            _set_first_exception(first_exception, error, stop_event)
            return
        finally:
            podcast_queue.task_done()


async def other_worker(first_exception: list[BaseException],
                       other_queue: asyncio.Queue[PostsData | None],
                       stop_event: asyncio.Event,
                       *,
                       on_cleanup: OnMessage | None = None,
                       on_message: OnMessage | None = None,
                       stats: Stats | None = None) -> None:
    """
    Save other post types sequentially.

    Parameters
    ----------
    first_exception : list[BaseException]
        Mutable container for the first observed fatal exception.
    other_queue : asyncio.Queue[PostsData | None]
        Queue containing unsupported post payloads.
    stop_event : asyncio.Event
        Event indicating that workers should stop.
    on_cleanup : OnMessage | None
        Optional callback that receives cleanup status updates.
    on_message : OnMessage | None
        Optional callback that receives progress text updates.
    stats : Stats | None
        Optional live statistics object updated after each saved non-media post.
    """
    while not stop_event.is_set():
        post = await other_queue.get()
        if post is None:
            other_queue.task_done()
            if on_cleanup is not None:
                on_cleanup('Other worker exited.')
            return
        try:
            save_other(post, on_message=on_message)
            if stats is not None:
                stats.increment(OTHERS_PROCESSED)
        except Exception as error:  # ruff:ignore[catch-exception-or-base-exception]
            _set_first_exception(first_exception, error, stop_event)
            return
        finally:
            other_queue.task_done()


async def run_workers(campaign_id: str,
                      first_exception: list[BaseException],
                      session: AsyncSession,
                      stop_event: asyncio.Event,
                      *,
                      fail: bool,
                      on_cleanup: OnMessage | None = None,
                      on_message: OnMessage | None = None,
                      stats: Stats | None = None,
                      use_yt_dlp_for_podcasts: bool,
                      ydl: AsyncYoutubeDL,
                      yt_dlp_idle_event: asyncio.Event | None = None,
                      yt_dlp_state: YTDLPState | None = None) -> None:
    """
    Run producer and workers for all post types.

    Parameters
    ----------
    campaign_id : str
        Campaign ID to fetch posts for.
    first_exception : list[BaseException]
        Mutable container for the first observed fatal exception.
    session : AsyncSession
        Session used by producer and download workers.
    stop_event : asyncio.Event
        Event indicating that workers should stop.
    fail : bool
        Whether yt-dlp failures should abort processing.
    on_cleanup : OnMessage | None
        Optional callback that receives cleanup status updates.
    on_message : OnMessage | None
        Optional callback that receives progress text updates.
    stats : Stats | None
        Optional live statistics object. When provided, the producer updates
        ``posts_handled`` and each worker updates its processed counter. The
        ``yt_dlp_status`` line is updated when ``yt_dlp_state`` is also provided.
    use_yt_dlp_for_podcasts : bool
        If ``True``, route podcast URLs to yt-dlp instead of the podcast worker.
    ydl : AsyncYoutubeDL
        Configured yt-dlp wrapper instance.
    yt_dlp_idle_event : asyncio.Event | None
        Optional event forwarded to :func:`yt_dlp_worker` to observe when the yt-dlp
        worker is idle.
    yt_dlp_state : YTDLPState | None
        Optional yt-dlp progress state shared between the producer and the yt-dlp
        worker for composing the rendered status line.
    """
    yt_dlp_queue: asyncio.Queue[str | None] = asyncio.Queue()
    image_queue: asyncio.Queue[PostsData | None] = asyncio.Queue()
    podcast_queue: asyncio.Queue[PostsData | None] = asyncio.Queue()
    other_queue: asyncio.Queue[PostsData | None] = asyncio.Queue()
    worker_tasks = (asyncio.create_task(
        yt_dlp_worker(fail=fail,
                      first_exception=first_exception,
                      idle_event=yt_dlp_idle_event,
                      on_cleanup=on_cleanup,
                      on_message=on_message,
                      stats=stats,
                      stop_event=stop_event,
                      ydl=ydl,
                      yt_dlp_queue=yt_dlp_queue,
                      yt_dlp_state=yt_dlp_state)),
                    asyncio.create_task(
                        image_worker(image_queue,
                                     first_exception,
                                     session,
                                     stop_event,
                                     on_cleanup=on_cleanup,
                                     on_message=on_message,
                                     stats=stats)),
                    asyncio.create_task(
                        podcast_worker(first_exception,
                                       podcast_queue,
                                       session,
                                       stop_event,
                                       on_cleanup=on_cleanup,
                                       on_message=on_message,
                                       stats=stats)),
                    asyncio.create_task(
                        other_worker(first_exception,
                                     other_queue,
                                     stop_event,
                                     on_cleanup=on_cleanup,
                                     on_message=on_message,
                                     stats=stats)))
    producer_task = asyncio.create_task(
        producer(campaign_id,
                 image_queue,
                 other_queue,
                 podcast_queue,
                 session,
                 stop_event,
                 on_cleanup=on_cleanup,
                 on_message=on_message,
                 stats=stats,
                 use_yt_dlp_for_podcasts=use_yt_dlp_for_podcasts,
                 yt_dlp_queue=yt_dlp_queue,
                 yt_dlp_state=yt_dlp_state))

    async def _cancel_producer_when_stopped() -> None:
        await stop_event.wait()
        if not producer_task.done():
            producer_task.cancel()

    producer_cancel_watcher = asyncio.create_task(_cancel_producer_when_stopped())
    cancelled_error: asyncio.CancelledError | None = None
    producer_error: Exception | None = None
    try:
        await producer_task
    except asyncio.CancelledError as error:
        cancelled_error = error
        stop_event.set()
        if on_cleanup is not None:
            on_cleanup('Producer cancellation received.')
    except Exception as error:  # ruff:ignore[catch-exception-or-base-exception]
        producer_error = error
        stop_event.set()
    finally:
        producer_cancel_watcher.cancel()
        with suppress(asyncio.CancelledError):
            await producer_cancel_watcher
    await asyncio.shield(asyncio.gather(*worker_tasks, return_exceptions=True))
    if on_cleanup is not None:
        on_cleanup('All worker tasks cleaned up.')
    if cancelled_error is not None:
        raise cancelled_error
    if producer_error is not None:
        raise producer_error
