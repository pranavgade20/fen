import json
import urllib.request
import urllib.error

try:
    urllib.request.build_opener(urllib.request.ProxyHandler({})).open('http://127.0.0.1:8081/health',timeout=3)
except urllib.error.HTTPError as error:
    if error.code == 403 and json.loads(error.read()).get('error') == 'Unknown client':
        raise SystemExit(0)
raise SystemExit(1)
