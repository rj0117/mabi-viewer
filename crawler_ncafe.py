# -*- coding: utf-8 -*-
"""네이버 카페 크롤러 (마비노기 도서관 카페 = mabinogidsg)

- 목록/공개 글: 비로그인 수집 가능
- 회원 전용 글: .env 에 본인 네이버 쿠키(NID_AUT, NID_SES)가 있어야 본문·댓글 수집
  (없으면 제목+원문 링크만 저장)

.env 채우는 법:
  1) 브라우저에서 naver.com 로그인
  2) F12 → Application(응용 프로그램) → Cookies → https://www.naver.com
  3) NID_AUT 값과 NID_SES 값을 복사해서 .env 의 해당 줄에 붙여넣기
수집기가 매 사이클 .env 를 다시 읽으므로 저장만 하면 1분 내 반영된다.
"""
import re
import pathlib
from datetime import datetime

import requests
from bs4 import BeautifulSoup

CAFE_URL_ID = "mabinogidsg"
CAFE_ID = 11029649
LIST_API = (f"https://apis.naver.com/cafe-web/cafe2/ArticleListV2dot1.json"
            f"?search.clubid={CAFE_ID}&search.queryType=lastArticle&search.page=1&search.perPage=30")
ARTICLE_API = (f"https://apis.naver.com/cafe-web/cafe-articleapi/v3/cafes/{CAFE_ID}"
               f"/articles/{{no}}?query=&useCafeId=true&requestFrom=A")
POST_URL = f"https://cafe.naver.com/{CAFE_URL_ID}/{{no}}"

ENV_FILE = pathlib.Path(__file__).parent / ".env"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://cafe.naver.com/",
    "Origin": "https://cafe.naver.com",
}

MEMBER_ONLY_BODY = ('<i style="color:#8b909c">카페 회원 전용 글입니다. '
                    '.env 에 네이버 쿠키를 등록하면 본문이 수집됩니다. '
                    '위의 "원문 보기"로 볼 수 있습니다.</i>')

# 주의: retry_member_only가 '회원 전용 글입니다' 문구로 재수집 대상을 찾으므로
# 이 문구는 절대 포함하면 안 됨 (레벨은 등급을 올리기 전엔 재시도해도 소용없음)
LEVEL_LIMITED_BODY = ('<i style="color:#8b909c">등급 제한 게시판이라 현재 카페 등급으로는 '
                      '열람할 수 없는 글입니다. 위의 "원문 보기"로 확인해 보세요.</i>')


class BlockedError(Exception):
    """403/429 등 차단 신호"""


def _ts_to_str(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


def load_cookies() -> dict:
    """.env 에서 NID_* 쿠키 읽기. 파일이 없거나 값이 비어 있으면 {}"""
    if not ENV_FILE.exists():
        return {}
    cookies = {}
    text = ENV_FILE.read_text(encoding="utf-8", errors="ignore")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k.startswith("NID") and v:
            cookies[k] = v
    return cookies


class NcafeCrawler:
    site = "ncafe"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.cookies = load_cookies()
        self.auth_state = "cookie" if self.cookies else "anonymous"
        if self.cookies:
            self.session.cookies.update(self.cookies)

    def reload_cookies(self):
        """쿠키 파일이 갱신됐을 수 있으니 다시 읽기 (만료 상태에서 주기적으로 호출)"""
        fresh = load_cookies()
        if fresh != self.cookies:
            self.cookies = fresh
            self.session.cookies.clear()
            if fresh:
                self.session.cookies.update(fresh)
            self.auth_state = "cookie" if fresh else "anonymous"

    def _get_json(self, url):
        r = self.session.get(url, timeout=15)
        if r.status_code == 429:
            raise BlockedError(f"HTTP 429 from {url}")
        try:
            return r.status_code, r.json()
        except ValueError:
            if r.status_code == 403:
                # JSON 에러코드조차 없는 403 → 진짜 차단
                raise BlockedError(f"HTTP 403 (비JSON) from {url}")
            return r.status_code, {}

    def list_posts(self):
        status, j = self._get_json(LIST_API)
        if status != 200:
            raise RuntimeError(f"목록 API HTTP {status}")
        arts = ((j.get("message") or {}).get("result") or {}).get("articleList") or []
        posts = []
        for a in arts:
            no = a.get("articleId")
            if not no:
                continue
            menu = a.get("menuName") or ""
            subject = a.get("subject") or "(제목 없음)"
            posts.append({
                "post_no": int(no),
                "title": f"[{menu}] {subject}" if menu else subject,
                "author": a.get("writerNickname") or "",
                "created_at": _ts_to_str(a.get("writeDateTimestamp")),
                "views": int(a.get("readCount") or 0),
                "reco": int(a.get("likeItCount") or 0),
                "reply_count": int(a.get("commentCount") or 0),
                "url": POST_URL.format(no=no),
            })
        return posts

    def fetch_detail(self, post_no: int):
        """본문 HTML/텍스트 + 댓글.
        회원 전용 글인데 인증이 없거나 만료됐으면 안내문을 본문으로 저장하고,
        auth_state를 'expired'/'anonymous'로 표시한다."""
        status, j = self._get_json(ARTICLE_API.format(no=post_no))
        res = j.get("result") or {}

        err = res.get("errorCode") or ""
        if status == 401 or err == "0004":
            if self.cookies:
                self.auth_state = "expired"   # 쿠키를 넣었는데도 거부 → 만료
            return MEMBER_ONLY_BODY, "", []
        if status == 403 or err == "4005":
            # 등급 제한 게시판 등 이 글만 권한 없음 → 안내문 저장하고 계속 진행
            return LEVEL_LIMITED_BODY, "", []
        if status != 200:
            raise RuntimeError(f"본문 API HTTP {status} (글 {post_no})")
        if self.cookies:
            self.auth_state = "cookie"

        art = res.get("article") or {}
        raw_html = art.get("contentHtml") or ""
        soup = BeautifulSoup(raw_html, "lxml")
        for bad in soup.select("script, style, iframe"):
            bad.decompose()
        main = soup.select_one(".se-main-container") or soup
        body_html = str(main)
        body_text = main.get_text(" ", strip=True)

        comments = []
        for c in (res.get("comments") or {}).get("items") or []:
            cid = int(c.get("id") or 0)
            if not cid:
                continue
            content = (c.get("content") or "").strip()
            if not content and (c.get("image") or c.get("sticker")):
                content = "[이미지/스티커]"
            ref = int(c.get("refId") or 0)
            comments.append({
                "cmt_no": cid,
                "author": (c.get("writer") or {}).get("nick") or "",
                "content": content,
                "created_at": _ts_to_str(c.get("updateDate")),
                "parent_no": ref if ref and ref != cid else 0,
            })
        return body_html, body_text, comments
