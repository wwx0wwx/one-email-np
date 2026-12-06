"""Lists the newest messages in a mailbox through IMAP (for checking that forwards arrive).

Usage: .venv/Scripts/python tests/imap_peek.py <address> <from-fragment> [--delete] [--show N]
The password comes from the env file, from TEST_<local part upper-cased>_PASSWORD.
"""
import imaplib
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
address, fragment = sys.argv[1], sys.argv[2]
delete = "--delete" in sys.argv
show = int(sys.argv[sys.argv.index("--show") + 1]) if "--show" in sys.argv else 0

env = {}
for line in Path(__file__).resolve().parent.parent.joinpath(".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.startswith("#"):
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip()
password = env["TEST_%s_PASSWORD" % address.split("@")[0].upper()]

FIELDS = "BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT REPLY-TO X-KMAIL-ADDRESS DATE)]"
m = imaplib.IMAP4_SSL(env.get("KMAIL_IMAP_HOST", "m-imap.easymailcontrol.com"), 993)
m.login(address, password)
typ, data = m.select("INBOX")
typ, data = m.uid("SEARCH", None, "ALL")
hits = []
for uid in data[0].split():
    typ, rows = m.uid("FETCH", uid, "(%s)" % FIELDS)
    header = next((r[1] for r in rows if isinstance(r, tuple)), b"").decode("utf-8", "replace")
    if fragment.lower() in header.lower():
        hits.append((uid, header))
print("%d message(s) in INBOX whose headers contain %r" % (len(hits), fragment))
for uid, header in hits[-show:] if show else []:
    print("---- uid", uid.decode())
    print(header.strip()[:900])
    typ, rows = m.uid("FETCH", uid, "(BODYSTRUCTURE)")
    print("structure:", repr(rows[0]).replace("b'", "").replace("'", "")[:500])
    typ, rows = m.uid("FETCH", uid, "(BODY.PEEK[TEXT])")
    for part in rows:
        if isinstance(part, tuple):
            print("text:", part[1].decode("utf-8", "replace").strip()[:800])
    typ, raw = m.uid("FETCH", uid, "(BODY.PEEK[])")
    Path("tests/out/last.eml").write_bytes(raw[0][1])
if delete and hits:
    for uid, _ in hits:
        m.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
    m.expunge()
    print("deleted %d" % len(hits))
m.logout()
