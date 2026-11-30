# Sending e-mail from the site (Gmail)

The site sends e-mail through the Gmail API (Render's free plan blocks normal e-mail ports).
You use the SAME Google Cloud project as the Drive backup.

1. https://console.cloud.google.com  -> choose your project -> APIs & Services -> Library -> search "Gmail API" -> Enable.
2. APIs & Services -> OAuth consent screen (Google Auth Platform) -> Data access / Scopes -> Add scope
   `.../auth/gmail.send` (and keep `.../auth/drive.file`) -> Save. Publishing status must be "In production".
3. On your PC open PowerShell in the project folder and run `python get_drive_token.py`.
   Sign in with theahmadi1922@gmail.com and Allow BOTH permissions
   (if "app not verified": Advanced -> Go to ... (unsafe)).
4. Render -> your service -> Environment: set GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, GDRIVE_REFRESH_TOKEN to the new values
   (they replace the old ones; the same token also does the Drive backup). Optional:
   `MAIL_FROM` (sender display name) and `ADMIN_NOTIFY_EMAIL` (default theahmadi1922@gmail.com).
5. Save -> Render restarts. In the site: "Send e-mails" -> keep "Test only" ticked -> Send now -> check the mailbox.
6. Menu "Jama'at names": type each Jama'at's e-mail address (several allowed, separated by comma).
Limit: a normal Gmail account sends about 500 e-mails a day.
