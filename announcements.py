"""Shabbat announcement broadcaster.

Broadcasts a voice reminder to Google Home speakers 5 minutes before
candle lighting or havdalah using pychromecast and gTTS.
"""

from __future__ import annotations

import os
import socket
import threading
import time
import collections.abc
import datetime
import typing

from absl import logging
import gtts
import pychromecast

REMINDER_MINUTES = 5
SPEAKER_NAME = "Kitchen display"
ANNOUNCEMENT_FILE = os.path.join("static", "announcement.mp3")
CHECK_INTERVAL_SECONDS = 30
DISCOVERY_CACHE_SECONDS = 5 * 60  # 5 minutes
CONNECT_PROBE_TIMEOUT_SECONDS = 1.5
CONNECT_PROBE_ATTEMPTS = 3
CONNECT_PROBE_BACKOFF_SECONDS = 0.5
CAST_WAIT_TIMEOUT_SECONDS = 15.0
MEDIA_ACTIVE_TIMEOUT_SECONDS = 15.0
CAST_DISCONNECT_TIMEOUT_SECONDS = 5.0
TTS_RETRIES = 2
TTS_RETRY_BACKOFF_SECONDS = 1.0
DINNER_BELL_TEXT = "Attention Kipper Family! Dinner is served in the kitchen."
DINNER_BELL_VOLUME_LEVEL = 0.7
MEDIA_STATUS_POLL_INTERVAL_SECONDS = 0.25
MEDIA_FINISH_TIMEOUT_SECONDS = 60.0
PREFERRED_SPEAKER_GROUP_NAME = "All Speakers"

# Track announced, flashed, seen, and missed events to avoid repeats and aid diagnostics.
_announced_events: set[str] = set()
_flashed_events: set[str] = set()
_seen_upcoming_events: set[str] = set()
_missed_events: set[str] = set()

# Cached discovery results: {"devices": [...], "cast_infos": {name: CastInfo}, "timestamp": float}
_discovery_cache: dict[str, typing.Any] = {"devices": None, "cast_infos": {}, "timestamp": 0.0}
_discovery_lock = threading.Lock()
_tts_lock = threading.Lock()


def _get_local_ip() -> str:
    """Get the local IP address of this machine."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def _format_time_for_speech(dt: datetime.datetime) -> str:
    """Format a datetime for spoken English, e.g. '7:34 PM'."""
    hour = dt.hour % 12 or 12
    minute = f"{dt.minute:02d}"
    ampm = "PM" if dt.hour >= 12 else "AM"
    return f"{hour}:{minute} {ampm}"


def _generate_tts(text: str) -> str:
    """Generate announcement audio and save to static file with retries."""
    attempts = TTS_RETRIES + 1
    last_exc: Exception | None = None
    with _tts_lock:
        for attempt in range(1, attempts + 1):
            try:
                tts = gtts.gTTS(text=text, lang="en")
                tts.save(ANNOUNCEMENT_FILE)
                logging.info("Generated TTS audio: %s", ANNOUNCEMENT_FILE)
                return ANNOUNCEMENT_FILE
            except Exception as exc:
                last_exc = exc
                if attempt < attempts:
                    logging.warning(
                        "TTS generation failed (%d/%d): %s", attempt, attempts, exc
                    )
                    time.sleep(TTS_RETRY_BACKOFF_SECONDS * attempt)

    if last_exc is None:
        raise RuntimeError("Unexpected: TTS generation failed without exception")
    raise last_exc


def _build_audio_url(filename: str, server_port: int) -> str:
    """Build a cache-busted HTTP URL for the generated announcement MP3."""
    local_ip = _get_local_ip()
    normalized = filename.lstrip("/")
    return f"http://{local_ip}:{server_port}/{normalized}?t={int(time.time())}"


def _invalidate_discovery_cache() -> None:
    """Expire the cached Chromecast discovery results so the next lookup rescans."""
    _discovery_cache["timestamp"] = 0.0


def discover_devices(timeout: int = 10, force_refresh: bool = False) -> list[dict[str, typing.Any]]:
    """Scan the network for all Chromecast devices and return info about each.

    Results are cached for DISCOVERY_CACHE_SECONDS to avoid repeated network scans.
    Empty scans are not cached so transient mDNS blips recover on the next attempt.
    Also caches the real CastInfo objects so we can connect without re-discovery.
    """
    with _discovery_lock:
        now_ts = time.time()
        cached_devices = _discovery_cache["devices"]
        if (
            not force_refresh
            and cached_devices
            and now_ts - _discovery_cache["timestamp"] < DISCOVERY_CACHE_SECONDS
        ):
            logging.info("Returning cached discovery results (%d devices)", len(cached_devices))
            return cached_devices

        logging.info(
            "Scanning for all Chromecast devices (timeout=%ds, force_refresh=%s)...",
            timeout,
            force_refresh,
        )
        zc = pychromecast.zeroconf.Zeroconf()  # type: ignore[attr-defined]
        browser = pychromecast.CastBrowser(  # type: ignore[attr-defined]
            pychromecast.SimpleCastListener(lambda uuid, name: None),  # type: ignore[attr-defined]
            zc,
        )
        devices: list[dict[str, typing.Any]] = []
        cast_infos: dict[str, typing.Any] = {}
        try:
            browser.start_discovery()
            time.sleep(timeout)
            for uuid, service in browser.devices.items():
                info = {
                    "name": service.friendly_name,
                    "model": service.model_name,
                    "host": str(service.host),
                    "port": service.port,
                    "uuid": str(uuid),
                    "cast_type": service.cast_type,
                }
                devices.append(info)
                if service.friendly_name:
                    cast_infos[service.friendly_name] = service
                logging.info(
                    "  Device: name='%s', model='%s', host=%s:%s, uuid=%s, type=%s",
                    info["name"], info["model"], info["host"], info["port"],
                    info["uuid"], info["cast_type"],
                )
            logging.info("Found %d device(s) on network", len(devices))
        finally:
            try:
                browser.stop_discovery()
            except Exception:
                logging.exception("Error stopping Chromecast discovery browser")
            try:
                zc.close()
            except Exception:
                logging.exception("Error closing Zeroconf instance")

        _discovery_cache["devices"] = devices
        _discovery_cache["cast_infos"] = cast_infos
        _discovery_cache["timestamp"] = time.time() if devices else 0.0
        return devices


def _resolve_speaker_cast_info(force_refresh: bool = False) -> pychromecast.CastInfo | None:  # type: ignore[name-defined]
    """Look up the CastInfo for SPEAKER_NAME, rescanning once if missing from cache."""
    cache_was_warm = (
        not force_refresh
        and bool(_discovery_cache["devices"])
        and time.time() - _discovery_cache["timestamp"] < DISCOVERY_CACHE_SECONDS
    )
    discover_devices(force_refresh=force_refresh)
    cast_info = _discovery_cache["cast_infos"].get(SPEAKER_NAME)

    if not cast_info and cache_was_warm:
        logging.warning(
            "Device '%s' not in cached discovery; forcing fresh mDNS scan...",
            SPEAKER_NAME,
        )
        discover_devices(force_refresh=True)
        cast_info = _discovery_cache["cast_infos"].get(SPEAKER_NAME)

    if cast_info:
        logging.info("Resolved '%s' -> %s:%s", SPEAKER_NAME, cast_info.host, cast_info.port)
    else:
        logging.error(
            "Device '%s' not found among %d discovered devices (available: %s)",
            SPEAKER_NAME,
            len(_discovery_cache["devices"] or []),
            sorted(_discovery_cache["cast_infos"].keys()),
        )
    return cast_info


def _wait_for_cast_ready(cast: typing.Any, timeout: float = CAST_WAIT_TIMEOUT_SECONDS) -> None:
    """Wait for a Chromecast connection to become ready within a bounded timeout."""
    try:
        cast.wait(timeout=timeout)
    except TypeError:
        cast.wait()
    if cast.status is None:
        raise TimeoutError(
            f"Timed out after {timeout:.0f}s waiting for Chromecast '{getattr(cast, 'name', 'unknown')}' status"
        )


def _safe_disconnect(cast: typing.Any) -> None:
    """Disconnect a Chromecast client with a bounded timeout, suppressing errors."""
    try:
        cast.disconnect(timeout=CAST_DISCONNECT_TIMEOUT_SECONDS)
    except TypeError:
        try:
            cast.disconnect()
        except Exception:
            logging.exception("Error disconnecting Chromecast")
    except Exception:
        logging.exception("Error disconnecting Chromecast")


def _play_on_device(
    cast: typing.Any,
    audio_url: str,
    target_host: str | None = None,
    target_port: int | None = None,
) -> None:
    """Play audio on an already-discovered Chromecast device."""
    resolved_host = target_host or getattr(cast.socket_client, "host", None)
    if resolved_host in (None, "", "unknown"):
        resolved_host = "unknown"
    resolved_port = target_port or getattr(cast.socket_client, "port", None)
    logging.info(
        "Casting to device: name='%s', model='%s', host=%s:%s, uuid=%s",
        cast.name, cast.model_name,
        resolved_host, resolved_port, cast.uuid,
    )
    _wait_for_cast_ready(cast)
    logging.info(
        "Device status: app_id=%s, display_name='%s', volume=%.2f, muted=%s",
        cast.status.app_id if cast.status else None,
        cast.status.display_name if cast.status else None,
        cast.status.volume_level if cast.status else -1,
        cast.status.volume_muted if cast.status else None,
    )
    mc = cast.media_controller
    logging.info("Playing media: %s", audio_url)
    mc.play_media(audio_url, "audio/mp3")
    try:
        mc.block_until_active(timeout=MEDIA_ACTIVE_TIMEOUT_SECONDS)
    except TypeError:
        mc.block_until_active()
    logging.info(
        "Media status: player_state=%s, content_id=%s",
        mc.status.player_state if mc.status else None,
        mc.status.content_id if mc.status else None,
    )


def _wait_for_media_to_finish(
    media_controller: typing.Any,
    timeout_seconds: float = MEDIA_FINISH_TIMEOUT_SECONDS,
) -> None:
    """Wait until the current media item is no longer actively playing."""
    deadline = time.monotonic() + timeout_seconds if timeout_seconds > 0 else None
    while True:
        update_status = getattr(media_controller, "update_status", None)
        if callable(update_status):
            try:
                update_status()
            except Exception:
                logging.exception("Failed to refresh media status while waiting for playback to finish")
                return

        status = getattr(media_controller, "status", None)
        player_state = getattr(status, "player_state", None)
        if player_state in (None, "UNKNOWN", "IDLE"):
            return

        if deadline is not None and time.monotonic() >= deadline:
            logging.warning(
                "Timed out waiting for media playback to finish (state=%s)",
                player_state,
            )
            return

        time.sleep(MEDIA_STATUS_POLL_INTERVAL_SECONDS)


def _is_tcp_reachable(
    host: str,
    port: int,
    timeout: float = CONNECT_PROBE_TIMEOUT_SECONDS,
    attempts: int = CONNECT_PROBE_ATTEMPTS,
) -> bool:
    """Fast reachability probe used to avoid long pychromecast retries."""
    for attempt in range(1, attempts + 1):
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError as exc:
            logging.warning(
                "TCP probe failed for %s:%s (%d/%d): %s",
                host,
                port,
                attempt,
                attempts,
                exc,
            )
            if attempt < attempts:
                time.sleep(CONNECT_PROBE_BACKOFF_SECONDS * attempt)
    return False


def _create_chromecast(cast_info: typing.Any) -> pychromecast.Chromecast:
    """Create a Chromecast client, preferring low-retry settings when supported."""
    try:
        return pychromecast.Chromecast(cast_info, tries=1, retry_wait=1.0)
    except TypeError:
        # Backward compatibility for pychromecast versions without these kwargs.
        return pychromecast.Chromecast(cast_info)


def _connect_by_cast_info(cast_info: typing.Any) -> pychromecast.Chromecast:
    """Connect to a Chromecast using a discovered CastInfo.

    Replaces MDNSServiceInfo services with a HostServiceInfo so the socket
    client connects directly by IP instead of trying mDNS resolution.
    """
    logging.info("Connecting to Chromecast '%s' at %s:%s...",
                 cast_info.friendly_name, cast_info.host, cast_info.port)
    if not _is_tcp_reachable(str(cast_info.host), int(cast_info.port)):
        raise OSError(f"Chromecast unreachable at {cast_info.host}:{cast_info.port}")
    host_service = pychromecast.HostServiceInfo(host=cast_info.host, port=cast_info.port)  # type: ignore[attr-defined]
    direct_info = pychromecast.CastInfo(  # type: ignore[attr-defined]
        services={host_service},
        uuid=cast_info.uuid,
        model_name=cast_info.model_name,
        friendly_name=cast_info.friendly_name,
        host=cast_info.host,
        port=cast_info.port,
        cast_type=cast_info.cast_type,
        manufacturer=cast_info.manufacturer,
    )
    return _create_chromecast(direct_info)


def _connect_by_host(host: str, port: int = 8009) -> pychromecast.Chromecast:
    """Connect to a Chromecast directly by IP (fallback for /api/test-announcement?host=)."""
    logging.info("Connecting directly to Chromecast at %s:%s...", host, port)
    if not _is_tcp_reachable(host, port):
        raise OSError(f"Chromecast unreachable at {host}:{port}")
    from uuid import UUID
    service = pychromecast.HostServiceInfo(host=host, port=port)  # type: ignore[attr-defined]
    cast_info = pychromecast.CastInfo(  # type: ignore[attr-defined]
        services={service},
        uuid=UUID(int=0),
        model_name=None,
        friendly_name=None,
        host=host,
        port=port,
        cast_type="cast",
        manufacturer=None,
    )
    return _create_chromecast(cast_info)


def _cast_to_speakers(audio_url: str) -> bool:
    """Cast an audio URL to the default speaker, retrying once with fresh discovery on failure."""
    for attempt in range(2):
        force_refresh = attempt > 0
        cast_info = _resolve_speaker_cast_info(force_refresh=force_refresh)
        if not cast_info:
            return False

        cast = None
        try:
            cast = _connect_by_cast_info(cast_info)
            _play_on_device(cast, audio_url, str(cast_info.host), int(cast_info.port))
            _wait_for_media_to_finish(cast.media_controller)
            logging.info("Announcement cast to '%s' (%s)", SPEAKER_NAME, cast_info.host)
            return True
        except Exception:
            logging.exception(
                "Failed to cast to '%s' (%s) on attempt %d/2",
                SPEAKER_NAME,
                cast_info.host,
                attempt + 1,
            )
            _invalidate_discovery_cache()
        finally:
            if cast:
                _safe_disconnect(cast)

    return False


def _cast_to_host(host: str, audio_url: str) -> bool:
    """Cast an audio URL to a specific Chromecast by IP address."""
    cast = None
    try:
        cast = _connect_by_host(host)
        _play_on_device(cast, audio_url, host, 8009)
        logging.info("Announcement cast to %s", host)
        return True
    except Exception:
        logging.exception("Failed to cast to %s", host)
        return False
    finally:
        if cast:
            _safe_disconnect(cast)


def _cast_to_all_speakers(audio_url: str) -> tuple[int, int]:
    """Cast an audio URL to a speaker group so all members play in sync."""
    discover_devices()
    group_infos = [
        cast_info
        for cast_info in _discovery_cache["cast_infos"].values()
        if str(getattr(cast_info, "cast_type", "")) == "group"
    ]

    if not group_infos:
        logging.warning("No speaker group devices found in cache; rescanning...")
        discover_devices(force_refresh=True)
        group_infos = [
            cast_info
            for cast_info in _discovery_cache["cast_infos"].values()
            if str(getattr(cast_info, "cast_type", "")) == "group"
        ]

    if not group_infos:
        logging.warning("No speaker group devices were discovered")
        return (0, 0)

    chosen_group: typing.Any | None = None
    if PREFERRED_SPEAKER_GROUP_NAME:
        chosen_group = next(
            (g for g in group_infos if g.friendly_name == PREFERRED_SPEAKER_GROUP_NAME),
            None,
        )
        if not chosen_group:
            logging.warning(
                "Preferred speaker group '%s' was not found; using first discovered group",
                PREFERRED_SPEAKER_GROUP_NAME,
            )

    if not chosen_group:
        chosen_group = sorted(group_infos, key=lambda g: (g.friendly_name or ""))[0]

    selected_group = typing.cast(typing.Any, chosen_group)

    cast = None
    previous_volume: float | None = None
    previous_muted: bool | None = None
    host = str(selected_group.host)
    port = int(selected_group.port)
    name = selected_group.friendly_name or host
    try:
        cast = _connect_by_cast_info(selected_group)
        _wait_for_cast_ready(cast)
        if cast.status:
            previous_volume = cast.status.volume_level
            previous_muted = cast.status.volume_muted

        if previous_muted:
            cast.set_volume_muted(False)
        cast.set_volume(DINNER_BELL_VOLUME_LEVEL)

        _play_on_device(cast, audio_url, host, port)
        _wait_for_media_to_finish(cast.media_controller)
        logging.info("Dinner bell cast to speaker group '%s' (%s:%s)", name, host, port)
        return (1, 1)
    except Exception:
        logging.exception("Failed dinner bell cast to speaker group '%s' (%s:%s)", name, host, port)
        _invalidate_discovery_cache()
        return (0, 1)
    finally:
        if cast:
            try:
                if previous_volume is not None:
                    cast.set_volume(previous_volume)
                if previous_muted is not None:
                    cast.set_volume_muted(previous_muted)
            except Exception:
                logging.exception("Failed to restore cast volume for dinner bell on '%s'", name)
            _safe_disconnect(cast)


def _broadcast(text: str, server_port: int) -> bool:
    """Generate TTS audio and cast it to the speaker group."""
    filename = _generate_tts(text)
    audio_url = _build_audio_url(filename, server_port)
    return _cast_to_speakers(audio_url)


def _warn_if_timezone_mismatch(event_time: datetime.datetime, event_key: str) -> None:
    """Log a warning if the host's local timezone offset differs from the Hebcal event."""
    if event_time.tzinfo is None:
        return
    event_offset = event_time.utcoffset()
    local_offset = datetime.datetime.now().astimezone().utcoffset()
    if event_offset is not None and local_offset is not None and event_offset != local_offset:
        logging.warning(
            "Timezone mismatch for %s: event offset is %s but system local offset is %s. "
            "Announcements may fire at the wrong time until the host timezone is configured.",
            event_key,
            event_offset,
            local_offset,
        )


def _trim_tracking_sets() -> None:
    """Prevent unbounded growth of per-event tracking sets."""
    for tracked in (_announced_events, _flashed_events, _seen_upcoming_events, _missed_events):
        if len(tracked) > 50:
            tracked.clear()


def _check_and_announce(
    get_now_fn: collections.abc.Callable[[], datetime.datetime],
    get_events_fn: collections.abc.Callable[[datetime.datetime, datetime.datetime], list[dict[str, typing.Any]]],
    server_port: int,
) -> None:
    """Check whether an event is ~5 min away and broadcast if so."""
    now = get_now_fn()
    events = get_events_fn(now, now)
    naive_now = now.replace(tzinfo=None) if now.tzinfo else now

    for event in events:
        if not (event["is_candle_lighting"] or event["is_havdalah"]):
            continue

        raw_event_time = event["parsed_date"]
        event_time = raw_event_time.replace(tzinfo=None) if raw_event_time.tzinfo else raw_event_time
        delta_seconds = (event_time - naive_now).total_seconds()
        event_key = event["date"]
        label = "Candle Lighting" if event["is_candle_lighting"] else "Havdalah"
        time_str = _format_time_for_speech(event_time)

        if delta_seconds > 0 and event_key not in _seen_upcoming_events:
            _seen_upcoming_events.add(event_key)
            logging.info(
                "Scheduled %s announcement for %s (event at %s, in %.1f min; window starts at T-%d min)",
                label,
                event_key,
                time_str,
                delta_seconds / 60.0,
                REMINDER_MINUTES,
            )
            _warn_if_timezone_mismatch(raw_event_time, event_key)

        if (
            delta_seconds <= 0
            and event_key in _seen_upcoming_events
            and event_key not in _announced_events
            and event_key not in _missed_events
        ):
            _missed_events.add(event_key)
            logging.error(
                "Missed %s announcement for %s (%s): event time passed without a successful broadcast",
                label,
                event_key,
                time_str,
            )

        # Announce when we first enter the 5-minute window.
        window = REMINDER_MINUTES * 60 + CHECK_INTERVAL_SECONDS
        if 0 < delta_seconds <= window and event_key not in _announced_events:
            text = (
                f"Attention Kipper Family! Attention Kipper Family! "
                f"{label} is in {REMINDER_MINUTES} minutes, at {time_str}. "
                f"Please prepare accordingly. "
                f"This is an automated announcement from the front door display. "
                f"Again, {label} is at {time_str}."
            )
            logging.info("Broadcasting %s reminder (%.0fs before event): %s", label, delta_seconds, text)
            if _broadcast(text, server_port):
                _announced_events.add(event_key)
            else:
                logging.warning(
                    "Broadcast attempt for %s (%s) failed with %.0fs remaining in window; will retry",
                    label,
                    event_key,
                    delta_seconds,
                )

            if event["is_candle_lighting"] and event_key not in _flashed_events:
                _flashed_events.add(event_key)
                try:
                    import lutron
                    lutron.flash_lights_for_shabbat_reminder()
                except Exception:
                    logging.exception("Failed to flash lights for Shabbat reminder")

    _trim_tracking_sets()


def _announcement_loop(
    get_now_fn: collections.abc.Callable[[], datetime.datetime],
    get_events_fn: collections.abc.Callable[[datetime.datetime, datetime.datetime], list[dict[str, typing.Any]]],
    server_port: int,
) -> None:
    """Background loop: periodically check for upcoming events."""
    time.sleep(10)
    while True:
        try:
            _check_and_announce(get_now_fn, get_events_fn, server_port)
        except Exception:
            logging.exception("Error in announcement loop")
        time.sleep(CHECK_INTERVAL_SECONDS)


def send_test(server_port: int, text: str = "This is a test announcement from the front door display.", host: str | None = None) -> bool:
    """Send a one-off test announcement.

    If *host* is given, cast directly to that IP instead of the speaker group.
    """
    filename = _generate_tts(text)
    audio_url = _build_audio_url(filename, server_port)
    if host:
        return _cast_to_host(host, audio_url)
    return _cast_to_speakers(audio_url)


def send_dinner_bell(server_port: int, text: str = DINNER_BELL_TEXT) -> tuple[int, int]:
    """Broadcast a dinner bell announcement to a discovered speaker group."""
    filename = _generate_tts(text)
    audio_url = _build_audio_url(filename, server_port)
    return _cast_to_all_speakers(audio_url)


def start_announcement_loop(
    get_now_fn: collections.abc.Callable[[], datetime.datetime],
    get_events_fn: collections.abc.Callable[[datetime.datetime, datetime.datetime], list[dict[str, typing.Any]]],
    server_port: int,
) -> None:
    """Launch the announcement background thread."""
    thread = threading.Thread(
        target=_announcement_loop,
        args=(get_now_fn, get_events_fn, server_port),
        daemon=True,
    )
    thread.start()
    logging.info("Announcement loop started (checking every %ds)", CHECK_INTERVAL_SECONDS)
