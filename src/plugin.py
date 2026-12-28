import asyncio
import dataclasses
import itertools
import json
import pathlib
import platform
import re
import subprocess
import sys
import time
import webbrowser
import logging
import datetime
import base64
import hmac
import hashlib
import os
from collections.abc import Callable, Iterable, AsyncIterator
from functools import partial
from typing import Any, AsyncGenerator, NamedTuple, NewType, cast

from urllib.parse import urlparse, parse_qs

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Add the bundled modules directory to sys.path.
def _resolve_modules_dir() -> str:
    base_dir = os.path.dirname(os.path.abspath(__file__))
    for candidate in ("modules", "Modules"):
        candidate_path = os.path.join(base_dir, candidate)
        if os.path.isdir(candidate_path):
            return candidate_path
    try:
        for entry in os.listdir(base_dir):
            if entry.lower() == "modules":
                candidate_path = os.path.join(base_dir, entry)
                if os.path.isdir(candidate_path):
                    return candidate_path
    except OSError:
        pass
    return os.path.join(base_dir, "modules")


def _normalized_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


_modules_dir = _resolve_modules_dir()
if os.path.isdir(_modules_dir):
    _resolved_modules_dir = os.path.abspath(_modules_dir)
    _normalized_sys_path = {_normalized_path(p) for p in sys.path}
    if _normalized_path(_resolved_modules_dir) not in _normalized_sys_path:
        sys.path.insert(0, _resolved_modules_dir)

LOCAL_GAMES_CACHE_VALID_PERIOD = 15
IS_WINDOWS = platform.system().lower() == "windows"
OFFERS_FETCH_BATCH_SIZE = 16
FRIENDS_IMPORT_RETRY_DELAYS = (0, 1.5, 3)

from galaxy.api.consts import Feature, LicenseType, Platform
from galaxy.api.errors import AccessDenied, AuthenticationRequired, BackendError, UnknownBackendResponse, UnknownError
from galaxy.api.plugin import create_and_run_plugin, Plugin
from galaxy.api.types import (
    Achievement, Authentication, UserInfo, UserPresence, PresenceState, Game, GameTime, LicenseInfo, LocalGame,
    NextStep, Subscription, SubscriptionGame
)

from backend import (
    MasterTitleId, OfferId, EABackendClient, Timestamp, AchievementSet, Json, GameSlug,
    is_extra_content, normalize_last_played_time,
)
from http_client import AuthenticatedHttpClient
from ea_device_sign import build_device_token, decode_jwt_user
from lgames_manifests import find_installation, folder_size, get_install_check, local_game_status, update_local_games
from uri_scheme_handler import is_uri_handler_installed
from version import __version__

# Fallback RTM client used when presence updates are unavailable.
class RtmClient:
    def __init__(self, *args, **kwargs):
        pass
    def start(self, *args, **kwargs):
        pass
    async def stop(self, *args, **kwargs):
        pass

LOGIN_JS = {
    ".*" + re.escape(r"juno/login?execution") + ".*": [
        'document.getElementById("rememberMe").checked = true;'
    ]
}

MultiplayerId = NewType("MultiplayerId", str)
GameId = NewType("GameId", str)

class AchievementsImportContext(NamedTuple):
    owned_games: dict[OfferId, AchievementSet]
    achievements: dict[AchievementSet, list[Achievement]]


class GameLibrarySettingsContext(NamedTuple):
    favorite: set[OfferId]
    hidden: set[OfferId]


class AuthenticationManager:
    def __init__(self, http_client: AuthenticatedHttpClient, backend_client: EABackendClient):
        self.http_client = http_client
        self.backend_client = backend_client
        self._user_id: str | None = None
        self._persona_id: str | None = None

    @property
    def user_id(self) -> str | None:
        return self._user_id

    @property
    def persona_id(self) -> str | None:
        return self._persona_id

    def is_authenticated(self) -> bool:
        return self.http_client.is_authenticated()

    def check_authenticated(self):
        if not self.is_authenticated():
            raise AuthenticationRequired("User not authenticated")

    async def begin_auth_flow(self) -> NextStep:
        import datetime, base64, hmac, hashlib
        from urllib.parse import quote

        try:
            # Queries the hardware through PowerShell, which takes seconds.
            pc_sign = await asyncio.get_running_loop().run_in_executor(None, build_device_token)
        except Exception as e:
            logger.error("Failed to generate PC sign: %s", e)
            pc_sign = ""

        if not pc_sign:
            try:
                ts = datetime.datetime.now(datetime.timezone.utc)
                ts_str = f"{ts.year}-{ts.month}-{ts.day} {ts.hour}:{ts.minute}:{ts.second}:{ts.microsecond // 1000}"
                fallback_dict = {
                    "av": "v1", "bsn": "None", "gid": 0, "hsn": "None",
                    "mac": "$000000000000", "mid": "14695981039346656037",
                    "msn": "None", "sv": "v1", "ts": ts_str
                }
                payload_json = json.dumps(fallback_dict, separators=(",", ":"))
                payload = base64.urlsafe_b64encode(payload_json.encode("utf-8")).rstrip(b"=").decode("ascii")
                sig = hmac.new(b"ISa3dpGOc8wW7Adn4auACSQmaccrOyR2", payload.encode("ascii"), hashlib.sha256).digest()
                sig_b64 = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
                pc_sign = f"{payload}.{sig_b64}"
            except Exception:
                pass

        redirect_uri = quote("qrc:///html/login_successful.html", safe="")

        params = {
            "window_title": "Login to EA Desktop",
            "window_width": 495 if IS_WINDOWS else 480,
            "window_height": 850 if IS_WINDOWS else 825,
            "start_uri": (
                f"https://accounts.ea.com/connect/auth"
                f"?response_type=code&client_id=JUNO_PC_CLIENT"
                f"&pc_sign={pc_sign}&display=junoClient/login&locale=en_US"
                f"&redirect_uri={redirect_uri}"
            ),
            "end_uri_regex": r"qrc:/+html/login_successful\.html.*"
        }
        return NextStep("web_session", params, js=LOGIN_JS)

    async def authenticate_with_code(self, code: str) -> tuple[str, str, str]:
        if not code:
            raise AuthenticationRequired("No authorization code provided")
        await self.http_client._exchange_auth_code_for_token(code)
        return await self.get_identity()


    async def get_identity(self) -> tuple[str, str, str]:
        token = getattr(self.http_client, "_access_token", None)
        if token:
            user_id, persona_id, user_name = decode_jwt_user(token)
            if user_id and persona_id and user_name:
                self._user_id, self._persona_id = user_id, persona_id
                logger.info("Identity obtained from JWT")
                return user_id, persona_id, user_name

        self._user_id, self._persona_id, user_name = await self.backend_client.get_identity()
        logger.info("Identity obtained from backend")
        return self._user_id, self._persona_id, user_name


class CacheManager:
    def __init__(self, plugin_instance):
        self.plugin = plugin_instance
        self._game_time_cache: dict[OfferId, GameTime] = {}
        self._offer_id_cache: dict[OfferId, Json] = {}
        self.owned_game_ids: set[str] | None = None
        # Offers received from EA since the plugin started; the rest come from the previous session.
        self.fresh_offers: set[OfferId] = set()

    @property
    def game_time_cache(self) -> dict[OfferId, GameTime]:
        return self._game_time_cache

    @game_time_cache.setter
    def game_time_cache(self, value: dict[OfferId, GameTime]):
        self._game_time_cache = value

    @property
    def offer_id_cache(self) -> dict[OfferId, Json]:
        return self._offer_id_cache

    @offer_id_cache.setter
    def offer_id_cache(self, value: dict[OfferId, Json]):
        self._offer_id_cache = value

    def cache_offers(self, offers: dict[OfferId, Json]):
        self._offer_id_cache.update(offers)


class LocalGameManager:
    def __init__(self, cache_manager: CacheManager):
        self.cache_manager = cache_manager
        self._local_games: list[LocalGame] = []
        self._local_games_last_update = 0
        self._local_games_update_in_progress = False
        self.scan_lock = asyncio.Lock()

    def update_local_games(self):
        return update_local_games(self)

    def get_local_game_status(self):
        return local_game_status(self)

    @property
    def _offer_id_cache(self):
        return self.cache_manager.offer_id_cache

    def should_update_cache(self) -> bool:
        return (
            not self._local_games_update_in_progress
            and time.time() - self._local_games_last_update >= LOCAL_GAMES_CACHE_VALID_PERIOD
        )


# Set to True to list the games of the store's subscription service (needs a restart of Galaxy).
# Galaxy sends an empty update to GOG after every check of an inactive subscription. GOG does not answer it, which
# blocks the synchronization of all platforms for about five minutes each time.
REPORT_SUBSCRIPTIONS = False


class OriginPlugin(Plugin):
    @property
    def features(self):
        features = super().features
        if not REPORT_SUBSCRIPTIONS:
            features = [f for f in features if f not in (Feature.ImportSubscriptions, Feature.ImportSubscriptionGames)]
        return features

    def __init__(self, reader, writer, token):
        super().__init__(Platform.Origin, __version__, reader, writer, token)

        self._authenticating = False
        self._http_client = AuthenticatedHttpClient()
        self._http_client.set_auth_lost_callback(self._on_auth_lost)
        self._http_client.set_cookies_updated_callback(self._update_stored_cookies)
        self._http_client.set_save_lats_callback(self._save_lats)
        self._http_client.set_save_tokens_callback(self._store_tokens)

        self._backend_client = EABackendClient(self._http_client)
        self._presence_manager = RtmClient(
            access_token_provider=lambda: getattr(self._http_client, "_access_token", None),
            on_presence_update=cast(Callable[[str, dict[Any, Any]], None], self.update_user_presence),
        )

        self._auth_manager = AuthenticationManager(self._http_client, self._backend_client)
        self._cache_manager = CacheManager(self)
        self._local_game_manager = LocalGameManager(self._cache_manager)

        self._persistent_cache_updated = False
        self._last_offers_prefetch = 0
        self._prefetch_task: asyncio.Task | None = None
        self._friends_cache: list[UserInfo] = []

    def _on_auth_lost(self):
        # While authenticating, the answer to Galaxy is the login window itself.
        if not self._authenticating:
            self.lost_authentication()

    def _schedule_offers_prefetch(self):
        if self._prefetch_task is None or self._prefetch_task.done():
            self._prefetch_task = asyncio.create_task(self._prefetch_offers_background())
            logger.debug("Scheduled offers background prefetch")
        else:
            logger.debug("Offers prefetch already scheduled, skipping duplicate")

    async def _prefetch_offers_background(self):
        now = int(time.time())
        if now - self._last_offers_prefetch < 60:
            return
        if not self._auth_manager.is_authenticated():
            return
        self._last_offers_prefetch = now

        await asyncio.sleep(2)
        try:
            entitlements = await self._backend_client.get_entitlements()
            offer_ids = [OfferId(e["id"]) for e in entitlements if e.get("id")]
            if offer_ids:
                await self._get_offers(offer_ids)
        except Exception as e:
            logger.debug("Background offers prefetch failed: %s", e)

    @property
    def _game_time_cache(self) -> dict[OfferId, GameTime]:
        return self._cache_manager.game_time_cache

    @_game_time_cache.setter
    def _game_time_cache(self, value: dict[OfferId, GameTime]):
        self._cache_manager.game_time_cache = value

    @property
    def _offer_id_cache(self) -> dict[OfferId, Json]:
        return self._cache_manager.offer_id_cache

    @_offer_id_cache.setter
    def _offer_id_cache(self, value: dict[OfferId, Json]):
        self._cache_manager.offer_id_cache = value

    def _check_authenticated(self):
        self._auth_manager.check_authenticated()

    async def shutdown(self):
        if self._presence_manager:
            await self._presence_manager.stop()
        await self._http_client.close()

    def tick(self):
        self.handle_local_game_update_notifications()

    async def authenticate(self, stored_credentials=None):
        if not stored_credentials:
            logger.info("Starting new authentication flow")
            return await self._auth_manager.begin_auth_flow()

        cookies = stored_credentials.get("cookies")
        if cookies and isinstance(cookies, dict):
            self._http_client._cookie_jar.update_cookies(cookies)

        access_token = stored_credentials.get("access_token")
        refresh_token = stored_credentials.get("refresh_token")
        if access_token:
            self._http_client._access_token = access_token
        if refresh_token:
            self._http_client._refresh_token = refresh_token

        if access_token or refresh_token:
            self._authenticating = True
            try:
                if not self._http_client.is_access_token_valid():
                    await self._http_client._refresh_access_token(refresh_token)
                return await self._finish_authentication()
            except (AccessDenied, AuthenticationRequired) as e:
                # Any other error (no network, EA is down) goes to Galaxy, which keeps the session and retries.
                logger.info("The stored session is no longer valid: %s", repr(e))
            finally:
                self._authenticating = False

        logger.info("Starting new authentication flow")
        return await self._auth_manager.begin_auth_flow()

    async def _finish_authentication(self) -> Authentication:
        user_id, _, user_name = await self._auth_manager.get_identity()
        if self.persistent_cache.get("owner") not in (None, user_id):
            self._cache_manager.owned_game_ids = None
            self._offer_id_cache = {}
            self._game_time_cache = {}
        self.persistent_cache["owner"] = user_id
        self._schedule_offers_prefetch()
        return Authentication(user_id, user_name)

    def _store_tokens(self, access_token, refresh_token):
        try:
            current = self.persistent_cache.get("credentials", {})
            if isinstance(current, str):
                try:
                    current = json.loads(current)
                except (json.JSONDecodeError, TypeError):
                    current = {}

            if current.get("access_token") == access_token and current.get("refresh_token") == refresh_token:
                logger.debug("Tokens unchanged, skipping store_credentials call")
                return

            credentials = current | {"access_token": access_token, "refresh_token": refresh_token}
            if pending := getattr(self, "_pending_cookies", None):
                credentials["cookies"] = pending

            logger.debug("Storing updated tokens and cookies")
            self.store_credentials(credentials)
            self.__dict__.pop("_pending_cookies", None)
        except Exception:
            logger.exception("Failed to store tokens")

    async def pass_login_credentials(self, step, credentials, cookies):
        logger.debug("Web process succeeded, passing credentials to plugin.")

        parsed_uri = urlparse(credentials["end_uri"])
        if not parsed_uri.query:
            raise AuthenticationRequired("Failed to extract query parameters from callback URL")

        params = parse_qs(parsed_uri.query)
        code = params.get("code", [None])[0]
        if not code:
            error = params.get("error_description", params.get("error", ["unknown error"]))[0]
            logger.error("EA login callback did not contain a code: %s", error)
            raise AuthenticationRequired(f"Login failed: {error}")

        await self._http_client._exchange_auth_code_for_token(code)
        return await self._finish_authentication()

    def _save_caches(self):
        """Lets the next start show installed games and launch them before EA answers."""
        owned = self._cache_manager.owned_game_ids
        self.persistent_cache["offers"] = json.dumps(self._offer_id_cache)
        self.persistent_cache["game_time"] = json.dumps({k: dataclasses.asdict(v) for k, v in self._game_time_cache.items()})
        self.persistent_cache["owned_games"] = json.dumps(sorted(owned) if owned is not None else None)
        self.push_cache()

    @staticmethod
    def _offer_id_from_game_id(game_id: str) -> OfferId:
        return OfferId(game_id.split("@")[0])

    async def _get_offers(self, offer_ids: Iterable[OfferId]) -> dict[OfferId, Json]:
        offers: dict[OfferId, Json] = {}
        missing: list[OfferId] = []

        fresh = self._cache_manager.fresh_offers

        for oid in offer_ids:
            cached = self._offer_id_cache.get(oid)
            if cached and oid in fresh:
                offers[oid] = cached
            else:
                missing.append(oid)

        if not missing:
            return offers

        unique_missing: list[OfferId] = list(dict.fromkeys(missing))

        async def fetch_with_retry(chunk: list[OfferId]) -> dict[OfferId, Json]:
            if not chunk:
                return {}
            try:
                result = await self._backend_client.get_offers([str(oid) for oid in chunk])
                logger.info("fetch_batch: got %d offers for chunk of %d", len(result), len(chunk))
                return {OfferId(k): v for k, v in result.items()}
            except Exception as e:
                if len(chunk) == 1:
                    logger.error("Failed to fetch offer %s: %s", chunk[0], e)
                    return {}
                midpoint = len(chunk) // 2
                logger.warning("Offers batch of %d failed, retrying in smaller chunks", len(chunk))
                first = await fetch_with_retry(chunk[:midpoint])
                second = await fetch_with_retry(chunk[midpoint:])
                return first | second

        for start in range(0, len(unique_missing), OFFERS_FETCH_BATCH_SIZE):
            chunk = unique_missing[start:start + OFFERS_FETCH_BATCH_SIZE]
            batch = await fetch_with_retry(chunk)
            for key, offer in batch.items():
                if not isinstance(offer, dict):
                    continue
                oid = OfferId(offer.get("offerId") or key)
                offers[oid] = offer
                fresh.add(oid)
                self._offer_id_cache[oid] = offer

        # EA did not answer for these: what is known from the previous session is better than nothing.
        for oid in unique_missing:
            if oid not in offers and (cached := self._offer_id_cache.get(oid)):
                offers[oid] = cached

        return offers

    @staticmethod
    def _entitlement_key(e: dict) -> tuple[bool, str, str]:
        product = e.get("product") or {}
        date = (product.get("gameProductUser") or {}).get("initialEntitlementDate") or "9999"
        return (not product.get("downloadable"), str(date), str(e.get("id")))

    async def get_owned_games(self) -> list[Game]:
        self._check_authenticated()

        entitlements = await self._backend_client.get_entitlements()
        logger.info("Fetched %d entitlements for user %s", len(entitlements), self._auth_manager.user_id)

        offer_ids = [OfferId(e["id"]) for e in entitlements if e.get("id")]
        offers = await self._get_offers(offer_ids)
        logger.info("_get_offers returned %d offers for %d offer IDs", len(offers), len(offer_ids))

        games: list[Game] = []
        seen_names = set()

        # Sorted, so that the same copy represents a game with several entitlements on every import.
        for e in sorted(entitlements, key=self._entitlement_key):
            if not (offer_id := e.get("id")):
                continue
            product = e.get("product") or {}
            offer = offers.get(offer_id)
            if offer is None:
                content_type = (product.get("baseItem") or {}).get("gameType")
                if offer_id in self._backend_client.extra_content_ids or is_extra_content(content_type) or not product.get("name"):
                    continue
                # Not marked as fresh, so the complete offer is requested again next time.
                offer = self._offer_id_cache[OfferId(offer_id)] = {
                    "offerId": offer_id,
                    "displayName": product["name"].strip(),
                    "gameSlug": product.get("gameSlug"),
                    "game_product": product,
                }
            display_name = (offer.get("displayName") or product.get("name") or "").strip()
            norm_name = display_name.lower().replace("™", "").replace("®", "").strip()
            if not display_name or norm_name in seen_names:
                continue
            seen_names.add(norm_name)
            games.append(Game(GameId(offer_id), display_name, None, LicenseInfo(LicenseType.SinglePurchase, None)))

        logger.info("get_owned_games returning %d games", len(games))
        self._cache_manager.owned_game_ids = {game.game_id for game in games}
        self._local_game_manager._local_games_last_update = 0
        self._save_caches()
        return games

    async def prepare_achievements_context(self, game_ids: list[str]) -> AchievementsImportContext:
        self._check_authenticated()

        if self._auth_manager.persona_id is None:
            logger.error("Persona ID is None, user might not be properly authenticated")
            raise AuthenticationRequired("User not properly authenticated")

        offer_ids = [self._offer_id_from_game_id(game_id) for game_id in game_ids]
        try:
            await self._get_offers(offer_ids)
        except Exception as e:
            logger.exception("Failed to fetch offers in batch: %s", repr(e))

        offer_sets: dict[OfferId, AchievementSet] = {}
        for offer_id in offer_ids:
            ach_set = (self._offer_id_cache.get(offer_id) or {}).get("achievementSetOverride")
            if ach_set:
                offer_sets[offer_id] = AchievementSet(str(ach_set))

        unique_sets = list(dict.fromkeys(offer_sets.values()))
        persona_id = self._auth_manager.persona_id
        results = await asyncio.gather(
            *(self._backend_client.get_achievements([a], persona_id) for a in unique_sets),
            return_exceptions=True
        )

        achievements: dict[AchievementSet, list[Achievement]] = {}
        for ach_set, result in zip(unique_sets, results):
            if isinstance(result, BaseException):
                logger.error("Failed to fetch achievement set %s: %s", ach_set, repr(result))
                continue
            achievements[ach_set] = result[1] or []

        return AchievementsImportContext(owned_games=offer_sets, achievements=achievements)

    async def get_unlocked_achievements(self, game_id: str, context: AchievementsImportContext) -> list[Achievement]:
        offer_id = self._offer_id_from_game_id(game_id)
        if offer_id not in self._offer_id_cache:
            raise UnknownBackendResponse()
        ach_set = context.owned_games.get(offer_id)
        if ach_set is None:
            return []
        if ach_set not in context.achievements:
            # An empty list would tell Galaxy that nothing is unlocked.
            raise BackendError()
        return context.achievements[ach_set]

    async def get_subscriptions(self) -> list[Subscription]:
        self._check_authenticated()
        return await self._backend_client.get_user_subscriptions()

    async def prepare_subscription_games_context(self, subscription_names: list[str]) -> dict[str, str]:
        self._check_authenticated()
        return {"EA Play": "standard", "EA Play Pro": "premium"}

    async def get_subscription_games(
        self, subscription_name: str, context: dict[str, str]
    ) -> AsyncIterator[list[SubscriptionGame]]:
        try:
            tier = context[subscription_name]
        except KeyError:
            raise UnknownError(f"Unknown subscription name {subscription_name}!")

        games = await self._backend_client.get_subscription_games_for_tier(tier)

        async def result_page() -> AsyncIterator[list[SubscriptionGame]]:
            yield games

        return result_page()

    async def _get_game_times_for_master_title(
        self, game_id: GameId, game_slug: GameSlug, lastplayed_time: Timestamp | None
    ) -> GameTime:
        def get_cached(_game_id: GameId, _lastplayed_time: Timestamp | None) -> GameTime | None:
            if normalize_last_played_time(_lastplayed_time) is None:
                return None
            offer_id = self._offer_id_from_game_id(_game_id)
            cached = self._game_time_cache.get(offer_id)
            if cached is None or normalize_last_played_time(cached.last_played_time) is None:
                return None
            # The subscription and the purchased copy share the entry, but not the id.
            return dataclasses.replace(cached, game_id=_game_id) if _lastplayed_time <= cached.last_played_time else None

        if cached := get_cached(game_id, lastplayed_time):
            return cached

        total_play_time, last_played_time = await self._backend_client.get_game_time(game_slug)
        game_time = GameTime(game_id, total_play_time, normalize_last_played_time(last_played_time))
        self._game_time_cache[self._offer_id_from_game_id(game_id)] = game_time
        self._persistent_cache_updated = True
        return game_time

    async def prepare_game_times_context(self, game_ids: list[str]) -> dict[GameSlug, Timestamp]:
        offer_ids = [self._offer_id_from_game_id(gid) for gid in game_ids]
        try:
            await self._get_offers(offer_ids)
        except Exception as e:
            logger.exception("Failed to fetch offers in batch: %s", repr(e))

        game_slugs = [
            GameSlug(slug) for slug in dict.fromkeys(
                (self._offer_id_cache.get(oid) or {}).get("gameSlug") for oid in offer_ids
            ) if slug
        ]

        try:
            last_played = await self._backend_client.get_lastplayed_games(game_slugs)
        except Exception as e:
            logger.exception("Failed to get last played games: %s", repr(e))
            last_played = {}

        normalized_last_played: dict[GameSlug, Timestamp] = {}
        for slug, timestamp in (last_played or {}).items():
            normalized_last_played[GameSlug(str(slug))] = timestamp

        return normalized_last_played

    async def get_game_time(self, game_id: str, context: dict[GameSlug, Timestamp]) -> GameTime:
        offer_id = self._offer_id_from_game_id(game_id)
        try:
            offer = self._offer_id_cache.get(offer_id)
            if offer is None:
                fetched = await self._backend_client.get_offers([offer_id])
                if isinstance(fetched, dict):
                    self._offer_id_cache.update({OfferId(k): v for k, v in fetched.items()})
                offer = self._offer_id_cache.get(offer_id)
                if offer is None:
                    logger.error("Offer %s not found after fetch", offer_id)
                    raise UnknownBackendResponse()

            if not (slug_val := offer.get("gameSlug") or offer.get("game_product", {}).get("gameSlug")):
                logger.error("Missing gameSlug for offer %s", offer_id)
                raise UnknownBackendResponse()

            return await self._get_game_times_for_master_title(
                GameId(game_id), GameSlug(slug_val), context.get(GameSlug(slug_val))
            )
        except KeyError as e:
            logger.exception("Failed to import game times %s", repr(e))
            raise UnknownBackendResponse()

    def game_times_import_complete(self):
        if self._persistent_cache_updated:
            self._save_caches()
            self._persistent_cache_updated = False

    async def get_friends(self) -> list[UserInfo]:
        self._check_authenticated()
        last_error: Exception | None = None
        cached_friends = list(self._friends_cache)

        for attempt, delay in enumerate(FRIENDS_IMPORT_RETRY_DELAYS):
            if delay:
                await asyncio.sleep(delay)

            try:
                friends = await self._backend_client.get_friends()
            except (BackendError, UnknownBackendResponse) as error:
                last_error = error
                if cached_friends:
                    logger.warning("Friends import failed, returning cached EA friend snapshot: %s", repr(error))
                    return cached_friends
                if attempt < len(FRIENDS_IMPORT_RETRY_DELAYS) - 1:
                    logger.info("EA friend snapshot unavailable during startup, retrying import")
                    continue
                raise

            friend_list = [
                UserInfo(user_id=str(uid), user_name=str(uname), avatar_url=url)
                for uid, (uname, url) in friends.items()
            ]

            if friend_list:
                if cached_friends and len(friend_list) + 5 < len(cached_friends):
                    logger.warning(
                        "EA friend snapshot shrank from %d to %d during startup, keeping cached list",
                        len(cached_friends),
                        len(friend_list),
                    )
                    return cached_friends
                self._friends_cache = friend_list
                return friend_list

            if cached_friends:
                logger.warning("EA friend snapshot was empty, returning cached friend list")
                return cached_friends

            if attempt < len(FRIENDS_IMPORT_RETRY_DELAYS) - 1:
                logger.info("EA friend snapshot was empty, retrying import")

        if last_error is not None:
            raise last_error
        return []

    def _open_uri(self, uri: str):
        logger.info("Opening %s", uri)
        webbrowser.open(uri)

    async def _launch_id(self, game_id: str) -> str:
        offer_id = self._offer_id_from_game_id(game_id)
        offer = self._offer_id_cache.get(offer_id)
        if offer is None and self._auth_manager.is_authenticated():
            offer = (await self._get_offers([offer_id])).get(offer_id)
        if offer is None:
            logger.error("Offer %s is unknown", offer_id)
            raise UnknownError()
        # The EA app accepts both ids; some offers have no content id.
        return offer.get("contentId") or offer_id

    async def launch_game(self, game_id: str):
        if is_uri_handler_installed("origin2"):
            uri = f"origin2://game/launch?offerIds={await self._launch_id(game_id)}"
        else:
            uri = "https://www.ea.com/ea-app"
        self._open_uri(uri)

    async def install_game(self, game_id: str):
        async def get_subscription_game_store_uri(offer_id: OfferId) -> str:
            try:
                offers = await self._backend_client.get_offers([offer_id])
                if offers and offer_id in offers:
                    return f"https://www.ea.com/games/{offers[offer_id]['gdpPath']}"
            except (KeyError, UnknownError, BackendError, UnknownBackendResponse):
                pass
            return "https://www.ea.com/ea-play/games"

        offer_id = self._offer_id_from_game_id(game_id)
        if game_id.endswith("subscription") and offer_id not in self._offer_id_cache:
            uri = await get_subscription_game_store_uri(offer_id)
        elif is_uri_handler_installed("origin2"):
            # The EA app has no download command: "autoDownload" was only known to Origin, and launching
            # a game that is not installed shows an error. This opens the page with the download button.
            uri = f"origin2://library/open?offerIds={offer_id}"
        else:
            uri = "https://www.ea.com/ea-app"

        self._open_uri(uri)

    if IS_WINDOWS:
        async def uninstall_game(self, game_id: str):
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, partial(subprocess.run, ["control", "appwiz.cpl"]))

    async def shutdown_platform_client(self) -> None:
        self._open_uri("origin2://quit")

    def _store_cookies(self, cookies: dict[str, str]):
        self._pending_cookies = cookies

    def _update_stored_cookies(self, morsels):
        try:
            self._store_cookies({m.key: m.value for m in morsels})
        except Exception:
            logger.exception("Failed to update stored cookies")

    async def get_local_games(self) -> list[LocalGame]:
        manager = self._local_game_manager
        # Waits for a scan in progress: an unfinished result would mark every game as not installed.
        async with manager.scan_lock:
            local_games = await asyncio.get_running_loop().run_in_executor(None, manager.update_local_games)
            manager._local_games_last_update = int(time.time())
            manager._local_games = local_games
            return local_games

    def handle_local_game_update_notifications(self):
        manager = self._local_game_manager
        if not self._auth_manager.is_authenticated():
            return
        if self._cache_manager.owned_game_ids is None or not self._offer_id_cache:
            if time.time() - self._last_offers_prefetch >= 60:
                self._schedule_offers_prefetch()
            return
        if manager.scan_lock.locked() or not manager.should_update_cache():
            return

        async def notify_local_games_changed():
            async with manager.scan_lock:
                try:
                    changes = await asyncio.get_running_loop().run_in_executor(None, manager.get_local_game_status)
                except Exception:
                    logger.exception("Failed to scan the installed games")
                    return
                finally:
                    manager._local_games_last_update = int(time.time())
                for local_game in changes:
                    self.update_local_game_status(local_game)

        manager._local_games_last_update = int(time.time())
        self._scan_task = asyncio.create_task(notify_local_games_changed())

    async def prepare_local_size_context(self, game_ids: list[str]) -> dict[str, str]:
        def find_folders(offers: dict) -> dict[str, str]:
            folders = {}
            for game_id in game_ids:
                offer_id = self._offer_id_from_game_id(game_id)
                try:
                    folder = find_installation(offers.get(offer_id) or {}, get_install_check(offer_id, offers))
                except Exception as e:
                    logger.warning("Install check of %s failed: %s", offer_id, repr(e))
                    continue
                if folder:
                    folders[game_id] = folder
            return folders

        return await asyncio.get_running_loop().run_in_executor(None, find_folders, dict(self._offer_id_cache))

    async def get_local_size(self, game_id: str, context: dict[str, str]) -> int | None:
        if not (folder := context.get(game_id)):
            return None
        return await asyncio.get_running_loop().run_in_executor(None, folder_size, folder)

    def handshake_complete(self):
        def load(key: str) -> Any:
            raw = self.persistent_cache.get(key)
            try:
                return json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                logger.warning("The stored '%s' cache is damaged, ignoring it", key)
                return None

        offers = load("offers")
        if isinstance(offers, dict):
            self._offer_id_cache = {OfferId(k): v for k, v in offers.items() if k and isinstance(v, dict)}

        times = load("game_time")
        for offer_id, entry in (times.items() if isinstance(times, dict) else ()):
            if "@" not in offer_id and isinstance(entry, dict) and entry.get("game_id"):
                self._game_time_cache[OfferId(offer_id)] = GameTime(
                    entry["game_id"], entry.get("time_played"), normalize_last_played_time(entry.get("last_played_time"))
                )

        owned = load("owned_games")
        if isinstance(owned, list):
            self._cache_manager.owned_game_ids = {str(game_id) for game_id in owned}

        self._http_client.load_lats_from_cache(self.persistent_cache.get("lats"))
        self._http_client.set_save_lats_callback(self._save_lats)

    def _save_lats(self, lats: int):
        self.persistent_cache["lats"] = str(lats)
        self.push_cache()


def main():
    create_and_run_plugin(OriginPlugin, sys.argv)


if __name__ == "__main__":
    main()
