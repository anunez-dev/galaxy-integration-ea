import json
import logging
from datetime import datetime
from typing import Any, Final, NewType
from urllib.parse import quote

from galaxy.api.errors import UnknownBackendResponse
from galaxy.api.types import Achievement, SubscriptionGame, Subscription

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

MasterTitleId = NewType("MasterTitleId", str)
AchievementSet = NewType("AchievementSet", str)
OfferId = NewType("OfferId", str)
Timestamp = NewType("Timestamp", int)
GameSlug = NewType("GameSlug", str)
Json = dict[str, Any]

BATCH_SIZE: Final = 100

_API_HOST: Final = "https://service-aggregation-layer.juno.ea.com/graphql"


# Compared without underscores, in lower case.
_EXTRA_CONTENT_TYPES: Final = {"addon", "expansion", "dlc", "extracontent"}


def is_extra_content(content_type: str | None) -> bool:
    return (content_type or "").replace("_", "").replace(" ", "").lower() in _EXTRA_CONTENT_TYPES


def _dig(response: Any, *path: str) -> Any:
    node = response
    for key in path:
        node = node.get(key) if isinstance(node, dict) else None
        if node is None:
            errors = response.get("errors") if isinstance(response, dict) else None
            logger.error("EA response has no '%s', errors: %s", ".".join(path), errors)
            raise UnknownBackendResponse()
    return node


def _records(items: Any) -> list[Json]:
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _parse_ea_timestamp(ts: str) -> Timestamp:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return Timestamp(int(dt.timestamp()))


def normalize_last_played_time(timestamp: int | None) -> Timestamp | None:
    if isinstance(timestamp, int) and not isinstance(timestamp, bool) and timestamp > 0:
        return Timestamp(timestamp)
    return None


def _parse_ea_last_played_time(ts: str | None) -> Timestamp | None:
    # EA can retain playtime for legacy titles without a usable session date.
    if not ts:
        return None
    try:
        return normalize_last_played_time(_parse_ea_timestamp(ts))
    except (AttributeError, TypeError, ValueError, OverflowError, OSError):
        return None


_IDENTITY_QUERY: Final = "query{me{player{pd psd displayName}}}"
_IDENTITY_URL: Final = f"{_API_HOST}?query={quote(_IDENTITY_QUERY)}"

_ENTITLEMENTS_QUERY: Final = """query getPreloadedOwnedGames($isMac: Boolean = false, $storefronts: [UserGameProductStorefront!], $processorArchitectures: [ProcessorArchitecture!]) {
    me {
        ownedGameProducts(
        storefronts: [EA, STEAM, EPIC]
        locale: "DEFAULT"
        paging: {limit: 9999, next: null}
        productFound: true
        orderBy: {field: NAME, direction: ASC}
        processorArchitectures: $processorArchitectures
        downloadableOnly: false
        entitlementEnabled: true
        platforms: [PC]
        ) {
        items {
            id: originOfferId
            status
            product {
            id
            name
            downloadable
            gameSlug
            trialDetails {
                trialType
            }
            baseItem(availabilities: [VISIBLE]) {
                title
                id
                baseGameSlug
                gameType
            }
            gamePlatformDetails @include(if: $isMac) {
                gamePlatform
            }
            processorArchitectureDetails @include(if: $isMac) {
                processorArchitecture
                platform
            }
            gameProductUser(storefronts: $storefronts) {
                ownershipMethods
                initialEntitlementDate
                entitlementId
                gameProductUserTrial {
                trialTimeRemainingSeconds
                }
                status
            }
            purchaseStatus {
                repurchasable
            }
            }
        }
        }
    }
}"""
_ENTITLEMENTS_URL: Final = f"{_API_HOST}?query={quote(_ENTITLEMENTS_QUERY)}"

_FRIENDS_QUERY: Final = "query{me{friends{items{player{pd psd displayName avatar{large{path}}}}}}}"
_FRIENDS_URL: Final = f"{_API_HOST}?query={quote(_FRIENDS_QUERY)}"

_SUBSCRIPTIONS_QUERY: Final = "query{me{subscriptions{offerId recurring start end level status offer{offerName duration} platform type statusReasonCode acquisitionMethod}}}"
_SUBSCRIPTIONS_URL: Final = f"{_API_HOST}?query={quote(_SUBSCRIPTIONS_QUERY)}"


class EABackendClient:
    def __init__(self, http_client):
        self._http_client = http_client
        # Offers that EA describes as add-ons, so that callers can tell them from missing ones.
        self.extra_content_ids: set[str] = set()

    async def get_identity(self) -> tuple[str, str, str]:
        pid_response = await self._http_client.get(_IDENTITY_URL)

        player = _dig(pid_response, "data", "me", "player")
        return str(_dig(player, "pd")), str(_dig(player, "psd")), str(player.get("displayName") or "")

    async def get_entitlements(self) -> list[Json]:
        response = await self._http_client.get(_ENTITLEMENTS_URL)

        return _records(_dig(response, "data", "me", "ownedGameProducts", "items"))

    async def get_offers(self, offer_ids: list[str]) -> dict[str, Json]:
        ids_json = json.dumps(offer_ids)
        query = f"""query{{
            legacyOffers(offerIds:{ids_json},locale:"DEFAULT"){{
                offerId:id contentId basePlatform primaryMasterTitleId mdmTitleIds
                achievementSetOverride multiplayerId installCheckOverride executePathOverride
                displayName displayType metadataInstallLocation softwarePlatform softwareId
            }}
            gameProducts(offerIds:{ids_json},locale:"DEFAULT"){{
                items{{id name originOfferId baseItem{{title gameType}} gameSlug}}
            }}
        }}"""
        url = f"{_API_HOST}?query={quote(query)}"
        response = await self._http_client.get(url)

        try:
            if not isinstance(response, dict):
                raise ValueError("Response is not a dict")
            data = response.get("data") or {}
            errors = response.get("errors")
            if errors:
                logger.warning("GraphQL errors in get_offers: %s", errors)

            if not data:
                raise ValueError("Response has no data")

            legacy_offers = data.get("legacyOffers") or []
            game_products = (data.get("gameProducts") or {}).get("items") or []

            by_origin_offer: dict[str, Json] = {}
            by_product_id: dict[str, Json] = {}
            for p in game_products:
                if isinstance(p, dict):
                    if oid := p.get("originOfferId"):
                        by_origin_offer[oid] = p
                    if pid := p.get("id"):
                        by_product_id[pid] = p

            result: dict[str, Json] = {}

            # Process offer records first to preserve compatibility and deduplicate entries.
            for legacy_offer in legacy_offers:
                if not isinstance(legacy_offer, dict):
                    continue

                offer_id = legacy_offer.get("offerId")
                if not offer_id:
                    continue

                product = (
                    by_origin_offer.get(offer_id)
                    or (by_product_id.get(content_id) if (content_id := legacy_offer.get("contentId")) else None)
                    or by_product_id.get(offer_id)
                    or {}
                )

                display_type = legacy_offer.get("displayType")
                game_type = (product.get("baseItem") or {}).get("gameType")

                if is_extra_content(display_type) or is_extra_content(game_type):
                    self.extra_content_ids.add(offer_id)
                    logger.debug("Offer %s filtered out as DLC (displayType=%s gameType=%s)", offer_id, display_type, game_type)
                    continue

                name = (legacy_offer.get("displayName") or product.get("name") or "").strip()
                legacy_offer["displayName"] = name or f"Unknown Game ({offer_id})"

                if product and product.get("gameSlug"):
                    legacy_offer["gameSlug"] = product["gameSlug"]

                if product:
                    legacy_offer["game_product"] = product

                result[offer_id] = legacy_offer

            # Preserve native games that do not have an offer entry.
            for p in game_products:
                if not isinstance(p, dict):
                    continue
                oid = p.get("originOfferId")
                pid = p.get("id")
                target_id = oid or pid

                if not target_id or target_id in result or target_id in self.extra_content_ids:
                    continue

                if is_extra_content((p.get("baseItem") or {}).get("gameType")):
                    self.extra_content_ids.add(target_id)
                    continue

                # Build a synthetic offer record that plugin.py can process.
                result[target_id] = {
                    "offerId": target_id,
                    "displayName": (p.get("name") or "").strip() or f"Unknown Game ({target_id})",
                    "gameSlug": p.get("gameSlug"),
                    "game_product": p
                }

            return result
        except Exception as e:
            logger.exception("Can not parse the offers: %s", repr(e))
            raise UnknownBackendResponse()

    async def get_achievements(
        self, achievement_sets: list[AchievementSet], persona: str
    ) -> tuple[str | None, list[Achievement]]:
        query = f"query{{achievements(achievementSetIds:{json.dumps([str(x) for x in achievement_sets])},playerPsd:\"{str(persona)}\",showHidden:true){{id achievements{{id name awardCount date}}}}}}"
        url = f"{_API_HOST}?query={quote(query)}"
        response = await self._http_client.get(url)

        all_achievements: list[Achievement] = []
        achievement_set_id: str | None = None
        sets = _dig(response, "data").get("achievements")
        if sets is None:
            _dig(response, "data", "achievements")

        for achievement_set in _records(sets):
            achievement_set_id = achievement_set_id or achievement_set.get("id")
            for achievement in _records(achievement_set.get("achievements")):
                if not achievement.get("awardCount") or not achievement.get("id"):
                    continue
                all_achievements.append(Achievement(
                    # Galaxy needs a date; one unknown date must not discard the others.
                    unlock_time=_parse_ea_last_played_time(achievement.get("date")) or Timestamp(0),
                    achievement_id=str(achievement["id"]),
                    achievement_name=achievement.get("name"),
                ))
        return achievement_set_id, all_achievements

    async def get_game_time(self, game_slug: GameSlug | list[GameSlug]) -> tuple[int, int | None]:
        slugs = [game_slug] if not isinstance(game_slug, list) else game_slug
        query = f"query{{me{{recentGames(gameSlugs:{json.dumps(slugs)}){{items{{lastSessionEndDate totalPlayTimeSeconds}}}}}}}}"
        url = f"{_API_HOST}?query={quote(query)}"
        response = await self._http_client.get(url)

        items = _records((_dig(response, "data", "me").get("recentGames") or {}).get("items"))
        if not items:
            return 0, None
        try:
            total_play_time = round(int(items[0].get("totalPlayTimeSeconds") or 0) / 60)
        except (TypeError, ValueError):
            raise UnknownBackendResponse()
        return total_play_time, _parse_ea_last_played_time(items[0].get("lastSessionEndDate"))

    async def get_friends(self) -> dict[str, tuple[str, str | None]]:
        response = await self._http_client.get(_FRIENDS_URL)

        friends: dict[str, tuple[str, str | None]] = {}
        for item in _records(_dig(response, "data", "me", "friends", "items")):
            player = item.get("player") or {}
            if not player.get("pd") or not player.get("displayName"):
                continue
            avatar = ((player.get("avatar") or {}).get("large") or {}).get("path")
            friends[str(player["pd"])] = (str(player["displayName"]), avatar or None)
        return friends

    async def get_lastplayed_games(self, game_slugs: list[GameSlug]) -> dict[GameSlug, Timestamp]:
        last_played: dict[GameSlug, Timestamp] = {}
        # The query travels in the URL, so its length has to stay bounded.
        for start in range(0, len(game_slugs), 50):
            chunk = json.dumps(game_slugs[start:start + 50])
            query = f"query{{me{{recentGames(gameSlugs:{chunk}){{items{{gameSlug lastSessionEndDate}}}}}}}}"
            response = await self._http_client.get(f"{_API_HOST}?query={quote(query)}")
            for game in _records((_dig(response, "data", "me").get("recentGames") or {}).get("items")):
                timestamp = _parse_ea_last_played_time(game.get("lastSessionEndDate"))
                if game.get("gameSlug") and timestamp is not None:
                    last_played[GameSlug(game["gameSlug"])] = timestamp
        return last_played

    async def _get_active_subscription(self, sub_json: Json) -> Subscription | None:
        if not str(sub_json.get("status") or "").startswith("ACTIVE"):
            return None
        return Subscription(
            subscription_name=str(sub_json.get("level") or "").lower(),
            end_time=_parse_ea_last_played_time(sub_json.get("end")),
        )

    async def _get_subscription_uris(self) -> list[Json]:
        response = await self._http_client.get(_SUBSCRIPTIONS_URL)
        # Accounts that never subscribed can get null here.
        return _records(_dig(response, "data", "me").get("subscriptions"))

    async def get_active_subscription(self) -> Subscription | None:
        for sub in await self._get_subscription_uris():
            user_sub = await self._get_active_subscription(sub)
            if user_sub and user_sub.subscription_name in ("standard", "premium"):
                return user_sub
            if user_sub:
                logger.warning("Unknown subscription level: %s", user_sub.subscription_name)
        return None

    async def get_user_subscriptions(self) -> list[Subscription]:
        subs = {
            "standard": Subscription(subscription_name="EA Play", owned=False),
            "premium": Subscription(subscription_name="EA Play Pro", owned=False),
        }
        user_sub = await self.get_active_subscription()
        if user_sub:
            subs[user_sub.subscription_name].owned = True
            subs[user_sub.subscription_name].end_time = user_sub.end_time
        return [subs["standard"], subs["premium"]]

    async def get_games_in_subscription(self, tier: str) -> list[SubscriptionGame]:
        api_tier = "origin-access-basic" if tier == "standard" else "origin-access-premier"

        query = f"""query {{
            gameSearch(filter: {{gameTypes: [BASE_GAME, COLLECTION], subscriptionAvailabilitiesWithFreeToPlay: ["{api_tier}"]}} paging: {{limit: 9999}}) {{
                items {{ slug }}
            }}
        }}
        """

        url = f"{_API_HOST}?query={quote(query)}"
        response = await self._http_client.get(url)

        try:
            slugs = [game["slug"] for game in _records(_dig(response, "data", "gameSearch", "items")) if game.get("slug")]
            seen: set[str] = set()
            subscription_games: list[SubscriptionGame] = []

            for i in range(0, len(slugs), BATCH_SIZE):
                batch = slugs[i : i + BATCH_SIZE]

                query = f"""query {{
                    games(slugs: {json.dumps(batch)}, locale: "DEFAULT") {{
                        items {{
                            slug
                            products {{
                                items {{
                                    id
                                    name
                                    originOfferId
                                    availableInSubscription {{
                                        slug
                                    }}
                                    trialDetails {{
                                        trialType
                                    }}
                                    baseItem {{
                                        gameType
                                    }}
                                }}
                            }}
                        }}
                    }}
                }}
                """

                url = f"{_API_HOST}?query={quote(query)}"
                games_batch = await self._http_client.get(url)

                for game in _records(_dig(games_batch, "data", "games", "items")):
                    for game_product in _records((game.get("products") or {}).get("items")):
                        offer_id = game_product.get("originOfferId")
                        if not offer_id or offer_id in seen or game_product.get("trialDetails"):
                            continue
                        if self._match_subscription_tier(game_product, tier):
                            seen.add(offer_id)
                            subscription_games.append(
                                SubscriptionGame(
                                    game_title=(game_product.get("name") or "").strip() or offer_id,
                                    game_id=offer_id + "@subscription",
                                )
                            )

            return subscription_games
        except (ValueError, KeyError) as e:
            logger.exception("Can not parse the subscription games: %s", repr(e))
            raise UnknownBackendResponse()

    def _match_subscription_tier(self, product: Json, tier: str) -> bool:
        type_slug = "origin-access-premier" if tier == "premium" else "origin-access-basic"
        for avail in product.get("availableInSubscription") or []:
            slug = avail.get("slug")
            slug_val = ",".join(str(s).lower() for s in slug) if isinstance(slug, list) else str(slug or "").lower()
            if type_slug in slug_val:
                return True
        return False

    async def get_subscription_games_for_tier(self, tier: str) -> list[SubscriptionGame]:
        return await self.get_games_in_subscription(tier)
