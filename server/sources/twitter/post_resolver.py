"""Resolve Twitter/X post URLs to their highest quality media URLs.

Uses the unauthenticated syndication endpoint that powers embedded tweets, so
no account cookies or API keys are needed. Posts that require login (protected
accounts, some age-restricted media) are reported as unavailable.
"""

import math
import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from api.serializers.twitter import TwitterMedia, TwitterPost

TWITTER_POST_HOSTS = frozenset(
    {
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "x.com",
        "www.x.com",
        "mobile.x.com",
    }
)
TWITTER_IMAGE_HOST = "pbs.twimg.com"
# Paths that accept ?format=<ext>&name=<size>; others, like profile_images,
# use a different scheme and 404 when rewritten
TWITTER_SIZED_IMAGE_PATH_PREFIXES = (
    "/media/",
    "/amplify_video_thumb/",
    "/ext_tw_video_thumb/",
    "/tweet_video_thumb/",
)
SYNDICATION_URL = "https://cdn.syndication.twimg.com/tweet-result"

# Post IDs are 64-bit snowflakes, so at most 20 digits
_POST_PATH_PATTERN = re.compile(r"^/(?:i/web|i|[A-Za-z0-9_]+)/status(?:es)?/(\d{1,20})(?:/|$)")
_BASE36_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


class TwitterPostUnavailableError(ValueError):
    """Raised when a post does not exist, is private, or has no media."""


class TwitterApiError(RuntimeError):
    """Raised when the syndication API returns an invalid or unsuccessful response."""


def get_twitter_post_id(url: str) -> str | None:
    """Return the post ID when ``url`` is a Twitter/X post URL."""
    parsed = urlparse(url)
    if parsed.hostname is None or parsed.hostname.lower() not in TWITTER_POST_HOSTS:
        return None

    match = _POST_PATH_PATTERN.match(parsed.path)
    if match is None:
        return None

    return match.group(1)


def _is_http_url(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _carry_base36(digits: list[int]) -> None:
    for index in range(len(digits) - 1, -1, -1):
        digits[index] += 1
        if digits[index] < 36:
            return
        digits[index] = 0
    digits.insert(0, 1)


def to_twimg_size_url(media_url: str, size: str) -> str:
    """Rewrite a pbs.twimg.com image URL to request a specific named size.

    Handles the legacy ``<id>.jpg:large`` form, the extension form
    ``<id>.jpg`` and the query form ``<id>?format=jpg&name=small``. The format
    is preserved because requesting a different one (e.g. png for a jpg upload)
    returns 404. Any other URL, including pbs.twimg.com paths that don't use this
    scheme, is returned unchanged.
    """
    parsed = urlparse(media_url)
    if parsed.hostname != TWITTER_IMAGE_HOST:
        return media_url
    if not parsed.path.startswith(TWITTER_SIZED_IMAGE_PATH_PREFIXES):
        return media_url

    path = parsed.path.split(":", 1)[0]
    query = parse_qs(parsed.query)
    image_format = query.get("format", [None])[0]

    directory, _, filename = path.rpartition("/")
    stem, dot, extension = filename.rpartition(".")
    if dot:
        filename = stem
        image_format = image_format or extension

    if not image_format:
        return media_url

    new_query = urlencode({"format": image_format, "name": size})
    return f"https://{TWITTER_IMAGE_HOST}{directory}/{filename}?{new_query}"


def _syndication_token(post_id: str) -> str:
    """Port of the embed widget token: ((id / 1e15) * PI).toString(36) without 0s and dots.

    Matches V8's Number.prototype.toString(36) half-ulp stopping and rounding.
    """
    value = (int(post_id) / 1e15) * math.pi
    integer_part = int(value)
    fraction = value - integer_part
    delta = max(0.5 * (math.nextafter(value, math.inf) - value), math.ulp(0.0))

    digits: list[int] = []
    if integer_part == 0:
        digits.append(0)
    else:
        while integer_part:
            integer_part, remainder = divmod(integer_part, 36)
            digits.append(remainder)
        digits.reverse()

    while fraction > 0.0 and fraction >= delta:
        fraction *= 36
        delta *= 36
        digit = int(fraction)
        fraction -= digit
        if (fraction > 0.5 or (fraction == 0.5 and (digit & 1))) and fraction + delta > 1.0:
            digits.append(digit)
            _carry_base36(digits)
            break
        digits.append(digit)

    return "".join(_BASE36_DIGITS[digit] for digit in digits if digit != 0)


def _best_video_url(media: dict[str, Any]) -> str | None:
    video_info = media.get("video_info")
    variants = video_info.get("variants") if isinstance(video_info, dict) else None
    if not isinstance(variants, list):
        return None

    mp4_variants = [
        variant
        for variant in variants
        if isinstance(variant, dict)
        and variant.get("content_type") == "video/mp4"
        and _is_http_url(variant.get("url"))
    ]
    if not mp4_variants:
        return None

    best = max(
        mp4_variants,
        key=lambda variant: (
            variant["bitrate"]
            if isinstance(variant.get("bitrate"), int) and not isinstance(variant.get("bitrate"), bool)
            else 0
        ),
    )
    return best["url"]


def _parse_media(media_details: list[dict[str, Any]]) -> list[TwitterMedia]:
    media_items: list[TwitterMedia] = []
    for index, media in enumerate(media_details, start=1):
        media_type = media.get("type")
        preview_url = media.get("media_url_https")
        if not isinstance(media_type, str) or not _is_http_url(preview_url):
            continue

        if media_type == "photo":
            download_url = to_twimg_size_url(preview_url, "orig")
        elif media_type in {"video", "animated_gif"}:
            download_url = _best_video_url(media)
        else:
            continue

        if download_url is None:
            continue

        original_info = media.get("original_info")
        if not isinstance(original_info, dict):
            original_info = {}
        media_items.append(
            TwitterMedia(
                index=index,
                type=media_type,
                url=download_url,
                thumbnail_url=to_twimg_size_url(preview_url, "small"),
                width=_positive_int(original_info.get("width")),
                height=_positive_int(original_info.get("height")),
            )
        )

    return media_items


def _unavailable_message(post_id: str, post: dict[str, Any]) -> str:
    """Explain a tombstone, using Twitter's own reason (e.g. age restriction) when given."""
    login_hint = "BijutsuBase reads posts without logging in, so this one can't be imported."
    tombstone = post.get("tombstone")
    text = tombstone.get("text") if isinstance(tombstone, dict) else None
    reason = text.get("text") if isinstance(text, dict) else None
    if isinstance(reason, str) and reason.strip():
        return f"Post {post_id} is unavailable: {reason.strip()} {login_hint}"

    return (
        f"Post {post_id} is unavailable. It may be age-restricted, from a protected or "
        f"suspended account, or deleted. {login_hint}"
    )


async def resolve_twitter_post(
    source_url: str,
    client: httpx.AsyncClient,
) -> TwitterPost:
    """Fetch a post's metadata and return its media at the highest available quality."""
    post_id = get_twitter_post_id(source_url)
    if post_id is None:
        raise ValueError(f"Not a Twitter/X post URL: {source_url}")

    response = await client.get(
        SYNDICATION_URL,
        params={"id": post_id, "token": _syndication_token(post_id), "lang": "en"},
    )
    if response.status_code == 404:
        raise TwitterPostUnavailableError(
            f"Post {post_id} was not found. It may have been deleted or belong to a "
            "protected account, which can't be read without logging in."
        )
    if response.status_code == 429:
        raise TwitterApiError(
            f"Twitter is rate limiting requests while resolving post {post_id}; "
            "try again in a few minutes"
        )
    if response.status_code != 200:
        raise TwitterApiError(
            f"Twitter returned {response.status_code} while resolving post {post_id}"
        )

    try:
        post = response.json()
    except ValueError as error:
        raise TwitterApiError(f"Twitter returned invalid metadata for post {post_id}") from error

    if not isinstance(post, dict):
        raise TwitterApiError(f"Twitter returned invalid metadata for post {post_id}")

    # Deleted, suspended, or login-gated posts come back as tombstones
    if post.get("__typename") == "TweetTombstone" or not isinstance(post.get("user"), dict):
        raise TwitterPostUnavailableError(_unavailable_message(post_id, post))

    media_details = post.get("mediaDetails")
    if media_details is None:
        media_details = []
    if not isinstance(media_details, list) or not all(
        isinstance(media, dict) for media in media_details
    ):
        raise TwitterApiError(f"Twitter returned invalid media metadata for post {post_id}")

    media_items = _parse_media(media_details)
    if not media_items:
        raise TwitterPostUnavailableError(f"Post {post_id} has no downloadable media")

    user = post["user"]
    raw_screen_name = user.get("screen_name")
    raw_name = user.get("name")
    raw_text = post.get("text")
    if (
        (raw_screen_name is not None and not isinstance(raw_screen_name, str))
        or (raw_name is not None and not isinstance(raw_name, str))
        or (raw_text is not None and not isinstance(raw_text, str))
    ):
        raise TwitterApiError(f"Twitter returned invalid metadata for post {post_id}")

    screen_name = raw_screen_name or "i"
    return TwitterPost(
        id=post_id,
        url=f"https://x.com/{screen_name}/status/{post_id}",
        author_screen_name=screen_name,
        author_name=raw_name or screen_name,
        text=raw_text or "",
        media=media_items,
    )
