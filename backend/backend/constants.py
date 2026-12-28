DELAY = 86400 * 4
LIVE_DELAY = 86400 * 4

REMOVAL_DELAY = DELAY * 3

# Each channel's RSS feed is tried this many times before being skipped for the
# current refresh. The timeout is requests' (connect, read) pair, in seconds.
RSS_FETCH_ATTEMPTS = 3
RSS_FETCH_TIMEOUT = (5, 10)
RSS_RETRY_DELAY = 1

# Downloads run in parallel, each through its own VPN gateway when possible, so
# a long video or a slow gateway doesn't hold up the whole queue.
MAX_CONCURRENT_DOWNLOADS = 2

# Download jobs blocked by YouTube's bot check are retried through other VPN
# gateways, with a growing delay, for up to this long before being failed.
BOT_CHECK_RETRY_WINDOW = 12 * 3600
BOT_CHECK_RETRY_BASE_DELAY = 30
BOT_CHECK_RETRY_MAX_DELAY = 15 * 60
