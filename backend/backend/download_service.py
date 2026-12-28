import json
import logging as _logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from time import time as current_time

from backend.constants import (
    BOT_CHECK_RETRY_BASE_DELAY,
    BOT_CHECK_RETRY_MAX_DELAY,
    BOT_CHECK_RETRY_WINDOW,
    MAX_CONCURRENT_DOWNLOADS,
)
from backend.engine import session_scope
from backend.logging import logging
from backend.models import YoutubeVideo
from backend.repo import (
    get_pending_download_jobs,
    get_retry_download_jobs,
    update_download_job_status,
)
from backend.utils import (
    BotCheckError,
    confirm_video_name,
    download_thumbnail,
    download_video,
    extract_video_info,
    get_video_size,
    remove_partial_video_files,
    terminate_active_download,
    video_type,
)
from backend.vpn_pool import get_vpn_pool

logger = logging.getLogger(__name__)
logger.setLevel(_logging.INFO)

_cancel_requested = set()


def request_job_cancel(job_id):
    """
    Request cancellation of a running download job.

    Flags the job so the worker thread stops at the next checkpoint and
    terminates its yt-dlp subprocess, if one is currently registered.

    :param job_id: Download job id to cancel
    """
    _cancel_requested.add(job_id)
    terminate_active_download(job_id)


def _mark_job_cancelled(job):
    remove_partial_video_files(job.video_url.split("=")[-1])
    update_download_job_status(job.id, "cancelled", "Cancelled by user")


class DownloadService:
    def __init__(self, max_concurrent_downloads=MAX_CONCURRENT_DOWNLOADS):
        """
        Initialize the download service.

        :param max_concurrent_downloads: Maximum number of concurrent downloads
        """
        self.max_concurrent_downloads = max_concurrent_downloads
        self.executor = ThreadPoolExecutor(max_workers=max_concurrent_downloads)
        self.active_downloads = {}
        self.running = False
        self.service_thread = None
        # Bot-check retry state per job id: first block time, attempts made,
        # and the earliest time the job may run again. In memory only: after a
        # restart a still-"retrying" job gets a fresh retry window.
        self._bot_first_blocked = {}
        self._bot_attempts = {}
        self._not_before = {}

    def start(self):
        """Start the download service."""
        if self.running:
            logger.warning("Download service is already running")
            return

        self.running = True
        logger.info(
            f"Starting download service with {self.max_concurrent_downloads} max concurrent downloads"
        )
        self.service_thread = threading.Thread(target=self._process_download_queue)
        self.service_thread.daemon = True
        self.service_thread.start()
        logger.info("Download service thread started successfully")

    def stop(self):
        """Stop the download service."""
        logger.info("Stopping download service...")
        self.running = False
        if self.service_thread:
            self.service_thread.join(timeout=10)
        self.executor.shutdown(wait=True)
        logger.info("Download service stopped successfully")

    def _process_download_queue(self):
        """Main loop to process download jobs."""
        logger.info("Download service queue processor thread started")

        while self.running:
            try:
                # Clean up completed futures first - more aggressive cleanup
                completed_jobs = []
                for job_id, future in list(self.active_downloads.items()):
                    if future.done():
                        completed_jobs.append(job_id)
                        try:
                            # Get the result to clear any exception state
                            future.result()
                        except Exception as e:
                            logger.error(f"Job {job_id} completed with error: {e}")

                for job_id in completed_jobs:
                    if self.active_downloads.pop(job_id, None):
                        logger.info(f"Cleaned up completed job {job_id}")

                # Check if we can start more downloads
                # Taken before reading the queue: a job just submitted, or just
                # finished, may still be listed there with its old status
                active_job_ids = set(self.active_downloads)
                active_count = len(active_job_ids)
                available_slots = self.max_concurrent_downloads - active_count

                logger.info(
                    f"Active downloads: {active_count}, Available slots: {available_slots}"
                )

                if available_slots <= 0:
                    logger.info("No available slots, sleeping...")
                    time.sleep(5)
                    continue

                # Get both pending and retry jobs, then combine and sort by priority
                pending_jobs = get_pending_download_jobs(
                    limit=10
                )  # Get more to have better selection
                retry_jobs = get_retry_download_jobs(limit=50)

                logger.info(
                    f"Found {len(pending_jobs)} pending jobs, {len(retry_jobs)} retry jobs"
                )

                # Combine and sort all jobs by priority (desc) and creation time,
                # leaving out jobs still waiting out a bot-check backoff
                now = time.time()
                all_jobs = [
                    job
                    for job in pending_jobs + retry_jobs
                    if job.id not in active_job_ids
                    and self._not_before.get(job.id, 0) <= now
                ]
                jobs_to_process = sorted(
                    all_jobs, key=lambda job: (-job.priority, job.created_at)
                )[:available_slots]

                if not jobs_to_process:
                    logger.info("No jobs to process, sleeping...")
                    time.sleep(10)  # Wait longer if no jobs
                    continue

                logger.info(f"Processing {len(jobs_to_process)} jobs")

                # Process available jobs
                for job in jobs_to_process:
                    if not self.running:
                        break

                    logger.info(
                        f"Submitting job {job.id} (status: {job.status}) for processing"
                    )
                    future = self.executor.submit(
                        self._process_download_job_with_cleanup, job
                    )
                    self.active_downloads[job.id] = future

            except Exception as e:
                logger.error(f"Error in download queue processor: {e}")
                time.sleep(5)

        logger.info("Download service queue processor stopped")

    def _process_download_job_with_cleanup(self, job):
        """
        Wrapper for _process_download_job that ensures cleanup.
        """
        try:
            return self._process_download_job(job)
        finally:
            _cancel_requested.discard(job.id)
            # Ensure this job is removed from active downloads
            if self.active_downloads.pop(job.id, None):
                logger.info(f"Force cleaning up job {job.id} from active downloads")

    def _process_download_job(self, job):
        """
        Process a single download job.

        :param job: DownloadJob instance
        """
        logger.info(f"Starting download job {job.id} for video: {job.video_title}")

        vpn_pool = get_vpn_pool()
        gateway = None
        if vpn_pool.enabled:
            gateway = vpn_pool.acquire()
            if gateway is None:
                self._defer_job(
                    job,
                    BOT_CHECK_RETRY_BASE_DELAY,
                    "Waiting for a VPN gateway: all are blocked or switching server",
                )
                return

        try:
            # Mark job as downloading
            update_download_job_status(job.id, "downloading")

            if job.id in _cancel_requested:
                _mark_job_cancelled(job)
                logger.info(f"Cancelled download job {job.id} before starting")
                return

            # Parse video data
            video_data = json.loads(job.video_data) if job.video_data else {}

            # Check if video already exists
            existing_video = self._check_existing_video(job.video_url)
            if (
                existing_video
                and existing_video.vid_path
                and existing_video.vid_path != "NA"
            ):
                logger.info(
                    f"Video {job.video_title} already downloaded, marking job as completed"
                )
                update_download_job_status(job.id, "completed")
                return

            # Extract video info
            video_info = extract_video_info(
                job.video_url, job_id=job.id, gateway=gateway, raise_bot_check=True
            )
            if video_info is None:
                raise Exception(f"Failed to extract video info for {job.video_url}")

            if job.id in _cancel_requested:
                _mark_job_cancelled(job)
                logger.info(f"Cancelled download job {job.id} after info extraction")
                return

            video_type_result = video_type(video_info)

            # Handle different video types
            if video_type_result in ["livestream", "premiere"]:
                self._process_livestream_job(job, video_data)
            else:
                self._process_regular_video_job(
                    job, video_data, video_type_result, gateway
                )

            self._forget_bot_state(job.id)
            update_download_job_status(job.id, "completed")
            logger.info(
                f"Successfully completed download job {job.id} for video: {job.video_title}"
            )

        except BotCheckError as e:
            if job.id in _cancel_requested:
                self._forget_bot_state(job.id)
                _mark_job_cancelled(job)
            else:
                self._handle_bot_check(job, e)

        except Exception as e:
            self._forget_bot_state(job.id)
            if job.id in _cancel_requested:
                _mark_job_cancelled(job)
                logger.info(
                    f"Cancelled download job {job.id} for video: {job.video_title}"
                )
            else:
                error_message = str(e)
                logger.error(
                    f"Failed to process download job {job.id}: {error_message}"
                )
                update_download_job_status(job.id, "failed", error_message)

        finally:
            if gateway is not None:
                vpn_pool.release(gateway)

    def _defer_job(self, job, delay, message):
        """Put a job back in the queue as 'retrying', not to run for delay seconds."""
        self._not_before[job.id] = time.time() + delay
        update_download_job_status(job.id, "retrying", message)

    def _forget_bot_state(self, job_id):
        self._bot_first_blocked.pop(job_id, None)
        self._bot_attempts.pop(job_id, None)
        self._not_before.pop(job_id, None)

    def _handle_bot_check(self, job, error):
        """
        Retry a job through another VPN server after its gateway failed.

        The VPN pool has already sent a gateway blocked by YouTube to switch
        server, or set aside one that is down. The job is retried with a growing delay until
        BOT_CHECK_RETRY_WINDOW has passed since its first block; without a VPN
        pool there is nothing to switch, so the job fails straight away.
        """
        now = time.time()
        first_blocked = self._bot_first_blocked.setdefault(job.id, now)
        attempts = self._bot_attempts.get(job.id, 0) + 1
        self._bot_attempts[job.id] = attempts

        if not get_vpn_pool().enabled or now - first_blocked > BOT_CHECK_RETRY_WINDOW:
            self._forget_bot_state(job.id)
            message = f"{error} (gave up after {attempts} attempts)"
            logger.error(f"Failed download job {job.id}: {message}")
            update_download_job_status(job.id, "failed", message)
            return

        delay = min(BOT_CHECK_RETRY_BASE_DELAY * attempts, BOT_CHECK_RETRY_MAX_DELAY)
        logger.warning(
            f"Download job {job.id}: {error} (attempt {attempts}), "
            f"retrying through another VPN server in {delay}s"
        )
        self._defer_job(
            job,
            delay,
            f"{error}; attempt {attempts}, retrying through another VPN server",
        )

    def _check_existing_video(self, video_url):
        """Check if video already exists in database."""
        try:
            with session_scope() as session:
                video = (
                    session.query(YoutubeVideo)
                    .filter(YoutubeVideo.vid_url == video_url)
                    .first()
                )
                return video
        except Exception as e:
            logger.error(f"Error checking existing video: {e}")
            return None

    def _process_livestream_job(self, job, video_data):
        """Process a livestream/premiere job."""
        try:
            # Check if video already exists
            existing_video = self._check_existing_video(job.video_url)

            if existing_video:
                # Update existing video if needed
                logger.info(f"Livestream {job.video_title} already exists in database")
                return

            # Create livestream entry
            video_object = YoutubeVideo(
                vid_url=job.video_url,
                thumb_url=video_data.get("thumbnail", ""),
                pub_date=int(video_data.get("epoch_date", current_time())),
                pub_date_human=video_data.get("human_date", ""),
                title=job.video_title,
                views=int(video_data.get("views", 0)),
                description=video_data.get("description", ""),
                channel=job.channel_name,
                livestream=True,
                short=False,
                inserted_at=int(current_time()),
                vid_path="NA",  # Livestreams don't have immediate video files
            )

            with session_scope() as session:
                session.add(video_object)
                session.commit()
                logger.info(f"Added livestream entry for {job.video_title}")

        except Exception as e:
            raise Exception(f"Failed to process livestream job: {e}")

    def _process_regular_video_job(
        self, job, video_data, video_type_result, gateway=None
    ):
        """Process a regular video download job."""
        try:
            file_name = job.video_url.split("=")[1]

            # Download video
            download_result = download_video(
                job.video_url,
                file_name,
                job_id=job.id,
                gateway=gateway,
                raise_bot_check=True,
            )
            if download_result != 0:
                raise Exception(f"YT_DLP failed to download video {job.video_url}")

            # Confirm video file exists
            if not confirm_video_name(file_name):
                raise Exception(f"Failed to confirm video file for {job.video_url}")

            vid_path = f"{file_name}.mp4"
            thumb_path = f"{file_name}.jpg"

            # Download thumbnail
            thumbnail_url = video_data.get("thumbnail", "")
            if thumbnail_url:
                download_thumbnail(thumbnail_url, thumb_path)

            # Get video size
            size = get_video_size(vid_path)

            now = int(current_time())

            # Check if video already exists, update or create
            existing_video = self._check_existing_video(job.video_url)

            if existing_video:
                # Update existing video
                with session_scope() as session:
                    video = (
                        session.query(YoutubeVideo)
                        .filter(YoutubeVideo.vid_url == job.video_url)
                        .first()
                    )
                    if video:
                        video.vid_path = vid_path
                        video.thumb_path = thumb_path
                        video.downloaded_at = now
                        video.size = size
                        if not video.title or video.title == "":
                            video.title = job.video_title
                        if not video.channel or video.channel == "":
                            video.channel = job.channel_name
                        session.commit()
                        logger.info(
                            f"Updated existing video entry for {job.video_title}"
                        )
            else:
                # Create new video entry
                video_object = YoutubeVideo(
                    vid_url=job.video_url,
                    vid_path=vid_path,
                    thumb_url=thumbnail_url,
                    thumb_path=thumb_path,
                    pub_date=int(video_data.get("epoch_date", now)),
                    pub_date_human=video_data.get("human_date", ""),
                    title=job.video_title,
                    views=int(video_data.get("views", 0)),
                    description=video_data.get("description", ""),
                    channel=job.channel_name,
                    livestream=False,
                    short=video_type_result == "short",
                    inserted_at=now,
                    downloaded_at=now,
                    size=size,
                )

                with session_scope() as session:
                    session.add(video_object)
                    session.commit()
                    logger.info(f"Added new video entry for {job.video_title}")

        except BotCheckError:
            raise
        except Exception as e:
            raise Exception(f"Failed to process regular video job: {e}")

    def get_active_download_count(self):
        """Get the number of currently active downloads."""
        return len(self.active_downloads)

    def get_service_status(self):
        """Get the status of the download service."""
        return {
            "running": self.running,
            "active_downloads": self.get_active_download_count(),
            "max_concurrent": self.max_concurrent_downloads,
        }


# Global download service instance
_download_service = None


def get_download_service():
    """Get the global download service instance."""
    global _download_service
    if _download_service is None:
        _download_service = DownloadService()
    return _download_service


def start_download_service():
    """Start the global download service."""
    logger.info("Starting global download service...")
    service = get_download_service()
    service.start()
    logger.info("Global download service started")


def stop_download_service():
    """Stop the global download service."""
    logger.info("Stopping global download service...")
    service = get_download_service()
    service.stop()
    logger.info("Global download service stopped")


def queue_download(video_url, video_title, channel_name, video_data, priority=0):
    """
    Queue a video for download.

    :param video_url: URL of the video
    :param video_title: Title of the video
    :param channel_name: Channel name
    :param video_data: Video data from RSS
    :param priority: Download priority
    :return: Tuple of (success, message, job_id)
    """
    from backend.repo import create_download_job

    return create_download_job(
        video_url, video_title, channel_name, video_data, priority
    )
