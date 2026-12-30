"""Reviewed final-game evidence. Never adjust the NBA pregame cutoff."""
from datetime import datetime

# NBA official scorer reports, page 1 (final) and page 9 (opening jump).
# https://statsdmz.nba.com/pdfs/20261020/20261020_OKCSAS_book.pdf
# https://statsdmz.nba.com/pdfs/20261216/20261216_LALMIN_book.pdf
# NBA scheduled UTC, ESPN listing UTC, observed period start UTC, home/away points.
DELAYED_FINALS = {
    ("0022600003", "401909090", "1610612759", "1610612760"): (
        "2026-10-21T01:30:00+00:00", "2026-10-21T01:50:00+00:00", "2026-10-21T01:52:00+00:00", 104, 116),
    ("0022600380", "401910129", "1610612750", "1610612747"): (
        "2026-12-17T02:30:00+00:00", "2026-12-17T02:47:00+00:00", "2026-12-17T02:47:00+00:00", 118, 121),
}


def reviewed_delay(key, stamp, home, away, status, hs, aws, event):
    record = DELAYED_FINALS.get((key, event["id"], home, away))
    if not record or status != "final" or not event.get("final") or event.get("status") != "STATUS_FINAL":
        return False
    scheduled, listed, started, h, a = record
    return (event["key"] == (home, away) and stamp == datetime.fromisoformat(scheduled)
            and event["start_utc"] == datetime.fromisoformat(listed)
            and event["start_utc"] <= datetime.fromisoformat(started)
            and str(hs) == str(h) and str(aws) == str(a)
            and (event["home"]["score"], event["away"]["score"]) == (h, a))


# https://statsdmz.nba.com/pdfs/20261129/20261129_NOPPOR_book.pdf pp. 1, 20
# Both substitutions at 00:02.9 of Q4. This is neither a DNP nor positive minutes.
ZERO_REASON = "NBA 20261129_NOPPOR_book p20 Q4 00:02.9 in/out"
