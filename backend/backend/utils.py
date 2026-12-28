import functools
import json
import logging as _logging
import os
import random
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from glob import glob
from subprocess import DEVNULL, PIPE, Popen, check_output
from time import sleep, time

import dateutil.parser as date_parser
import feedparser
import opml
import requests
import yt_dlp

from backend.constants import (
    DELAY,
    REMOVAL_DELAY,
    RSS_FETCH_ATTEMPTS,
    RSS_FETCH_TIMEOUT,
    RSS_RETRY_DELAY,
)
from backend.engine import session_scope
from backend.env_vars import DATA_FOLDER
from backend.logging import logging
from backend.models import YoutubeVideo
from backend.repo import (
    expire_video,
    get_downloaded_video_urls,
    get_expired_videos,
    get_json,
    get_livestream_videos,
    get_video_by_id,
    update_json,
    update_rss_date,
    update_view_count,
)
from backend.vpn_pool import get_vpn_pool, is_bot_check, is_gateway_down

logger = logging.getLogger(__name__)
logger.setLevel(_logging.INFO)

video_executor = ThreadPoolExecutor(max_workers=1)
update_count_executor = ThreadPoolExecutor(max_workers=32)

YTDLP_BIN = shutil.which("yt-dlp") or "yt-dlp"

USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.10 Safari/605.1.1",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/113.0.0.0 Safari/537.3",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.3",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.3",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.",
]

_active_download_processes = {}


def _via(gateway):
    if gateway is None:
        return ""
    return f" via {gateway.host} ({gateway.public_ip or 'unknown IP'})"


class BotCheckError(Exception):
    """YouTube answered with its "confirm you're not a bot" sign-in wall."""

    def __init__(self, message, gateway=None):
        super().__init__(message)
        self.gateway = gateway


class GatewayDownError(BotCheckError):
    """The VPN gateway had no connectivity; the job should use another one."""


def _raise_if_gateway_failed(stderr, action, gateway):
    """
    Raise when yt-dlp failed because of its VPN gateway, not of the video.

    :param stderr: yt-dlp stderr text
    :param action: What was being done, for the error message
    :param gateway: VpnGateway used, if any
    """
    if is_bot_check(stderr):
        raise BotCheckError(f"YouTube bot check while {action}{_via(gateway)}", gateway)
    if gateway is not None and is_gateway_down(stderr):
        raise GatewayDownError(
            f"VPN gateway not responding while {action}{_via(gateway)}", gateway
        )


def _run_ytdlp(args, job_id=None, gateway=None):
    """
    Run yt-dlp through a VPN gateway and report the outcome to the pool.

    Without an explicit gateway one is taken from the pool, when the pool is
    enabled; otherwise yt-dlp uses the environment proxy settings, if any.

    :param args: yt-dlp arguments, without the binary
    :param job_id: Download job id used to register the process for cancellation
    :param gateway: VpnGateway to use, or None to pick one
    :return: Tuple of (returncode, stdout bytes, stderr text, gateway used)
    """
    pool = get_vpn_pool()
    acquired = None
    if gateway is None and pool.enabled:
        gateway = acquired = pool.acquire()

    command = [YTDLP_BIN]
    if gateway is not None:
        command += ["--proxy", gateway.proxy_url]
    command += args

    try:
        returncode, stdout, stderr = _run_tracked(command, job_id)
    finally:
        if acquired is not None:
            pool.release(acquired)
    stderr_text = stderr.decode(errors="replace")

    if gateway is not None:
        if returncode == 0:
            pool.report_success(gateway)
        elif is_bot_check(stderr_text):
            pool.report_blocked(gateway)
        elif is_gateway_down(stderr_text):
            pool.report_unreachable(gateway)

    return returncode, stdout, stderr_text, gateway


_processes_lock = threading.Lock()


def _run_tracked(command, job_id=None):
    """
    Run a yt-dlp command as a subprocess registered for cancellation.

    :param command: yt-dlp command line as a list
    :param job_id: Download job id used as the registration key
    :return: Tuple of (returncode, stdout bytes, stderr bytes)
    """
    process = Popen(command, stdout=PIPE, stderr=PIPE)
    if job_id is not None:
        with _processes_lock:
            _active_download_processes[job_id] = process
    try:
        stdout, stderr = process.communicate()
    finally:
        if job_id is not None:
            with _processes_lock:
                _active_download_processes.pop(job_id, None)
    return process.returncode, stdout, stderr


def terminate_active_download(job_id):
    """
    Terminate the yt-dlp subprocess currently running for a download job.

    :param job_id: Download job id
    :return: True if a process was terminated, False otherwise
    """
    with _processes_lock:
        process = _active_download_processes.get(job_id)
    if process is None:
        return False
    try:
        process.terminate()
        return True
    except Exception as error:
        logger.error(f"Failed to terminate download process for job {job_id}", error)
        return False


def remove_partial_video_files(file_name):
    """Delete the .part files yt-dlp leaves behind for an interrupted download."""
    for part_file in glob(f"{DATA_FOLDER}/videos/{file_name}*.part"):
        try:
            os.remove(part_file)
            logger.info(f"Removed partial file: {part_file}")
        except Exception as error:
            logger.error(f"Failed to remove partial file: {part_file}", error)


def log_decorator(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        logger.info(f"Entering function {func.__name__}")
        result = func(*args, **kwargs)
        logger.info(f"Exiting function {func.__name__}")
        return result

    return wrapper


@log_decorator
def get_rss_data():
    """
    Parse the OPML file containing YouTube channel subscriptions and fetch channel data.

    A channel whose feed can't be fetched keeps the data from the last refresh.

    :return: A dictionary containing channel names as keys and their video data as values.
    :rtype: dict
    :raises RuntimeError: When no channel at all could be fetched
    """
    with open(f"{DATA_FOLDER}/subscription_manager", "r") as data:
        nested = opml.parse(data)
    all_channels = dict()
    failed_channels = []
    get_vpn_pool().start_feed_refresh()

    with ThreadPoolExecutor(max_workers=8) as rss_executor:
        futures = [
            (channel.title, rss_executor.submit(get_channel_data, channel))
            for channel in nested[0]
        ]

    for title, future in futures:
        try:
            channel_data, channel_name = future.result()
            all_channels[channel_name] = channel_data
        except Exception as error:
            logger.warning(f"Failed to refresh RSS feed of {title}: {error!r}")
            failed_channels.append(title)

    if failed_channels:
        if len(failed_channels) == len(futures):
            raise RuntimeError("Failed to refresh the RSS feed of every channel")

        previous_data = json.loads(get_json() or "{}")
        for title in failed_channels:
            if title in previous_data:
                all_channels.setdefault(title, previous_data[title])

    logger.info(
        f"Refreshed {len(futures) - len(failed_channels)} of {len(futures)} RSS feeds"
    )
    return all_channels


def fetch_with_retries(url):
    """
    Download a small file, such as a feed or thumbnail, retrying on failure.

    With a VPN pool, each retry goes through another gateway. Without one, the
    proxy set in the environment applies, if any.

    :param url: The URL to download
    :return: The content, as bytes
    :raises requests.RequestException: When every attempt failed
    """
    pool = get_vpn_pool()
    tried = []
    for attempt in range(1, RSS_FETCH_ATTEMPTS + 1):
        gateway = pool.acquire_for_feed(tried)
        proxies = None
        if gateway:
            proxies = {"http": gateway.proxy_url, "https": gateway.proxy_url}
        try:
            response = requests.get(url, timeout=RSS_FETCH_TIMEOUT, proxies=proxies)
            response.raise_for_status()
            if gateway:
                pool.report_feed_result(gateway, success=True)
            return response.content
        except requests.RequestException:
            if gateway:
                tried.append(gateway)
                pool.report_feed_result(gateway, success=False)
            if attempt == RSS_FETCH_ATTEMPTS:
                raise
            sleep(RSS_RETRY_DELAY * attempt)


@log_decorator
def remove_old_videos():
    """
    Remove old videos and their thumbnails based on the REMOVAL_DELAY value.
    """
    min_pub_date = time() - REMOVAL_DELAY
    records = get_expired_videos(min_pub_date)
    for expired_video in records:
        try:
            file_path = os.path.join(f"{DATA_FOLDER}/videos", expired_video.vid_path)
            if not os.path.exists(file_path):
                file_path = os.path.join(
                    f"{DATA_FOLDER}/videos", expired_video.vid_path.split(".")[0]
                )
            os.remove(file_path)
            logger.info(f"Delete video at path: {file_path}")

        except Exception:
            logger.error(f"Failed to delete video at path: {file_path}")

        try:
            thumb_path = os.path.join(
                f"{DATA_FOLDER}/thumbnails", expired_video.thumb_path
            )
            os.remove(thumb_path)
            logger.info(f"Delete thumbnail at path: {thumb_path}")
        except Exception:
            logger.error(f"Failed to delete thumbnail at path: {thumb_path}")

        expire_video(expired_video.id)


@log_decorator
def get_rss_feed():
    """
    Update the RSS feed data, fetch new data, and start a new thread to download the videos.

    :return: The thread object responsible for downloading videos.
    :rtype: threading.Thread
    """
    date = datetime.now()
    date_str = datetime.strftime(date, "%d/%m/%Y, %H:%M:%S GMT")
    logger.info(f"[{date_str}] Getting RSS feed!")
    new_json = get_rss_data()
    update_json(new_json)
    # Only now is the refresh done; a failed one must not look like it worked
    finished_at = datetime.strftime(datetime.now(), "%d/%m/%Y, %H:%M:%S GMT")
    update_rss_date(finished_at)
    thread = threading.Thread(target=get_video)
    thread.start()
    return thread


@log_decorator
def get_channel_data(channel):
    """
    Fetch video data from a channel using the feedparser library.

    :param channel: The channel object containing the YouTube channel information.
    :type channel: object
    :return: A tuple containing a list of video data dictionaries and the channel title.
    :rtype: tuple
    """
    channel_data = list()
    video_feed = feedparser.parse(fetch_with_retries(channel.xmlUrl))

    for entry in video_feed["entries"]:
        thumbnail = entry["media_thumbnail"]
        date = date_parser.parse(entry["published"])
        human_readable_date = datetime.strftime(date, "%a %B %d, %Y %I:%M %p GMT")
        epoch_date = datetime.strftime(date, "%s")
        description = entry["summary"]
        rating = entry["media_starrating"]
        views = entry["media_statistics"]
        video_url = entry["link"]
        title = entry["title"]
        all_info = {
            "title": title,
            "thumbnail": thumbnail[0]["url"],
            "human_date": human_readable_date,
            "epoch_date": epoch_date,
            "description": description,
            "rating": rating["average"],
            "views": views["views"],
            "video_url": video_url,
        }
        channel_data.append(all_info)
    return channel_data, channel.title


@log_decorator
def get_video():
    """
    Queue videos for async download based on the DELAY value.
    """
    logger.info("Queueing videos for download!")
    try:
        from backend.download_service import queue_download

        down_vid_urls = get_downloaded_video_urls()
        min_date = time() - DELAY
        json_video_data = json.loads(get_json())

        queued_count = 0
        updated_count = 0

        futures = []
        for channel in json_video_data.keys():
            for video in json_video_data[channel]:
                url = video["video_url"]
                if url in down_vid_urls:
                    # Still update view counts for existing videos
                    futures.append(
                        update_count_executor.submit(update_view_count, video)
                    )
                    updated_count += 1
                    continue
                if float(video["epoch_date"]) < min_date:
                    continue
                if "/shorts/" in url:
                    continue

                # Queue video for async download instead of downloading immediately
                success, message, job_id = queue_download(
                    video_url=url,
                    video_title=video.get("title", "Unknown Title"),
                    channel_name=channel,
                    video_data=video,
                    priority=0,
                )

                if success:
                    queued_count += 1
                    logger.info(
                        f"Queued download job {job_id} for video: {video.get('title', 'Unknown')}"
                    )
                else:
                    logger.warning(
                        f"Failed to queue video {video.get('title', 'Unknown')}: {message}"
                    )

        # Wait for view count updates to complete
        for future in futures:
            future.result()

        logger.info(
            f"Queued {queued_count} videos for download, updated {updated_count} view counts"
        )

    except Exception as error:
        logger.error("Failed to queue new videos for download", error)
    finally:
        logger.info("Video queueing completed!")


@log_decorator
def video_type(video_info):
    """
    Determines the type of video based on its information.

    Args:
        video_info (dict): A dictionary containing information about the video.

    Returns:
        str: A string representing the type of video. Possible values are "premiere", "livestream", "short", and "regular video".
    """

    if video_info is None:
        return "premiere"
    elif video_info["is_live"]:
        return "livestream"
    elif video_info["duration"] is not None and video_info["duration"] < 62:
        return "short"
    elif video_info["duration"] is not None and video_info["duration"] > 10800:
        return "very_long_video"
    else:
        return "regular video"


@log_decorator
def extract_video_info(video_url, job_id=None, gateway=None, raise_bot_check=False):
    """
    Extracts video information for a given YouTube video URL using yt-dlp.

    Runs yt-dlp as a subprocess so that a stuck extraction can be terminated
    from another thread via terminate_active_download.

    :param video_url: The URL of the YouTube video
    :param job_id: Download job id, used to register the process for cancellation
    :param gateway: VpnGateway to run through, or None to pick one from the pool
    :param raise_bot_check: Raise BotCheckError when the gateway is blocked or down
    :return: The extracted video information dict, or None on failure
    """
    args = [
        "--dump-single-json",
        "--user-agent",
        random.choice(USER_AGENTS),
        video_url,
    ]

    try:
        returncode, stdout, stderr, gateway = _run_ytdlp(args, job_id, gateway)
    except Exception as error:
        logger.error(f"Failed to extract video info for {video_url}", error)
        return None

    if returncode != 0:
        logger.error(
            f"Failed to extract video info for {video_url}"
            f"{_via(gateway)}: {stderr[-500:]}"
        )
        if raise_bot_check:
            _raise_if_gateway_failed(stderr, f"extracting {video_url}", gateway)
        return None

    try:
        return json.loads(stdout)
    except ValueError as error:
        logger.error(f"Failed to parse video info for {video_url}", error)
        return None


@log_decorator
def video_download_thread(video, channel):
    """
    Download a video and its thumbnail based on the video type and update the database.

    :param video: A dictionary containing the video data.
    :type video: dict
    :param channel: The name of the YouTube channel.
    :type channel: str
    """
    try:
        video_info = extract_video_info(video["video_url"])

        type = video_type(video_info)

        video_object = None

        if type in ["livestream", "premiere", "very_long_video"]:
            video_object = YoutubeVideo(
                vid_url=video["video_url"],
                thumb_url=video["thumbnail"],
                pub_date=int(video["epoch_date"]),
                pub_date_human=video["human_date"],
                title=video["title"],
                views=int(video["views"]),
                description=video["description"],
                channel=channel,
                livestream=True,
                short=False,
                inserted_at=int(time()),
            )
        else:
            file_name = video["video_url"].split("=")[1]

            download_video(video["video_url"], file_name)

            now = int(time())

            if not confirm_video_name(file_name):
                return

            vid_path = f"{file_name}.mp4"
            thumb_path = f"{file_name}.jpg"

            download_thumbnail(video["thumbnail"], thumb_path)

            size = get_video_size(vid_path)

            video_object = YoutubeVideo(
                vid_url=video["video_url"],
                vid_path=vid_path,
                thumb_url=video["thumbnail"],
                thumb_path=thumb_path,
                pub_date=int(video["epoch_date"]),
                pub_date_human=video["human_date"],
                title=video["title"],
                views=int(video["views"]),
                description=video["description"],
                channel=channel,
                livestream=False,
                short=type == "short",
                inserted_at=now,
                downloaded_at=now,
                size=size,
            )

        with session_scope() as session:
            try:
                session.add(video_object)
                session.commit()
                logger.info(
                    f"{type} - {video['title']} from channel {channel} was added."
                )
            except Exception as error:
                logger.error(
                    "Failed to insert the Youtube video into the YoutubeVideo table",
                    error,
                )
    except Exception as error:
        logger.error(
            f"Failed at some point in the video_download_thread function - {video['title']}/{video['video_url']}",
            error,
        )


@log_decorator
def confirm_video_name(filename):
    path = f"{DATA_FOLDER}/videos/{filename}.mp4"
    if os.path.exists(path):
        return True
    else:
        path = path.split(".")[0]
        if os.path.exists(path):
            os.rename(path, path + ".mp4")
            return True
        return False


@log_decorator
def download_thumbnail(url, filename):
    content = fetch_with_retries(url)
    with open(f"{DATA_FOLDER}/thumbnails/{filename}", "wb") as f:
        f.write(content)


@log_decorator
def get_queue_size():
    return video_executor._work_queue.qsize()


@log_decorator
def download_old_livestreams():
    """
    Downloads old livestreams and their thumbnails and updates the database.

    This function retrieves a list of old livestreams from the database and downloads each one using the
    `livestream_download_thread` function. It also logs any errors that occur during the download process.

    :return: None
    """
    logger.info("Starting download of old livestreams...")
    old_livestreams = [x[0] for x in get_livestream_videos()]
    futures = []
    for livestream in old_livestreams:
        try:
            futures.append(
                video_executor.submit(livestream_download_thread, livestream)
            )
        except Exception as error:
            logger.error(
                f"Failed to download old livestream {livestream.vid_url}", error
            )
    for future in futures:
        future.result()
    logger.info("Download of old livestreams complete.")


@log_decorator
def livestream_download_thread(video):
    """
    Download a livestream and its thumbnail and update the database.

    :param video: A YoutubeVideo object containing all livestream data.
    :type video: YoutubeVideo
    """
    file_name = video.vid_url.split("=")[1]

    if download_video(video.vid_url, file_name) != 0:
        logger.error(f"YT_DLP Failed to download_video for video {video.vid_url}")
        return

    if not confirm_video_name(file_name):
        logger.error(f"Failed to confirm_video_name for video {video.vid_url}")
        return

    video.vid_path = f"{file_name}.mp4"
    video.thumb_path = f"{file_name}.jpg"

    download_thumbnail(video.thumb_url, video.thumb_path)
    size = get_video_size(video.vid_path)

    with session_scope() as session:
        try:
            # Update the video record in the database.
            session.query(YoutubeVideo).filter(YoutubeVideo.id == video.id).update(
                {
                    "vid_path": video.vid_path,
                    "thumb_path": video.thumb_path,
                    "downloaded_at": int(time()),
                    "size": size,
                }
            )
            session.commit()
            logger.info(f"Livestream - {video.title} was updated.")
        except Exception as error:
            logger.error(
                "Failed to update the Youtube Livestream",
                error,
            )


@log_decorator
def get_video_size(video_path):
    output = check_output(
        f"ffprobe {DATA_FOLDER}/videos/{video_path} -show_format",
        shell=True,
        universal_newlines=True,
        stderr=DEVNULL,
    )

    return int(float(output.split("duration=")[1].split("\n")[0]))


@log_decorator
def download_video(url, filename, job_id=None, gateway=None, raise_bot_check=False):
    """
    Download a video with the yt-dlp CLI in a subprocess.

    A subprocess can be terminated mid-download (see terminate_active_download),
    which is not possible with the in-process yt-dlp Python API.

    :param url: Video URL
    :param filename: File name (without extension) to download to
    :param job_id: Download job id, used to register the process for cancellation
    :param gateway: VpnGateway to run through, or None to pick one from the pool
    :param raise_bot_check: Raise BotCheckError when the gateway is blocked or down
    :return: yt-dlp exit code (0 on success)
    """
    args = [
        "--format",
        "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]",
        "--output",
        f"{DATA_FOLDER}/videos/{filename}.mp4",
        "--quiet",
        "--no-progress",
        "--force-overwrites",
        "--extractor-args",
        "youtube:player_client=default,-tv_simply",
        "--user-agent",
        random.choice(USER_AGENTS),
        url,
    ]

    try:
        returncode, _, stderr, gateway = _run_ytdlp(args, job_id, gateway)
    except Exception as error:
        logger.error(
            f"Failed to fetch new video {filename} at {url} with yt-dlp", error
        )
        return None

    if returncode != 0:
        logger.error(
            f"Failed to fetch new video {filename} at {url} with yt-dlp"
            f"{_via(gateway)}: {stderr[-500:]}"
        )
        if raise_bot_check:
            _raise_if_gateway_failed(stderr, f"downloading {url}", gateway)
    return returncode


@log_decorator
def download_and_keep(video_id):
    """
    Download an old video and keep it forever.

    :param video_id: A video_id for a YoutubeVideo
    :type video_id: str
    """

    video = get_video_by_id(video_id)[0]
    is_missing = video.vid_path == "NA"

    file_name = video.vid_url.split("=")[1]

    if is_missing:
        if download_video(video.vid_url, file_name) != 0:
            logger.error(f"YT_DLP Failed to download_video for video {video.vid_url}")
            return

        if not confirm_video_name(file_name):
            logger.error(f"Failed to confirm_video_name for video {video.vid_url}")
            return

        video.vid_path = f"{file_name}.mp4"
        video.thumb_path = f"{file_name}.jpg"

        download_thumbnail(video.thumb_url, video.thumb_path)
        size = get_video_size(video.vid_path)

    with session_scope() as session:
        try:
            session.query(YoutubeVideo).filter(YoutubeVideo.id == video.id).update(
                {
                    "vid_path": video.vid_path,
                    "thumb_path": video.thumb_path,
                    "downloaded_at": int(time()) if is_missing else video.downloaded_at,
                    "size": size if is_missing else video.size,
                    "keep": True,
                }
            )
            session.commit()
            logger.info(f"Video - {video.title} was updated and will be kept")
        except Exception as error:
            logger.error(
                "Failed to update the video",
                error,
            )


@log_decorator
def unkeep(video_id):
    with session_scope() as session:
        try:
            session.query(YoutubeVideo).filter(YoutubeVideo.id == video_id).update(
                {"keep": False}
            )
            session.commit()
            logger.info(f"Video - {video_id} was unkept")
        except Exception as error:
            logger.error(
                "Failed to update the video",
                error,
            )


def pick_channel_avatar(info):
    """
    Pick the channel avatar URL from a flat channel extraction.

    Flat channel tabs expose banners and the avatar inside the
    'thumbnails' list; avatar entries carry an id containing 'avatar'.
    """
    if not isinstance(info, dict):
        return ""
    for thumb in reversed(info.get("thumbnails") or []):
        if "avatar" in str(thumb.get("id", "")) and thumb.get("url"):
            return str(thumb["url"])
    return ""


def preview_channel_info(channel_input):
    """
    Preview channel information using yt-dlp and RSS feeds without adding it.

    :param channel_input: Channel URL, channel ID, or channel name
    :type channel_input: str
    :return: A dictionary containing channel information or error
    :rtype: dict
    """
    try:
        # Handle different input formats
        if channel_input.startswith("UC") and len(channel_input) == 24:
            # It's a channel ID
            channel_url = f"https://www.youtube.com/channel/{channel_input}"
        elif channel_input.startswith("http"):
            # It's a URL
            channel_url = channel_input
        else:
            # Try as username/handle
            if channel_input.startswith("@"):
                channel_url = f"https://www.youtube.com/{channel_input}"
            else:
                channel_url = f"https://www.youtube.com/c/{channel_input}"

        # Extract basic channel info using yt-dlp
        ydl_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            try:
                info = ydl.extract_info(
                    channel_url.rstrip("/") + "/about", download=False
                )

                if not info:
                    return {
                        "success": False,
                        "error": "Could not find channel information. Please check the channel URL/ID and try again.",
                    }

                # Safely extract channel information
                channel_name = "Unknown"
                if isinstance(info, dict):
                    if "title" in info and info["title"]:
                        channel_name = str(info["title"])
                    elif "uploader" in info and info["uploader"]:
                        channel_name = str(info["uploader"])

                channel_id = ""
                if (
                    isinstance(info, dict)
                    and "channel_id" in info
                    and info["channel_id"]
                ):
                    channel_id = str(info["channel_id"])

                channel_info = {
                    "channel_name": channel_name,
                    "channel_id": channel_id,
                    "channel_url": (
                        str(info.get("channel_url", channel_url))
                        if isinstance(info, dict)
                        else channel_url
                    ),
                    "subscriber_count": (
                        int(
                            info.get("subscriber_count")
                            or info.get("channel_follower_count")
                            or 0
                        )
                        if isinstance(info, dict)
                        and (
                            info.get("subscriber_count")
                            or info.get("channel_follower_count")
                        )
                        else 0
                    ),
                    "video_count": (
                        int(info.get("video_count", 0))
                        if isinstance(info, dict) and info.get("video_count")
                        else 0
                    ),
                    "description": (
                        str(info.get("description", ""))
                        if isinstance(info, dict) and info.get("description")
                        else ""
                    ),
                    "thumbnail": pick_channel_avatar(info),
                    "feed_url": (
                        f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
                        if channel_id
                        else None
                    ),
                }

                # Try to get recent videos from RSS feed if we have channel_id
                if channel_id:
                    try:
                        feed_url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
                        video_feed = feedparser.parse(feed_url)

                        if hasattr(video_feed, "entries") and video_feed.entries:
                            recent_videos = []
                            for entry in video_feed.entries[
                                :3
                            ]:  # Get 3 most recent videos
                                recent_videos.append(
                                    {
                                        "title": (
                                            entry.get("title", "")
                                            if hasattr(entry, "get")
                                            else ""
                                        ),
                                        "published": (
                                            entry.get("published", "")
                                            if hasattr(entry, "get")
                                            else ""
                                        ),
                                        "link": (
                                            entry.get("link", "")
                                            if hasattr(entry, "get")
                                            else ""
                                        ),
                                    }
                                )
                            channel_info["recent_videos"] = recent_videos
                            channel_info["feed_working"] = True
                        else:
                            channel_info["recent_videos"] = []
                            channel_info["feed_working"] = False
                    except Exception as e:
                        logger.warning(f"Could not fetch RSS feed for channel: {e}")
                        channel_info["recent_videos"] = []
                        channel_info["feed_working"] = False
                else:
                    channel_info["recent_videos"] = []
                    channel_info["feed_working"] = False

                return {"success": True, "channel_info": channel_info}

            except Exception as e:
                logger.error(f"Failed to extract channel info: {e}")
                return {
                    "success": False,
                    "error": "Could not find channel information. Please check the channel URL/ID and try again.",
                }

    except Exception as e:
        logger.error(f"Error in preview_channel_info: {e}")
        return {
            "success": False,
            "error": "An error occurred while fetching channel information.",
        }
