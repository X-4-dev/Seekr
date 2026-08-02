import os
import sys

# Never touch anything but the test volume DB.
assert os.environ.get("SEEKR_DB_PATH") == "/db/seekr.db", (
    f"REFUSING: unexpected DB {os.environ.get('SEEKR_DB_PATH')!r}")
sys.path.insert(0, "/app")
import db as dbmod  # noqa: E402
import webauth  # noqa: E402

d = dbmod.Database(os.environ["SEEKR_DB_PATH"])
creds = {"admin": "seekr-dev-admin", "pix": "seekr-dev-user", "user": "seekr-dev-dl"}
for u in d.list_users():
    if u["username"] in creds:
        d.update_user_password(u["id"], webauth.hash_password(creds[u["username"]]))
        print(f"reset {u['username']} (role={u['role']})")
