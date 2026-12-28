"""py test_regressions.py <plugin_dir> [Class]  -  no account or network needed."""
import asyncio, base64, json, logging, os, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
P = os.path.abspath(sys.argv.pop(1)); sys.path[:0] = [P, os.path.join(P, 'modules')]
logging.disable(50)
from aiohttp import web, ClientSession
import plugin as pl, backend, http_client, lgames_manifests as lm
from galaxy.api.errors import AuthenticationRequired, NetworkError
from galaxy.api.types import Authentication, LocalGameState as LS, NextStep

def jwt(exp=None, n=0, **nexus):
    nexus = nexus or dict(pid=11, psid=22, psif=[{'dis': 'me'}])
    e = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b'=').decode()
    return '.'.join((e({}), e(dict(exp=int(exp or time.time() + 3600), nexus=nexus, n=n)), 'sig'))
def ent(i, name='G', slug='g', gt='BASE_GAME', down=True, date='2020'):
    return dict(id=i, status='ACTIVE', product=dict(id='p' + i, name=name, downloadable=down, gameSlug=slug, baseItem=gt and dict(gameType=gt), gameProductUser=dict(initialEntitlementDate=date)))
def leg(i, name='G', **k): return dict(dict(offerId=i, contentId='c' + i, displayType='FullGame', displayName=name, installCheckOverride=None, executePathOverride=None, achievementSetOverride=None), **k)
def prod(i, name='G', slug='g', gt='BASE_GAME'): return dict(id='p' + i, name=name, originOfferId=i, baseItem=dict(gameType=gt), gameSlug=slug)
def offer(i, name='G', slug='g', **k): return leg(i, name, gameSlug=slug, **k)

class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.t = tempfile.TemporaryDirectory(); self.root = Path(self.t.name); self.p = self.make()
        self.b, self.h = self.p._backend_client, self.p._http_client
    def make(self):
        p = pl.OriginPlugin(MagicMock(), MagicMock(), 't')
        for n in ('store_credentials', 'lost_authentication', 'update_local_game_status', 'push_cache'): setattr(p, n, MagicMock())
        p._http_client.set_auth_lost_callback(getattr(p, '_on_auth_lost', p.lost_authentication)); p._persistent_cache = {}
        self.addAsyncCleanup(p._http_client.close); return p
    async def asyncTearDown(self): self.t.cleanup()
    def login(self): self.h._access_token = jwt(); self.h._refresh_token = 'R'; self.p._auth_manager._user_id, self.p._auth_manager._persona_id = '11', '22'
    async def server(self):
        """Local stand-in for EA; every https request of the plugin lands here."""
        self.hits = []; self.valid = set(); self.n = 0; self.refresh = 'ok'; self.gql = lambda q: {'data': {}}
        async def tok(r):
            d = await r.post(); self.hits.append(dict(d)); await asyncio.sleep(.02)
            if self.refresh == 'down': return web.Response(status=503)
            if self.refresh == 'slow': raise asyncio.TimeoutError
            if self.refresh == 'bad' or d.get('refresh_token', 'R') != getattr(self, 'rt', 'R'): return web.json_response({'error': 'invalid_grant'}, status=400)
            self.n += 1; self.rt = 'R%d' % self.n; a = jwt(n=self.n) if d.get('token_format') == 'JWS' or self.refresh == 'ok' else 'opaque%d' % self.n
            self.valid = {a}; return web.json_response(dict(access_token=a, refresh_token=self.rt, expires_in=3600))
        async def g(r):
            self.hits.append(r.query['query'])
            if r.headers.get('Authorization', '')[7:] not in self.valid: return web.json_response({'errors': [{'extensions': {'code': 'UNAUTHENTICATED'}}], 'data': None}, status=401)
            return web.json_response(self.gql(r.query['query']))
        app = web.Application(); app.router.add_post('/connect/token', tok); app.router.add_get('/graphql', g)
        run = web.AppRunner(app); await run.setup(); self.addAsyncCleanup(run.cleanup); site = web.TCPSite(run, '127.0.0.1', 0); await site.start()
        port = site._server.sockets[0].getsockname()[1]; real = ClientSession._request
        fix = lambda s, m, u, **k: real(s, m, 'http://127.0.0.1:%d/%s' % (port, str(u).split('/', 3)[3]) if 'encoded' else u, **k)
        for q in (patch.object(ClientSession, '_request', fix), patch.object(http_client, 'RETRY_BACKOFF', 0.01)): q.start(); self.addCleanup(q.stop)

class Session(Base):
    CRED = lambda s, **k: dict(dict(access_token=jwt(time.time() - 10), refresh_token='R'), **k)
    async def test_expired_token_is_renewed_silently(self):
        await self.server(); self.assertEqual(await self.p.authenticate(self.CRED()), Authentication('11', 'me')); self.p.lost_authentication.assert_not_called()
    async def test_offline_start_keeps_the_session(self):
        await self.server(); self.refresh = 'down'
        with self.assertRaises(Exception) as e: await self.p.authenticate(self.CRED()); self.fail('asked for a new login')
        self.assertNotIsInstance(e.exception, (AssertionError, AuthenticationRequired)); self.p.lost_authentication.assert_not_called()
    async def test_timeout_keeps_the_session(self):
        self.login(); r = MagicMock(); r.__aenter__ = AsyncMock(side_effect=asyncio.TimeoutError)
        with patch.object(self.h._session, 'post', MagicMock(return_value=r)), self.assertRaises(Exception): await self.h._refresh_access_token('R')
        self.assertEqual(self.h._refresh_token, 'R'); self.p.lost_authentication.assert_not_called()
    async def test_rejected_refresh_asks_for_login_once(self):
        await self.server(); self.refresh = 'bad'
        with patch.object(pl, 'build_device_token', return_value='x'): self.assertIsInstance(await self.p.authenticate(self.CRED()), NextStep)
        self.p.lost_authentication.assert_not_called()
    async def test_rejected_refresh_while_running_reports_lost_session(self):
        await self.server(); self.login(); self.refresh = 'bad'
        with self.assertRaises(AuthenticationRequired): await self.b.get_entitlements()
        self.p.lost_authentication.assert_called_once()
    async def test_parallel_requests_refresh_once(self):
        await self.server(); self.login(); self.gql = lambda q: {'data': {'me': {'ownedGameProducts': {'items': []}, 'subscriptions': [], 'friends': {'items': []}}}}
        r = await asyncio.gather(self.b.get_entitlements(), self.b.get_friends(), self.b.get_user_subscriptions(), return_exceptions=True)
        self.assertFalse([x for x in r if isinstance(x, Exception)]); self.assertEqual(self.n, 1); self.p.lost_authentication.assert_not_called()
    async def test_opaque_token_uses_backend_identity(self):
        await self.server(); self.valid = {'opaque'}; self.h._access_token = 'opaque'; self.gql = lambda q: {'data': {'me': {'player': dict(pd='11', psd='22', displayName='me')}}}
        self.assertEqual(await self.p._auth_manager.get_identity(), ('11', '22', 'me'))
    async def test_login_does_not_block_the_event_loop(self):
        ticks = 0
        async def tick():
            nonlocal ticks
            while True: await asyncio.sleep(.02); ticks += 1
        t = asyncio.create_task(tick())
        with patch.object(pl, 'build_device_token', lambda: time.sleep(.4) or 'sig'): s = await self.p._auth_manager.begin_auth_flow()
        t.cancel(); self.assertGreater(ticks, 5); self.assertRegex('qrc:///html/login_successful.html?code=1', s.auth_params['end_uri_regex'])
    async def test_responses_are_not_reused(self):
        await self.server(); self.login(); self.valid = {self.h._access_token}; n = [0]
        def gql(q): n[0] += 1; return {'data': {'me': {'ownedGameProducts': {'items': [ent('a')] * n[0]}}}}
        self.gql = gql; await self.b.get_entitlements(); self.assertEqual(len(await self.b.get_entitlements()), 2)

class Library(Base):
    async def asyncSetUp(self): await super().asyncSetUp(); self.login()
    def answer(self, legacy, products): self.h.get = AsyncMock(return_value={'data': {'legacyOffers': legacy, 'gameProducts': {'items': products}}})
    async def own(self, ents, offers):
        self.b.get_entitlements = AsyncMock(return_value=ents); self.b.get_offers = AsyncMock(side_effect=offers if callable(offers) else lambda ids: {i: offers[i] for i in ids if i in offers})
        return await self.p.get_owned_games()
    async def test_null_types_do_not_break_the_batch(self):
        self.answer([leg('a', displayType=None), leg('b', 'H')], [dict(prod('a'), baseItem=dict(gameType=None)), prod('b', 'H')])
        self.assertEqual(set(await self.b.get_offers(['a', 'b'])), {'a', 'b'})
    async def test_one_failed_offer_does_not_hide_the_game(self):
        def off(ids):
            if 'b' in ids: raise backend.UnknownBackendResponse()
            return {i: offer(i, 'A') for i in ids}
        self.assertEqual({g.game_title for g in await self.own([ent('a', 'A'), ent('b', 'B')], off)}, {'A', 'B'})
    async def test_fallback_excludes_extra_content(self):
        self.assertEqual([g.game_id for g in await self.own([ent('a', 'A'), ent('d', 'Coins', gt='EXTRA_CONTENT')], MagicMock(side_effect=backend.UnknownBackendResponse()))], ['a'])
    async def test_failed_offer_is_asked_again(self):
        await self.own([ent('a', 'A')], MagicMock(side_effect=backend.UnknownBackendResponse()))
        await self.own([ent('a', 'A')], {'a': offer('a', 'A')}); self.assertEqual(self.p._offer_id_cache['a'].get('contentId'), 'ca')
    async def test_duplicate_choice_is_stable(self):
        e = [ent('a', down=False), ent('b')]; o = {i: offer(i) for i in 'ab'}
        one = await self.own(e, o); two = await self.own(e[::-1], lambda ids: {i: o[i] for i in reversed(ids)}); self.assertEqual([one[0].game_id, two[0].game_id], ['b', 'b'])
    async def test_titles_are_trimmed(self): self.assertEqual((await self.own([ent('a')], {'a': offer('a', 'Battlefield\n')}))[0].game_title, 'Battlefield')
    async def test_friend_without_avatar(self):
        self.h.get = AsyncMock(return_value={'data': {'me': {'friends': {'items': [{'player': dict(pd='1', displayName='x', avatar=None)}, {'player': None}]}}}})
        r = await self.p.get_friends(); self.assertEqual([(u.user_id, u.avatar_url) for u in r], [('1', None)])
    async def test_no_subscription(self):
        self.h.get = AsyncMock(return_value={'data': {'me': {'subscriptions': None}}}); self.assertEqual([s.owned for s in await self.b.get_user_subscriptions()], [False, False])
    async def test_subscription_without_end_date(self):
        self.h.get = AsyncMock(return_value={'data': {'me': {'subscriptions': [dict(status='ACTIVE', level='STANDARD', end=None)]}}}); self.assertEqual([s.owned for s in await self.b.get_user_subscriptions()], [True, False])
    async def test_subscription_games_have_ids(self):
        g = lambda i: dict(name='N\n', originOfferId=i, availableInSubscription=[dict(slug='origin-access-basic')])
        self.h.get = AsyncMock(side_effect=[{'data': {'gameSearch': {'items': [{'slug': 'n'}]}}}, {'data': {'games': {'items': [{'slug': 'n', 'products': {'items': [g(None), g('a')]}}]}}}])
        self.assertEqual([(s.game_id, s.game_title) for s in await self.b.get_games_in_subscription('standard')], [('a@subscription', 'N')])
    async def test_failed_achievements_are_not_reported_as_none(self):
        self.p._offer_id_cache['a'] = offer('a', achievementSetOverride='S'); self.b.get_offers = AsyncMock(return_value={'a': offer('a', achievementSetOverride='S')}); self.b.get_achievements = AsyncMock(side_effect=NetworkError())
        c = await self.p.prepare_achievements_context(['a'])
        with self.assertRaises(Exception): await self.p.get_unlocked_achievements('a', c)
    async def test_achievement_sets_per_edition(self):
        o = {i: offer(i, achievementSetOverride='S' + i) for i in 'ab'}; self.b.get_offers = AsyncMock(return_value=o); self.b.get_achievements = AsyncMock(side_effect=lambda s, p: (s[0], [s[0]]))
        c = await self.p.prepare_achievements_context(['a', 'b']); self.assertEqual([await self.p.get_unlocked_achievements(i, c) for i in 'ab'], [['Sa'], ['Sb']])
    async def test_achievement_without_date(self):
        self.h.get = AsyncMock(return_value={'data': {'achievements': [dict(id='S', achievements=[dict(id='1', name='x', awardCount=1, date=None), dict(id='2', name='y', awardCount=1, date='2020-01-01T00:00:00Z')])]}})
        self.assertIn('2', [a.achievement_id for a in (await self.b.get_achievements(['S'], '22'))[1]])
    async def test_null_playtime(self):
        self.h.get = AsyncMock(return_value={'data': {'me': {'recentGames': {'items': [dict(totalPlayTimeSeconds=None, lastSessionEndDate=None)]}}}}); self.assertEqual(await self.b.get_game_time('g'), (0, None))

class Cache(Base):
    async def test_offers_and_playtime_survive_a_restart(self):
        self.login(); self.b.get_entitlements = AsyncMock(return_value=[ent('a')]); self.b.get_offers = AsyncMock(return_value={'a': offer('a')}); self.b.get_game_time = AsyncMock(return_value=(5, 100)); self.b.get_lastplayed_games = AsyncMock(return_value={'g': 100})
        self.p.handshake_complete(); await self.p.get_owned_games(); await self.p.get_game_time('a', await self.p.prepare_game_times_context(['a'])); self.p.game_times_import_complete()
        q = self.make(); q._persistent_cache = json.loads(json.dumps(self.p.persistent_cache)); q.handshake_complete()
        self.assertEqual(q._offer_id_cache['a']['contentId'], 'ca'); self.assertEqual(q._game_time_cache['a'].time_played, 5); self.assertEqual(q._cache_manager.owned_game_ids, {'a'})
    async def test_damaged_cache_is_ignored(self):
        self.p._persistent_cache = dict(offers='{"a": 3, "b": {"offerId": "b"}}', game_time='[1]', lats='None'); self.p.handshake_complete(); self.assertEqual(list(self.p._offer_id_cache), ['b'])

class Local(Base):
    async def asyncSetUp(self):
        await super().asyncSetUp(); self.login(); self.d = self.root / 'Game'; self.d.mkdir(); self.exes = []
        for q in (patch.object(lm, '_cached_reg_value', lambda h, k, v: str(self.d) if 'Mine' in k else None), patch.object(lm, 'process_iter', lambda: iter([(1, e) for e in self.exes]))): q.start(); self.addCleanup(q.stop)
        self.p._offer_id_cache['a'] = offer('a', installCheckOverride=r'[HKEY_LOCAL_MACHINE\SOFTWARE\Mine\Install Dir]\bin\game.exe'); self.p._cache_manager.owned_game_ids = {'a'}
    def install(self): (self.d / 'bin').mkdir(); (self.d / 'bin' / 'game.exe').write_bytes(b'x' * 10); (self.d / 'data.big').write_bytes(b'x' * 90)
    async def state(self, i='a'): return {g.game_id: g.local_game_state for g in await self.p.get_local_games()}.get(i)
    async def test_installed(self): self.install(); self.assertEqual(await self.state(), LS.Installed)
    async def test_leftover_folder_is_not_installed(self): self.assertEqual(await self.state(), LS.None_)
    async def test_running_with_another_executable(self):
        self.install(); self.exes = [str(self.d / 'bin' / 'game_dx12.exe').upper()]; self.assertEqual(await self.state(), LS.Installed | LS.Running)
    async def test_same_exe_name_elsewhere_is_not_running(self):
        self.install(); self.exes = [r'C:\other\game.exe']; self.assertEqual(await self.state(), LS.Installed)
    async def test_edition_without_check_uses_its_sibling(self):
        self.install(); self.p._offer_id_cache['b'] = offer('b', 'G Deluxe'); self.p._cache_manager.owned_game_ids = {'b'}; self.assertEqual(await self.state('b'), LS.Installed)
    async def test_changes_are_seen_with_an_expired_token(self):
        await self.state(); self.install(); self.h._access_token = jwt(time.time() - 5); self.p._local_game_manager._local_games_last_update = 0; self.p.tick(); await asyncio.sleep(.3)
        self.p.update_local_game_status.assert_called_once()
    async def test_games_that_are_not_installed_are_not_announced(self):
        self.p.tick(); await asyncio.sleep(.3); self.p.update_local_game_status.assert_not_called()
    async def test_scan_in_progress_does_not_report_an_empty_list(self):
        self.install(); real = lm.update_local_games
        with patch.object(lm, 'update_local_games', lambda s: time.sleep(.2) or real(s)): self.p.tick(); await asyncio.sleep(.05); self.assertEqual(await self.state(), LS.Installed)
    async def test_failing_scan_is_not_repeated_every_tick(self):
        with patch.object(lm, 'process_iter', MagicMock(side_effect=RuntimeError)) as m:
            for _ in range(3): self.p.tick(); await asyncio.sleep(.1)
            self.assertEqual(m.call_count, 1)
    async def test_failing_prefetch_is_not_repeated_every_tick(self):
        self.p._offer_id_cache.clear(); self.b.get_entitlements = AsyncMock(side_effect=NetworkError()); real = asyncio.sleep
        with patch.object(pl.asyncio, 'sleep', lambda s: real(0)):
            for _ in range(4): self.p.tick(); await real(.02)
        self.assertEqual(self.b.get_entitlements.await_count, 1)
    async def test_size(self):
        self.install(); self.assertEqual(await self.p.get_local_size('a', await self.p.prepare_local_size_context(['a'])), 100)
    async def test_size_of_missing_game(self): self.assertIsNone(await self.p.get_local_size('a', await self.p.prepare_local_size_context(['a'])))
    async def test_launch_without_content_id(self):
        self.p._offer_id_cache['a'] = offer('a', contentId=None); self.p._open_uri = MagicMock()
        with patch.object(pl, 'is_uri_handler_installed', return_value=True): await self.p.launch_game('a')
        self.p._open_uri.assert_called_once_with('origin2://game/launch?offerIds=a')
    async def test_install_opens_the_page_of_the_game(self):
        self.p._open_uri = MagicMock()
        with patch.object(pl, 'is_uri_handler_installed', return_value=True): await self.p.install_game('a')
        self.p._open_uri.assert_called_once_with('origin2://library/open?offerIds=a')
    async def test_launch_with_empty_cache(self):
        self.p._offer_id_cache.clear(); self.b.get_offers = AsyncMock(return_value={'a': offer('a')}); self.p._open_uri = MagicMock()
        with patch.object(pl, 'is_uri_handler_installed', return_value=True): await self.p.launch_game('a')
        self.p._open_uri.assert_called_once_with('origin2://game/launch?offerIds=ca')
class Features(Base):
    async def test_subscriptions_are_not_reported(self):
        names = {getattr(f, 'value', f) for f in self.p.features}; self.assertFalse([n for n in names if 'Subscription' in n]); self.assertIn('ImportOwnedGames', names)

if __name__ == '__main__': unittest.main()
