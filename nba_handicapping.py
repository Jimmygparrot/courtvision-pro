"""Read-only NBA game analysis and a user-supplied futures board."""
from datetime import datetime, timedelta
from statistics import mean
from math import isfinite
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
# Transcribed from the user's NBA Championship Winner screenshot.
FUTURES = {
    "San Antonio Spurs": 235, "Boston Celtics": 640, "Oklahoma City Thunder": 850,
    "Minnesota Timberwolves": 1000, "Philadelphia 76ers": 1000, "New York Knicks": 1200,
    "Los Angeles Lakers": 1700, "Houston Rockets": 1800, "Detroit Pistons": 2100,
    "Miami Heat": 2200, "Denver Nuggets": 2500, "Toronto Raptors": 2700,
    "Portland Trail Blazers": 3500, "Cleveland Cavaliers": 4500, "Golden State Warriors": 5000,
    "Indiana Pacers": 6000, "Orlando Magic": 6500, "Atlanta Hawks": 8000,
    "Memphis Grizzlies": 10000, "Dallas Mavericks": 17500, "Phoenix Suns": 45000,
    "Charlotte Hornets": 100000, "Utah Jazz": 150000, "Washington Wizards": 150000,
    "Chicago Bulls": 200000, "New Orleans Pelicans": 200000, "Los Angeles Clippers": 200000,
    "Milwaukee Bucks": 200000, "Brooklyn Nets": 200000, "Sacramento Kings": 200000,
}


def implied(price):
    if not isfinite(price) or abs(price) < 100:
        raise ValueError("Use American odds of −100 or lower or +100 or higher.")
    return 100 / (100 + price) if price > 0 else -price / (100 - price)


def market(prices):
    raw = [implied(price) for price in prices]
    return [p / sum(raw) for p in raw]


def fair(p):
    if not 0 < p < 1:
        return "—"
    return f"{(100 * (1-p) / p if p <= .5 else -100 * p / (1-p)):+.0f}"


def form(row, side):
    team = row[side + "_team_id"]
    tip = row["canonical_tipoff"].astimezone(ET).date()
    games = {}
    for g in (row.get("manifest") or {}).get("team_results") or []:
        if not g or g["game_date"] >= tip.isoformat() or g["game_id"] == row["game_id"]:
            continue
        if team not in (g["home_team_id"], g["away_team_id"]):
            continue
        a, h = g["away_score"], g["home_score"]
        if a is None or h is None or min(a, h) <= 0 or a == h:
            continue
        pts, opp = (h, a) if team == g["home_team_id"] else (a, h)
        games[g["game_id"]] = (g["game_date"], pts, opp)
    recent = sorted(games.values(), reverse=True)[:10]
    if len(recent) < 5:
        return None
    pf = mean(x[1] for x in recent)
    pa = mean(x[2] for x in recent)
    rest = (tip - datetime.fromisoformat(recent[0][0]).date()).days - 1
    return dict(team=row[side + "_team"], n=len(recent), wins=sum(a>b for _,a,b in recent),
                pf=pf, pa=pa, net=pf-pa, rest=rest)


def scores(away, home, away_loss=0., home_loss=0.):
    # Divide a two-point home advantage equally so the total stays unchanged.
    return (round((away["pf"] + home["pa"]) / 2 - 1 - away_loss, 1),
            round((home["pf"] + away["pa"]) / 2 + 1 - home_loss, 1))


def compare(diff, positive, negative):
    diff = round(diff, 2)
    if not diff:
        return "Even with the line"
    unit = "point" if abs(diff) == 1 else "points"
    return f"{positive if diff > 0 else negative} by {abs(diff):g} {unit}"


def pregame(row, now):
    return (row["canonical_status"] == "scheduled" and now < row["canonical_tipoff"]
            and row["created_at"] < row["canonical_tipoff"])


def championship(st):
    st.subheader("NBA championship winner")
    st.caption("30 teams · Prices from your screenshot · No live feed or confirmed quote time")
    st.write("Implied % is the break-even chance at that price. Market share divides each chance "
             "by the sum for all teams to remove the overall markup proportionally.")
    teams = list(FUTURES)
    weights = market(FUTURES.values())
    team = st.selectbox("Find a team", sorted(teams), index=sorted(teams).index(teams[0]))
    with st.container(border=True):
        st.markdown(f"**{team}** · {FUTURES[team]:+d}")
        st.write(f"Implied {implied(FUTURES[team]):.2%} · Market share {weights[teams.index(team)]:.2%}")
        price = st.number_input("Compare another price (American)", value=None, step=1,
                                key="cv_future_" + team)
        if price is not None:
            try:
                st.write(f"New break-even chance {implied(price):.2%}")
            except ValueError as exc:
                st.warning(str(exc))
    st.dataframe([{"Team": t, "Odds": f"{FUTURES[t]:+d}", "Implied": f"{implied(FUTURES[t]):.2%}",
                   "Market share": f"{w:.2%}"} for t,w in zip(teams, weights)],
                 hide_index=True, width="stretch")
    st.caption(f"Implied total {sum(map(implied, FUTURES.values())):.1%}. "
               "Market shares are estimates from the prices, not CourtVision title forecasts.")


def matchup(st, row, away, home, now):
    a, h = row["away_team"], row["home_team"]
    key = "cv_hcap_" + str(row["game_id"])
    active = pregame(row, now)
    with st.container(border=True):
        st.caption(f"{row['canonical_status'].title()} · {row['canonical_tipoff'].astimezone(ET):%I:%M %p} ET")
        st.markdown(f"**Saved winner · {row['predicted_winner']} · {row['win_probability']:.1%}**")
        st.caption(f"Recorded {row['created_at'].astimezone(ET):%b %d, %I:%M %p} ET")
    if not active:
        st.info("Pregame comparisons are closed. Showing the saved pick and original form estimates.")
    st.subheader("Score estimate")
    if away and home:
        losses = [0., 0.]
        if active:
            with st.expander("Injury adjustments"):
                st.write("Enter estimated points lost for each team. No live injury report is connected. "
                         "These deductions only affect the score, spread and total.")
                losses = [st.number_input(t + " points lost", 0., 50., 0., .5, key=key+s)
                          for t,s in ((a,"away"),(h,"home"))]
        x, y = scores(away, home, *losses)
        with st.container(border=True):
            if any(losses):
                st.caption("Manual injury scenario")
            st.write(f"{a} · **{x:.1f}**")
            st.write(f"{h} · **{y:.1f}**")
            st.markdown(f"Home spread **{x-y:+.1f}** · Total **{x+y:.1f}**")
            for t in (away, home):
                rest = "back-to-back" if not t["rest"] else f"{t['rest']} days off"
                st.caption(f"{t['team']} · {t['wins']}–{t['n']-t['wins']} · {rest}")
        st.caption("Experimental form estimate. It can disagree with the saved winner model. "
                   "A projected margin is not a cover probability.")
        if active:
            spread = st.number_input(h + " sportsbook spread", -100., 100., value=None,
                                     step=.5, placeholder="Example −3.5", key=key+"spread")
            if spread is not None:
                st.write("Spread lean · " + compare(y-x+spread, h, a))
            total = st.number_input("Sportsbook total", 0.5, 500., value=None, step=.5,
                                    placeholder="Example 224.5", key=key+"total")
            if total is not None:
                st.write("Total lean · " + compare(x+y-total, "Over", "Under"))
    else:
        st.info("Score estimates need at least five earlier results for each team.")
    if not active:
        return
    st.subheader("Moneyline")
    st.caption("Enter both prices from the same book. Uses the original saved win chances. "
               "Manual entries reset when you leave this matchup.")
    probs = [float(row[s+"_win_probability"]) for s in ("away","home")]
    prices = [st.number_input(f"{t} · {p:.1%} win · fair {fair(p)}", value=None, step=1,
                              key=key+"ml"+str(i), placeholder="American odds")
              for i,(t,p) in enumerate(zip((a,h),probs))]
    if None not in prices:
        try:
            shares = market(prices)
        except ValueError as exc:
            st.warning(str(exc))
            return
        for team, p, q, price in zip((a,h), probs, shares, prices):
            with st.container(border=True):
                st.markdown(f"**{team}** · {price:+d}")
                st.write(f"No-vig market {q:.1%} · Model gap {(p-q)*100:+.1f} pp")
                st.write(f"Break-even {implied(price):.1%} · Estimated return {(p/implied(price)-1):+.1%}")
        with st.expander("Kelly calculator · theoretical only"):
            st.write("Uses the saved winner probabilities and entered prices. The rankings and injury "
                     "scenario do not change this calculation. Small errors in probability can overstate "
                     "the result. Zero means no positive estimated edge.")
            for team,p,price in zip((a,h),probs,prices):
                fraction = kelly(p,price)
                st.write(f"{team} · Full Kelly {fraction:.2%} · Quarter Kelly {fraction/4:.2%}")
        st.caption("The gap is in percentage points. Estimated net return includes the quoted price "
                   "and depends on how accurate the saved probabilities are.")



SYSTEMS = ("Elo", "Massey", "Colley", "Pythagorean")


def valid_games(rows, ids, day):
    season = day.year - int(day.month < 10)
    games = {}
    for r in rows:
        gid = r["game_id"]
        if not gid.startswith(f"002{season%100:02d}"):
            continue
        tip = r["tipoff_utc"]
        a,h = r["away_team_id"], r["home_team_id"]
        x,y = r["away_score"], r["home_score"]
        if (tip.astimezone(ET).date() >= day or a not in ids or h not in ids or a == h
                or None in (x,y) or min(x,y) <= 0 or x == y or r.get("disputed")):
            continue
        record = (tip,gid,a,h,x,y)
        if gid in games and games[gid] != record:
            raise ValueError("Conflicting game results. Rankings paused.")
        games[gid] = record
    return sorted(games.values())


def ratings(games, ids, weights):
    import numpy as np
    n = len(ids)
    if len(weights) != 4 or min(weights) < 0 or sum(weights) <= 0:
        raise ValueError("Choose at least one rating system.")
    ix = {tid:i for i,tid in enumerate(ids)}
    lap = np.zeros((n,n))
    elo = np.full(n,1500.)
    pf,pa,record = np.zeros((3,n))
    for _,_,away,home,x,y in games:
        i,j = ix[away],ix[home]
        change = 20*((x>y) - 1/(1+10**((elo[j]-elo[i])/400)))
        elo[i] += change
        elo[j] -= change
        lap[i,i] += 1
        lap[j,j] += 1
        lap[i,j] -= 1
        lap[j,i] -= 1
        pf[i] += x
        pa[i] += y
        pf[j] += y
        pa[j] += x
        record[i] += 1 if x>y else -1
        record[j] -= 1 if x>y else -1
    if n < 2 or np.linalg.matrix_rank(lap) != n-1:
        raise ValueError("More games are needed to connect all teams in the rankings.")
    massey = np.linalg.solve(lap + np.ones_like(lap)/n, pf-pa)
    colley = np.linalg.solve(lap + 2*np.eye(n), 1+record/2)
    pyth = 1/(1+(pa/pf)**14)
    raw = np.column_stack((elo,massey,colley,pyth))
    rounded = raw.round(10)
    # Average tied places. Each system contributes on the same scale.
    delta = rounded[:,None,:] - rounded[None,:,:]
    pct = ((delta>0).sum(axis=1) + ((delta==0).sum(axis=1)-1)/2)*100/(n-1)
    blend = np.average(pct,axis=1,weights=weights)
    result = {}
    for i,t in enumerate(ids):
        gp = int(lap[i,i])
        wins = int((gp+record[i])/2)
        result[t] = {"Rank":1+int((blend.round(9)>round(float(blend[i]),9)).sum()),
                     "Score":float(blend[i]), "W–L":f"{wins}–{gp-wins}",
                     **dict(zip(SYSTEMS,map(float,raw[i]))), "percentiles":pct[i].tolist()}
    return result


def kelly(p, price):
    if not 0 <= p <= 1:
        raise ValueError("Invalid win probability")
    q = implied(price)
    return max(0.,(p-q)/(1-q))


def league(st, day):
    import db
    from canonical_schedule import NBA_TEAMS
    from verified_player_stats import boundary

    @st.cache_data(ttl=300, show_spinner=False)
    def fetch(cutoff):
        season = cutoff.year - int(cutoff.month < 10)
        start = cutoff.replace(year=season,month=10,day=1)
        with db.connect() as conn:
            conn.read_only = True
            return conn.execute("""
                SELECT game_id, tipoff_utc, home_team_id, away_team_id, home_score, away_score
                FROM public.nba_expected_player_boxes
                WHERE disputed IS FALSE AND home_score IS NOT NULL AND away_score IS NOT NULL
                  AND tipoff_utc >= %s AND tipoff_utc < %s
                ORDER BY tipoff_utc, game_id
            """,(boundary(start),boundary(cutoff))).fetchall()

    try:
        rows = fetch(day)
    except (db.HistoryUnavailable,db.psycopg.Error):
        st.warning("League results could not be loaded. Try again shortly.")
        return
    names = {tid:t["full_name"] for tid,t in NBA_TEAMS.items()}
    st.subheader("League power rankings")
    with st.expander("Adjust the four weights"):
        st.caption("Equal by default. Set a weight to zero to leave that system out. Changes apply here only.")
        weights = [st.slider(label,0,100,25,5,key="power_"+label) for label in SYSTEMS]
    try:
        games = valid_games(rows,names,day)
        table = ratings(games,list(names),weights)
    except ValueError as err:
        st.info(str(err))
        return
    order = sorted(table,key=lambda t:(table[t]["Rank"],names[t]))
    latest = games[-1][0].astimezone(ET).date()
    st.caption(f"{len(order)} teams · {len(games)} regular-season results · Latest game {latest:%b %d, %Y} ET")
    if (day-latest).days>1:
        st.warning("The latest result is older than yesterday. Check schedule coverage.")
    st.write("The score combines each team's league position in four systems on a 0–100 scale. "
             "It measures relative strength, not win probability or point spread.")
    st.caption(" · ".join(f"{k} {v/sum(weights):.0%}" for k,v in zip(SYSTEMS,weights)))
    st.dataframe([{"#":table[t]["Rank"],"Team":names[t],"Score":round(table[t]["Score"],1),
                   "W–L":table[t]["W–L"]} for t in order],hide_index=True,width="stretch",height=400)
    st.subheader("Compare teams")
    a = st.selectbox("First team",order,format_func=names.get,key="cv_rank_first")
    b = st.selectbox("Second team",[t for t in order if t!=a],format_func=names.get,key="cv_rank_second")
    for t in (a,b):
        r=table[t]
        st.markdown(f"**#{r['Rank']} {names[t]}** · {r['Score']:.1f}/100 · {r['W–L']}")
    st.dataframe([{"System":s,names[a]:round(table[a]["percentiles"][k],1),
                   names[b]:round(table[b]["percentiles"][k],1)} for k,s in enumerate(SYSTEMS)],
                 hide_index=True,width="stretch")
    st.caption("Each column shows league percentiles before weighting. Ties share the average position.")
    with st.expander("Raw ratings and assumptions"):
        st.write("Elo starts at 1,500 and updates after each result with K=20. Massey estimates "
                 "point margins adjusted for opponents. Colley uses wins, losses and opponent strength. "
                 "Pythagorean expectation uses scoring and points allowed with exponent 14.")
        st.write("Only available undisputed results before today Eastern are included. No adjustment "
                 "for injuries or venue here. The systems share inputs and their weights are experimental.")
        st.dataframe([{"Team":names[t],"Elo":round(table[t]["Elo"],1),
                       "Massey":round(table[t]["Massey"],2),"Colley":round(table[t]["Colley"],3),
                       "Pythagorean":f"{table[t]['Pythagorean']:.1%}"} for t in order],
                     hide_index=True,width="stretch")


def render_handicapping():
    import streamlit as st
    st.subheader("Handicapping")
    view = st.segmented_control("Market", ["Rankings", "Games", "Championship"], default="Rankings",
                                key="cv_hcap_market", width="stretch", wrap=True)
    if view in (None,"Rankings"):
        league(st,datetime.now(ET).date())
        return
    if view == "Championship":
        championship(st)
        return
    import db
    from prediction_dashboard import winner_records
    now = datetime.now(ET)
    day = now.date() + timedelta(days=int(st.radio("Game day", ["Today","Tomorrow"],
                                                   horizontal=True, key="cv_hcap_day") == "Tomorrow"))
    try:
        rows, _ = winner_records(day)
    except (db.HistoryUnavailable, db.psycopg.Error):
        st.warning("Saved winner picks are unavailable. Try again shortly.")
        return
    if not rows:
        st.info(f"No automatic winner picks saved for {day:%B %d}.")
        return
    rows = sorted(rows, key=lambda r: (not pregame(r, now), r["canonical_tipoff"]))
    forms = [(form(r,"away"), form(r,"home")) for r in rows]
    names = [r["away_team"]+" @ "+r["home_team"] for r in rows]
    ids = [r["game_id"] for r in rows]
    selected = st.selectbox(f"{day:%B %d} · {len(rows)} saved matchups", ids,
                            format_func=lambda gid: names[ids.index(gid)], key="cv_hcap_select_"+str(day))
    i = ids.index(selected)
    matchup(st, rows[i], *forms[i], now)
    with st.expander("All games · Unadjusted"):
        board = []
        for name, r, (a,h) in zip(names, rows, forms):
            item = {"Game": name, "Pick": r["predicted_winner"], "Win": f"{r['win_probability']:.1%}"}
            if a and h:
                x,y = scores(a,h)
                item.update({"Away": x, "Home": y, "Home spread": round(x-y,1), "Total": round(x+y,1)})
            board.append(item)
        st.dataframe(board, hide_index=True, width="stretch")
    with st.expander("Power rankings · Teams on this slate"):
        teams = {t["team"]:t for pair in forms for t in pair if t}
        st.dataframe([{"Rank": j, "Team": t["team"], "Net": round(t["net"],1),
                       "Scored": round(t["pf"],1), "Allowed": round(t["pa"],1), "Games": t["n"]}
                      for j,t in enumerate(sorted(teams.values(), key=lambda t:-t["net"]),1)],
                     hide_index=True, width="stretch")
    with st.expander("How the estimates work"):
        st.write("Rankings use average point differential in each team's last 10 available games "
                 "from the saved pregame data, with a minimum of five. Each score averages that team's "
                 "points scored and its opponent's points allowed. The home team gains one point and "
                 "the visitor loses one. This two-point home advantage is an untested assumption. "
                 "Rest is shown for context. No automatic injury or schedule-strength adjustment is applied.")
