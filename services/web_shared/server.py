import json
import os
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

SHARED=Path(__file__).parent


def serve(role,port):
    root=SHARED.parent/role
    class Assets(SimpleHTTPRequestHandler):
        def __init__(self,*args,**kwargs):super().__init__(*args,directory=str(root),**kwargs)
        def do_GET(self):
            path=urlsplit(self.path).path
            if path=='/runtime.json':
                data=json.dumps({'api':os.environ.get('VIAPOL_API_URL','http://127.0.0.1:8100'),'role':role}).encode()
                self.send_response(200);self.send_header('Content-type','application/json');self.end_headers();self.wfile.write(data);return
            super().do_GET()
        def translate_path(self,url):
            path=urlsplit(url).path
            if path in ['/chat','/app.js','/style.css','/manifest.webmanifest','/sw.js','/icon.svg']:
                return str(SHARED/('chat.html' if path=='/chat' else path[1:]))
            if path=='/' and role=='pwa':return str(SHARED/'chat.html')
            return super().translate_path(url)
        def list_directory(self,path):self.send_error(404)
    ThreadingHTTPServer((os.environ.get('VIAPOL_BIND','127.0.0.1'),int(os.environ.get('PORT',port))),Assets).serve_forever()
