# -*- coding: utf-8 -*-
"""웹 서버: 수집된 글을 통합 타임라인으로 보여준다.

실행: python -m uvicorn app:app --host 127.0.0.1 --port 8000
"""
import re
import html
import pathlib
from datetime import datetime
from urllib.parse import quote, urlparse

import requests
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse

import db
from crawler_dc import DcCrawler
from crawler_arca import ArcaCrawler
from crawler_ncafe import NcafeCrawler, MEMBER_ONLY_BODY, LEVEL_LIMITED_BODY

app = FastAPI(title="mabi-viewer")
BASE = pathlib.Path(__file__).parent

# 이미지 프록시 허용 도메인 → 보낼 Referer (원 사이트가 Referer를 검사함)
IMG_HOST_REFERER = {
    ".dcinside.com": "https://gall.dcinside.com/",
    ".dcinside.co.kr": "https://gall.dcinside.com/",
    ".namu.la": "https://arca.live/",
    ".arca.live": "https://arca.live/",
    ".pstatic.net": "https://cafe.naver.com/",
    ".naver.net": "https://cafe.naver.com/",
}

# 열람 시 재수집용 크롤러 (프론트가 ?refresh=1 로 요청)
_crawlers = {"dc": DcCrawler(), "arca": ArcaCrawler(), "ncafe": NcafeCrawler()}
NCAFE_STUBS = (MEMBER_ONLY_BODY, LEVEL_LIMITED_BODY)

_img_session = requests.Session()
_img_session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
})


def _img_referer(url: str):
    host = urlparse(url).hostname or ""
    for suffix, referer in IMG_HOST_REFERER.items():
        if host.endswith(suffix):
            return referer
    return None


def _proxy_img_src(body_html: str) -> str:
    """본문 HTML 내 이미지/동영상 주소를 프록시 경로로 치환"""
    def repl(m):
        attr = m.group(1)
        url = html.unescape(m.group(2))  # 속성값의 &amp; → & 복원
        if url.startswith("//"):
            url = "https:" + url
        if _img_referer(url):
            return f'{attr}="/api/img?u={quote(url, safe="")}"'
        return m.group(0)
    return re.sub(r'(src|poster)="((?:https?:)?//[^"]+)"', repl, body_html or "")


@app.get("/")
def index():
    return FileResponse(BASE / "index.html")


@app.get("/api/posts")
def list_posts(limit: int = Query(50, le=200), offset: int = 0,
               q: str = "", after_id: int = 0, sites: str = ""):
    with db.connect() as con:
        params, where = [], []
        site_list = [s for s in sites.split(",") if s in ("dc", "arca", "ncafe")]
        if site_list:
            where.append(f"site IN ({','.join('?' * len(site_list))})")
            params += site_list
        if q:
            where.append("(title LIKE ? OR body_text LIKE ?)")
            like = f"%{q}%"
            params += [like, like]
        if after_id:
            where.append("id > ?")
            params.append(after_id)
        where_sql = ("WHERE " + " AND ".join(where)) if where else ""
        rows = con.execute(
            f"SELECT id, site, post_no, title, author, created_at, views, reco, "
            f"reply_count, url, read_at, (body_html IS NOT NULL) AS has_body "
            f"FROM posts {where_sql} "
            f"ORDER BY created_at DESC, post_no DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        max_id = con.execute("SELECT COALESCE(MAX(id),0) m FROM posts").fetchone()["m"]
        return {"posts": [dict(r) for r in rows], "max_id": max_id}


def _refresh_post(con, post) -> bool:
    """글 열람 시 원문에서 본문/댓글을 즉석 재수집"""
    crawler = _crawlers.get(post["site"])
    if crawler is None:
        return False
    if hasattr(crawler, "reload_cookies"):
        crawler.reload_cookies()
    try:
        body_html, body_text, comments = crawler.fetch_detail(post["post_no"])
    except Exception:
        return False  # 실패하면 저장돼 있던 내용 그대로 표시
    # 이미 본문이 있는 네카페 글이 쿠키 만료 등으로 안내문으로 돌아오면 덮어쓰지 않음
    if post["site"] == "ncafe" and body_html in NCAFE_STUBS \
            and post["body_html"] and post["body_html"] not in NCAFE_STUBS:
        return False
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    con.execute(
        "UPDATE posts SET body_html=?, body_text=?, fetched_at=?, comments_fetched_at=? WHERE id=?",
        (body_html if body_html is not None else post["body_html"],
         body_text or post["body_text"], now, now, post["id"]),
    )
    for c in comments:
        con.execute(
            "INSERT INTO comments(post_id, cmt_no, author, content, created_at, parent_no) "
            "VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(post_id, cmt_no) DO UPDATE SET content=excluded.content",
            (post["id"], c["cmt_no"], c["author"], c["content"], c["created_at"], c["parent_no"]),
        )
    con.commit()
    return True


@app.get("/api/posts/{post_id}")
def post_detail(post_id: int, refresh: int = 0):
    with db.connect() as con:
        post = con.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        if post is None:
            raise HTTPException(404)
        if refresh and _refresh_post(con, post):
            post = con.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
        comments = con.execute(
            "SELECT cmt_no, author, content, created_at, parent_no "
            "FROM comments WHERE post_id=? ORDER BY cmt_no",
            (post_id,),
        ).fetchall()
        d = dict(post)
        d["body_html"] = _proxy_img_src(d.get("body_html") or "")
        d["comments"] = [dict(c) for c in comments]
        return d


@app.post("/api/posts/{post_id}/read")
def mark_read(post_id: int):
    with db.connect() as con:
        con.execute("UPDATE posts SET read_at=? WHERE id=? AND read_at IS NULL",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), post_id))
        con.commit()
    return {"ok": True}


@app.get("/api/status")
def status():
    with db.connect() as con:
        total = con.execute("SELECT COUNT(*) c FROM posts").fetchone()["c"]
        result = {"post_count": total}
        for site in ("dc", "arca", "ncafe"):
            result[f"{site}_last_ok"] = db.get_meta(con, f"{site}_last_ok")
            result[f"{site}_last_error"] = db.get_meta(con, f"{site}_last_error")
        result["ncafe_note"] = db.get_meta(con, "ncafe_note") or ""
        result["ncafe_auth"] = db.get_meta(con, "ncafe_auth") or ""
        return result


@app.get("/api/img")
def img_proxy(u: str):
    referer = _img_referer(u)
    if referer is None:
        raise HTTPException(400, "allowed hosts only")
    try:
        r = _img_session.get(u, stream=True, timeout=15, headers={"Referer": referer})
        r.raise_for_status()
    except requests.RequestException:
        raise HTTPException(502, "image fetch failed")
    return StreamingResponse(
        r.iter_content(chunk_size=65536),
        media_type=r.headers.get("Content-Type", "image/jpeg"),
        headers={"Cache-Control": "public, max-age=86400"},
    )


db.init()
