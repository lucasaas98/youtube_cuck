"""
Pool of gluetun VPN gateways used as HTTP proxies for yt-dlp and RSS feeds.

YouTube blocks some VPN exit IPs with a "Sign in to confirm you're not a bot"
check. Each gateway is a gluetun container exposing its HTTP proxy (port 8888)
and its control server (port 8000). When a gateway gets blocked it is asked to
reconnect, which makes gluetun pick another random server (and so another exit
IP) from its SERVER_COUNTRIES, while the other gateways keep serving downloads.

Configured with VPN_GATEWAYS (comma-separated gluetun hostnames) and
GLUETUN_API_KEY. With no gateways configured the pool is disabled and yt-dlp
runs without an explicit proxy, as before.
"""

import logging as _logging
import threading
import time

import requests

from backend.env_vars import GLUETUN_API_KEY, VPN_GATEWAYS
from backend.logging import logging

logger = logging.getLogger(__name__)
logger.setLevel(_logging.INFO)

PROXY_PORT = 8888
CONTROL_PORT = 8000

# How long a blocked gateway is skipped when it cannot be rotated (no API key,
# or the rotation failed).
BLOCKED_COOLDOWN = 30 * 60
# How long a gateway whose tunnel is down is skipped. gluetun reconnects by
# itself, so it only needs time.
UNREACHABLE_COOLDOWN = 5 * 60
# How long to wait for a reconnected gateway to report a new public IP.
ROTATION_TIMEOUT = 180
ROTATION_POLL_INTERVAL = 3
# gluetun's own public IP lookup often fails right after a reconnect, leaving
# its IP empty; then the IP is asked for through the gateway's proxy instead.
# The firewall in gluetun drops traffic while the tunnel is down, so this can
# never report the host's own IP.
IP_ECHO_URLS = (
    "https://www.cloudflare.com/cdn-cgi/trace",
    "https://api.ipify.org",
)

# Besides the sign-in wall, YouTube also blocks an exit IP by serving the video
# info and then refusing the video data (403), or by rate limiting it (429).
BOT_CHECK_MARKERS = (
    "confirm you're not a bot",
    "confirm you’re not a bot",
    "http error 403: forbidden",
    "http error 429: too many requests",
)

# yt-dlp errors when the gateway has no working tunnel
GATEWAY_DOWN_MARKERS = (
    "unable to connect to proxy",
    "tunnel connection failed",
    "timed out",
)


def is_gateway_down(text):
    """
    Tell whether yt-dlp output means the VPN gateway has no connectivity.

    :param text: yt-dlp stderr text
    :return: True when the error comes from the gateway and not from YouTube
    """
    lowered = text.lower()
    return any(marker in lowered for marker in GATEWAY_DOWN_MARKERS)


def is_bot_check(text):
    """
    Tell whether yt-dlp output means YouTube is blocking the exit IP.

    :param text: yt-dlp stderr text
    :return: True when the error means the exit IP is blocked
    """
    lowered = text.lower()
    return any(marker in lowered for marker in BOT_CHECK_MARKERS)


class VpnGateway:
    def __init__(self, host):
        self.host = host
        self.proxy_url = f"http://{host}:{PROXY_PORT}"
        self.control_url = f"http://{host}:{CONTROL_PORT}"
        self.public_ip = None
        self.rotating = False
        self.blocked_until = 0
        self.last_used = 0
        self.in_use = 0
        self.last_success = 0
        self.last_block = 0
        self.successes = 0
        self.blocks = 0
        self.rotations = 0
        # Kept apart from the download stats: YouTube can block an IP for
        # videos while still serving it RSS feeds
        self.feed_failures = 0
        self.feed_last_used = 0

    def available(self, now):
        return not self.rotating and self.blocked_until <= now

    def as_dict(self, now):
        return {
            "host": self.host,
            "public_ip": self.public_ip,
            "available": self.available(now),
            "rotating": self.rotating,
            "blocked_for_seconds": max(0, int(self.blocked_until - now)),
            "successes": self.successes,
            "blocks": self.blocks,
            "rotations": self.rotations,
            "last_success": self.last_success or None,
        }


class VpnPool:
    def __init__(self, hosts, api_key=None):
        self.gateways = [VpnGateway(host) for host in hosts]
        self.api_key = api_key
        self._lock = threading.Lock()
        # Control-server calls go straight to the gluetun containers, never
        # through the HTTP(S)_PROXY set in the environment.
        self._http = requests.Session()
        self._http.trust_env = False

    @property
    def enabled(self):
        return bool(self.gateways)

    def acquire(self):
        """
        Pick the gateway to use for the next yt-dlp run.

        Prefers gateways no other run is using, then those whose last outcome
        was a success, then the least recently used one, so load spreads across
        healthy exit IPs. Pass the gateway to release() when done with it.

        :return: A VpnGateway, or None when every gateway is blocked or rotating
        """
        now = time.time()
        with self._lock:
            candidates = [gw for gw in self.gateways if gw.available(now)]
            if not candidates:
                return None
            gateway = min(
                candidates,
                key=lambda gw: (
                    gw.in_use,
                    gw.last_block > gw.last_success,
                    gw.last_used,
                ),
            )
            gateway.last_used = now
            gateway.in_use += 1
            return gateway

    def release(self, gateway):
        """Mark a run started with acquire() as finished."""
        with self._lock:
            gateway.in_use -= 1

    def start_feed_refresh(self):
        """Forget past feed failures, giving every gateway a new chance."""
        with self._lock:
            for gateway in self.gateways:
                gateway.feed_failures = 0

    def acquire_for_feed(self, tried=()):
        """
        Pick the gateway to fetch an RSS feed through.

        Prefers gateways not yet tried for this feed, then available ones, then
        those with the fewest feed failures in a row, then the least recently
        used one.

        :param tried: Gateways that already failed for this feed
        :return: A VpnGateway, or None when the pool is disabled
        """
        now = time.time()
        with self._lock:
            if not self.gateways:
                return None
            gateway = min(
                self.gateways,
                key=lambda gw: (
                    gw in tried,
                    not gw.available(now),
                    gw.feed_failures,
                    gw.feed_last_used,
                ),
            )
            gateway.feed_last_used = now
            return gateway

    def report_feed_result(self, gateway, success):
        with self._lock:
            gateway.feed_failures = 0 if success else gateway.feed_failures + 1

    def report_success(self, gateway):
        with self._lock:
            gateway.successes += 1
            gateway.last_success = time.time()

    def report_unreachable(self, gateway):
        """Skip a gateway for a while because its tunnel is down."""
        with self._lock:
            if gateway.rotating:
                return
            gateway.blocked_until = time.time() + UNREACHABLE_COOLDOWN
        logger.warning(
            f"VPN gateway {gateway.host} is not responding; "
            f"skipping it for {UNREACHABLE_COOLDOWN}s"
        )

    def report_blocked(self, gateway):
        """
        Take a gateway out of rotation after a bot check and reconnect it.

        :param gateway: The VpnGateway whose exit IP got blocked
        """
        now = time.time()
        with self._lock:
            gateway.blocks += 1
            gateway.last_block = now
            if gateway.rotating:
                return
            if not self.api_key:
                gateway.blocked_until = now + BLOCKED_COOLDOWN
                logger.warning(
                    f"VPN gateway {gateway.host} ({gateway.public_ip}) blocked by "
                    f"YouTube; no GLUETUN_API_KEY, skipping it for "
                    f"{BLOCKED_COOLDOWN}s"
                )
                return
            gateway.rotating = True

        logger.warning(
            f"VPN gateway {gateway.host} ({gateway.public_ip}) blocked by YouTube, "
            "switching to another server"
        )
        threading.Thread(target=self._rotate, args=(gateway,), daemon=True).start()

    def _control(self, method, url, **kwargs):
        response = self._http.request(
            method,
            url,
            headers={"X-API-Key": self.api_key},
            timeout=15,
            **kwargs,
        )
        response.raise_for_status()
        return response.json()

    def _set_vpn_status(self, gateway, status):
        self._control(
            "PUT", f"{gateway.control_url}/v1/vpn/status", json={"status": status}
        )

    def _fetch_public_ip(self, gateway, fallback=True):
        data = self._control("GET", f"{gateway.control_url}/v1/publicip/ip")
        ip = data.get("public_ip") or None
        if ip or not fallback:
            return ip
        return self._fetch_public_ip_via_proxy(gateway)

    def _fetch_public_ip_via_proxy(self, gateway):
        proxies = {"http": gateway.proxy_url, "https": gateway.proxy_url}
        for url in IP_ECHO_URLS:
            try:
                response = self._http.get(url, proxies=proxies, timeout=5)
                response.raise_for_status()
            except requests.RequestException:
                continue
            text = response.text.strip()
            if "ip=" in text:
                lines = dict(
                    line.split("=", 1) for line in text.splitlines() if "=" in line
                )
                text = lines.get("ip", "")
            if text and len(text) <= 45 and " " not in text:
                return text
        return None

    def _rotate(self, gateway):
        old_ip = gateway.public_ip
        new_ip = None
        try:
            self._set_vpn_status(gateway, "stopped")
            self._set_vpn_status(gateway, "running")
            deadline = time.time() + ROTATION_TIMEOUT
            while time.time() < deadline:
                time.sleep(ROTATION_POLL_INTERVAL)
                try:
                    new_ip = self._fetch_public_ip(gateway)
                except requests.RequestException:
                    new_ip = None
                if new_ip:
                    break
        except requests.RequestException as error:
            logger.error(f"Failed to rotate VPN gateway {gateway.host}: {error}")

        with self._lock:
            gateway.rotating = False
            gateway.rotations += 1
            if new_ip:
                gateway.public_ip = new_ip
                logger.info(f"VPN gateway {gateway.host} rotated: {old_ip} -> {new_ip}")
            else:
                gateway.blocked_until = time.time() + BLOCKED_COOLDOWN
                logger.error(
                    f"VPN gateway {gateway.host} did not come back with a public IP "
                    f"within {ROTATION_TIMEOUT}s; skipping it for {BLOCKED_COOLDOWN}s"
                )

    def refresh_public_ips(self):
        """Fill in each gateway's current exit IP, for status reporting."""
        if not self.api_key:
            return
        for gateway in self.gateways:
            if gateway.rotating:
                continue
            try:
                # Ask through the proxy only when no IP is known yet, so the
                # status page does not hit the IP echo services on every load
                gateway.public_ip = self._fetch_public_ip(gateway, fallback=False) or (
                    gateway.public_ip or self._fetch_public_ip_via_proxy(gateway)
                )
            except requests.RequestException as error:
                logger.warning(f"Could not read public IP of {gateway.host}: {error}")

    def status(self):
        now = time.time()
        with self._lock:
            return {
                "enabled": self.enabled,
                "can_rotate": bool(self.api_key),
                "gateways": [gw.as_dict(now) for gw in self.gateways],
            }


_pool = None
_pool_lock = threading.Lock()


def get_vpn_pool():
    """Get the process-wide VPN gateway pool built from the environment."""
    global _pool
    with _pool_lock:
        if _pool is None:
            hosts = [h.strip() for h in (VPN_GATEWAYS or "").split(",") if h.strip()]
            _pool = VpnPool(hosts, GLUETUN_API_KEY or None)
            if hosts:
                logger.info(f"VPN gateway pool enabled with {len(hosts)} gateways")
        return _pool
