# -*- coding: utf-8 -*-
"""承認された投稿案を Instagram に公開する。

投稿案の Issue にユーザーが「OK」とコメントすると、GitHub Actions 経由でこのスクリプトが動く。
Issue本文から素材と文章を読み、Instagram API(Instagramログイン方式・graph.instagram.com)で公開する。

種類:
  IMAGE    … 写真1枚(素材URL 1つ)
  CAROUSEL … 写真を何枚か入れた投稿(横にめくる)。素材URL の行を 2〜10 個、並べた順に載る
  REELS    … 公開URLの動画(いまはアプリから手で投稿しているので、ふだんは使わない)

IG_CHECK_ONLY=1 のときは投稿しない。インスタに写真を読ませて、投稿の準備(入れ物)が作れるかだけを確かめ、
結果を Issue にコメントする(作った入れ物は使わないまま、24時間で消える)。
本文に <!-- 確認用 --> がある投稿案は、「OK」が来ても投稿しない(仕組みを試すための案)。
"""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

GRAPH = "https://graph.instagram.com/v23.0"
MAX_CAPTION = 2200      # インスタの本文の上限(文字)
MAX_TAGS = 5            # インスタはハッシュタグを5つまでしか載せない(2026-10 の投稿で確認)
EXPECTED_ACCOUNT = "biei_explorer"


def gh_api(path, data=None, method=None):
    repo = os.environ["GITHUB_REPOSITORY"]
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}{path}",
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                 "Accept": "application/vnd.github+json"},
        method=method or ("POST" if data is not None else "GET"),
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def ig_api(path, params, method="GET"):
    params = dict(params, access_token=os.environ["IG_ACCESS_TOKEN"])
    qs = urllib.parse.urlencode(params)
    if method == "GET":
        req = urllib.request.Request(f"{GRAPH}{path}?{qs}")
    else:
        req = urllib.request.Request(f"{GRAPH}{path}", data=qs.encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", {}).get("message", "")
        except Exception:
            msg = ""
        raise RuntimeError(f"Instagram API {e.code}: {msg}") from None


def parse_issue(body):
    mtype = re.search(r"\*\*種類\*\*:\s*(\w+)", body)
    urls = re.findall(r"\*\*素材URL\*\*:\s*(\S+)", body)
    cap = re.search(r"--- 本文ここから ---\s*\n(.*?)\n--- 本文ここまで ---", body, re.S)
    if not (mtype and urls and cap):
        raise ValueError("Issue本文から 種類/素材URL/本文 を読み取れません")
    return mtype.group(1).upper(), urls, cap.group(1).strip()


def check_caption(caption):
    """本文の上限を確かめる。上限を超えるときは止め、ハッシュタグが多いときは注意を返す"""
    if len(caption) > MAX_CAPTION:
        raise ValueError(f"本文が長すぎます({len(caption)}文字。上限{MAX_CAPTION})")
    tags = re.findall(r"(?:^|\s)#\S+", caption)
    if len(tags) > MAX_TAGS:
        return f"ハッシュタグが{len(tags)}個あります。インスタには先頭の{MAX_TAGS}個しか載りません"
    return ""


def wait_ready(cid):
    """入れ物の準備(インスタが写真や動画を読み終えるの)を待つ"""
    for _ in range(30):
        st = ig_api(f"/{cid}", {"fields": "status_code"})
        code = st.get("status_code")
        if code in (None, "FINISHED"):
            return
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"インスタが素材を読めませんでした({code})")
        time.sleep(10)
    raise RuntimeError("インスタの準備が5分たっても終わりませんでした")


def make_container(uid, media_type, urls, caption):
    """投稿の入れ物を作って、その id を返す(まだ公開はしない)"""
    if media_type == "CAROUSEL":
        if not 2 <= len(urls) <= 10:
            raise ValueError(f"写真を何枚か入れた投稿は2〜10枚です(いま{len(urls)}枚)")
        children = []
        for i, u in enumerate(urls, 1):
            c = ig_api(f"/{uid}/media", {"image_url": u, "is_carousel_item": "true"}, method="POST")["id"]
            wait_ready(c)
            print(f"  {i}枚目: 読めました")
            children.append(c)
        params = {"media_type": "CAROUSEL", "children": ",".join(children), "caption": caption}
    elif media_type == "REELS":
        params = {"media_type": "REELS", "video_url": urls[0], "caption": caption}
    else:
        params = {"image_url": urls[0], "caption": caption}
    cid = ig_api(f"/{uid}/media", params, method="POST")["id"]
    wait_ready(cid)
    return cid


def comment(issue_no, text):
    gh_api(f"/issues/{issue_no}/comments", {"body": text})


def main():
    issue_no = os.environ["ISSUE_NUMBER"]
    check_only = os.environ.get("IG_CHECK_ONLY") == "1"
    # 本文はイベント時点ではなく、いま現在のものを読む(直前の編集を反映するため)
    issue = gh_api(f"/issues/{issue_no}")
    if issue.get("state") != "open":
        print("Issueがクローズ済みのため何もしません")
        return 0
    body = issue["body"] or ""
    if not check_only and "<!-- 確認用 -->" in body:
        comment(issue_no, "これは仕組みを確かめるための投稿案なので、投稿しません。")
        gh_api(f"/issues/{issue_no}", {"state": "closed"}, method="PATCH")
        return 0
    try:
        media_type, urls, caption = parse_issue(body)
        note = check_caption(caption)
        me = ig_api("/me", {"fields": "user_id,username"})
        uid = me.get("user_id") or me.get("id")
        print(f"アカウント: @{me.get('username')} ({uid}) / 種類: {media_type} / 素材 {len(urls)} 件")
        if me.get("username") != EXPECTED_ACCOUNT:
            # 同じ端末に別のアカウントもあるので、違うアカウントのトークンなら何もしない
            raise RuntimeError(f"トークンのアカウントが @{me.get('username')} で、@{EXPECTED_ACCOUNT} ではありません")
        cid = make_container(uid, media_type, urls, caption)
        if check_only:
            n = f"{len(urls)}枚" if media_type == "CAROUSEL" else "素材"
            text = (f"✅ インスタがこの投稿案の{n}を読めることを確かめました(まだ投稿していません)。"
                    "投稿してよければ「OK」とコメントしてください。")
            comment(issue_no, text + (f"\n\n⚠️ {note}" if note else ""))
            print("確認だけ: 投稿はしていません")
            return 0
        result = ig_api(f"/{uid}/media_publish", {"creation_id": cid}, method="POST")
    except Exception as e:
        msg = str(e).replace(os.environ.get("IG_ACCESS_TOKEN", "") or "\0", "***")
        if "expired" in msg.lower() or "session" in msg.lower():
            msg += "\n(トークンが切れているようです。README の「トークンの作り直し」を見てください)"
        what = "確かめられませんでした" if check_only else "投稿できませんでした"
        comment(issue_no, f"⚠️ {what}: {msg}")
        raise
    media_id = result.get("id", "?")
    print(f"投稿しました: media_id={media_id}")

    link = ""
    try:
        info = ig_api(f"/{media_id}", {"fields": "permalink"})
        link = info.get("permalink", "")
    except Exception:
        pass

    comment(issue_no, f"✅ 投稿しました。{link}")
    gh_api(f"/issues/{issue_no}", {"state": "closed"}, method="PATCH")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
