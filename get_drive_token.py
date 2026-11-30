"""One-time helper: gets the Google REFRESH TOKEN for the Drive backup AND for sending e-mail (Gmail).
Run on your own PC (needs only Python, nothing to install):   python get_drive_token.py
You need the Client ID and Client secret of the Google 'Desktop app' OAuth client (see GOOGLE_DRIVE_BACKUP.md).
"""
import http.server
import json
import threading
import urllib.parse
import urllib.request
import webbrowser

PORT = 8765
REDIRECT = f"http://127.0.0.1:{PORT}"
# one token with both permissions: Drive backup (drive.file) and sending e-mail (gmail.send)
SCOPE = "https://www.googleapis.com/auth/drive.file https://www.googleapis.com/auth/gmail.send"

client_id = input("Client ID: ").strip()
client_secret = input("Client secret: ").strip()
result = {}


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        result["code"] = q.get("code", [None])[0]
        result["error"] = q.get("error", [None])[0]
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"<h2>Done. You can close this tab and go back to the black window.</h2>")
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def log_message(self, *a):
        pass


url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
    "client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code", "scope": SCOPE,
    "access_type": "offline", "prompt": "consent"})
print("\nYour browser will open. Sign in with theahmadi1922@gmail.com (it keeps the backups AND sends the e-mails), then click Allow for BOTH permissions.\nIf Google says 'app not verified': click Advanced, then 'Go to ... (unsafe)'.")
print("If it does not open, copy this address into the browser:\n" + url + "\n")
server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
webbrowser.open(url)
server.serve_forever()

if not result.get("code"):
    raise SystemExit(f"Google did not give a code ({result.get('error')}). Try again.")
data = urllib.parse.urlencode({"code": result["code"], "client_id": client_id, "client_secret": client_secret,
                               "redirect_uri": REDIRECT, "grant_type": "authorization_code"}).encode()
try:
    out = json.load(urllib.request.urlopen(urllib.request.Request("https://oauth2.googleapis.com/token", data=data)))
except Exception as e:
    raise SystemExit(f"Token request failed: {e}")
if "refresh_token" not in out:
    raise SystemExit("No refresh token received. Remove the app at https://myaccount.google.com/permissions and run again.")
print("\n==== Put these three in Render > Environment ====")
print("GDRIVE_CLIENT_ID     =", client_id)
print("GDRIVE_CLIENT_SECRET =", client_secret)
print("GDRIVE_REFRESH_TOKEN =", out["refresh_token"])
print("(The same three values are used for the Drive backup and for e-mail sending.)")
print("\nKeep them secret. Do not upload them to GitHub.")
