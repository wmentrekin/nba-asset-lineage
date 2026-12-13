"""TEMPORARY (delete before merge): write the Memphis-relevant rows of the live feed to a fixture.

Keeps every row of a GroupSort that touches Memphis, plus every row of any player who appears in
one (so the signed-elsewhere expiry rule can see him), on or after the given start date.
"""

import hashlib
import json
import sys

from lineage.fetch import FEED_URL, fetch_payload
from lineage.teams import MEM_TEAM_ID


def main(out_path: str, start: str) -> None:
    raw = fetch_payload(FEED_URL)
    rows = json.loads(raw)["NBA_Player_Movement"]["rows"]
    recent = [r for r in rows if r["TRANSACTION_DATE"][:10] >= start]
    mem_groups = {
        r["GroupSort"]
        for r in recent
        if int(r["TEAM_ID"] or 0) == MEM_TEAM_ID or int(r["Additional_Sort"] or 0) == MEM_TEAM_ID
    }
    players = {int(r["PLAYER_ID"]) for r in recent if r["GroupSort"] in mem_groups} - {0}
    kept = [r for r in recent if r["GroupSort"] in mem_groups or int(r["PLAYER_ID"] or 0) in players]
    payload = {"NBA_Player_Movement": {"rows": kept}}
    with open(out_path, "w") as fh:
        json.dump(payload, fh, indent=1)
        fh.write("\n")
    print(f"feed sha256={hashlib.sha256(raw).hexdigest()} rows={len(rows)} kept={len(kept)}")
    print(f"earliest feed row {min(r['TRANSACTION_DATE'] for r in rows)}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
