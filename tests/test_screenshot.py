import datetime as dt
import io
from zoneinfo import ZoneInfo

from PIL import Image

from clients import screenshot


def _badge(colour):
    img = Image.new("RGB", (140, 160), (20, 22, 30))  # the app's dark background
    img.paste(colour, (40, 60, 100, 100))
    return img


def test_badge_colours_tell_c_d_g_apart():
    assert screenshot._badge_colour(_badge((90, 170, 250))) == "C"
    assert screenshot._badge_colour(_badge((230, 190, 60))) == "D"
    assert screenshot._badge_colour(_badge((190, 225, 60))) == "G"
    assert screenshot._badge_colour(_badge((80, 210, 170))) == "TEAL"
    assert screenshot._badge_colour(_badge((150, 150, 160))) is None  # BN / IR+: grey


def test_rows_pair_each_name_with_the_line_below(monkeypatch):
    lines = [(30, 480, 40, "Forwards/Defensemen"),
             (358, 587, 40, "M. SCHEIFELE"), (360, 636, 40, "C\ufffdWPG"), (359, 678, 40, "No Game"),
             (359, 767, 40, "B. SCHENN 目"), (360, 814, 40, "Final L 1-2 @ TOR"),
             (357, 1125, 40, "A. TUCH"), (360, 1176, 40, "LW,RW . WSH")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_slot", lambda img, y, h: "C")
    image = Image.new("RGB", (1179, 2556))
    buf = io.BytesIO()
    image.save(buf, "PNG")
    rows = screenshot.read_roster(buf.getvalue())
    assert rows == [
        {"slot": "C", "name": "M. SCHEIFELE", "team": "WPG", "positions": ["C"], "tag": None},
        {"slot": "C", "name": "B. SCHENN", "team": "", "positions": [], "tag": None},
        {"slot": "C", "name": "A. TUCH", "team": "WSH", "positions": ["LW", "RW"], "tag": None},
    ]


def test_a_position_and_team_line_is_not_read_as_a_name(monkeypatch):
    # 2026-10-13: "C • SJ" came out as "C. SJ" and "D • WPG" as "D. WPG", read as players.
    lines = [(358, 587, 40, "M. CELEBRINI"), (360, 636, 40, "C. SJ"),
             (358, 787, 40, "N. PIONK"), (360, 836, 40, "D. WPG")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_slot", lambda img, y, h: "C")
    buf = io.BytesIO()
    Image.new("RGB", (1179, 2556)).save(buf, "PNG")
    assert [(r["name"], r["team"]) for r in screenshot.read_roster(buf.getvalue())] == [
        ("M. CELEBRINI", "SJ"), ("N. PIONK", "WPG")]


def test_a_wing_badge_that_wont_read_is_a_one_wing_players_wing(monkeypatch):
    lines = [(358, 587, 40, "F. FORSBERG"), (360, 636, 40, "LW • NSH"),
             (358, 787, 40, "A. TUCH"), (360, 836, 40, "LW,RW • WSH")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_slot", lambda img, y, h: "TEAL")
    buf = io.BytesIO()
    Image.new("RGB", (1179, 2556)).save(buf, "PNG")
    assert [r["slot"] for r in screenshot.read_roster(buf.getvalue())] == ["LW", None]


def test_a_matchup_reads_both_sides_the_slot_between_them_and_the_score(monkeypatch):
    # OCR lines as read from Nico's scrolled matchup screenshot (922 px wide).
    lines = [(300, 151, 38, "13.40 / 51.50"), (309, 202, 28, "159.79"), (445, 202, 28, "164.52"),
             (325, 740, 33, "0.00"), (532, 740, 34, "2.90"), (644, 742, 26, "O.EKMAN-LARSSON"),
             (37, 743, 27, "E. LINDELL"), (36, 777, 31, "D\ufffdDAL"), (330, 780, 34, "6.87"),
             (533, 780, 32, "10.64"), (784, 781, 24, "D\ufffdTOR"), (635, 812, 30, "Final (W)2-1 vs NYI"),
             (324, 1341, 33, "0.00"), (533, 1341, 33, "0.00"), (37, 1343, 27, "K.VEJMELKA"),
             (717, 1344, 27, "L.THOMPSON"), (443, 1376, 29, "BN"), (37, 1380, 28, "G\ufffdUTA"),
             (775, 1380, 27, "G.WSH"), (319, 1381, 33, "16.45"), (534, 1381, 32, "10.94")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_badge_colour", lambda badge: "D")
    buf = io.BytesIO()
    Image.new("RGB", (922, 2000)).save(buf, "PNG")
    shot = screenshot.read(buf.getvalue())
    assert shot["kind"] == "matchup"
    assert shot["score"] == (13.4, 51.5) and shot["projected"] == (159.79, 164.52)
    assert [r["slot"] for r in shot["rows"]] == ["D", "BN"]  # badge colour, then the badge's own text
    first = shot["rows"][0]
    assert first["mine"] == {"name": "E. LINDELL", "team": "DAL", "positions": ["D"], "points": 0.0, "projected": 6.87,
                             "status": None, "tag": None}
    assert first["theirs"] == {"name": "O. EKMAN-LARSSON", "team": "TOR", "positions": ["D"], "points": 2.9,
                               "projected": 10.64, "status": "Final (W)2-1 vs NYI", "tag": None}
    assert shot["rows"][1]["theirs"]["name"] == "L. THOMPSON"  # "G.WSH" below it isn't a player


def test_each_players_status_is_measured_from_his_own_name_line(monkeypatch):
    # 2026-10-17, OCR lines as read (590 px wide): the opponent's name boxes are
    # 2 px taller, and from them "No Game" sat exactly 2 heights below, so three
    # went unread and the night's score looked unfinished (the plan used box scores).
    lines = [(486, 681, 24, "T.ZEGRAS"), (209, 682, 24, "8.65"), (340, 682, 24, "9.80"), (23, 683, 22, "J.MCBAIN"),
             (283, 706, 20, "LW"), (23, 708, 19, "C,LW.UTA"), (341, 708, 23, "12.59"), (445, 708, 19, "C,LW,RWPHI"),
             (204, 709, 22, "12.86"), (22, 729, 22, "No Game"), (487, 730, 19, "No Game"),
             (457, 873, 24, "W.NYLANDER"), (208, 874, 24, "6.90"), (340, 874, 24, "7.25"), (22, 875, 22, "S.STAMKOS"),
             (281, 897, 22, "RW"), (23, 901, 18, "C,RW·NSH"), (468, 901, 19, "C,RW·TOR"), (205, 902, 20, "19.63"),
             (341, 902, 20, "17.88"), (22, 921, 21, "No Game"), (487, 921, 21, "No Game"),
             (23, 971, 19, "G.LANDESKOG"), (490, 970, 22, "M.BOLDY"), (23, 996, 18, "LW,RW.COL"),
             (456, 995, 19, "LW,RWMIN"), (23, 1018, 20, "Final (W)5-2vsPIT"), (487, 1018, 19, "No Game")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_badge_colour", lambda badge: "TEAL")
    buf = io.BytesIO()
    Image.new("RGB", (590, 1280)).save(buf, "PNG")
    shot = screenshot.read(buf.getvalue())
    assert [(r["mine"]["status"], r["theirs"]["status"]) for r in shot["rows"]] == [
        ("No Game", "No Game"), ("No Game", "No Game"), ("Final (W)5-2vsPIT", "No Game")]
    assert (shot["rows"][0]["mine"]["positions"], shot["rows"][0]["theirs"]["team"]) == (["C", "LW"], "PHI")


def test_a_team_page_is_not_a_matchup(monkeypatch):
    lines = [(358, 587, 40, "M. SCHEIFELE"), (360, 636, 40, "C\ufffdWPG")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_slot", lambda img, y, h: "C")
    buf = io.BytesIO()
    Image.new("RGB", (1179, 2556)).save(buf, "PNG")
    assert screenshot.read(buf.getvalue()) == {
        "kind": "team", "rows": [{"slot": "C", "name": "M. SCHEIFELE", "team": "WPG", "positions": ["C"],
                                   "tag": None}]}


def test_a_small_coloured_letter_still_counts_at_telegram_size():
    img = Image.new("RGB", (70, 120), (20, 22, 30))
    img.paste((230, 190, 60), (30, 50, 36, 60))  # a few gold pixels: a "D" letter shrunk by Telegram
    assert screenshot._badge_colour(img) == "D"


def test_transactions_read_adds_drops_and_trades_with_their_dates(monkeypatch):
    # OCR lines as read from Nico's League > Transactions screenshot (590 px wide).
    lines = [(194, 102, 21, "LeagueTransactions"),
             (22, 191, 27, "Drop"), (404, 195, 17, "jeu.oct.110:32AM"), (22, 233, 28, "Gwp"),
             (423, 236, 21, "A. Stolarz G (W)"),
             (22, 303, 21, "Add"), (374, 305, 18, "mer.sept.3010:30PM"), (24, 346, 20, "Bottomthree"),
             (412, 347, 19, "A.Nikishin D (FA)"),
             (22, 634, 20, "Trade"), (370, 637, 16, "mer.sept.3002:04PM"), (20, 677, 21, "Pastasauce"),
             (436, 678, 18, "Vanilla Thunder"), (20, 701, 22, "Trading away"), (456, 701, 22, "Trading away"),
             (21, 726, 19, "D.Cozens C"), (395, 726, 18, "K.Sherwood LW,RW"), (464, 750, 19, "J.TavaresC"),
             (22, 816, 21, "Add/Drop"), (372, 818, 18, "mer.sept.3002:03PM"), (23, 859, 20, "Pastasauce"),
             (387, 860, 18, "J.McCannC,LW(FA)"), (387, 900, 18, "J. Faulk D"),
             (22, 1146, 22, "Add")]  # cut off by the nav bar: no date, so left out
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_icon_action", lambda img, y, h: "add" if y < 880 else "drop")
    buf = io.BytesIO()
    Image.new("RGB", (590, 1280)).save(buf, "PNG")
    shot = screenshot.read(buf.getvalue())
    assert shot["kind"] == "transactions"
    rows = shot["rows"]
    assert [(r["type"], r["when"], r["teams"]) for r in rows] == [
        ("drop", (10, 1, 10, 32), ["Gwp"]), ("add", (9, 30, 22, 30), ["Bottomthree"]),
        ("trade", (9, 30, 14, 4), ["Pastasauce", "Vanilla Thunder"]), ("add/drop", (9, 30, 14, 3), ["Pastasauce"])]
    assert rows[0]["players"] == [{"name": "A. Stolarz", "positions": ["G"], "action": "drop"}]
    assert [(p["name"], p["action"]) for p in rows[2]["players"]] == [
        ("D. Cozens", "from:0"), ("K. Sherwood", "from:1"), ("J. Tavares", "from:1")]
    assert [(p["name"], p["positions"], p["action"]) for p in rows[3]["players"]] == [
        ("J. McCann", ["C", "LW"], "add"), ("J. Faulk", ["D"], "drop")]


def test_a_transactions_row_without_its_header_doesnt_join_the_row_above(monkeypatch):
    # 2026-10-05: rows took the player of the row below when its header wasn't
    # read, and Stolarz (Gwp's add) went on Nico's roster.
    lines = [(194, 102, 21, "LeagueTransactions"),
             (22, 191, 27, "Add"), (404, 195, 17, "mer.sept.3010:59AM"), (22, 233, 28, "Nico's Groovy Team"),
             (423, 236, 21, "E. Lindell D (FA)"),
             (22, 303, 21, "Add"), (374, 305, 18, "mer.sept.3O10:58AM"), (24, 346, 20, "Gwp"),  # date misread
             (412, 347, 19, "A. Stolarz G (FA)"),
             (22, 529, 21, "Add/Drop"), (374, 531, 18, "mer.sept.3009:00AM"), (24, 572, 20, "Bottomthree"),
             (412, 573, 19, "A. Nikishin D (FA)"), (412, 600, 19, "J. Faulk D"), (412, 640, 19, "J. McCann C")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_icon_action", lambda img, y, h: "add" if y < 590 else "drop")
    buf = io.BytesIO()
    Image.new("RGB", (590, 1280)).save(buf, "PNG")
    rows = screenshot.read(buf.getvalue())["rows"]
    assert [(r["teams"], [(p["name"], p["action"]) for p in r["players"]]) for r in rows] == [
        (["Nico's Groovy Team"], [("E. Lindell", "add")]),  # the undated header still ends the row
        (["Bottomthree"], [("A. Nikishin", "add"), ("J. Faulk", "drop")])]  # McCann: a second drop, a lost row


def test_a_website_row_keeps_the_players_level_with_it(monkeypatch):
    # Gwp's row (Lindholm) has no date read, so its player is nearest Lazy Lew's
    # row; Bellova's two drops at one minute are two rows, one unread.
    lines = [(57, 43, 27, "Transactions"),
             (123, 184, 17, "VasilyPodkolzinEDM-LW,RW"), (124, 202, 17, "Free Agent"), (827, 205, 17, "Lazy Lew"),
             (796, 221, 17, "Oct2,3:21am"), (124, 223, 17, "MatthewWoodNSH-C,Rw"), (123, 241, 17, "To Waivers"),
             (122, 266, 19, "Elias Lindholm Bos-c"), (851, 270, 18, "GWp"), (122, 284, 20, "Free Agent"),
             (124, 330, 17, "YakovTreninMIN-C"), (123, 348, 17, "To Waivers"), (827, 334, 17, "Bellova"),
             (796, 350, 17, "Oct4,9:44am"),
             (124, 372, 17, "IvanBarbashevVGK-C,LW"), (123, 390, 17, "To Waivers")]
    rows = _read(monkeypatch, lines, (974, 900), dt.datetime(2026, 10, 5, 8, 0, tzinfo=ZoneInfo("Europe/Helsinki")))["rows"]
    assert [(r["teams"], [(p["name"], p["action"]) for p in r["players"]]) for r in rows] == [
        (["Lazy Lew"], [("Vasily Podkolzin", "add"), ("Matthew Wood", "drop")]),
        (["Bellova"], [("Yakov Trenin", "drop")])]


HELSINKI_NOW = dt.datetime(2026, 10, 2, 10, 30, tzinfo=ZoneInfo("Europe/Helsinki"))


def _read(monkeypatch, lines, size, now=HELSINKI_NOW):
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    buf = io.BytesIO()
    Image.new("RGB", size).save(buf, "PNG")
    return screenshot.read(buf.getvalue(), now=now)


def test_the_websites_transactions_page_reads_full_names_and_eastern_times(monkeypatch):
    # OCR lines from Nico's yahoo.com Transactions screenshot at Telegram's size (974 px wide).
    lines = [(57, 43, 27, "Transactions"), (811, 116, 17, "AllTeamsY"),
             (123, 184, 17, "VasilyPodkolzinEDM-LW,RW"), (124, 202, 17, "Free Agent"), (827, 205, 17, "Lazy Lew"),
             (796, 221, 17, "Oct2,3:21am"), (124, 223, 17, "MatthewWoodNSH-C,Rw"), (123, 241, 17, "To Waivers"),
             (122, 276, 19, "Elias Lindholm Bos-c目"), (851, 280, 18, "GWp"), (122, 294, 20, "Free Agent"),
             (797, 294, 19, "Oct2,3:04 am"),
             (123, 756, 18, "Dylan CozensoTT-c"), (726, 759, 17, "Vanilla Thunder( Mikael)"), (620, 767, 17, "Traded to"),
             (789, 776, 17, "Sep 30, 7:04 am"), (125, 777, 17, "SethJarvisCAR-LW,RWIR-NR"),
             (748, 811, 22, "Pastasauce(fMikael)"), (125, 813, 17, "KieferSherwoodsJ-LW,Rw"),
             (620, 822, 18, "Traded to"), (788, 831, 17, "Sep30,7:04am"), (124, 832, 17, "JohnTavaresTOR-c"),
             (124, 866, 20, "Jared McCann SEA-C,Lw"), (814, 867, 20, "Pastasauce"),
             (123, 885, 17, "Free Agent"), (789, 885, 17, "Sep30,7:03am")]
    shot = _read(monkeypatch, lines, (974, 900))
    assert shot["kind"] == "transactions"
    rows = shot["rows"]
    assert [(r["type"], r["when"], r["teams"]) for r in rows] == [
        ("add/drop", (10, 2, 10, 21), ["Lazy Lew"]), ("add", (10, 2, 10, 4), ["GWp"]),  # 3:21 am in New York
        ("trade", (9, 30, 14, 4), ["Pastasauce", "Vanilla Thunder"]), ("add", (9, 30, 14, 3), ["Pastasauce"])]
    assert rows[0]["players"] == [{"name": "Vasily Podkolzin", "positions": ["LW", "RW"], "action": "add"},
                                  {"name": "Matthew Wood", "positions": ["C", "RW"], "action": "drop"}]
    assert [(p["name"], p["action"]) for p in rows[2]["players"]] == [
        ("Dylan Cozens", "from:0"), ("Seth Jarvis", "from:0"), ("Kiefer Sherwood", "from:1"),
        ("John Tavares", "from:1")]


def test_a_block_cut_off_at_the_bottom_of_the_website_is_left_out(monkeypatch):
    lines = [(124, 443, 17, "JackMcBainUTA-C,LW"), (123, 461, 17, "Free Agent"), (771, 465, 16, "Nico'sGroovyTeam"),
             (790, 482, 14, "Oct1,11:48am")]  # Schenn's drop is below the screen's edge
    assert _read(monkeypatch, lines, (974, 490))["rows"] == []


def test_the_league_chat_reads_moves_dated_relative_to_when_it_was_sent(monkeypatch):
    # OCR lines from Nico's league chat screenshots at Telegram's size (590 px wide), joined.
    lines = [(61, 33, 25, "10:18N"),  # the phone's clock: taken at 10:18
             (97, 204, 23, "Yahoo Fantasy"), (287, 207, 19, "hiera18:48"),
             (96, 233, 24, "Nico's Groovy Team added Jack McBain"), (97, 262, 24, "anddroppedBraydenSchenn"),
             (147, 325, 20, "JackMcBainUTA-C,LW"), (149, 362, 24, "Brayden Schenn NYI-C,LW"),
             (97, 685, 27, "Yahoo Fantasy"), (296, 691, 19, "hiera20:18"),
             (96, 715, 26, "Nico's Groovy Team dropped Sergei"), (95, 745, 24, "Murashov"),
             (148, 807, 23, "Sergei Murashov PIT-G"),
             (97, 922, 25, "Yahoo Fantasy"), (297, 926, 23, "13mago"),
             (97, 951, 26, "Gwp added Elias Lindholm"), (147, 1015, 21, "EliasLindholmBos-C"),
             (29, 1078, 21, "Hitthe+(plus)iconto createa poll"), (108, 1176, 24, "Add a message")]
    rows = _read(monkeypatch, lines, (590, 1280))["rows"]
    assert [(r["type"], r["when"], r["teams"]) for r in rows] == [  # newest first
        ("add", (10, 2, 10, 5), ["Gwp"]), ("drop", (10, 1, 20, 18), ["Nico'sGroovyTeam"]),
        ("add/drop", (10, 1, 18, 48), ["Nico'sGroovyTeam"])]
    assert rows[2]["players"] == [{"name": "Jack McBain", "positions": ["C", "LW"], "action": "add"},
                                  {"name": "Brayden Schenn", "positions": ["C", "LW"], "action": "drop"}]
    assert rows[1]["players"][0]["name"] == "Sergei Murashov"  # the wrapped sentence, the card's name


def test_the_league_chat_reads_processed_claims_and_moves_sent_together(monkeypatch):
    lines = [(96, 185, 26, "Yahoo Fantasy"), (295, 190, 18, "avant-hiera10:49"),
             (97, 216, 22, "ViktoriosaddedEastonCowan"), (148, 279, 21, "EastonCowanToR-LW"),
             (135, 384, 21, "Transactionshavebeenprocessed"), (108, 477, 25, "2 new transactions"),
             (156, 543, 23, "Jyri(Gwp)"), (153, 574, 21, "AnthonyStolarzToR-G"),
             (97, 789, 24, "Nico's Groovy Team added Esa Lindell"), (150, 851, 21, "Esa Lindell DAL-D"),
             (424, 947, 19, "Joakim,Thomas"),
             (97, 982, 24, "Vantaa added Joey Daccord")]  # its card hidden by the poll tip: the sentence will do
    monkeypatch.setattr(screenshot, "_icon_action", lambda *a: "add")
    rows = _read(monkeypatch, lines, (590, 1280))["rows"]
    assert [(r["teams"], [p["name"] for p in r["players"]]) for r in rows] == [
        (["Vantaa"], ["Joey Daccord"]), (["Nico'sGroovyTeam"], ["Esa Lindell"]), (["Gwp"], ["Anthony Stolarz"]),
        (["Viktorios"], ["Easton Cowan"])]
    assert {r["when"] for r in rows} == {(9, 30, 10, 49)}  # sent together: the header's time for all


def test_chat_dates():
    now = dt.datetime(2026, 10, 2, 10, 18, tzinfo=ZoneInfo("Europe/Helsinki"))  # a Friday
    assert screenshot._chat_when("hier à 18:48", now) == (10, 1, 18, 48)
    assert screenshot._chat_when("avant-hier a13:16", now) == (9, 30, 13, 16)
    assert screenshot._chat_when("13m ago", now) == (10, 2, 10, 5)
    assert screenshot._chat_when("2h ago", now) == (10, 2, 8, 18)
    assert screenshot._chat_when("Yesterday at 6:48 PM", now) == (10, 1, 18, 48)
    assert screenshot._chat_when("lun. à 09:00", now) == (9, 28, 9, 0)
    assert screenshot._chat_when("Not for everyone!", now) is None


def test_player_lines_split_the_name_from_a_glued_team_code():
    assert screenshot._player_line("KieferSherwoodsJ-LW,Rw") == {
        "name": "Kiefer Sherwood", "team": "SJ", "positions": ["LW", "RW"]}
    assert screenshot._player_line("JackMcBainUTA-C,LW")["name"] == "Jack McBain"
    assert screenshot._player_line("JamieDrysdalePHl-D")["team"] == "PHI"
    assert screenshot._player_line("Jean-Gabriel PageauNYI-C")["name"] == "Jean-Gabriel Pageau"
    assert screenshot._player_line("Free Agent") is None


def _shot(monkeypatch, lines, width=1179):
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    buf = io.BytesIO()
    Image.new("RGB", (width, 2556)).save(buf, "PNG")
    return screenshot.read(buf.getvalue())


# OCR lines from Nico's League tab screenshot (2026-10-03, 1179 px wide): the
# rank digits 1-9 are missed, umlauts dropped, a logo's text read too.
STANDINGS_LINES = [
    (122.0, 67.0, 44.0, "10:524"), (390.0, 226.0, 40.0, "Not for everyone! ^"), (344.0, 369.0, 54.0, "Matchup"),
    (892.0, 371.0, 54.0, "League"), (252.0, 467.0, 42.0, "Bottom three"), (820.0, 468.0, 41.0, "0-0-0"),
    (997.0, 469.0, 38.0, "0.00"), (251.0, 708.0, 47.0, "Bahelin Boys"), (820.0, 709.0, 41.0, "2-1-0"),
    (999.0, 710.0, 39.0, "512.30"), (165.0, 739.0, 15.0, "ACouScou"),
    (251.0, 1431.0, 40.0, "Nico's Groovy Team"), (997.0, 1428.0, 42.0, "430.15"), (820.0, 1429.0, 41.0, "1-2-0"),
    (70.0, 1668.0, 44.0, "11"), (820.0, 1668.0, 41.0, "0-0-0"), (997.0, 1668.0, 42.0, "0.00"),
    (254.0, 1670.0, 38.0, "Jattilaisentie Giants"), (930.0, 2353.0, 53.0, "012"), (414.0, 2427.0, 33.0, "Games"),
]


def test_standings_rows_pair_each_team_with_its_record_and_points_for(monkeypatch):
    shot = _shot(monkeypatch, STANDINGS_LINES)
    assert shot["kind"] == "standings"
    assert shot["rows"] == [
        {"team": "Bottom three", "w": 0, "l": 0, "t": 0, "pf": 0.0},
        {"team": "Bahelin Boys", "w": 2, "l": 1, "t": 0, "pf": 512.3},
        {"team": "Nico's Groovy Team", "w": 1, "l": 2, "t": 0, "pf": 430.15},
        {"team": "Jattilaisentie Giants", "w": 0, "l": 0, "t": 0, "pf": 0.0},
    ]


# Nico's League tab after week 8 (2026-11-23) as Telegram's JPEG reads: some
# rows' record and points for come as one line, his highlighted row most often.
MERGED_STANDINGS_LINES = [
    (124.0, 480.0, 23.0, "Lollot Hontsaajat"), (412.0, 481.0, 20.0, "4-4-0"), (479.0, 481.0, 19.0, "1950.60"),
    (124.0, 539.0, 26.0, "Nico'sGroovyTeam"), (412.0, 541.0, 20.0, "4-4-01863.00"),
    (124.0, 598.0, 26.0, "Viktorios"), (412.0, 602.0, 20.0, "4-4-0:1789.60"),
    (124.0, 658.0, 30.0, "Gwp"), (410.0, 660.0, 22.0, "4-4-0"), (485.0, 661.0, 21.0, "1524.70"),
]


def test_a_record_and_points_for_read_as_one_line_split(monkeypatch):
    shot = _shot(monkeypatch, MERGED_STANDINGS_LINES, width=590)
    assert [(r["team"], r["w"], r["l"], r["t"], r["pf"]) for r in shot["rows"]] == [
        ("Lollot Hontsaajat", 4, 4, 0, 1950.6), ("Nico'sGroovyTeam", 4, 4, 0, 1863.0),
        ("Viktorios", 4, 4, 0, 1789.6), ("Gwp", 4, 4, 0, 1524.7)]
    assert screenshot._record_and_points("0-0-00.00") == ((0, 0, 0), "0.00")
    assert screenshot._record_and_points("4-4-0") is None


# OCR lines from the website's Standings table (Nico's screenshot after week 1,
# 949 px wide): Rank, Team, W-L-T, Pct, Pts, Waiver, Moves.
WEB_STANDINGS_LINES = [
    (20, 10, 22, "Standings"), (181, 10, 20, "Playoffs"), (39, 77, 22, "Rank"), (453, 77, 21, "W-L-T"),
    (748, 77, 21, "Waiver"), (108, 78, 21, "Team"), (554, 78, 20, "Pct"), (653, 78, 20, "Pts"),
    (856, 78, 21, "Moves"),
    (454, 119, 22, "1-0-0"), (527, 119, 22, "1.000"), (640, 119, 21, "244.50"), (145, 120, 21, "Lazy Lew"),
    (453, 211, 22, "1-0-0"), (526, 211, 21, "1.000"), (642, 211, 21, "198.80"), (147, 214, 17, "Bottom three"),
    (147, 394, 26, "Gwp"), (453, 395, 22, "1-0-0"), (526, 395, 22, "1.000"), (641, 395, 22, "175.15"),
    (763, 396, 21, "16"),
    (453, 671, 22, "0-1-0"), (527, 671, 22, ".000"), (763, 671, 22, "12"), (47, 672, 21, "13"),
    (641, 672, 18, "163.85"), (147, 673, 20, "Nico's Groovy Team"),
    (527, 716, 22, ".000"), (47, 717, 21, "14"), (453, 717, 21, "0-1-0"), (642, 717, 21, "150.05"),
    (763, 717, 21, "15"), (147, 718, 20, "Lollot Hontsaajat"),
]


def test_the_websites_standings_table_reads_too(monkeypatch):
    shot = _read(monkeypatch, WEB_STANDINGS_LINES, (949, 855))
    assert shot["kind"] == "standings"
    assert [(r["team"], r["w"], r["l"], r["t"], r["pf"]) for r in shot["rows"]] == [
        ("Lazy Lew", 1, 0, 0, 244.5), ("Bottom three", 1, 0, 0, 198.8), ("Gwp", 1, 0, 0, 175.15),
        ("Nico's Groovy Team", 0, 1, 0, 163.85), ("Lollot Hontsaajat", 0, 1, 0, 150.05)]


# From Nico's All Matchups screenshot (week 1): Lazy Lew is cut off at the bottom.
SCOREBOARD_LINES = [
    (461.0, 203.0, 42.0, "All Matchups"), (441.0, 253.0, 37.0, "Not for everyone!"), (200.0, 398.0, 41.0, "Week 1"),
    (969.0, 501.0, 38.0, "87.40"), (265.0, 511.0, 39.0, "Nico's Groovy Team"), (981.0, 561.0, 34.0, "175.62"),
    (262.0, 566.0, 34.0, "Nico ·0-0-0"), (961.0, 645.0, 36.0, "114.25"), (263.0, 654.0, 43.0, "Bahelin Boys"),
    (972.0, 705.0, 34.0, "166.68"), (264.0, 712.0, 33.0, "Musse ·0-0-0"), (147.0, 716.0, 17.0, "ACOUSCOU"),
    (969.0, 897.0, 38.0, "96.35"), (263.0, 910.0, 33.0, "HAN-NES"), (980.0, 955.0, 38.0, "174.62"),
    (262.0, 961.0, 37.0, "Klaus · 0-0-0"), (961.0, 1042.0, 35.0, "114.95"), (261.0, 1050.0, 44.0, "HC Bulju"),
    (73.0, 1079.0, 36.0, "14"), (962.0, 1101.0, 34.0, "204.09"), (264.0, 1108.0, 33.0, "Johannes ·O-0-0"),
    (388.0, 1652.0, 35.0, "MATCHUP OF.THE WEEK"),
    (955.0, 1729.0, 35.0, "80.65"), (273.0, 1733.0, 50.0, "Randy"), (962.0, 1788.0, 34.0, "162.98"),
    (275.0, 1794.0, 34.0, "Kalle ·0-0-0"), (940.0, 1872.0, 37.0, "134.85"), (275.0, 1882.0, 40.0, "Vantaa"),
    (957.0, 1934.0, 31.0, "206.77"), (274.0, 1936.0, 38.0, "Thomas · 0-0-0"),
    (955.0, 2278.0, 37.0, "119.20"), (262.0, 2289.0, 41.0, "Lazy Lew"), (979.0, 2338.0, 34.0, "207.19"),
    (262.0, 2344.0, 35.0, "Jere"), (357.0, 2344.0, 34.0, "0-0-0"),
]


def test_a_scoreboard_reads_each_matchup_with_scores_and_projections(monkeypatch):
    shot = _shot(monkeypatch, SCOREBOARD_LINES)
    assert shot["kind"] == "scoreboard" and shot["week"] == 1
    teams = shot["teams"]
    assert teams[0] == {"team": "Nico's Groovy Team", "score": 87.4, "projected": 175.62}
    assert teams[3] == {"team": "HC Bulju", "score": 114.95, "projected": 204.09}  # "O-0-0": a manager line
    assert [(teams[i]["team"], teams[j]["team"]) for i, j in shot["pairs"]] == [
        ("Nico's Groovy Team", "Bahelin Boys"), ("HAN-NES", "HC Bulju"), ("Randy", "Vantaa")]
    assert teams[-1] == {"team": "Lazy Lew", "score": 119.2, "projected": 207.19}  # its opponent is off screen


# OCR of Nico's week 2 matchup, top of the page, before any games (Oct 3).
PREGAME_LINES = [
    (996, 67, 43, "75"), (108, 68, 42, "12:20"), (335, 225, 42, "Not for everyone! ^"), (633, 369, 55, "Players"),
    (343, 370, 52, "Matchup"), (126, 372, 47, "Team"), (891, 373, 50, "League"),
    (111, 519, 30, "NICO'S GROOVY TEAM"), (714, 519, 30, "RETROT CHICKEN WINGS"), (298, 689, 39, "247.58"),
    (781, 689, 39, "188.96"), (105, 762, 45, "0/43"), (998, 764, 41, "0/35"), (474, 768, 36, "Games Played"),
    (975, 903, 41, "All Matchu"), (518, 904, 44, "Matchup Totals"), (180, 907, 34, "Week 2 1"),
    (416, 1034, 41, "0.00"), (683, 1035, 40, "0.00"), (1023, 1035, 39, "S. AHO"), (49, 1038, 33, "M. SCHEIFELE"),
    (405, 1085, 39, "20.38"), (683, 1085, 39, "26.25"),
]


def test_before_any_games_the_top_card_is_yahoos_projection_not_the_score(monkeypatch):
    shot = _shot(monkeypatch, PREGAME_LINES)
    assert shot["kind"] == "matchup"
    assert shot["score"] == (0.0, 0.0) and shot["projected"] == (247.58, 188.96)
    assert shot["week"] == 2 and shot["totals"]  # "Week 2 1": the picker's arrow read as a 1


# OCR of Nico's week 14 matchup (2026-12-29): the top of the page, then scrolled down, where the
# first row's name is cut off and its numbers were read as the score.
CARD_LINES = [
    (54, 244, 20, "NICO'SGROOVYTEAM"), (396, 244, 20, "VANILLA THUNDER"), (150, 285, 36, "34.45"),
    (354, 285, 36, "35.35"), (150, 332, 18, "34.45"), (401, 332, 18, "35.35"), (54, 370, 18, "7/47"),
    (237, 370, 18, "Games Played"), (500, 370, 18, "5/44"), (92, 440, 20, "Week 14"),
]
CUT_OFF_LINES = [
    (25, 229, 17, "D·WSH"), (210, 230, 19, "0.00"), (343, 230, 19, "0.00"), (501, 229, 17, "D·VGK"),
    (25, 250, 17, "Final (W)4-2vsEDM"), (407, 250, 17, "Final(L)3-4@MIN"),
]
WHOLE_ROW = [
    (25, 502, 18, "S. KNIGHT"), (210, 502, 19, "0.00"), (343, 502, 19, "7.95"), (449, 502, 18, "F. GUSTAVSSON"),
    (25, 526, 17, "G·CHI"), (210, 526, 19, "0.00"), (343, 526, 19, "0.00"), (501, 526, 17, "G·MIN"),
]


def _week_14(monkeypatch, lines):
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines + WHOLE_ROW)
    buf = io.BytesIO()
    Image.new("RGB", (590, 1280)).save(buf, "PNG")
    return screenshot.read(buf.getvalue())


def test_a_cut_off_rows_points_are_not_the_score(monkeypatch):
    shot = _week_14(monkeypatch, CUT_OFF_LINES)
    assert shot["kind"] == "matchup" and shot["score"] is None and shot["projected"] is None


def test_a_projection_equal_to_the_score_with_games_to_come_is_no_forecast(monkeypatch):
    shot = _week_14(monkeypatch, CARD_LINES)
    assert shot["score"] == (34.45, 35.35) and shot["projected"] is None
    over = [(x, y, h, {"7/47": "47/47", "5/44": "44/44"}.get(t, t)) for x, y, h, t in CARD_LINES]
    assert _week_14(monkeypatch, over)["projected"] == (34.45, 35.35)


def test_a_card_scrolled_past_its_score_gives_none(monkeypatch):
    shot = _week_14(monkeypatch, [line for line in CARD_LINES if line[1] > 300])
    assert shot["score"] is None and shot["projected"] is None


def test_the_week_label_survives_the_pickers_arrows():
    lines = lambda t: [(0, 0, 0, t)]
    assert screenshot._week_label(lines("Week 2 1")) == 2 and screenshot._week_label(lines("Week 19")) == 19
    assert screenshot._week_label(lines("Week 40")) is None and screenshot._week_label(lines("Weekly")) is None


# OCR of the website's week 1 matchup header Nico sent (2026-10-03).
WEB_MATCHUP_LINES = [
    (502, 47, 19, "CompareManagers"), (440, 106, 23, "87.40"), (634, 106, 23, "114.25"), (565, 111, 14, "vs"),
    (889, 120, 29, "BahelinBoys"), (16, 121, 28, "Nico'sGroovy Team"), (240, 154, 20, "Nico"),
    (888, 155, 18, "Musse"), (788, 171, 11, "ACOUSCOU"), (188, 182, 17, "0-0-0/9th"), (888, 182, 17, "0-0-0/3rd"),
    (451, 196, 18, "188.20"), (542, 196, 19, "Orig Proj"), (638, 196, 18, "165.01"), (542, 222, 19, "Live Proj"),
    (452, 223, 16, "175.62"), (639, 223, 17, "166.68"),
]


def test_the_websites_matchup_header_reads_yahoos_original_projection(monkeypatch):
    shot = _shot(monkeypatch, WEB_MATCHUP_LINES)
    assert shot == {"kind": "web_matchup", "teams": ("Nico'sGroovy Team", "BahelinBoys"), "score": (87.4, 114.25),
                    "orig": (188.2, 165.01), "live": (175.62, 166.68), "week": None}


def test_injury_tags_beside_a_name_are_read_on_the_team_page(monkeypatch):
    # Roadmap item 10 (2026-11-27, Guhle DTD in Yahoo): RapidOCR reads "DTD" in a box of its
    # own level with the name (a mock-up of the badge); sometimes run into the name.
    lines = [(358, 587, 40, "K. GUHLE"), (520, 592, 30, "DTD"), (360, 636, 40, "D\ufffdMTL"),
             (358, 787, 40, "N. PIONK DTD"), (360, 836, 40, "D\ufffdWPG"),
             (358, 987, 40, "M. SAMUELSS...O"), (360, 1036, 40, "D\ufffdBUF"),
             (358, 1187, 40, "A. TUCH"), (360, 1236, 40, "LW,RW\ufffdWSH")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_slot", lambda img, y, h: "D")
    buf = io.BytesIO()
    Image.new("RGB", (1179, 2556)).save(buf, "PNG")
    assert [(r["name"], r["tag"]) for r in screenshot.read_roster(buf.getvalue())] == [
        ("K. GUHLE", "DTD"), ("N. PIONK", "DTD"), ("M. SAMUELSS", "O"), ("A. TUCH", None)]


def test_points_run_into_a_long_name_are_split_off(monkeypatch):
    # 2026-12-08, OCR lines as read (590 px wide): the opponent's 0.00 ran into
    # "M. BRANDSEGG-NYGÅ...", so the row read as empty and his projection was lost.
    lines = [(207, 819, 23, "0.00"), (22, 820, 22, "R.RAKELL"), (341, 820, 19, "0.0OM.BRANDSEGG-NYGA."),
             (284, 842, 20, "BN"), (341, 845, 23, "10.10"), (23, 846, 18, "C,LW,RWPIT"), (202, 846, 21, "16.30"),
             (458, 846, 19, "LW,RWDET"), (23, 865, 22, "No Game"), (487, 866, 20, "No Game")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    buf = io.BytesIO()
    Image.new("RGB", (590, 1280)).save(buf, "PNG")
    shot = screenshot.read(buf.getvalue())
    assert shot["kind"] == "matchup"
    assert shot["rows"][0]["slot"] == "BN"
    assert shot["rows"][0]["theirs"] == {"name": "M. BRANDSEGG-NYGA", "team": "DET", "positions": ["LW", "RW"],
                                         "points": 0.0, "projected": 10.1, "status": "No Game", "tag": None}
    assert screenshot.split_points("-1.20 M. ROY") == ("-1.20", "M. ROY")
    assert screenshot.split_points("O.EKMAN-LARSSON") == (None, "O.EKMAN-LARSSON")  # an initial, no points
    assert screenshot.split_points("10.10") == (None, "10.10")


def test_injury_tags_on_a_matchup_from_text_or_an_unread_red_badge(monkeypatch):
    # Left: a "DTD" box; right: a tag run into the name; second row: a red, about square
    # badge OCR didn't read ("O"), and the centre column's "IR" slot is no player's tag.
    from PIL import ImageDraw
    lines = [(325, 740, 33, "0.00"), (532, 740, 34, "2.90"), (37, 743, 27, "K. GUHLE"), (190, 745, 20, "DTD"),
             (644, 742, 26, "O.EKMAN-LARSSON DTD"), (36, 777, 31, "D\ufffdMTL"), (330, 780, 34, "6.87"),
             (533, 780, 32, "10.64"), (784, 781, 24, "D\ufffdTOR"),
             (324, 1341, 33, "0.00"), (533, 1341, 33, "0.00"), (37, 1343, 27, "Q.HUGHES"),
             (717, 1344, 27, "L.THOMPSON"), (443, 1376, 29, "IR"), (37, 1380, 28, "D\ufffdVAN"),
             (775, 1380, 27, "G.WSH"), (319, 1381, 33, "16.45"), (534, 1381, 32, "10.94")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_badge_colour", lambda badge: "D")
    image = Image.new("RGB", (922, 2000), (18, 18, 20))
    ImageDraw.Draw(image).rectangle((180, 1346, 203, 1369), fill=(215, 40, 40))  # Hughes's "O"
    buf = io.BytesIO()
    image.save(buf, "PNG")
    rows = screenshot.read(buf.getvalue())["rows"]
    assert [(r["mine"]["name"], r["mine"]["tag"], r["theirs"]["name"], r["theirs"]["tag"]) for r in rows] == [
        ("K. GUHLE", "DTD", "O. EKMAN-LARSSON", "DTD"), ("Q. HUGHES", "O", "L. THOMPSON", None)]


def test_a_wide_red_badge_alone_is_no_tag():
    from PIL import ImageDraw
    image = Image.new("RGB", (922, 200), (18, 18, 20))
    ImageDraw.Draw(image).rectangle((180, 46, 226, 69), fill=(215, 40, 40))  # "DTD"-wide, unread
    assert screenshot._red_badge(image, 0, 320, 43, 27) == "?"
    assert screenshot._red_badge(image, 0, 170, 43, 27) is None


def test_a_tag_run_into_either_end_of_a_name_is_split_off():
    assert screenshot.split_tag("O B. SCHENN") == ("B. SCHENN", "O")  # the badge left of the name (a mock-up)
    assert screenshot.split_tag("M. SAMUELSS...DTD") == ("M. SAMUELSS", "DTD")
    assert screenshot.split_tag("K. GUHLE IR-LT") == ("K. GUHLE", "IR-LT")
    assert screenshot.split_tag("O.EKMAN-LARSSON") == ("O.EKMAN-LARSSON", None)  # an initial, no tag
    assert screenshot.split_tag("J. NEIGHBOURS") == ("J. NEIGHBOURS", None)


def test_negative_points_in_red_are_no_tag(monkeypatch):
    # A mock-up's opponent at -1.00, in red, ran into the span searched for a badge and read as "O".
    from PIL import ImageDraw
    lines = [(325, 740, 33, "0.00"), (528, 742, 28, "-1.00"), (37, 743, 27, "K. GUHLE"),
             (741, 745, 23, "B. CLARKE"), (36, 777, 31, "D�MTL"), (740, 777, 21, "D�NYR")]
    monkeypatch.setattr(screenshot, "_read_lines", lambda img: lines)
    monkeypatch.setattr(screenshot, "_badge_colour", lambda badge: "D")
    image = Image.new("RGB", (922, 1000), (18, 18, 20))
    ImageDraw.Draw(image).rectangle((560, 746, 598, 768), fill=(230, 60, 60))  # the "00" of -1.00
    buf = io.BytesIO()
    image.save(buf, "PNG")
    row = screenshot.read(buf.getvalue())["rows"][0]
    assert (row["mine"]["tag"], row["theirs"]["name"], row["theirs"]["tag"]) == (None, "B. CLARKE", None)
