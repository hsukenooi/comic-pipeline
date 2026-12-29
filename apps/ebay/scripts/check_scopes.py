"""BUI-1482: which OAuth scopes will this keyset grant? No sign-in; prints no secret.

Run from apps/ebay: uv run python scripts/check_scopes.py
Controls: sell.auction.read is granted; buy.auction.read and not.a.scope are rejected.
"""
import sys,time,requests
from urllib.parse import urlencode,urlparse,parse_qs
sys.path.insert(0,"src")
import ebay_user_token as e
cid=e.load_config()[0]; ru=e.load_runame(); P=e.BASE_SCOPE+"/"
for s in ("sell.auction.read","buy.auction.read","not.a.scope","buy.order.read","buy.watchlist.read","commerce.shipping"):
    r=requests.get(e.AUTH_URL+"?"+urlencode({"client_id":cid,"redirect_uri":ru,"response_type":"code","scope":e.BASE_SCOPE+" "+P+s}),headers={"User-Agent":"Mozilla/5.0"},timeout=30)
    u=urlparse(r.url); print(s,r.status_code,u.netloc+u.path,parse_qs(u.query).get("errorId")); time.sleep(1)
