"""Isolated browser host for manual project selection and automatic handoff.

Uses the real panel and backend with generated text files. Native directory
selection and Codex routing are simulated; no real picker or user data is used.
"""
import importlib.util
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1] / 'plugins/reference-native-test'
spec = importlib.util.spec_from_file_location('manual_browser_server', ROOT / 'server.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def main():
    os.environ.pop("REFERENCE_PROJECT_ROOT", None)
    with tempfile.TemporaryDirectory(prefix='reference-project-browser-') as temporary:
        folder = Path(temporary).resolve()
        probe.STATE_DIR = folder / 'state'
        probe.LIST_DIR = probe.STATE_DIR / 'lists'
        probe.LOG = probe.STATE_DIR / 'diagnostics.jsonl'
        probe.PICKER.warm = lambda: None
        probe.THUMBNAILS.get = lambda paths: {p: {'status': 'none'} for p in paths}
        projects = [folder / '手动项目 A', folder / '聊天项目 B']
        paths = set()
        for index, root in enumerate(projects):
            root.mkdir()
            note = root / ('项目 A 原有参考.txt' if index == 0 else '项目 B 原有参考.txt')
            note.write_text(('手动选择的项目参考' if index == 0 else '自动识别的聊天参考') + '\n\n这是独立临时夹具。')
            paths.add(str(note))
            probe.STORE.save('project:path:' + str(root), [{'path': str(note)}], 0)
        state = {'auto': None, 'cancel': False}
        routing = sys.modules[probe.ProjectScopes.__module__]
        routing.codex_thread_project = lambda _: {'root': str(projects[state['auto']]), 'source': 'codex-thread'} if state['auto'] is not None else None
        probe.PROJECTS = probe.ProjectScopes()

        def select_project():
            if state['cancel']:
                state['cancel'] = False
                return {'status': 'cancelled', 'source': 'NSOpenPanel', 'paths': []}
            return {'status': 'selected', 'source': 'NSOpenPanel', 'paths': [str(projects[0])]}

        probe.PICKER.select_project = select_project
        meta = {'threadId': '00000000-0000-0000-0000-000000000001'}
        token = '/' + secrets.token_urlsafe(24)
        page = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>参考面板 · 项目选择验证</title>
<style>body{margin:0;background:#eae9e4;font:13px -apple-system,sans-serif;color:#43463f}header{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:12px}button{font:inherit}iframe{display:block;border:0;width:440px;max-width:100%;height:800px;background:#fbfaf7}</style>
<header>本地隔离夹具<button id="cancel-next">下次选择取消</button><button id="recognize">模拟发送后自动识别 B</button><button id="switch">模拟自动切换到 A</button><button id="reset">恢复未发送状态</button></header>
<iframe title="参考" src="TOKEN/panel"></iframe>
<script>const frame=document.querySelector('iframe');
for(const id of ['cancel-next','recognize','switch','reset'])document.getElementById(id).onclick=()=>fetch('TOKEN/'+id,{method:'POST'});
window.addEventListener('message',async e=>{if(e.source!==frame.contentWindow||e.data?.jsonrpc!=='2.0'||e.data.id==null||!e.data.method)return;
const m=e.data;try{let result;if(m.method==='ui/initialize')result={hostInfo:{name:'isolated-project-fixture'},hostContext:{theme:'light'},protocolVersion:'2026-01-26'};
else if(m.method==='tools/call'){const r=await fetch('TOKEN/rpc',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(m.params)});result=await r.json();if(result.error)throw Error(result.error);}
else result={};frame.contentWindow.postMessage({jsonrpc:'2.0',id:m.id,result},location.origin);
}catch(error){frame.contentWindow.postMessage({jsonrpc:'2.0',id:m.id,error:{message:error.message}},location.origin);}});</script></html>'''.replace('TOKEN', token)

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, body, mime):
                encoded = body.encode()
                self.send_response(200)
                self.send_header('Content-Type', mime)
                self.send_header('Content-Length', str(len(encoded)))
                self.send_header('Cache-Control', 'no-store')
                if self.path == token + '/panel':
                    self.send_header('Content-Security-Policy',
                                     "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                     "img-src blob: data:; connect-src 'none'; base-uri 'none'; form-action 'none'")
                self.end_headers()
                self.wfile.write(encoded)

            def allowed(self):
                return self.headers.get('Host') == f'127.0.0.1:{self.server.server_port}'

            def do_GET(self):
                if not self.allowed():
                    return self.send_error(403)
                if self.path == '/favicon.ico':
                    self.send_response(204)
                    self.end_headers()
                    return
                if self.path == token:
                    self.send(page, 'text/html; charset=utf-8')
                elif self.path == token + '/panel':
                    self.send((ROOT / 'panel.html').read_text(), 'text/html; charset=utf-8')
                else:
                    self.send_error(404)

            def do_POST(self):
                if not self.allowed() or self.headers.get('Origin') != f'http://127.0.0.1:{self.server.server_port}':
                    return self.send_error(403)
                if self.path in {token + '/recognize', token + '/switch', token + '/reset', token + '/cancel-next'}:
                    if self.path.endswith('/cancel-next'):
                        state['cancel'] = True
                    else:
                        state['auto'] = {'recognize': 1, 'switch': 0}.get(self.path.split('/')[-1])
                        probe.PROJECTS.cache.clear()
                        if state['auto'] is None:
                            for kind in ('thread-projects', 'manual-projects'):
                                binding = probe.LIST_DIR / kind / probe.STORE.path(meta['threadId']).name
                                if binding.exists():
                                    binding.unlink()
                    self.send('{}', 'application/json')
                    return
                if self.path != token + '/rpc':
                    return self.send_error(404)
                try:
                    size = int(self.headers.get('Content-Length', 0))
                    if not 0 < size <= 512000:
                        raise ValueError('Invalid request size')
                    params = json.loads(self.rfile.read(size))
                    allowed = {'read_probe_context', 'choose_reference_project', 'clear_reference_project', 'transfer_reference_project',
                               'save_reference_list', 'save_probe_snapshot', 'prepare_reference_preview',
                               'release_reference_preview', 'read_reference_preview_chunk', 'read_reference_thumbnails'}
                    name = params.get('name')
                    if name not in allowed:
                        raise ValueError('Unavailable in fixture')
                    args = params.get('arguments') or {}
                    if name == 'prepare_reference_preview' and args.get('path') not in paths:
                        raise ValueError('Not a fixture')
                    if name == 'save_reference_list' and any(f.get('path') not in paths for f in args.get('references', [])):
                        raise ValueError('Not a fixture')
                    if name == 'save_probe_snapshot' and 'references' in args.get('snapshot', {}):
                        raise ValueError('Not a fixture')
                    result = probe.dispatch('tools/call', {**params, '_meta': meta})
                except Exception as error:
                    result = {'error': str(error)}
                self.send(json.dumps(result, ensure_ascii=False), 'application/json')

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        print(f'http://127.0.0.1:{server.server_port}{token}', flush=True)
        try:
            server.serve_forever()
        finally:
            server.server_close()
            probe.PREVIEWS.close()


if __name__ == '__main__':
    main()
