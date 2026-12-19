DELAY = 86400 * 4
LIVE_DELAY = 86400 * 4

REMOVAL_DELAY = DELAY * 3

# Download jobs blocked by YouTube's bot check are retried through other VPN
# gateways, with a growing delay, for up to this long before being failed.
BOT_CHECK_RETRY_WINDOW = 12 * 3600
BOT_CHECK_RETRY_BASE_DELAY = 30
BOT_CHECK_RETRY_MAX_DELAY = 15 * 60
