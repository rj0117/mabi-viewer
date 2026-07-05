# -*- coding: utf-8 -*-
"""수집기: 매 60초마다 목록을 확인하고 새 글/변경된 댓글을 수집해서 DB에 저장.

사용법:
    python collector.py          # 무한 루프 (상시 구동)
    python collector.py --once   # 1사이클만 실행하고 종료 (테스트용)
"""
import sys
import time
import logging
import pathlib
from datetime import datetime, timedelta

import db
import crawler_dc
import crawler_arca
import crawler_ncafe
from crawler_dc import DcCrawler
from crawler_arca import ArcaCrawler
from crawler_ncafe import NcafeCrawler, MEMBER_ONLY_BODY

BLOCKED = (crawler_dc.BlockedError, crawler_arca.BlockedError, crawler_ncafe.BlockedError)

CYCLE_SEC = 60            # 목록 확인 주기
DETAIL_CAP = 10           # 사이클당 본문/댓글 요청 상한 (예의 지키기)
REQUEST_GAP = 1.5         # 상세 요청 사이 간격(초)
BLOCK_COOLDOWN = 600      # 차단 감지 시 휴식(초)
RETENTION_DAYS = 30       # 글 보관 기간

LOG_PATH = pathlib.Path(__file__).parent / "collector.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(LOG_PATH, encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("collector")


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def upsert_post_stub(con, site, p):
    """목록에서 본 글을 등록/갱신. 새 글이면 True."""
    cur = con.execute(
        "SELECT id, reply_count, body_html FROM posts WHERE site=? AND post_no=?",
        (site, p["post_no"]),
    )
    row = cur.fetchone()
    if row is None:
        con.execute(
            "INSERT INTO posts(site, post_no, title, author, created_at, views, reco, reply_count, url) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (site, p["post_no"], p["title"], p["author"], p["created_at"],
             p["views"], p["reco"], p["reply_count"], p["url"]),
        )
        return True, True  # 새 글, 상세 수집 필요
    # 기존 글: 조회수/추천/댓글수 갱신
    con.execute(
        "UPDATE posts SET title=?, views=?, reco=?, reply_count=? WHERE id=?",
        (p["title"], p["views"], p["reco"], p["reply_count"], row["id"]),
    )
    stored_cmts = con.execute(
        "SELECT COUNT(*) c FROM comments WHERE post_id=?", (row["id"],)
    ).fetchone()["c"]
    need_detail = row["body_html"] is None or p["reply_count"] != stored_cmts
    return False, need_detail


def save_detail(con, site, post_no, body_html, body_text, comments):
    row = con.execute(
        "SELECT id FROM posts WHERE site=? AND post_no=?", (site, post_no)
    ).fetchone()
    if row is None:
        return
    pid = row["id"]
    con.execute(
        "UPDATE posts SET body_html=?, body_text=?, fetched_at=?, comments_fetched_at=? WHERE id=?",
        (body_html if body_html is not None else "(삭제되었거나 접근할 수 없는 글)",
         body_text or "", now_str(), now_str(), pid),
    )
    for c in comments:
        con.execute(
            "INSERT INTO comments(post_id, cmt_no, author, content, created_at, parent_no) "
            "VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(post_id, cmt_no) DO UPDATE SET content=excluded.content",
            (pid, c["cmt_no"], c["author"], c["content"], c["created_at"], c["parent_no"]),
        )


def purge_old(con):
    cutoff = (datetime.now() - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    cur = con.execute("DELETE FROM posts WHERE created_at < ?", (cutoff,))
    if cur.rowcount:
        log.info("보관기간 지난 글 %d개 삭제", cur.rowcount)


def retry_member_only(con, crawler, budget):
    """네카페: 쿠키 등록 후, '회원 전용' 안내문으로 저장됐던 글을 재수집"""
    if getattr(crawler, "auth_state", "") != "cookie" or budget <= 0:
        return
    # 안내 문구가 버전에 따라 조금씩 달라도 잡히게 부분 일치로 검색
    rows = con.execute(
        "SELECT post_no FROM posts WHERE site='ncafe' "
        "AND body_html LIKE '%회원 전용 글입니다%' "
        "ORDER BY post_no DESC LIMIT ?",
        (budget,),
    ).fetchall()
    for row in rows:
        try:
            body_html, body_text, comments = crawler.fetch_detail(row["post_no"])
            if body_html != MEMBER_ONLY_BODY:
                save_detail(con, "ncafe", row["post_no"], body_html, body_text, comments)
                con.commit()
                log.info("[ncafe] 회원전용이던 글 %s 본문 수집 완료", row["post_no"])
        except BLOCKED:
            raise
        except Exception as e:
            log.warning("[ncafe] 글 %s 재수집 실패: %s", row["post_no"], e)
        time.sleep(REQUEST_GAP)


NCAFE_NOTES = {
    "anonymous": "쿠키 없음 — .env에 네이버 쿠키를 넣으면 회원전용 글도 수집",
    "expired": "쿠키 만료 — .env 갱신 필요",
    "cookie": "",
}


def run_cycle(crawler):
    site = crawler.site
    if hasattr(crawler, "reload_cookies"):
        crawler.reload_cookies()
    with db.connect() as con:
        try:
            posts = crawler.list_posts()
        except BLOCKED:
            raise
        except Exception as e:
            log.warning("[%s] 목록 수집 실패: %s", site, e)
            db.set_meta(con, f"{site}_last_error", f"{now_str()} 목록 실패: {e}")
            return

        new_cnt, detail_targets = 0, []
        for p in posts:
            is_new, need_detail = upsert_post_stub(con, site, p)
            new_cnt += is_new
            if need_detail:
                detail_targets.append(p["post_no"])
        con.commit()

        fetched = 0
        for post_no in detail_targets[:DETAIL_CAP]:
            try:
                body_html, body_text, comments = crawler.fetch_detail(post_no)
                save_detail(con, site, post_no, body_html, body_text, comments)
                con.commit()
                fetched += 1
            except BLOCKED:
                raise
            except Exception as e:
                log.warning("[%s] 글 %s 상세 수집 실패: %s", site, post_no, e)
            time.sleep(REQUEST_GAP)

        if site == "ncafe":
            retry_member_only(con, crawler, DETAIL_CAP - fetched)
            auth = getattr(crawler, "auth_state", "")
            db.set_meta(con, "ncafe_note", NCAFE_NOTES.get(auth, ""))
            db.set_meta(con, "ncafe_auth", auth)

        db.set_meta(con, f"{site}_last_ok", now_str())
        con.commit()
        if new_cnt or fetched:
            log.info("[%s] 새 글 %d, 상세 수집 %d (대기 %d)",
                     site, new_cnt, fetched, max(0, len(detail_targets) - DETAIL_CAP))


def main():
    once = "--once" in sys.argv
    db.init()
    crawlers = [DcCrawler(), ArcaCrawler(), NcafeCrawler()]
    cooldown_until = {}  # site → 차단 해제 시각 (monotonic)
    log.info("수집기 시작 (사이트 %s, 주기 %ds, 사이클당 상세 %d건)",
             [c.site for c in crawlers], CYCLE_SEC, DETAIL_CAP)

    last_purge = datetime.min
    while True:
        started = time.monotonic()
        for crawler in crawlers:
            if cooldown_until.get(crawler.site, 0) > time.monotonic():
                continue  # 차단 휴식 중인 사이트는 건너뜀
            try:
                run_cycle(crawler)
            except BLOCKED as e:
                log.warning("[%s] 차단 감지(%s) — %d초 휴식", crawler.site, e, BLOCK_COOLDOWN)
                cooldown_until[crawler.site] = time.monotonic() + BLOCK_COOLDOWN
                with db.connect() as con:
                    db.set_meta(con, f"{crawler.site}_last_error", f"{now_str()} 차단: {e}")
                    con.commit()
            except Exception as e:
                log.error("[%s] 사이클 오류: %s", crawler.site, e, exc_info=True)

        try:
            if datetime.now() - last_purge > timedelta(hours=24):
                with db.connect() as con:
                    purge_old(con)
                    con.commit()
                last_purge = datetime.now()
        except Exception as e:
            log.error("보관기간 정리 오류: %s", e)

        if once:
            log.info("1사이클 완료 (--once)")
            break
        time.sleep(max(5, CYCLE_SEC - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
