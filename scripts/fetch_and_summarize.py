import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from urllib.parse import urljoin, urlparse
import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

# ==========================================
# 設定（必要に応じてカスタマイズ可能）
# ==========================================
ARTICLES_FILE = "articles.json"
MAX_TOTAL_ARTICLES = 200             # サイトに保持する最大記事数（10件ごとに自動でページ分割）
MAX_MEXT_ITEMS_PER_DAY = 2           # 1日の要約に含める文科省情報の最大件数
MAX_PUBLISHER_ITEMS_PER_DAY = 2      # 1日の要約に含める出版社情報の最大件数
MAX_UNIVERSITY_ITEMS_PER_DAY = 3     # 1日の要約に含める4大学研究成果の最大件数
MAX_SOCIAL_STUDIES_ITEMS_PER_DAY = 2 # 毎回必ず収集する「社会科」専用枠の最大件数
MODEL_NAME = "gemini-3.5-flash-lite"

# 1. 文部科学省の公式フィード・新着ページ
MEXT_RSS_URLS = [
    "https://www.mext.go.jp/b_menu/news/index.rdf",
    "https://www.mext.go.jp/b_menu/houdou/index.rdf",
]
MEXT_HTML_FALLBACK_URLS = [
    "https://www.mext.go.jp/a_menu/shotou/index.htm",
    "https://www.mext.go.jp/b_menu/news/index.html",
]

# 2. 教育関連出版社の情報源
PUBLISHER_SOURCES = [
    {
        "org": "東京書籍",
        "urls": [
            "https://www.tokyo-shoseki.co.jp/education/es/",
            "https://www.tokyo-shoseki.co.jp/news/",
        ],
        "domain": "tokyo-shoseki.co.jp",
        "max_per_org": 1,
    },
    {
        "org": "明治図書",
        "urls": [
            "https://www.meijitosho.co.jp/",
            "https://www.meijitosho.co.jp/eduzine/",
        ],
        "domain": "meijitosho.co.jp",
        "max_per_org": 1,
    },
    {
        "org": "光村図書",
        "urls": [
            "https://www.mitsumura-tosho.co.jp/kyokasho/s-kokugo",
            "https://www.mitsumura-tosho.co.jp/oshirase",
        ],
        "domain": "mitsumura-tosho.co.jp",
        "max_per_org": 1,
    },
    {
        "org": "東洋館出版社",
        "urls": [
            "https://www.toyokan.co.jp/",
        ],
        "domain": "toyokan.co.jp",
        "max_per_org": 1,
    },
]

# 3. 大学研究機関の情報源（筑波大・千葉大・東大・東京学芸大）
UNIVERSITY_SOURCES = [
    {"org": "筑波大学", "affiliation_ja": "筑波大学", "institution_en": "University of Tsukuba", "max_per_org": 1},
    {"org": "千葉大学", "affiliation_ja": "千葉大学", "institution_en": "Chiba University", "max_per_org": 1},
    {"org": "東京大学", "affiliation_ja": "東京大学", "institution_en": "The University of Tokyo", "max_per_org": 1},
    {"org": "東京学芸大学", "affiliation_ja": "東京学芸大学", "institution_en": "Tokyo Gakugei University", "max_per_org": 1},
]

ELEMENTARY_KEYWORDS = [
    "小学校", "初等", "義務教育", "児童", "学習指導要領", "教育課程",
    "教科書", "デジタル教科書", "GIGA", "ギガ", "特別支援", "道徳",
    "学力・学習状況調査", "全国学力", "不登校", "いじめ", "生徒指導",
    "学校保健", "学校安全", "食育", "給食", "体育", "外国語", "英語教育",
    "総合的な学習", "探究", "教職員", "教員", "働き方改革", "免許",
    "学級", "通級", "幼児教育", "幼保小", "小中", "学校教育", "初等中等",
    "図書館", "読書", "情報モラル", "生成AI", "教育委員会", "授業",
    "国語", "算数", "理科", "社会科", "指導案", "ルーブリック", "評価",
    "学級経営", "板書", "発問", "単元", "教材", "教育書",
]

SOCIAL_STUDIES_KEYWORDS = [
    "社会科", "歴史", "地理", "公民", "主権者", "地域学習", "まちたんけん",
    "地図", "ハザードマップ", "防災", "憲法", "政治", "選挙", "ESD", "SDGs",
    "市民性", "シティズンシップ", "産業", "農業", "工業", "森林", "環境教育",
]

ELEMENTARY_URL_PATTERNS = [
    "/a_menu/shotou/",
    "/b_menu/shingi/chukyo/chukyo3/",
]

EXCLUDE_KEYWORDS = [
    "大学入学者選抜", "大学院", "科研費", "科学研究費", "宇宙開発",
    "原子力", "核融合", "南極地域観測", "宗教法人", "国立大学法人",
    "高等専門学校", "専修学校", "私立大学",
    "プライバシーポリシー", "個人情報保護", "利用規約", "会社概要",
    "採用情報", "お問い合わせ", "サイトマップ", "ログイン", "カート",
    "会員登録", "特定商取引法", "アクセス", "よくある質問",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
}

client = genai.Client()


def fetch_response_text(url: str) -> str:
    res = requests.get(url, headers=HEADERS, timeout=25)
    res.raise_for_status()
    if not res.encoding or res.encoding.lower() == "iso-8859-1":
        res.encoding = res.apparent_encoding or "utf-8"
    return res.text


def is_elementary_related(title: str, url: str) -> bool:
    if not title or not url or len(title) < 8:
        return False
    for ex in EXCLUDE_KEYWORDS:
        if ex in title:
            return False
    for pattern in ELEMENTARY_URL_PATTERNS:
        if pattern in url:
            return True
    for kw in ELEMENTARY_KEYWORDS:
        if kw in title:
            return True
    return False


def parse_rss_items(rss_url: str, org: str = "文部科学省") -> list:
    items = []
    try:
        xml_text = fetch_response_text(rss_url)
        root = ET.fromstring(xml_text.encode("utf-8"))
        for elem in root.iter():
            if elem.tag.endswith("item"):
                title = link = pub_date = desc = ""
                for child in elem:
                    tag = child.tag.split("}")[-1].lower()
                    text = (child.text or "").strip()
                    if tag == "title" and text:
                        title = text
                    elif tag == "link" and text:
                        link = text
                    elif tag in ("date", "pubdate") and text:
                        pub_date = text[:10]
                    elif tag == "description" and text:
                        desc = text
                if title and link:
                    items.append({
                        "org": org,
                        "title": title,
                        "url": link,
                        "published": pub_date,
                        "snippet": desc,
                    })
    except Exception as e:
        print(f"RSS取得スキップ ({rss_url}): {e}")
    return items


def parse_html_links(page_url: str, org: str, allowed_domain: str) -> list:
    items = []
    try:
        html = fetch_response_text(page_url)
        soup = BeautifulSoup(html, "html.parser")
        main_area = (
            soup.find(id="contentsArea")
            or soup.find("main")
            or soup.find("article")
            or soup.body
        )
        if not main_area:
            return items

        seen = set()
        for a in main_area.find_all("a", href=True):
            title = re.sub(r"\s+", " ", a.get_text(strip=True))
            href = urljoin(page_url, a["href"]).split("#")[0]
            parsed = urlparse(href)
            if not parsed.scheme.startswith("http") or allowed_domain not in parsed.netloc:
                continue
            if len(title) < 10 or href in seen:
                continue
            if href.endswith((".pdf", ".xlsx", ".docx", ".zip", ".jpg", ".png")):
                continue
            seen.add(href)
            items.append({
                "org": org,
                "title": title,
                "url": href,
                "published": "",
                "snippet": "",
            })
            if len(items) >= 40:
                break
    except Exception as e:
        print(f"HTML取得スキップ ({org}: {page_url}): {e}")
    return items


def fetch_page_body(url: str) -> str:
    try:
        html = fetch_response_text(url)
        soup = BeautifulSoup(html, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "aside", "form"]):
            tag.decompose()
        content = (
            soup.find(id="contentsArea")
            or soup.find("main")
            or soup.find("article")
            or soup.body
        )
        if not content:
            return ""
        text = content.get_text("\n", strip=True)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text[:2600]
    except Exception as e:
        print(f"本文取得エラー ({url}): {e}")
        return ""


def reconstruct_openalex_abstract(inverted_index: dict) -> str:
    if not inverted_index:
        return ""
    words = []
    for word, positions in inverted_index.items():
        for pos in positions:
            words.append((pos, word))
    words.sort(key=lambda x: x[0])
    return " ".join(w for _, w in words)


def query_cinii(q: str, affiliation: str, org_label: str, existing_urls: set, limit: int = 1) -> list:
    """CiNii Research OpenSearch API 汎用検索ヘルパー"""
    items = []
    url = "https://cir.nii.ac.jp/opensearch/articles"
    params = {
        "q": q,
        "format": "json",
        "count": 15,
        "sortorder": 0,
    }
    if affiliation:
        params["affiliation"] = affiliation

    try:
        res = requests.get(url, params=params, headers=HEADERS, timeout=25)
        res.raise_for_status()
        data = res.json()

        for entry in data.get("items", []):
            link = entry.get("@id") or (entry.get("link") or {}).get("@id") or ""
            if not link or link in existing_urls:
                continue

            title = entry.get("title", "")
            if isinstance(title, list):
                title = title[0] if title else ""
            title = str(title).strip()
            if not title or len(title) < 6:
                continue

            creators = entry.get("dc:creator", [])
            if isinstance(creators, str):
                creators = [creators]
            authors = ", ".join(str(c) for c in creators[:3]) if creators else "著者情報あり"

            pub_date = str(entry.get("prism:publicationDate") or entry.get("dc:date") or "")[:10]
            journal = str(entry.get("prism:publicationName") or "")
            desc = entry.get("description") or entry.get("dc:description") or ""
            if isinstance(desc, list):
                desc = " ".join(str(d) for d in desc)

            body_text = (
                f"著者: {authors}\n"
                f"掲載誌・紀要: {journal}\n"
                f"概要・抄録: {desc}"
            ).strip()

            if len(str(desc)) < 40:
                fetched = fetch_page_body(link)
                if fetched:
                    body_text += "\n" + fetched[:1600]

            items.append({
                "org": org_label,
                "title": title,
                "url": link,
                "published": pub_date,
                "body": body_text[:2400],
            })
            if len(items) >= limit:
                break
    except Exception as e:
        print(f"CiNii取得スキップ ({org_label} / {q}): {e}")
    return items


def query_openalex(keyword: str, institution_en: str, org_label: str, existing_urls: set, limit: int = 1) -> list:
    """OpenAlex API 汎用検索ヘルパー"""
    items = []
    url = "https://api.openalex.org/works"
    filter_parts = [f"title_and_abstract.search:{keyword}", "has_abstract:true"]
    if institution_en:
        filter_parts.insert(0, f"raw_affiliation_strings.search:{institution_en}")
    params = {
        "filter": ",".join(filter_parts),
        "sort": "publication_date:desc",
        "per-page": 10,
    }
    try:
        res = requests.get(url, params=params, headers={"User-Agent": "EduAllInOne/2.0"}, timeout=25)
        res.raise_for_status()
        data = res.json()

        for entry in data.get("results", []):
            link = entry.get("doi") or entry.get("id") or ""
            if not link or link in existing_urls:
                continue
            title = (entry.get("title") or "").strip()
            abstract = reconstruct_openalex_abstract(entry.get("abstract_inverted_index"))
            if not title or len(abstract) < 80:
                continue

            authors = [
                a["author"]["display_name"]
                for a in entry.get("authorships", [])[:3]
                if a.get("author", {}).get("display_name")
            ]
            items.append({
                "org": org_label,
                "title": title,
                "url": link,
                "published": entry.get("publication_date", ""),
                "body": f"著者: {', '.join(authors)}\n抄録: {abstract[:2200]}",
            })
            if len(items) >= limit:
                break
    except Exception as e:
        print(f"OpenAlex取得スキップ ({org_label}): {e}")
    return items


def collect_mext_items(existing_urls: set) -> list:
    raw_items = []
    for rss_url in MEXT_RSS_URLS:
        raw_items.extend(parse_rss_items(rss_url, org="文部科学省"))
    if len(raw_items) < 5:
        for html_url in MEXT_HTML_FALLBACK_URLS:
            raw_items.extend(parse_html_links(html_url, org="文部科学省", allowed_domain="mext.go.jp"))

    selected = []
    seen_urls = set(existing_urls)
    for item in raw_items:
        url = item["url"]
        if url in seen_urls or not is_elementary_related(item["title"], url):
            continue
        seen_urls.add(url)
        body = fetch_page_body(url)
        item["body"] = body or item.get("snippet", "")
        selected.append(item)
        time.sleep(1)
        if len(selected) >= MAX_MEXT_ITEMS_PER_DAY:
            break
    return selected


def collect_publisher_items(existing_urls: set) -> list:
    selected = []
    seen_urls = set(existing_urls)
    for pub in PUBLISHER_SOURCES:
        if len(selected) >= MAX_PUBLISHER_ITEMS_PER_DAY:
            break
        org = pub["org"]
        domain = pub["domain"]
        max_for_org = pub.get("max_per_org", 1)
        org_count = 0
        for page_url in pub["urls"]:
            if org_count >= max_for_org or len(selected) >= MAX_PUBLISHER_ITEMS_PER_DAY:
                break
            candidates = parse_html_links(page_url, org=org, allowed_domain=domain)
            for item in candidates:
                url = item["url"]
                if url in seen_urls or not is_elementary_related(item["title"], url):
                    continue
                seen_urls.add(url)
                body = fetch_page_body(url)
                if len(body) < 80:
                    continue
                item["body"] = body
                selected.append(item)
                org_count += 1
                time.sleep(1)
                if org_count >= max_for_org or len(selected) >= MAX_PUBLISHER_ITEMS_PER_DAY:
                    break
    return selected


def collect_university_items(existing_urls: set) -> list:
    selected = []
    seen_urls = set(existing_urls)
    for uni in UNIVERSITY_SOURCES:
        if len(selected) >= MAX_UNIVERSITY_ITEMS_PER_DAY:
            break
        limit = uni.get("max_per_org", 1)
        found = query_cinii("小学校 OR 初等教育 OR 児童", uni["affiliation_ja"], uni["org"], seen_urls, limit=limit)
        if not found:
            found = query_openalex("elementary education", uni["institution_en"], uni["org"], seen_urls, limit=limit)
        for item in found:
            seen_urls.add(item["url"])
            selected.append(item)
        time.sleep(1)
    return selected[:MAX_UNIVERSITY_ITEMS_PER_DAY]


def collect_social_studies_items(existing_urls: set) -> list:
    """毎回必ず「小学校社会科」に関する話題・研究成果を専用枠で収集する"""
    selected = []
    seen_urls = set(existing_urls)

    # 1. まずは4大学（筑波大・千葉大・東大・東京学芸大）の社会科教育研究を優先取得
    for uni in UNIVERSITY_SOURCES:
        if len(selected) >= MAX_SOCIAL_STUDIES_ITEMS_PER_DAY:
            break
        found = query_cinii("小学校 社会科", uni["affiliation_ja"], uni["org"], seen_urls, limit=1)
        for item in found:
            item["is_social_studies"] = True
            seen_urls.add(item["url"])
            selected.append(item)
        time.sleep(0.8)

    # 2. 枠が余っていれば全国（CiNii Research）の最新「小学校 社会科」研究成果を補完
    if len(selected) < MAX_SOCIAL_STUDIES_ITEMS_PER_DAY:
        need = MAX_SOCIAL_STUDIES_ITEMS_PER_DAY - len(selected)
        found = query_cinii("小学校 社会科 授業 OR 実践", "", "社会科教育研究(CiNii)", seen_urls, limit=need)
        for item in found:
            item["is_social_studies"] = True
            seen_urls.add(item["url"])
            selected.append(item)

    # 3. それでも不足する場合はOpenAlexの社会科教育研究で補完
    if len(selected) < MAX_SOCIAL_STUDIES_ITEMS_PER_DAY:
        need = MAX_SOCIAL_STUDIES_ITEMS_PER_DAY - len(selected)
        found = query_openalex("elementary social studies education", "", "社会科教育研究(国際論文)", seen_urls, limit=need)
        for item in found:
            item["is_social_studies"] = True
            seen_urls.add(item["url"])
            selected.append(item)

    return selected[:MAX_SOCIAL_STUDIES_ITEMS_PER_DAY]


def generate_daily_1500_summary(general_items: list, social_items: list) -> dict:
    """通常情報＋毎回特集の社会科情報を統合し、約1,500字レポートと社会科スポットライトを生成する"""
    jst = timezone(timedelta(hours=9))
    today_str = datetime.now(jst).strftime("%Y-%m-%d")

    all_items = general_items + social_items

    def format_block(items, prefix):
        blocks = []
        for idx, item in enumerate(items, start=1):
            blocks.append(
                f"【{prefix}{idx}（発信元: {item['org']}）】\n"
                f"タイトル: {item['title']}\n"
                f"公開日: {item.get('published') or today_str}\n"
                f"URL: {item['url']}\n"
                f"本文・抄録抜粋:\n{item.get('body', '')[:1900]}\n"
            )
        return "\n---\n".join(blocks) if blocks else "（該当なし）"

    general_text = format_block(general_items, "初等教育資料")
    social_text = format_block(social_items, "社会科特集資料")

    prompt = f"""あなたは日本の初等教育（小学校教育）および小学校社会科に精通した教育専門メディアの編集長です。
本日収集した「初等教育全般の最新情報（文科省・4大学・教育出版社）」と「毎回特集：小学校社会科の話題・研究成果」をもとに、小学校の教員が夕方・夜に5分で最新動向を把握できるWeb記事を作成してください。

【初等教育全般の一次情報・研究成果】
{general_text}

【毎回特集：小学校社会科の一次情報・研究成果】
{social_text}

【出力条件】
以下のキーを持つJSON形式のみで出力してください。事実に基づかない推測は書かず、提供された一次情報のみに基づいて分かりやすく解説してください（英語論文が含まれる場合は日本語で解説すること）。
- title: 本日の発信内容と社会科トピックの核心を伝える日本語タイトル（38字以内）
- category: 次の中から最も適切なものを1つだけ選択（"社会科・公民・地域", "学習指導要領・教育課程", "大学研究・実践論文", "ICT・GIGAスクール", "児童指導・学級経営", "教科書・教材・教育書", "教員・働き方改革"）
- lead: 記事全体の要点をまとめたリード文（100〜130字程度）
- highlights: 重要ポイントを端的に示す3つの短い箇条書き（文字列の配列・各55字以内）
- social_studies_spotlight: 毎回必ず表示する「社会科特集ボックス」用のオブジェクト。以下の4キーを含めること。
  - topic_title: 今回の社会科トピックの見出し（35字以内）
  - trend_summary: 社会科に関する最新話題の要約（100〜150字）
  - research_finding: 社会科に関する研究成果のポイント（110〜160字）
  - classroom_tip: 明日の小学校社会科の授業に活かせる具体的なヒント（80〜120字）
- body: 全体で**約1,500字（1,350〜1,650字目安）**の日本語本文。
  * 必ず以下の5つの見出し（###）をすべて含め、見出しの後は改行して丁寧な「です・ます調」で記述すること。
    ### 本日のトピック概要
    ### 主な発出内容・研究成果の詳細
    ### 【毎回特集】社会科の注目トピックと研究成果
    ### 小学校・教育現場への影響とポイント
    ### まとめ
  * **重要（ソースリンクの埋め込み）**: 本文の中で各機関・大学・出版社・社会科論文に言及する箇所には、必ずMarkdown形式のリンク `[発信元や内容を示す自然な日本語](提供されたURL)` を使って、一次情報URLを記事本文中に直接埋め込むこと（提供されたURLのみを使用し、架空のURLは作らないこと）。
"""

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0.3,
        ),
    )

    result = json.loads(response.text)
    valid_categories = {
        "社会科・公民・地域",
        "学習指導要領・教育課程",
        "大学研究・実践論文",
        "ICT・GIGAスクール",
        "児童指導・学級経営",
        "教科書・教材・教育書",
        "教員・働き方改革",
    }
    category = result.get("category", "社会科・公民・地域")
    if category not in valid_categories:
        category = "社会科・公民・地域"

    body_text = result["body"].strip()
    plain_text = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", body_text)
    plain_len = len(re.sub(r"[#\s]", "", plain_text))

    source_orgs = []
    for item in all_items:
        if item["org"] not in source_orgs:
            source_orgs.append(item["org"])

    spotlight = result.get("social_studies_spotlight") or {}
    spotlight_data = {
        "topic_title": str(spotlight.get("topic_title", "小学校社会科の最新トピック")).strip(),
        "trend_summary": str(spotlight.get("trend_summary", "")).strip(),
        "research_finding": str(spotlight.get("research_finding", "")).strip(),
        "classroom_tip": str(spotlight.get("classroom_tip", "")).strip(),
        "sources": [
            {
                "org": item["org"],
                "title": item["title"],
                "url": item["url"],
            }
            for item in social_items
        ],
    }

    return {
        "id": f"edu-{int(time.time() * 1000)}",
        "date": today_str,
        "title": result["title"].strip(),
        "category": category,
        "source_orgs": source_orgs,
        "lead": result["lead"].strip(),
        "highlights": result.get("highlights", [])[:3],
        "social_studies_spotlight": spotlight_data,
        "body": body_text,
        "char_count": plain_len,
        "sources": [
            {
                "org": item["org"],
                "title": item["title"],
                "url": item["url"],
                "published": item.get("published") or today_str,
            }
            for item in all_items
        ],
    }


def main():
    if os.path.exists(ARTICLES_FILE):
        with open(ARTICLES_FILE, "r", encoding="utf-8") as f:
            articles = json.load(f)
    else:
        articles = []

    existing_urls = set()
    for art in articles:
        for src in art.get("sources", []):
            if src.get("url"):
                existing_urls.add(src["url"])

    # 1. 社会科専用枠を最優先で収集（毎回必ず社会科の話題＆研究成果を反映）
    social_items = collect_social_studies_items(existing_urls)
    for item in social_items:
        existing_urls.add(item["url"])

    # 2. 文科省・4大学・教育出版社の初等教育全般情報を収集
    mext_items = collect_mext_items(existing_urls)
    for item in mext_items:
        existing_urls.add(item["url"])

    university_items = collect_university_items(existing_urls)
    for item in university_items:
        existing_urls.add(item["url"])

    publisher_items = collect_publisher_items(existing_urls)

    general_items = mext_items + university_items + publisher_items
    print(
        f"取得件数 -> 社会科専用: {len(social_items)}件 / 文部科学省: {len(mext_items)}件 / "
        f"4大学: {len(university_items)}件 / 教育出版社: {len(publisher_items)}件"
    )

    if not general_items and not social_items:
        print("本日は新しい初等教育・社会科関連情報が見つかりませんでした。更新をスキップします。")
        return

    print("Gemini APIで約1,500字の日次レポート（社会科特集付き）を生成中...")
    new_article = generate_daily_1500_summary(general_items, social_items)

    updated_articles = ([new_article] + articles)[:MAX_TOTAL_ARTICLES]
    with open(ARTICLES_FILE, "w", encoding="utf-8") as f:
        json.dump(updated_articles, f, ensure_ascii=False, indent=2)

    print(f"完了: 「{new_article['title']}」（約{new_article['char_count']}字）を {ARTICLES_FILE} に保存しました。")


if __name__ == "__main__":
    main()
