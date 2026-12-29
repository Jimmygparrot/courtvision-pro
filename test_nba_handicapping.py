import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock
import nba_handicapping as n


class HandicapTests(unittest.TestCase):
    def setUp(self):
        tip = datetime(2026,12,29,19,tzinfo=n.ET)
        games = [dict(game_id=str(i),game_date=f"2026-12-{i:02}",home_team_id="H",
                      away_team_id="A",home_score=120,away_score=110) for i in range(15,29)]
        self.row = dict(game_id="next",away_team_id="A",home_team_id="H",away_team="Away",
                        home_team="Home",canonical_tipoff=tip,canonical_status="scheduled",
                        created_at=tip-timedelta(hours=3),manifest=dict(team_results=games),
                        home_win_probability=.6,away_win_probability=.4,
                        predicted_winner="Home",win_probability=.6)
        self.games = games
        self.tip = tip

    def test_futures(self):
        self.assertEqual(len(n.FUTURES),30)
        self.assertAlmostEqual(sum(n.market(n.FUTURES.values())),1)
        self.assertAlmostEqual(n.implied(235),100/335)

    def test_prices(self):
        self.assertEqual(n.market([-110,-110]),[.5,.5])
        self.assertAlmostEqual(n.implied(-150),.6)
        self.assertEqual(n.fair(.4),"+150")
        self.assertEqual(n.fair(.6),"-150")
        for bad in (-99, 0, 99, float("nan")):
            self.assertRaises(ValueError,n.implied,bad)

    def test_window(self):
        self.games[0]["home_score"]=180
        self.games.append(dict(self.games[-1],game_date="2026-12-29",game_id="late",home_score=170))
        t=n.form(self.row,"home")
        self.assertEqual((t["n"], t["pf"], t["rest"]),(10,120,0))

    def test_minimum(self):
        self.games[:]=self.games[:4]*3
        self.assertIsNone(n.form(self.row,"away"))

    def test_adjust(self):
        a,h=[n.form(self.row,s) for s in ("away","home")]
        self.assertEqual(n.scores(a,h),(109,121))
        self.assertEqual(n.scores(a,h,3,5),(106,116))
        self.assertEqual(n.scores(a,h),(109,121))

    def test_lines(self):
        self.assertEqual(n.compare(5-5,"H","A"),"Even with the line")
        self.assertEqual(n.compare(5-6.5,"H","A"),"A by 1.5 points")
        self.assertEqual(n.compare(-3+4,"H","A"),"H by 1 point")

    def test_tip(self):
        self.assertTrue(n.pregame(self.row,self.row["created_at"]))
        self.assertFalse(n.pregame(self.row,self.tip))
        self.assertFalse(n.pregame(dict(self.row,canonical_status="live"),self.row["created_at"]))

    def test_lock(self):
        st=MagicMock()
        n.matchup(st,self.row,None,None,self.tip)
        st.number_input.assert_not_called()

    def test_market_ui(self):
        st=MagicMock()
        st.number_input.side_effect=[0,0,-4,225,150,-160]
        n.matchup(st,self.row,n.form(self.row,"away"),n.form(self.row,"home"),self.row["created_at"])
        self.assertIn("Estimated return",str(st.write.call_args_list))
        self.assertIn("Home by 8",str(st.write.call_args_list))


class RankingTests(unittest.TestCase):
    ids = ["A","B","C"]
    games = [(1,"g1","A","B",110,100),(2,"g2","B","C",110,100),(3,"g3","A","C",120,100)]

    def test_ratings(self):
        r=n.ratings(self.games,self.ids,[1]*4)
        self.assertEqual(r["A"]["Rank"],1)
        self.assertEqual(r["C"]["Rank"],3)
        self.assertAlmostEqual(r["A"]["Massey"]-r["C"]["Massey"],20)
        self.assertAlmostEqual(r["B"]["Colley"],.5)
        self.assertAlmostEqual(r["B"]["Pythagorean"],.5)
        self.assertAlmostEqual(sum(row["Elo"] for row in r.values()),4500)

    def test_weights_and_ties(self):
        g=[(1,"g1","A","B",110,100),(2,"g2","B","C",110,100),(3,"g3","C","A",130,100)]
        for k in range(4):
            r=n.ratings(g,self.ids,[int(j==k) for j in range(4)])
            for row in r.values():
                self.assertAlmostEqual(row["Score"],row["percentiles"][k])
            if k==2:
                self.assertTrue(all(x["Rank"]==1 and x["Score"]==50 for x in r.values()))

    def test_guards(self):
        with self.assertRaises(ValueError):
            n.ratings(self.games,self.ids,[0]*4)
        with self.assertRaises(ValueError):
            n.ratings(self.games[:1],self.ids,[1]*4)

    def test_cutoff(self):
        day=datetime(2026,12,29,tzinfo=n.ET)
        r=dict(game_id="0022600450",tipoff_utc=day-timedelta(minutes=1),
               away_team_id="A",home_team_id="B",away_score=100,home_score=105)
        rows=[r,r,dict(r,game_id="0022600451",tipoff_utc=day),
              dict(r,game_id="0022600452",disputed=True),dict(r,game_id="0022500453")]
        self.assertEqual(len(n.valid_games(rows,self.ids,day.date())),1)
        with self.assertRaises(ValueError):
            n.valid_games([r,dict(r,home_score=109)],self.ids,day.date())

    def test_kelly(self):
        self.assertAlmostEqual(n.kelly(.55,100),.10)
        self.assertEqual(n.kelly(.45,-110),0)
        self.assertAlmostEqual(n.kelly(.6,-150),0)


if __name__ == "__main__":
    unittest.main()
