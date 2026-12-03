#!/usr/bin/env python3
"""Statik blog üretici.

Soro API'sinden yazı listesini ve içerikleri çeker, /blog/ altına tamamen
statik, indekslenebilir HTML sayfalar üretir ve sitemap.xml'i yeniden yazar.
Soro panelinden yeni yazı yayınlandığında bu script'i tekrar çalıştırmak
yeterlidir (GitHub Action bunu günlük yapar):

    python3 tools/build-blog.py
"""
import hashlib
import json
import html as htmlmod
import os
import re
import sys
import urllib.request
from datetime import date

import nh3  # içerik temizleyici — güvenlik kontrolü, opsiyonel değil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SITE = "https://newslearner.com"
TOKEN = "a4b15ddd-bcef-4fae-88b7-d9ce5ebb8a2b"
API = "https://app.trysoro.com"
APP_URL = "https://apps.apple.com/us/app/newslearner-learn-languages/id6757966210"
PLAY_URL = "https://play.google.com/store/apps/details?id=com.learn.languages.newslearner"

def _css_version():
    """blog.css içeriğinin kısa özeti — dosya değişince URL değişir, tarayıcı
    önbelleği kendiliğinden tazelenir."""
    try:
        data = open(os.path.join(ROOT, "blog", "blog.css"), "rb").read()
        return hashlib.md5(data).hexdigest()[:8]
    except OSError:
        return "1"


CSS_VER = _css_version()


# Sitemap'teki statik sayfalar: (path, lastmod). Blog sayfaları otomatik eklenir.
STATIC_PAGES = [
    ("/", None),  # ana sayfa "From the blog" bölümünü taşıyor -> en yeni yazıyla güncellenir
    ("/blog/", None),  # None -> en yeni yazının tarihi
    ("/privacy.html", "2026-03-12"),
    ("/terms.html", "2026-03-12"),
    ("/data-deletion.html", "2026-07-16"),
]


def _ssl_context():
    import ssl
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


_CTX = _ssl_context()


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "newslearner-blog-build/1.0"})
    with urllib.request.urlopen(req, timeout=30, context=_CTX) as r:
        return r.read()


def get_articles():
    js = fetch(f"{API}/api/embed/{TOKEN}?theme=dark").decode("utf-8")
    m = re.search(r"var SORO_ARTICLES = (\[.*?\]);\n", js, re.S)
    if m:
        # Eski format: tüm yazılar tek dizide
        articles = json.loads(m.group(1))
    else:
        # Yeni format (Aralık 2026): ilk sayfa gömülü, kalanlar /articles?page=N
        m = re.search(r"var SORO_FIRST_PAGE = (\{.*?\});\n", js, re.S)
        if not m:
            raise SystemExit("SORO_ARTICLES / SORO_FIRST_PAGE embed script'inde bulunamadı")
        first = json.loads(m.group(1))
        total = int(first.get("totalPages") or 1)
        if not 1 <= total <= 100:
            raise SystemExit(f"Beklenmedik totalPages, build durduruldu: {total!r}")
        articles = list(first["articles"])
        for n in range(2, total + 1):
            page = json.loads(fetch(f"{API}/api/embed/{TOKEN}/articles?page={n}"))
            articles.extend(page["articles"])
        # Sayfalar arası kayma (çekim sırasında yeni yazı gelirse) tekrar üretmesin
        seen = set()
        articles = [a for a in articles if not (a["id"] in seen or seen.add(a["id"]))]
    for a in articles:
        # slug dosya yolu kurmakta kullanılıyor — dış veriyi doğrulamadan kullanma
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,120}", a.get("slug") or ""):
            raise SystemExit(f"Geçersiz slug, build durduruldu: {a.get('slug')!r}")
        # isoDate HTML niteliklerine ve JSON-LD'ye ham gömülüyor — biçimini garanti et
        from datetime import datetime as _dt
        try:
            _dt.fromisoformat(a["isoDate"])
        except (KeyError, ValueError, TypeError):
            raise SystemExit(f"Geçersiz isoDate, build durduruldu: {a.get('isoDate')!r}")
        if not a.get("content"):
            data = json.loads(fetch(f"{API}/api/embed/{TOKEN}/article/{a['id']}"))
            a["content"] = data["content"]
        # Gövde HTML'i sayfaya ham gömülüyor — XSS'e karşı beyaz listeden geçir
        # (script/on* /javascript: temizlenir; p, h2, strong, a, img vb. korunur)
        ham = a["content"] or ""
        a["content"] = nh3.clean(ham)
        # Sessiz bütünlük kaybını görünür yap: temizlik bir etiket türünü tamamen
        # sökerse (örn. Soro yeni bir embed türü gönderirse) log'a uyarı düş
        from collections import Counter
        once = Counter(re.findall(r"<(\w+)[\s>]", ham))
        sonra = Counter(re.findall(r"<(\w+)[\s>]", a["content"]))
        sokulen = {t: n for t, n in (once - sonra).items()}
        if sokulen:
            print(f"  UYARI: temizlik blog/{a['slug']} içinden etiket söktü: {sokulen}"
                  f" — kasıtlıysa sorun yok, meşru içerikse nh3 beyaz listesi genişletilmeli")
        # nh3 her linke rel="noopener noreferrer" ekler; site içi linklerde
        # anlamsız (dış linklerdeki güvenlik amacı burada geçerli değil) — sök
        a["content"] = re.sub(
            r'(<a href="(?:/|https://newslearner\.com)[^"]*") rel="noopener noreferrer"',
            r"\1", a["content"])
    articles.sort(key=lambda a: a["isoDate"], reverse=True)
    return articles


def esc(s):
    return htmlmod.escape(s or "", quote=True)


def reading_minutes(content):
    words = len(re.sub(r"<[^>]+>", " ", content).split())
    return max(1, round(words / 200))


def cover_path(a):
    return f"blog/{a['slug']}/cover.webp"


MAX_COVER_BYTES = 10 * 1024 * 1024  # kapak indirme tavanı


def fetch_capped(url, cap):
    req = urllib.request.Request(url, headers={"User-Agent": "newslearner-blog-build/1.0"})
    with urllib.request.urlopen(req, timeout=30, context=_CTX) as r:
        data = r.read(cap + 1)
    if len(data) > cap:
        raise ValueError(f"dosya {cap} bayt tavanını aşıyor")
    return data


def valid_image(data):
    """Baytlar gerçekten çözülebilir bir raster görsel mi? (PIL, dev-piksel
    bombalarına karşı kendi limitini de uygular)"""
    import io
    from PIL import Image
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        with Image.open(io.BytesIO(data)) as im:
            if im.format not in {"WEBP", "PNG", "JPEG", "GIF"}:
                return None
            return im.size
    except Exception:
        return None


def download_covers(articles):
    for a in articles:
        a["cover"] = None
        a["cover_w"] = a["cover_h"] = None
        url = a.get("image")
        dest = os.path.join(ROOT, cover_path(a))
        if not os.path.exists(dest):
            # yeni indirme: https zorunlu + boyut tavanı + görsel doğrulaması
            if not (url and url.startswith("https://")):
                if url:
                    print(f"  UYARI: https olmayan kapak atlandı: blog/{a['slug']}")
                continue
            try:
                data = fetch_capped(url, MAX_COVER_BYTES)
            except Exception as e:
                print(f"  UYARI: kapak indirilemedi ({e}): blog/{a['slug']}")
                continue
            if not valid_image(data):
                print(f"  UYARI: kapak geçerli bir görsel değil, atlandı: blog/{a['slug']}")
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            open(dest, "wb").write(data)
        size = valid_image(open(dest, "rb").read())
        if not size:
            print(f"  UYARI: diskteki kapak geçersiz, sayfadan çıkarıldı: blog/{a['slug']}")
            continue
        a["cover"] = "/" + cover_path(a)
        a["cover_w"], a["cover_h"] = size
        # og:image için JPEG kopya — bazı sosyal scraper'lar (LinkedIn vb.)
        # WebP önizlemeyi işlemiyor; sayfa içinde WebP kalır
        jpg = dest[: -len(".webp")] + ".jpg"
        if not os.path.exists(jpg):
            import io
            from PIL import Image
            try:
                with Image.open(dest) as im:
                    im.convert("RGB").save(jpg, "JPEG", quality=85)
            except Exception as e:
                print(f"  UYARI: og-jpeg üretilemedi ({e}): blog/{a['slug']}")
        if os.path.exists(jpg):
            a["cover_og"] = a["cover"][: -len(".webp")] + ".jpg"


NAV = f"""<nav>
  <div class="wrap">
    <a class="brand" href="/"><img src="/favicon.png" alt="" width="34" height="34">NewsLearner</a>
    <div class="navlinks">
      <a href="/#how">How it works</a>
      <a href="/#inside">Inside the app</a>
      <a href="/#faq">FAQ</a>
      <a href="/blog/" style="color:var(--cream)">Blog</a>
      <a class="btn" href="/#get">Get the app</a>
    </div>
  </div>
</nav>"""

FOOTER = """<footer>
  <div class="wrap">
    <a class="brand" href="/" style="color:var(--cream)"><img src="/favicon.png" alt="" width="28" height="28" style="border-radius:8px">NewsLearner</a>
    <div class="foot-links">
      <a href="/blog/">Blog</a>
      <a href="/privacy.html">Privacy</a>
      <a href="/terms.html">Terms</a>
      <a href="mailto:support@newslearner.com">support@newslearner.com</a>
    </div>
  </div>
</footer>"""


def head(title, description, canonical, og_type="website", og_image=f"{SITE}/og-image.png", extra=""):
    return f"""<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
<link rel="canonical" href="{canonical}">
<meta name="theme-color" content="#0A0E2A">
<meta name="apple-itunes-app" content="app-id=6757966210">
<meta property="og:site_name" content="NewsLearner">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(description)}">
<meta property="og:type" content="{og_type}">
<meta property="og:url" content="{canonical}">
<meta property="og:image" content="{og_image}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{esc(title)}">
<meta name="twitter:description" content="{esc(description)}">
<meta name="twitter:image" content="{og_image}">
<link rel="icon" type="image/png" href="/favicon.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<link rel="preload" href="/assets/fonts/jakarta-400.woff2" as="font" type="font/woff2" crossorigin>
<link rel="preload" href="/assets/fonts/jakarta-800.woff2" as="font" type="font/woff2" crossorigin>
<link rel="stylesheet" href="/blog/blog.css?v={CSS_VER}">
<link rel="alternate" type="application/rss+xml" title="NewsLearner Blog" href="/blog/feed.xml">
{extra}"""


def card(a):
    img = ""
    if a["cover"]:
        dims = f' width="{a["cover_w"]}" height="{a["cover_h"]}"' if a.get("cover_w") else ""
        # kart linkinin içinde başlık zaten var — alt boş kalmalı (çift okuma olmasın)
        img = f'<img src="{a["cover"]}" alt=""{dims} loading="lazy">'
    return f"""    <a class="card" href="/blog/{a['slug']}/">
      {img}
      <div class="card-body">
        <h2>{esc(a['title'])}</h2>
        <p>{esc(a['excerpt'])}</p>
        <time datetime="{a['isoDate'][:10]}">{esc(a['date'])}</time>
      </div>
    </a>"""


# ---------------------------------------------------------------------------
# İç linkleme. Google "Keşfedildi – dizine eklenmemiş" durumunda URL'yi bilir
# ama taramaya değer bulmaz; en güçlü sinyallerden biri sayfaya site içinden
# kaç link geldiğidir. Eskiden her yazının altında yalnızca EN YENİ 3 yazı
# vardı: yazıların yarısından fazlasına başka hiçbir yazıdan link gelmiyordu.
# Artık her yazı: (1) konuca en yakın yazılara, (2) bir önceki/sonraki yazıya
# link verir; /blog/ tüm yazıları listeler; ana sayfa en yenileri gösterir.
# ---------------------------------------------------------------------------
RELATED_COUNT = 3      # yazı altındaki "Keep reading" kartı sayısı
RELATED_MAX_IN = 6     # tek bir yazının bu yoldan alabileceği en çok link
HOME_POSTS = 6         # ana sayfadaki "From the blog" yazı sayısı

_STOP = set("""a an and are as at be but by can do does for from how in into is it its of on or
that the their this to what when where which while who why with without you your versus vs
that's actually really real news newslearner language languages learner learners learn
learning app apps read reading guide""".split())


def _tokens(a):
    text = f"{a['title']} {a['slug'].replace('-', ' ')} {a.get('excerpt') or ''}".lower()
    out = set()
    for w in re.findall(r"[a-z]+", text):
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]  # kaba tekilleştirme: "levels" ~ "level"
        if len(w) > 2 and w not in _STOP:
            out.add(w)
    return out


def assign_related(articles):
    """Her yazıya a['related'] (konuca yakın yazılar) ve a['newer']/a['older']
    (kronolojik komşular) ata. Deterministik: aynı girdi -> aynı çıktı, yani
    yeni yazı gelmedikçe sayfalar boşuna değişmez."""
    import math
    from collections import Counter
    toks = {a["slug"]: _tokens(a) for a in articles}
    df = Counter(t for ts in toks.values() for t in ts)
    n = len(articles)
    idf = {t: math.log(n / c) for t, c in df.items()}
    incoming = Counter()
    for i, a in enumerate(articles):  # articles: yeniden eskiye sıralı
        a["newer"] = articles[i - 1] if i > 0 else None
        a["older"] = articles[i + 1] if i + 1 < n else None
    # eskiden yeniye işle: eski yazıların seçimi yeni yazı gelince oynamasın
    for a in reversed(articles):
        mine = toks[a["slug"]]
        scored = sorted(
            ((sum(idf[t] for t in mine & toks[o["slug"]]), o["isoDate"], o)
             for o in articles if o is not a),
            key=lambda x: (-x[0], x[1]))
        picked = [o for _, _, o in scored if incoming[o["slug"]] < RELATED_MAX_IN][:RELATED_COUNT]
        if len(picked) < RELATED_COUNT:  # tavan yüzünden eksik kaldıysa tamamla
            picked += [o for _, _, o in scored if o not in picked][:RELATED_COUNT - len(picked)]
        for o in picked:
            incoming[o["slug"]] += 1
        a["related"] = picked


def all_posts_block(articles):
    """Tüm yazıların düz link listesi — /blog/ sayfalarının altında. Sayfalama
    derinliğinden bağımsız olarak her yazıyı ana sayfadan 2 tık uzağa getirir."""
    items = "\n".join(
        f'      <li><a href="/blog/{a["slug"]}/">{esc(a["title"])}</a></li>' for a in articles)
    return f"""    <section class="allposts" aria-labelledby="allposts-title">
      <h2 class="more-title" id="allposts-title">All articles</h2>
      <ul>
{items}
      </ul>
    </section>"""


HOME_START = "<!-- blog:start (tools/build-blog.py tarafından üretilir — elle düzenlemeyin) -->"
HOME_END = "<!-- blog:end -->"


def build_home(articles):
    """Ana sayfadaki "From the blog" bölümünü en yeni yazılarla doldur. Ana
    sayfa sitenin en güçlü sayfası; yeni yazıya oradan link, Google'ın onu
    taramasını hızlandıran en doğrudan sinyal."""
    path = os.path.join(ROOT, "index.html")
    page = open(path, encoding="utf-8").read()
    if HOME_START not in page or HOME_END not in page:
        print("  UYARI: index.html içinde blog işaretleri yok — ana sayfa güncellenmedi")
        return
    cards = "\n".join(
        f"""      <a class="bpost" href="/blog/{a['slug']}/">
        <time datetime="{a['isoDate'][:10]}">{esc(a['date'])}</time>
        <h3>{esc(a['title'])}</h3>
        <p>{esc(a['excerpt'])}</p>
      </a>""" for a in articles[:HOME_POSTS])
    block = f"""{HOME_START}
    <div class="bposts reveal">
{cards}
    </div>
    {HOME_END}"""
    before, rest = page.split(HOME_START, 1)
    after = rest.split(HOME_END, 1)[1]
    new = before + block + after
    if new != page:
        open(path, "w", encoding="utf-8").write(new)


PER_PAGE = 24  # bu eşiğe kadar tek sayfa; aşılınca /blog/page/2/ ... otomatik açılır


def build_index(articles):
    import shutil
    global ALL_POSTS
    ALL_POSTS = all_posts_block(articles)
    pages = [articles[i:i + PER_PAGE] for i in range(0, len(articles), PER_PAGE)] or [[]]
    # eski sayfalama dizinlerini temizle (yazı sayısı azalırsa artık sayfa kalmasın)
    pagedir = os.path.join(ROOT, "blog", "page")
    if os.path.isdir(pagedir):
        shutil.rmtree(pagedir)
    for n, chunk in enumerate(pages, 1):
        build_index_page(n, chunk, len(pages))


def build_index_page(n, articles, total):
    cards = "\n".join(card(a) for a in articles)
    canonical = f"{SITE}/blog/" if n == 1 else f"{SITE}/blog/page/{n}/"
    title = ("Blog — NewsLearner | Language Learning with Real News" if n == 1
             else f"Blog — Page {n} — NewsLearner")
    # blogPost alanı BlogPosting bekler (ListItem yalnızca ItemList'e ait —
    # Google eskisini sessizce yok sayıyordu)
    items = ",\n    ".join(
        f'{{"@type":"BlogPosting","headline":{json.dumps(a["title"])},'
        f'"url":"{SITE}/blog/{a["slug"]}/","datePublished":"{a["isoDate"]}"}}'
        for a in articles
    )
    ld = f"""<script type="application/ld+json">
{{
  "@context": "https://schema.org",
  "@type": "Blog",
  "name": "NewsLearner Blog",
  "description": "Guides on learning languages by reading real news.",
  "url": "{canonical}",
  "publisher": {{"@type": "Organization", "name": "NewsLearner", "url": "{SITE}/", "logo": "{SITE}/apple-touch-icon.png"}},
  "blogPost": [
    {items}
  ]
}}
</script>"""
    pager = ""
    if total > 1:
        newer = "" if n == 1 else f'<a class="pager-link" href="{"/blog/" if n == 2 else f"/blog/page/{n-1}/"}">&larr; Newer posts</a>'
        older = "" if n == total else f'<a class="pager-link" href="/blog/page/{n+1}/">Older posts &rarr;</a>'
        pager = f"""    <nav class="pager" aria-label="Blog pages">
      {newer}
      <span class="pager-info">Page {n} of {total}</span>
      {older}
    </nav>"""
    redirect = ("""<script>(function(){var p=new URLSearchParams(location.search).get('post');"""
                """if(p&&/^[a-z0-9-]+$/.test(p))location.replace('/blog/'+p+'/');})();</script>"""
                if n == 1 else "")
    page = f"""<!doctype html>
<html lang="en">
<head>
{head(title,
      "Guides and ideas on learning languages by reading real news: methods, CEFR levels, vocabulary science, and language-specific tips from the NewsLearner team.",
      canonical, extra=ld)}
</head>
<body>
{redirect}
{NAV}
<header class="head">
  <div class="wrap">
    <span class="eyebrow">NewsLearner Blog</span>
    <h1>Learning a language, one headline at a time.</h1>
    <p class="lede">Guides and ideas on learning languages through real news — methods that work, CEFR levels explained, and the science of making vocabulary stick.</p>
  </div>
</header>
<main class="blogbox">
  <div class="wrap">
    <div class="cards">
{cards}
    </div>
{pager}
{ALL_POSTS}
  </div>
</main>
{FOOTER}
</body>
</html>
"""
    out = (os.path.join(ROOT, "blog", "index.html") if n == 1
           else os.path.join(ROOT, "blog", "page", str(n), "index.html"))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    open(out, "w", encoding="utf-8").write(page)


def build_post(a, articles):
    # Kisa marka eki: "Blog" kelimesi eklenince 4 yazinin title'i 65 karakteri
    # asip SERP'te kirpiliyordu
    title = f"{a['title']} — NewsLearner"
    canonical = f"{SITE}/blog/{a['slug']}/"
    og_image = f"{SITE}{a.get('cover_og') or a['cover']}" if a["cover"] else f"{SITE}/og-image.png"
    mins = reading_minutes(a["content"])
    ld = f"""<script type="application/ld+json">
{{
  "@context": "https://schema.org",
  "@type": "BlogPosting",
  "headline": {json.dumps(a['title'])},
  "description": {json.dumps(a['excerpt'])},
  "image": "{og_image}",
  "datePublished": "{a['isoDate']}",
  "dateModified": "{a['isoDate']}",
  "mainEntityOfPage": "{canonical}",
  "author": {{"@type": "Organization", "name": "NewsLearner", "url": "{SITE}/"}},
  "publisher": {{"@type": "Organization", "name": "NewsLearner", "url": "{SITE}/", "logo": {{"@type": "ImageObject", "url": "{SITE}/apple-touch-icon.png"}}}}
}}
</script>
<script type="application/ld+json">
{{
  "@context": "https://schema.org",
  "@type": "BreadcrumbList",
  "itemListElement": [
    {{"@type": "ListItem", "position": 1, "name": "Home", "item": "{SITE}/"}},
    {{"@type": "ListItem", "position": 2, "name": "Blog", "item": "{SITE}/blog/"}},
    {{"@type": "ListItem", "position": 3, "name": {json.dumps(a['title'])}, "item": "{canonical}"}}
  ]
}}
</script>"""
    others = a.get("related") or []
    more = ""
    if others:
        more_cards = "\n".join(card(o) for o in others)
        more = f"""<section class="more">
  <div class="wrap">
    <h2 class="more-title">Keep reading</h2>
    <div class="cards">
{more_cards}
    </div>
    <p class="more-all"><a href="/blog/">Browse all articles &rarr;</a></p>
  </div>
</section>"""
    # kronolojik önceki/sonraki: zincir sayesinde hiçbir yazı linksiz kalmaz
    step = ""
    if a.get("older") or a.get("newer"):
        o, nw = a.get("older"), a.get("newer")
        prev_l = (f'<a class="step-link" rel="prev" href="/blog/{o["slug"]}/">'
                  f'<span>&larr; Previous</span>{esc(o["title"])}</a>') if o else "<span></span>"
        next_l = (f'<a class="step-link step-next" rel="next" href="/blog/{nw["slug"]}/">'
                  f'<span>Next &rarr;</span>{esc(nw["title"])}</a>') if nw else "<span></span>"
        step = f"""    <nav class="stepnav" aria-label="More articles">
      {prev_l}
      {next_l}
    </nav>"""
    cover = ""
    if a["cover"]:
        dims = f' width="{a["cover_w"]}" height="{a["cover_h"]}"' if a.get("cover_w") else ""
        cover = f'<img class="cover" src="{a["cover"]}" alt="{esc(a["title"])}"{dims} fetchpriority="high">'
    meta_extra = (f'<meta property="article:published_time" content="{a["isoDate"]}">\n'
                  f'<meta property="article:modified_time" content="{a["isoDate"]}">\n' + ld)
    page = f"""<!doctype html>
<html lang="en">
<head>
{head(title, a['excerpt'], canonical, og_type="article", og_image=og_image, extra=meta_extra)}
</head>
<body>
{NAV}
<main class="postbox">
  <article class="wrap article">
    <p class="crumbs"><a href="/">Home</a> · <a href="/blog/">Blog</a></p>
    <span class="eyebrow">NewsLearner Blog</span>
    <h1>{esc(a['title'])}</h1>
    <p class="postmeta"><time datetime="{a['isoDate'][:10]}">{esc(a['date'])}</time> · {mins} min read</p>
    {cover}
    <div class="content">
{a['content']}
    </div>
    <aside class="cta">
      <h2>Put it into practice</h2>
      <p>NewsLearner turns today's real headlines into reading practice at your level — tap any word to save it, then review until it sticks. Free on iPhone and Android, in seven languages.</p>
      <div class="storerow">
        <a class="storebadge" href="{APP_URL}" target="_blank" rel="noopener">
          <svg viewBox="0 0 24 24" width="23" height="23" fill="#0b0f24" aria-hidden="true"><path d="M17.05 12.54c-.02-2.06 1.68-3.05 1.76-3.1-.96-1.4-2.45-1.6-2.98-1.62-1.27-.13-2.48.75-3.12.75-.65 0-1.64-.73-2.7-.71-1.39.02-2.67.81-3.38 2.05-1.44 2.5-.37 6.2 1.03 8.23.69.99 1.5 2.1 2.57 2.06 1.03-.04 1.42-.66 2.67-.66 1.24 0 1.6.66 2.69.64 1.11-.02 1.81-1 2.49-2 .78-1.15 1.11-2.26 1.13-2.32-.02-.01-2.17-.83-2.19-3.29zM15.1 6.2c.57-.69.95-1.65.85-2.6-.82.03-1.81.54-2.4 1.23-.53.61-.99 1.58-.86 2.51.91.07 1.84-.46 2.41-1.14z"/></svg>
          <span><span class="s">Download on the</span><span class="b">App Store</span></span>
        </a>
        <a class="storebadge" href="{PLAY_URL}" target="_blank" rel="noopener">
          <svg viewBox="0 0 24 24" width="23" height="23" aria-hidden="true"><path fill="#00A0FF" d="M3.5 1.8 13.6 12 3.5 22.2a1.6 1.6 0 0 1-.5-1.2V3a1.6 1.6 0 0 1 .5-1.2z"/><path fill="#00DE76" d="M3.5 1.8c.35-.3.87-.35 1.4-.05L17 8.65 13.6 12z"/><path fill="#FFBC00" d="M17 8.65 20.4 10.6c1 .57 1 1.65 0 2.22L17 15.35 13.6 12z"/><path fill="#FF3A44" d="M3.5 22.2 13.6 12 17 15.35 4.9 22.25c-.53.3-1.05.25-1.4-.05z"/></svg>
          <span><span class="s">Get it on</span><span class="b">Google Play</span></span>
        </a>
      </div>
    </aside>
{step}
  </article>
</main>
{more}
{FOOTER}
</body>
</html>
"""
    out = os.path.join(ROOT, "blog", a["slug"], "index.html")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    open(out, "w", encoding="utf-8").write(page)


def build_sitemap(articles, orphans=()):
    newest = articles[0]["isoDate"][:10] if articles else date.today().isoformat()
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for path, lastmod in STATIC_PAGES:
        lm = lastmod or newest
        lines.append(f"  <url><loc>{SITE}{path}</loc><lastmod>{lm}</lastmod></url>")
    for a in articles:
        lines.append(f"  <url><loc>{SITE}/blog/{a['slug']}/</loc><lastmod>{a['isoDate'][:10]}</lastmod></url>")
    # Soro listesinden düşmüş ama sitede tutulan yazılar da sitemap'te kalsın
    for slug in orphans:
        lines.append(f"  <url><loc>{SITE}/blog/{slug}/</loc></url>")
    lines.append("</urlset>")
    open(os.path.join(ROOT, "sitemap.xml"), "w", encoding="utf-8").write("\n".join(lines) + "\n")


def build_feed(articles):
    """RSS 2.0 beslemesi — okuyucular, dizinler ve AI tarayıcıları için."""
    from datetime import datetime

    def rfc822(iso):
        return datetime.fromisoformat(iso).strftime("%a, %d %b %Y %H:%M:%S %z")

    items = []
    for a in articles[:20]:
        items.append(f"""    <item>
      <title>{esc(a['title'])}</title>
      <link>{SITE}/blog/{a['slug']}/</link>
      <guid isPermaLink="true">{SITE}/blog/{a['slug']}/</guid>
      <pubDate>{rfc822(a['isoDate'])}</pubDate>
      <description>{esc(a['excerpt'])}</description>
    </item>""")
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>NewsLearner Blog</title>
    <link>{SITE}/blog/</link>
    <atom:link href="{SITE}/blog/feed.xml" rel="self" type="application/rss+xml"/>
    <description>Guides on learning languages by reading real news.</description>
    <language>en</language>
{chr(10).join(items)}
  </channel>
</rss>
"""
    open(os.path.join(ROOT, "blog", "feed.xml"), "w", encoding="utf-8").write(feed)


def report_orphans(articles):
    """Soro listesinde artık olmayan yazıları BİLDİR — asla silme.

    Otomatik silme bilinçli olarak kapalı: yayınlanmış her yazı kalıcı bir
    varlıktır. Bir yazıyı gerçekten kaldırmak isterseniz blog/<yazı>/ dizinini
    elle silin; sitemap bir sonraki senkronda kendiliğinden güncellenir.
    """
    keep = {a["slug"] for a in articles} | {"page"}
    blogdir = os.path.join(ROOT, "blog")
    orphans = [n for n in os.listdir(blogdir)
               if os.path.isdir(os.path.join(blogdir, n)) and n not in keep]
    for name in orphans:
        print(f"  NOT: blog/{name}/ Soro listesinde yok — sitede tutuluyor"
              f" (otomatik silme kapalı)")
    return orphans


def existing_post_count():
    blogdir = os.path.join(ROOT, "blog")
    return sum(1 for n in os.listdir(blogdir)
               if os.path.isdir(os.path.join(blogdir, n)) and n != "page")


def main():
    articles = get_articles()
    # Sigorta: API boş/eksik liste döndürürse mevcut siteyi boşaltma
    if not articles and existing_post_count() > 0:
        raise SystemExit("API boş liste döndürdü ama sitede yazılar var — "
                         "muhtemel API arızası, build durduruldu.")
    print(f"{len(articles)} yazı bulundu")
    download_covers(articles)
    orphans = report_orphans(articles)
    assign_related(articles)
    build_index(articles)
    for a in articles:
        build_post(a, articles)
        print(f"  blog/{a['slug']}/")
    build_sitemap(articles, orphans)
    build_feed(articles)
    build_home(articles)
    print("sitemap.xml + feed.xml güncellendi")


if __name__ == "__main__":
    sys.exit(main())
