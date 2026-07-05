# -*- coding: utf-8 -*-
"""디시인사이드 마이너 갤러리 크롤러 (모리안갤)"""
import re
from datetime import datetime

import requests
from bs4 import BeautifulSoup

GALL_ID = "morianmabi"
LIST_URL = f"https://gall.dcinside.com/mgallery/board/lists/?id={GALL_ID}"
VIEW_URL = f"https://gall.dcinside.com/mgallery/board/view/?id={GALL_ID}&no={{no}}"
COMMENT_URL = "https://gall.dcinside.com/board/comment/"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9",
}


class BlockedError(Exception):
    """403/429 등 차단 신호"""


def _int(text, default=0):
    m = re.search(r"\d+", str(text or ""))
    return int(m.group()) if m else default


def _strip_tags(html_text: str) -> str:
    return BeautifulSoup(html_text or "", "lxml").get_text(" ", strip=True)


def _normalize_cmt_date(s: str) -> str:
    """'07.05 22:29:21' 또는 '2025.12.31 10:00:00' → 'YYYY-MM-DD HH:MM:SS'"""
    s = (s or "").strip()
    m = re.match(r"^(\d{4})\.(\d{2})\.(\d{2})\s+(\d{2}:\d{2}(?::\d{2})?)$", s)
    if m:
        return f"{m[1]}-{m[2]}-{m[3]} {m[4]}"
    m = re.match(r"^(\d{2})\.(\d{2})\s+(\d{2}:\d{2}(?::\d{2})?)$", s)
    if m:
        now = datetime.now()
        year = now.year
        if (int(m[1]), int(m[2])) > (now.month, now.day):
            year -= 1  # 연도 표기가 없는 날짜가 미래면 작년 글
        return f"{year}-{m[1]}-{m[2]} {m[3]}"
    return s


class DcCrawler:
    site = "dc"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

    def _get(self, url, **kw):
        r = self.session.get(url, timeout=15, **kw)
        if r.status_code in (403, 429):
            raise BlockedError(f"HTTP {r.status_code} from {url}")
        r.raise_for_status()
        return r

    def list_posts(self):
        """목록 1페이지의 일반 글 목록 (공지/광고 제외), 최신순"""
        r = self._get(LIST_URL)
        soup = BeautifulSoup(r.text, "lxml")
        posts = []
        for row in soup.select("tr.ub-content"):
            no = row.get("data-no")
            dtype = row.get("data-type") or ""
            if not no or dtype == "icon_notice":
                continue
            tit = row.select_one(".gall_tit a")
            writer = row.select_one(".gall_writer")
            date = row.select_one(".gall_date")
            nick = (writer.get("data-nick") or "").strip() if writer else ""
            ip = (writer.get("data-ip") or "").strip() if writer else ""
            author = f"{nick}({ip})" if ip else nick
            posts.append({
                "post_no": int(no),
                "title": tit.get_text(strip=True) if tit else "(제목 없음)",
                "author": author,
                "created_at": (date.get("title") or date.get_text(strip=True)) if date else "",
                "views": _int(row.select_one(".gall_count")),
                "reco": _int(row.select_one(".gall_recommend")),
                "reply_count": _int(row.select_one(".reply_num")),
                "url": VIEW_URL.format(no=no),
            })
        return posts

    def fetch_detail(self, post_no: int):
        """본문 HTML/텍스트 + 댓글 목록. 삭제된 글이면 body가 None."""
        view_url = VIEW_URL.format(no=post_no)
        r = self._get(view_url)
        soup = BeautifulSoup(r.text, "lxml")

        body_div = soup.select_one(".write_div")
        body_html = None
        body_text = None
        if body_div is not None:
            for bad in body_div.select("script, style, iframe"):
                bad.decompose()
            body_html = str(body_div)
            body_text = body_div.get_text(" ", strip=True)

        esno_el = soup.select_one("input#e_s_n_o")
        comments = []
        if esno_el is not None:
            comments = self._fetch_comments(post_no, esno_el.get("value"), view_url)
        return body_html, body_text, comments

    def _fetch_comments(self, post_no, esno, referer, max_pages=5):
        comments = []
        for page in range(1, max_pages + 1):
            data = {
                "id": GALL_ID, "no": post_no, "cmt_id": GALL_ID, "cmt_no": post_no,
                "e_s_n_o": esno, "comment_page": str(page), "_GALLTYPE_": "M",
            }
            r = self.session.post(
                COMMENT_URL, data=data, timeout=15,
                headers={"X-Requested-With": "XMLHttpRequest", "Referer": referer},
            )
            if r.status_code in (403, 429):
                raise BlockedError(f"HTTP {r.status_code} from comment api")
            try:
                cj = r.json()
            except ValueError:
                break
            raw = cj.get("comments") or []
            for c in raw:
                # 광고/삭제 안내 봇 댓글 제외
                if c.get("nicktype") == "COMMENT_BOY" or c.get("name") == "댓글돌이":
                    continue
                name = c.get("name") or ""
                ip = c.get("ip") or ""
                memo = c.get("memo") or ""
                # 디시콘 이미지는 텍스트로 치환
                if "<img" in memo and not _strip_tags(memo):
                    content = "[디시콘]"
                else:
                    content = _strip_tags(memo)
                comments.append({
                    "cmt_no": _int(c.get("no")),
                    "author": f"{name}({ip})" if ip else name,
                    "content": content,
                    "created_at": _normalize_cmt_date(c.get("reg_date")),
                    "parent_no": _int(c.get("parent")),
                })
            total = _int(cj.get("total_cnt"))
            if len(raw) == 0 or len(comments) >= total:
                break
        return comments
