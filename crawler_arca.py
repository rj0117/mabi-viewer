# -*- coding: utf-8 -*-
"""아카라이브 마비노기 채널 크롤러

주의: 이미지/동영상 URL은 서명(expires+key)이 걸려 있어 약 1시간 뒤 만료된다.
오래된 글은 열람 시점에 fetch_detail을 다시 호출해 새 URL로 갱신해야 한다.
"""
import re
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

CHANNEL = "mabi"
BASE = "https://arca.live"
LIST_URL = f"{BASE}/b/{CHANNEL}"
VIEW_URL = f"{BASE}/b/{CHANNEL}/{{no}}"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8",
}


class BlockedError(Exception):
    """403/429/Cloudflare 챌린지 등 차단 신호"""


def _int(text, default=0):
    m = re.search(r"\d+", str(text or "").replace(",", ""))
    return int(m.group()) if m else default


def _utc_to_local(iso: str) -> str:
    """'2026-07-05T13:44:13.000Z' → 로컬(KST) 'YYYY-MM-DD HH:MM:SS'"""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso


class ArcaCrawler:
    site = "arca"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)

    def _get(self, url, **kw):
        r = self.session.get(url, timeout=15, **kw)
        if r.status_code in (403, 429, 503):
            raise BlockedError(f"HTTP {r.status_code} from {url}")
        r.raise_for_status()
        # Cloudflare 챌린지 페이지 감지
        if "cf-challenge" in r.text[:3000] or "Just a moment" in r.text[:3000]:
            raise BlockedError("Cloudflare challenge page")
        return r

    def list_posts(self):
        """목록 1페이지의 일반 글 (공지 제외), 최신순"""
        r = self._get(LIST_URL)
        soup = BeautifulSoup(r.text, "lxml")
        posts = []
        for row in soup.select("a.vrow.column"):
            cls = row.get("class") or []
            if "notice" in cls:
                continue
            href = row.get("href") or ""
            m = re.search(rf"/b/{CHANNEL}/(\d+)", href)
            if not m:
                continue
            title_el = row.select_one(".title")
            author_el = row.select_one(".user-info")
            time_el = row.select_one("time")
            posts.append({
                "post_no": int(m.group(1)),
                "title": title_el.get_text(strip=True) if title_el else "(제목 없음)",
                "author": author_el.get_text(strip=True) if author_el else "",
                "created_at": _utc_to_local(time_el.get("datetime") if time_el else ""),
                "views": _int(row.select_one(".col-view")),
                "reco": _int(row.select_one(".col-rate")),
                "reply_count": _int(row.select_one(".comment-count")),
                "url": VIEW_URL.format(no=m.group(1)),
            })
        return posts

    def fetch_detail(self, post_no: int):
        """본문 HTML/텍스트 + 댓글. 삭제/접근불가면 body가 None."""
        r = self._get(VIEW_URL.format(no=post_no))
        soup = BeautifulSoup(r.text, "lxml")

        body_div = soup.select_one(".article-content")
        body_html = None
        body_text = None
        if body_div is not None:
            for bad in body_div.select("script, style, iframe"):
                bad.decompose()
            body_html = str(body_div)
            body_text = body_div.get_text(" ", strip=True)

        comments = []
        for c in soup.select(".comment-item"):
            cid = _int(c.get("id"))  # id="c_930227441"
            if not cid:
                continue
            author_el = c.select_one(".user-info")
            time_el = c.select_one("time")
            msg = c.select_one(".message")
            if msg is None:
                content = ""
            elif msg.select_one(".emoticon-wrapper"):
                text = msg.get_text(" ", strip=True)
                content = f"[아카콘] {text}".strip() if text else "[아카콘]"
            else:
                content = msg.get_text(" ", strip=True)
            content = re.sub(r"\s*펼쳐보기▼\s*", " ", content).strip()  # 접힌 댓글 UI 텍스트 제거
            # 대댓글: 부모 comment-item 안에 중첩된 경우
            parent_item = None
            anc = c.find_parent(class_="comment-item")
            if anc is not None:
                parent_item = _int(anc.get("id"))
            comments.append({
                "cmt_no": cid,
                "author": author_el.get_text(strip=True) if author_el else "",
                "content": content,
                "created_at": _utc_to_local(time_el.get("datetime") if time_el else ""),
                "parent_no": parent_item or 0,
            })
        return body_html, body_text, comments
