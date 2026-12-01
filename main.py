"""賽事提醒主程式。

用法：
  python main.py preview      抓賽程印在畫面上（不碰 Telegram，最適合第一次測試）
  python main.py calendar     產生 docs/calendar.ics（給 iPhone 行事曆訂閱）
  python main.py digest       推播「接下來 30 小時」摘要（一天只送一次）
  python main.py digest --force   忽略時間與去重限制，強制送出
  python main.py remind       推播即將開賽的比賽（開賽前 20 分鐘內）
  python main.py results      推播剛結束的比賽比分（會記錄避免重複）
  python main.py tick         摘要 + remind + results，排程實際跑的就是這個
  python main.py tick --watch-flag F   同上；還有比賽在打時寫入檔案 F（notify.yml 用）
  python main.py chat-id      找出你的 Telegram chat id（只需要 BOT_TOKEN）
  python main.py test-notify  送一則測試訊息，確認 Telegram 設定正確
"""

import argparse
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import config
import icsfile
import notify
import sources
import state
from models import Game, StandingTable

CALENDAR_PATH = Path(__file__).parent / "docs" / "calendar.ics"

# 摘要要涵蓋往後幾小時。06:00 送出、看到隔天中午 12:00，
# 隔天上午的 NBA / NFL 也會在前一天早上先看到。
DIGEST_HOURS = 30

# Windows 主控台預設不是 UTF-8，直接印中文會變亂碼；Linux/Actions 上不受影響。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


def _tz() -> ZoneInfo:
    return ZoneInfo(config.TIMEZONE)


def collect(days_back: int, days_ahead: int) -> tuple[list[Game], list[str]]:
    """抓取所有啟用聯賽在指定區間內的比賽。

    回傳 (比賽清單, 抓取失敗的聯賽 key)。單一聯賽抓失敗時只記錄不中斷 ——
    一個聯賽的 API 掛掉不該讓其他聯賽的提醒也停擺 —— 但失敗必須被回報出去，
    否則「資料源全掛」跟「這個時段沒比賽」在 Actions 上長得一模一樣，都是綠燈。
    """
    leagues = config.enabled_leagues()
    if not leagues:
        print("config.py 裡沒有任何 enabled 的聯賽。", file=sys.stderr)
        return [], []

    # ESPN 的日期參數是以美東日期為準，前後各多抓一天避免跨時區漏掉邊界場次
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=days_back + 1)
    end = today + timedelta(days=days_ahead + 1)

    games: list[Game] = []
    failed: list[str] = []
    for league in leagues:
        try:
            fetched = sources.fetch(league, start, end)
            games.extend(fetched)
            print(f"  {league['name']}: {len(fetched)} 場")
        except Exception as err:
            print(f"  {league['name']}: 抓取失敗 — {err}", file=sys.stderr)
            failed.append(league["key"])
    games.sort(key=lambda g: g.start)
    return games, failed


def _league_name(key: str) -> str:
    for league in config.LEAGUES:
        if league["key"] == key:
            return league["name"]
    return key


def _report_failures(data: dict, failed: list[str]) -> int:
    """把抓取失敗變成 Actions 頁面上看得到的訊號。

    判斷的依據是「連續失敗次數」而不是「這次失敗幾個聯賽」。原因是舊做法
    只在全部聯賽都失敗時才紅燈，結果英超與西甲因為 ESPN 不吃日期區間而
    從頭到尾抓不到，卻因為只是「部分失敗」而永遠只印 warning —— 沒有人會去
    翻每 10 分鐘一次的 run 頁面，於是兩個聯賽悄悄掛了好幾天沒人知道。

    改成：偶發抖動（連續次數還沒到門檻）維持 warning 不紅燈，天天寄紅燈信
    只會讓你之後全部忽略；但只要有聯賽連續失敗到 FAIL_STREAK_ALERT 次，
    就紅燈寄信，即使其他聯賽都還活著。全部聯賽同時失敗一樣立刻紅燈 ——
    那種情況這次鐵定不會有任何通知。

    （workflow command 讀的是 stdout，不能寫 stderr。）
    """
    for league in config.enabled_leagues():
        state.record_fetch(data, league["key"], league["key"] not in failed)

    if not failed:
        return 0

    names = "、".join(_league_name(k) for k in failed)
    if len(failed) >= len(config.enabled_leagues()):
        print(f"::error::所有聯賽都抓取失敗（{names}），這次不會有任何通知。")
        return 1

    threshold = config.FAIL_STREAK_ALERT
    chronic = [k for k in failed if state.fail_streak(data, k) >= threshold]
    if chronic:
        detail = "、".join(
            f"{_league_name(k)}（連續 {state.fail_streak(data, k)} 次）"
            for k in chronic
        )
        print(f"::error::{detail} 持續抓取失敗，這些聯賽已經沒有通知了。")
        return 1

    print(f"::warning::{names} 抓取失敗，其他聯賽照常處理。")
    return 0


def _league_order(game: Game) -> int:
    """config.LEAGUES 裡的順序，用來讓同一個聯賽的比賽排在一起。

    訊息裡的聯賽表頭是「跟上一場不同才印」，所以清單必須先按聯賽分群，
    否則時間排序下 MLB -> NFL -> MLB 會印出兩個 MLB 表頭。
    """
    for i, league in enumerate(config.LEAGUES):
        if league["key"] == game.league_key:
            return i
    return len(config.LEAGUES)


def _fmt_time(game: Game) -> str:
    return game.local_start().strftime("%m/%d %H:%M")


# ---------------------------------------------------------------- commands


def cmd_preview(_args) -> int:
    print("抓取賽程中…")
    games, _failed = collect(days_back=1, days_ahead=config.SCHEDULE_DAYS_AHEAD)
    if not games:
        print("沒有抓到任何比賽。")
        return 1

    print(f"\n共 {len(games)} 場（時間為 {config.TIMEZONE}）\n")
    current_day = None
    for game in games:
        day = game.local_start().date()
        if day != current_day:
            current_day = day
            print(f"── {day:%Y-%m-%d (%a)} ──")
        label = {"pre": " ", "in": "▶", "post": "✓", "void": "✗"}.get(game.state, " ")
        line = f" {label} {_fmt_time(game)}  {game.emoji} {game.league_name:6} {game.score_line()}"
        if game.note:
            line += f"  [{game.note}]"
        print(line)
    return 0


def cmd_calendar(_args) -> int:
    print("抓取賽程中…")
    # 往回抓幾天，這樣行事曆上前幾天的比賽會帶著比分，不是空的對戰組合
    games, _failed = collect(days_back=3, days_ahead=config.SCHEDULE_DAYS_AHEAD)
    if not games:
        print("沒有抓到任何比賽，維持原有的行事曆檔不動。", file=sys.stderr)
        return 1

    CALENDAR_PATH.parent.mkdir(parents=True, exist_ok=True)
    CALENDAR_PATH.write_text(icsfile.build(games), encoding="utf-8", newline="")
    size_kb = CALENDAR_PATH.stat().st_size / 1024
    print(f"\n已寫入 {CALENDAR_PATH.relative_to(Path(__file__).parent)}"
          f"（{len(games)} 場，{size_kb:.1f} KB）")
    return 0


def _mark_digest_sent(data: dict) -> None:
    state.mark(data, "digest", datetime.now(_tz()).date().isoformat())
    state.prune(data)
    state.save(data)


def _digest_gate(data: dict, force: bool) -> str | None:
    """判斷這次該不該送每日摘要。回傳跳過的原因，None 表示可以送。

    排程掛了三個時間點（台灣 05:00 / 06:00 / 07:00），因為 GitHub 的排程會
    遲到、幅度又不固定（實測每日摘要遲了 103-118 分鐘）。這裡負責兩件事：
    還太早就不送、交給下一次排程；今天已經送過就不再送。

    這樣不論 GitHub 遲到 0 到 2 小時，摘要都會落在 DIGEST_NOT_BEFORE 之後
    且只送一次 —— 比把 cron 往前推去賭遲到幅度不變可靠得多。
    """
    local = datetime.now(_tz())
    key = local.date().isoformat()

    if not force and state.already(data, "digest", key):
        return f"今天（{key}）的摘要已經送過了，跳過。"

    hour, _, minute = config.DIGEST_NOT_BEFORE.partition(":")
    earliest = local.replace(
        hour=int(hour), minute=int(minute or 0), second=0, microsecond=0
    )
    if not force and local < earliest:
        return (f"現在 {local:%H:%M} 早於 {config.DIGEST_NOT_BEFORE}，"
                f"這次不送，交給下一次排程。")
    return None


def cmd_digest(args) -> int:
    force = bool(getattr(args, "force", False))
    data = state.load()

    skip = _digest_gate(data, force)
    if skip:
        print(skip)
        return 0

    print(f"抓取接下來 {DIGEST_HOURS} 小時的賽程…")
    games, failed = collect(days_back=0, days_ahead=2)
    code = _report_failures(data, failed)
    _send_digest(data, games)
    return code


def _maybe_digest(data: dict, games: list[Game]) -> None:
    """tick 順手檢查：過了 DIGEST_NOT_BEFORE、今天還沒送，就送出摘要。"""
    if _digest_gate(data, force=False) is None:
        _send_digest(data, games)


def _send_digest(data: dict, games: list[Game]) -> None:
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=DIGEST_HOURS)
    upcoming = [
        g for g in games
        if not g.finished and now <= g.start <= horizon
    ]

    local_now = datetime.now(_tz())
    header = (
        f"<b>📅 接下來 {DIGEST_HOURS} 小時的賽事</b>\n"
        f"<i>{local_now:%m/%d %H:%M} 起</i>"
    )
    if not upcoming:
        notify.send(f"{header}\n\n這段時間沒有你關注的比賽。")
        _mark_digest_sent(data)
        print(f"接下來 {DIGEST_HOURS} 小時沒有比賽，已送出空摘要。")
        return

    # 摘要的重點是「接下來會發生什麼」，所以按時間排、不按聯賽分群，
    # 聯賽名稱標在每一場旁邊。分群反而會讓你看不出先後順序。
    lines = [header, ""]
    current_day = None
    for game in upcoming:
        day = game.local_start().date()
        if day != current_day:
            current_day = day
            lines.append(f"<u>{day:%m/%d (%a)}</u>")
        note = f" <i>({notify.esc(game.note)})</i>" if game.note else ""
        lines.append(
            f"  {game.local_start():%H:%M}  {game.emoji} "
            f"{notify.esc(game.league_name)}  {notify.esc(game.matchup)}{note}"
        )
    notify.send("\n".join(lines))
    _mark_digest_sent(data)
    print(f"已推播摘要：{len(upcoming)} 場比賽。")


def cmd_remind(_args) -> int:
    """推播即將開賽的比賽（單獨執行用；排程跑的是 tick）。"""
    print("檢查即將開賽的比賽…")
    data = state.load()
    games, failed = collect(days_back=0, days_ahead=1)
    code = _report_failures(data, failed)
    _push_reminders(data, games)
    state.prune(data)
    state.save(data)
    return code


def cmd_results(_args) -> int:
    """推播已結束的賽果與延賽（單獨執行用；排程跑的是 tick）。"""
    print("檢查已結束的比賽…")
    first_run = not state.STATE_PATH.exists()
    data = state.load()
    games, failed = collect(days_back=config.RESULTS_LOOKBACK_DAYS, days_ahead=0)
    code = _report_failures(data, failed)
    _push_results(data, games, first_run)
    removed = state.prune(data)
    state.save(data)
    print(f"（清掉 {removed} 筆過期紀錄）")
    return code


def cmd_tick(args) -> int:
    """排程每次醒來要做的事：每日摘要（到時間才送）、即將開賽提醒、剛結束的賽果。

    合併成一個指令是為了讓排程只跑一個 job —— 兩個 job 各自 commit
    同一個 state.json 會互相衝突，而且重複的 checkout / pip install 很浪費。

    資料只抓一次、兩邊共用。舊版是 remind 和 results 各自 collect()，
    每 10 分鐘把所有聯賽抓兩遍（Yahoo 逐日查，光 CPBL 一次 tick 就 9 個請求），
    而且 _report_failures 也跟著跑兩次，連續失敗計數一次 tick 加 2 ——
    FAIL_STREAK_ALERT=3 實際上 20 分鐘就紅燈，不是設計的 30 分鐘。
    抓取範圍取兩者的聯集：往回 RESULTS_LOOKBACK_DAYS 天（賽果）、往後 1 天（提醒）。
    """
    print("抓取賽程中…")
    first_run = not state.STATE_PATH.exists()
    data = state.load()
    games, failed = collect(days_back=config.RESULTS_LOOKBACK_DAYS, days_ahead=1)
    codes = [_report_failures(data, failed)]

    steps = (
        ("每日摘要", lambda: _maybe_digest(data, games)),
        ("開賽提醒", lambda: _push_reminders(data, games)),
        ("賽果推播", lambda: _push_results(data, games, first_run)),
    )
    for label, run in steps:
        try:
            run()
        except notify.NotConfigured:
            raise  # 設定不完整會同時打死兩邊，交給 main() 印出完整說明
        except Exception as err:
            # 提醒那半邊爆掉（Telegram 剛好在維護）不該讓賽果也整批停擺，
            # 所以各自 try 起來，最後回傳最嚴重的那個結果。
            print(f"::error::{label} 執行失敗：{err}")
            codes.append(1)
        finally:
            # 每一步之後都存：提醒送出了、賽果卻爆掉時，提醒的紀錄不能跟著丟，
            # 否則下一次 tick 會再提醒一遍。save() 在內容沒變時不會寫檔。
            state.save(data)

    removed = state.prune(data)
    state.save(data)
    print(f"（清掉 {removed} 筆過期紀錄）")

    flag = getattr(args, "watch_flag", None)
    if flag:
        reason = _watch_reason(games, data)
        flag_path = Path(flag)
        if reason:
            print(f"繼續盯：{reason}")
            flag_path.write_text(reason, encoding="utf-8")
        else:
            print("沒有進行中或即將開打的比賽，這次排程到此結束。")
            flag_path.unlink(missing_ok=True)
    return max(codes)


# 標成進行中卻已經開打這麼久的比賽，視為資料源卡住，不為它一直留下來。
# 最長的是 NFL / MLB 延長賽，大約 5 小時；LoL 一場 BO5 也差不多。
_STUCK_AFTER = timedelta(hours=8)


def _watch_reason(games: list[Game], data: dict | None = None) -> str | None:
    """排程該不該留下來，過幾分鐘再檢查一次。回傳原因，None 表示可以走了。

    GitHub 的排程一天只跑 4-8 次，跑完就走的話，10 點開打的比賽可能
    傍晚才收到賽果。所以有比賽在打、或很快要開打時，workflow 會留下來
    每 WATCH_INTERVAL_MINUTES 分鐘再跑一次 tick（見 notify.yml）。

    每日摘要也一樣：凌晨那一次排程如果發現摘要還沒送、離 DIGEST_NOT_BEFORE
    又在盯得到的範圍內，就留下來等到時間送出。digest.yml 的三槍偶爾會整天
    都沒觸發（2026-11-17 就是），06:00 之後也可能好幾個小時沒有任何排程。
    """
    now = datetime.now(timezone.utc)
    soon = now + timedelta(minutes=config.WATCH_AHEAD_MINUTES)
    live = [g for g in games if g.state == "in" and now - g.start < _STUCK_AFTER]
    if live:
        return f"{len(live)} 場比賽進行中（{_league_names(live)}）"
    upcoming = [g for g in games if g.state == "pre" and now <= g.start <= soon]
    if upcoming:
        first = min(upcoming, key=lambda g: g.start)
        return (f"{config.WATCH_AHEAD_MINUTES} 分鐘內有比賽要開打"
                f"（{first.local_start():%H:%M} {first.league_name}）")
    if data is not None:
        wait = _minutes_until_digest(data)
        # 留 30 分鐘餘裕：迴圈每輪 10 分鐘外加抓資料的時間，會慢慢往後漂
        if wait is not None and wait <= config.WATCH_MAX_MINUTES - 30:
            return f"等 {config.DIGEST_NOT_BEFORE} 送每日摘要（還有 {wait} 分鐘）"
    return None


def _minutes_until_digest(data: dict) -> int | None:
    """離今天的摘要時間還有幾分鐘；今天已經送過、或時間已經過了就回傳 None。"""
    local = datetime.now(_tz())
    if state.already(data, "digest", local.date().isoformat()):
        return None
    hour, _, minute = config.DIGEST_NOT_BEFORE.partition(":")
    target = local.replace(hour=int(hour), minute=int(minute or 0), second=0, microsecond=0)
    if local >= target:
        return None
    return -(-int((target - local).total_seconds()) // 60)


def _league_names(games: list[Game]) -> str:
    keys = dict.fromkeys(g.league_key for g in games)
    return "、".join(_league_name(k) for k in keys)


def _push_reminders(data: dict, games: list[Game]) -> None:
    """從 games 挑出即將開賽、還沒提醒過的比賽推播，並記錄到 data。

    刻意把同一批比賽併成一則訊息 —— CPBL 三場同時 18:35 開打、MLB 常常
    十幾場擠在同一個時段，一場一則會變成連續轟炸。
    """
    now = datetime.now(timezone.utc)
    lead = timedelta(minutes=config.REMIND_LEAD_MINUTES)
    catchup = timedelta(minutes=config.REMIND_CATCHUP_MINUTES)
    # 視窗刻意往回延伸 catchup。只看未來（now < start）的話，排程一旦延遲超過
    # lead，比賽開打的瞬間就從視窗裡消失，那場比賽永遠不會被提醒也不留痕跡 ——
    # 而 GitHub Actions 延遲 20-60 分鐘甚至整槍被丟掉是常態，不是例外。
    # 真正擋住重複推播的是 reminded 這個 bucket，不是視窗的左邊界。
    # void（延賽、取消）要排除：原定時間到了也不會開打，提醒只會誤導。
    upcoming = [
        g for g in games
        if not g.finished
        and not g.void
        and now - catchup <= g.start <= now + lead
        and not state.already(data, "reminded", g.uid)
    ]

    if not upcoming:
        print("這個時段沒有即將開賽的比賽。")
        return

    lines = ["<b>🔔 即將開賽</b>", ""]
    current_league = None
    for game in sorted(upcoming, key=lambda g: (_league_order(g), g.start)):
        if game.league_name != current_league:
            current_league = game.league_name
            lines.append(f"{game.emoji} <b>{notify.esc(game.league_name)}</b>")
        mins = round((game.start - now).total_seconds() / 60)
        # mins <= 0 表示排程遲到、比賽已經開打。照樣推，但要講清楚是補送的 ——
        # 舊版寫死 max(1, ...) 會把遲到 40 分鐘的比賽顯示成「1 分鐘後」。
        if mins >= 1:
            when = f"{mins} 分鐘後"
        elif mins == 0:
            when = "即將開打"
        else:
            when = f"已開打 {abs(mins)} 分鐘"
        note = f" <i>({notify.esc(game.note)})</i>" if game.note else ""
        lines.append(
            f"  {game.local_start():%H:%M}（{when}）"
            f"  {notify.esc(game.matchup)}{note}"
        )

    notify.send("\n".join(lines))

    for game in upcoming:
        state.mark(data, "reminded", game.uid)
    print(f"已推播 {len(upcoming)} 場開賽提醒。")


def _push_results(data: dict, games: list[Game], first_run: bool) -> None:
    """從 games 挑出新結束的賽果與新出現的延賽推播，並記錄到 data。"""
    # 第一次執行時 state.json 還不存在，如果照常推播會一次補送過去幾天
    # 所有比賽的賽果。這種情況只建立基準，不發通知。
    if first_run:
        for game in games:
            if game.finished:
                state.mark(data, "notified", game.uid)
            elif game.void:
                state.mark(data, "voided", game.uid)
        print(f"首次執行：已把 {len(data['notified'])} 場既有賽果設為基準，未發送通知。")
        return

    pending = [
        g for g in games
        if g.finished and not state.already(data, "notified", g.uid)
    ]
    # 延賽 / 取消也要主動講 —— 只是安靜地不推的話，你會以為賽果還沒出來，
    # 一直等一場不會打的比賽。tick 的抓取範圍往後看 1 天，所以提前公布的
    # 延賽大約會在原定開賽前一到兩天內送到。
    voided = [
        g for g in games
        if g.void and not state.already(data, "voided", g.uid)
    ]

    if not pending and not voided:
        print("沒有新結束或延賽的比賽。")
        return

    # 兩種併成一則訊息，各自一段；只有其中一種時就只印那一段。
    sections = []
    if pending:
        sections.append(_result_section(
            "🏁 賽果", pending, lambda g: g.score_line()
        ))
    if voided:
        sections.append(_result_section(
            "⚠️ 延賽 / 取消", voided,
            lambda g: f"{g.matchup}（{g.note or '延賽'}）",
        ))
    notify.send("\n\n".join(sections))

    # 推播成功才記錄，失敗時下次排程會重試
    for game in pending:
        state.mark(data, "notified", game.uid)
    for game in voided:
        state.mark(data, "voided", game.uid)
    print(f"已推播 {len(pending)} 場賽果、{len(voided)} 場延賽／取消。")

    _push_standings(pending, games)


# ---------------------------------------------------------------- 戰績


def _push_standings(pending: list[Game], games: list[Game]) -> None:
    """賽果之後，替「這一輪剛打完」的聯賽另外推一則戰績。

    只看這次有新賽果的聯賽：沒有新賽果，戰績就不會變，不用再推一次。
    戰績失敗不影響賽果 —— 賽果已經送出也記錄了，這裡爆掉只印警告。
    """
    ready = _leagues_ready_for_standings(pending, games)
    if not ready:
        return

    blocks = []
    for league in ready:
        try:
            tables = sources.fetch_standings(league)
        except Exception as err:
            print(f"::warning::{league['name']} 戰績抓取失敗：{err}")
            continue
        if tables:
            blocks.append(_standings_block(league, tables))
    if not blocks:
        return

    try:
        for message in _pack(["<b>📊 戰績</b>"] + blocks):
            notify.send(message)
    except notify.NotConfigured:
        raise
    except Exception as err:
        print(f"::warning::戰績推播失敗：{err}")
        return
    print(f"已推播戰績：{'、'.join(lg['name'] for lg in ready)}")


def _leagues_ready_for_standings(pending: list[Game], games: list[Game]) -> list[dict]:
    """這次有新賽果、而且「這一輪」已經打完的聯賽。

    打完的定義：這個聯賽沒有比賽在進行中，接下來 STANDINGS_QUIET_HOURS 小時內
    也沒有比賽要開打。NBA 一個比賽日的十幾場是陸續結束的，不等最後一場打完，
    一個早上就會收到好幾則只差一兩場的戰績。
    """
    now = datetime.now(timezone.utc)
    horizon = now + timedelta(hours=config.STANDINGS_QUIET_HOURS)
    with_results = {g.league_key for g in pending}

    ready = []
    for league in config.LEAGUES:
        key = league["key"]
        if key not in with_results or not sources.supports_standings(league):
            continue
        busy = any(
            g.league_key == key
            and (g.state == "in" or (g.state == "pre" and g.start <= horizon))
            for g in games
        )
        if not busy:
            ready.append(league)
    return ready


# 隊名欄寬。<pre> 是等寬字，手機上一行大約 35-40 字，再寬就會折行。
_TEAM_WIDTH = 13


def _standings_block(league: dict, tables: list[StandingTable]) -> str:
    """一個聯賽的戰績，整段放在 <pre> 裡讓欄位對齊。"""
    if league["path"].startswith("soccer/"):
        lines = [f"{'':3}{'':{_TEAM_WIDTH}}{'P':>3}{'W-D-L':>9}{'GD':>5}{'Pts':>5}"]
        for row in tables[0].rows:
            wdl = f"{row.wins}-{row.ties}-{row.losses}"
            lines.append(
                f"{row.rank or '':>2} {row.team[:_TEAM_WIDTH]:<{_TEAM_WIDTH}}"
                f"{row.played:>3}{wdl:>9}{row.goal_diff:>5}{row.points:>5}"
            )
    else:
        # 只有真的出現和局（NFL 偶爾會有）才多一欄，不然 W-L-T 的 -0 只是雜訊
        has_ties = any(r.ties for t in tables for r in t.rows)
        record_label = "W-L-T" if has_ties else "W-L"
        # 只分東西區時把種子序印在隊名前：1-6 直接晉級、7-10 打附加賽，一眼看得出來
        seeded = all(not t.division and r.seed for t in tables for r in t.rows)
        pad = 3 if seeded else 2
        lines = [f"{'':{pad}}{'':{_TEAM_WIDTH}}{record_label:>8}{'GB':>5}{'STRK':>5}"]
        current_conf = None
        for table in tables:
            if table.conference != current_conf:
                current_conf = table.conference
                lines.append(table.conference)
            if table.division:
                lines.append(f" {table.division}")
            for row in table.rows:
                record = f"{row.wins}-{row.losses}"
                if has_ties:
                    record += f"-{row.ties}"
                prefix = f"{row.seed:>2} " if seeded else ""
                lines.append(
                    f"{prefix:<{pad}}{row.team[:_TEAM_WIDTH]:<{_TEAM_WIDTH}}"
                    f"{record:>8}{row.games_behind:>5}{row.streak:>5}"
                )

    body = notify.esc("\n".join(lines))
    return (f"{league.get('emoji', '')} <b>{notify.esc(league['name'])}</b>\n"
            f"<pre>{body}</pre>")


def _pack(blocks: list[str]) -> list[str]:
    """把多段併成盡量少的訊息，但絕不從一段的中間切開。

    notify.send 遇到太長的訊息會按行切，那會把 <pre>...</pre> 切成兩半，
    Telegram 收到不成對的標籤會整則拒收。所以這裡先以「一個聯賽」為單位裝箱。
    """
    messages: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if current and len(candidate) > notify.MAX_LEN:
            messages.append(current)
            current = block
        else:
            current = candidate
    if current:
        messages.append(current)
    return messages


def _result_section(title: str, games: list[Game], describe) -> str:
    """一段「標題 + 依聯賽分群的清單」。describe 決定每場那一行要印什麼。"""
    lines = [f"<b>{title}</b>", ""]
    current_league = None
    for game in sorted(games, key=lambda g: (_league_order(g), g.start)):
        if game.league_name != current_league:
            current_league = game.league_name
            lines.append(f"{game.emoji} <b>{notify.esc(game.league_name)}</b>")
        lines.append(f"  {_fmt_time(game)}  {notify.esc(describe(game))}")
    return "\n".join(lines)

def cmd_chat_id(_args) -> int:
    """找出你的 chat id —— 取代手動貼 getUpdates 網址的做法。"""
    bot = notify.describe_bot()
    username = bot.get("username", "?")
    print(f"Bot 連線正常：@{username}（{bot.get('first_name')}）")
    print()

    chats = notify.find_chats()
    if not chats:
        print("找不到任何對話紀錄。請照以下順序做：")
        print(f"  1. 在 Telegram 搜尋 @{username}")
        print("  2. 按 START，或隨便傳一句話給它")
        print("  3. 回來再執行一次 python main.py chat-id")
        print()
        print("（Telegram 只保留最近約 24 小時的訊息紀錄，")
        print("  所以要先傳訊息、再馬上查。）")
        return 1

    print("找到以下對話，把 chat id 設成 TELEGRAM_CHAT_ID：")
    print()
    for chat in chats:
        name = " ".join(
            filter(None, [chat.get("first_name"), chat.get("last_name")])
        ) or chat.get("title") or ""
        print(f"  chat id = {chat['id']}    （{chat.get('type')} {name}）")
    return 0


def cmd_test_notify(_args) -> int:
    now = datetime.now(_tz()).strftime("%Y-%m-%d %H:%M:%S")
    notify.send(
        "<b>✅ catchGame 測試訊息</b>\n\n"
        f"如果你看到這則訊息，Telegram 設定正確。\n"
        f"本機時間：{now} ({config.TIMEZONE})"
    )
    print("測試訊息已送出，請看你的 Telegram。")
    return 0


COMMANDS = {
    "chat-id": cmd_chat_id,
    "preview": cmd_preview,
    "remind": cmd_remind,
    "tick": cmd_tick,
    "calendar": cmd_calendar,
    "digest": cmd_digest,
    "results": cmd_results,
    "test-notify": cmd_test_notify,
}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="多聯賽賽程整合：行事曆訂閱 + Telegram 賽果推播",
    )
    parser.add_argument("command", choices=sorted(COMMANDS), help="要執行的動作")
    parser.add_argument(
        "--force",
        action="store_true",
        help="digest 專用：忽略「太早」與「今天已送過」的限制，直接送出",
    )
    parser.add_argument(
        "--watch-flag",
        metavar="PATH",
        help="tick 專用：還有比賽進行中或即將開打時寫入這個檔案，否則刪掉"
             "（notify.yml 靠它決定要不要留下來再跑一次）",
    )
    args = parser.parse_args()
    try:
        return COMMANDS[args.command](args)
    except notify.NotConfigured as err:
        print(f"設定不完整：{err}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
