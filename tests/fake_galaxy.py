"""Runs the plugin with Galaxy's own runner and Python, speaking its JSON-RPC protocol. No login is sent."""
import asyncio, json, os, sys, tempfile
P = os.path.abspath(sys.argv[1]); G = r'C:\Program Files (x86)\GOG Galaxy'
async def main():
    got = asyncio.get_running_loop().create_future()
    srv = await asyncio.start_server(lambda r, w: got.set_result((r, w)), '127.0.0.1', 0); port = srv.sockets[0].getsockname()[1]
    log = os.path.join(tempfile.mkdtemp(), 'p.log')
    pr = await asyncio.create_subprocess_exec(G + r'\python\python.exe', G + r'\plugin_runner.py', P + r'\plugin.py', 'tok', str(port), log, env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'})
    r, w = await asyncio.wait_for(got, 25); n = 0
    async def call(m, **p):
        nonlocal n; n += 1; w.write(json.dumps(dict(jsonrpc='2.0', id=str(n), method=m, params=p)).encode() + b'\n')
        while True:
            d = json.loads(await asyncio.wait_for(r.readline(), 25))
            if d.get('id') == str(n): return d
    c = (await call('get_capabilities'))['result']; print('plataforma', c['platform_name'], 'funciones', len(c['features']))
    print('cache', 'error' not in await call('initialize_cache', data={}))
    a = await call('init_authentication'); print('login', a['result']['next_step'], a['result']['auth_params']['start_uri'][:75], a['result']['auth_params']['end_uri_regex'])
    print('locales', await call('import_local_games'))
    print('apagado', 'error' not in await call('shutdown')); w.close()
    print('salida', await asyncio.wait_for(pr.wait(), 15))
    print(*[l[:260].rstrip() for l in open(log, encoding='utf8', errors='replace') if any(k in l for k in ('ERROR', 'WARNING', 'Local data', 'cache files', 'Error'))], sep='\n')
asyncio.run(main())
