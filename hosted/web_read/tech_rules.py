"""Technology fingerprints: our own rules, matched against a page's HTML, response headers and
cookies. Each rule is (name, category, matchers); a matcher is ("html", regex), ("header", name,
regex) or ("cookie", regex). The first matching evidence is reported, so every detection can be
checked."""

from __future__ import annotations

import re
from typing import Any

H, HD, CK = "html", "header", "cookie"

RULES: list[tuple[str, str, list[tuple[str, ...]]]] = [
    # CMS and site builders
    (
        "WordPress",
        "CMS",
        [
            (H, r"/wp-content/|/wp-includes/"),
            (H, r'<meta name="generator" content="WordPress'),
        ],
    ),
    (
        "Drupal",
        "CMS",
        [
            (H, r"Drupal\.settings|/sites/default/files/"),
            (HD, "x-generator", r"Drupal"),
        ],
    ),
    ("Joomla", "CMS", [(H, r'content="Joomla')]),
    (
        "Ghost",
        "CMS",
        [
            (H, r'<meta name="generator" content="Ghost'),
            (HD, "x-ghost-cache-status", r"."),
        ],
    ),
    (
        "Wix",
        "Site builder",
        [(H, r"static\.wixstatic\.com|wix-bolt"), (HD, "x-wix-request-id", r".")],
    ),
    ("Squarespace", "Site builder", [(H, r"static1\.squarespace\.com|Squarespace\.")]),
    (
        "Webflow",
        "Site builder",
        [(H, r"data-wf-site=|webflow\.js|assets\.website-files\.com")],
    ),
    ("Framer", "Site builder", [(H, r"framerusercontent\.com|data-framer-")]),
    ("HubSpot CMS", "CMS", [(H, r"hs-sites\.com|/hubfs/"), (HD, "x-hs-hub-id", r".")]),
    (
        "Contentful",
        "Headless CMS",
        [(H, r"images\.ctfassets\.net|cdn\.contentful\.com")],
    ),
    ("Sanity", "Headless CMS", [(H, r"cdn\.sanity\.io")]),
    ("Strapi", "Headless CMS", [(HD, "x-powered-by", r"Strapi")]),
    ("Prismic", "Headless CMS", [(H, r"images\.prismic\.io|prismic\.io")]),
    ("Bubble", "No-code", [(H, r"bubble_page_load|cdn\.bubble\.io")]),
    ("Notion", "Site builder", [(H, r"notion-static\.com/|super-static-assets")]),
    ("Docusaurus", "Docs", [(H, r'<meta name="generator" content="Docusaurus')]),
    ("GitBook", "Docs", [(H, r"static\.gitbook\.com|gitbook-x-prod")]),
    ("Mintlify", "Docs", [(H, r"mintlify\.s3|mintcdn\.com|_mintlify")]),
    ("ReadMe", "Docs", [(H, r"cdn\.readme\.io|readmeio-")]),
    ("MkDocs", "Docs", [(H, r'<meta name="generator" content="mkdocs')]),
    (
        "Sphinx",
        "Docs",
        [(H, r"_static/sphinx|Created using <a href=\"https://www\.sphinx-doc\.org")],
    ),
    ("Hugo", "Static site generator", [(H, r'<meta name="generator" content="Hugo')]),
    (
        "Jekyll",
        "Static site generator",
        [(H, r'<meta name="generator" content="Jekyll')],
    ),
    ("Gatsby", "JavaScript framework", [(H, r"___gatsby|/page-data/")]),
    # Frameworks
    (
        "Next.js",
        "JavaScript framework",
        [(H, r"__NEXT_DATA__|/_next/static/"), (HD, "x-powered-by", r"Next\.js")],
    ),
    ("Nuxt", "JavaScript framework", [(H, r"__NUXT__|/_nuxt/")]),
    ("Remix", "JavaScript framework", [(H, r"__remixContext|__remixManifest")]),
    ("SvelteKit", "JavaScript framework", [(H, r"__sveltekit|data-sveltekit")]),
    (
        "Astro",
        "JavaScript framework",
        [(H, r"<astro-island|astro-[a-z0-9]+\.css|/_astro/")],
    ),
    ("Angular", "JavaScript framework", [(H, r'ng-version="')]),
    (
        "React",
        "JavaScript library",
        [(H, r"data-reactroot|react-dom(\.production)?\.min\.js|__NEXT_DATA__")],
    ),
    (
        "Vue.js",
        "JavaScript library",
        [(H, r"data-v-[0-9a-f]{8}|vue(\.runtime)?(\.global)?(\.prod)?\.js|__NUXT__")],
    ),
    ("jQuery", "JavaScript library", [(H, r"jquery[.-]?[0-9.]*(\.min)?\.js")]),
    ("Alpine.js", "JavaScript library", [(H, r"<script[^>]+alpinejs")]),
    ("htmx", "JavaScript library", [(H, r"htmx\.org|hx-get=|hx-post=")]),
    (
        "Bootstrap",
        "UI framework",
        [(H, r"bootstrap(\.min)?\.css|bootstrap(\.bundle)?(\.min)?\.js")],
    ),
    ("Tailwind CSS", "UI framework", [(H, r"tailwindcss|cdn\.tailwindcss\.com")]),
    ("Laravel", "Web framework", [(CK, r"laravel_session")]),
    ("Django", "Web framework", [(CK, r"csrftoken="), (H, r"csrfmiddlewaretoken")]),
    (
        "Ruby on Rails",
        "Web framework",
        [
            (H, r'<meta name="csrf-param" content="authenticity_token"'),
            (CK, r"_rails_session|_session_id="),
        ],
    ),
    (
        "ASP.NET",
        "Web framework",
        [
            (HD, "x-aspnet-version", r"."),
            (HD, "x-powered-by", r"ASP\.NET"),
            (H, r"__VIEWSTATE"),
        ],
    ),
    ("PHP", "Language", [(HD, "x-powered-by", r"PHP"), (CK, r"PHPSESSID")]),
    ("Express", "Web framework", [(HD, "x-powered-by", r"^Express")]),
    # Hosting, CDN and servers
    ("Cloudflare", "CDN", [(HD, "cf-ray", r"."), (HD, "server", r"cloudflare")]),
    ("Vercel", "Hosting", [(HD, "x-vercel-id", r"."), (HD, "server", r"^Vercel")]),
    ("Netlify", "Hosting", [(HD, "x-nf-request-id", r"."), (HD, "server", r"Netlify")]),
    (
        "Amazon CloudFront",
        "CDN",
        [(HD, "x-amz-cf-id", r"."), (HD, "via", r"CloudFront")],
    ),
    ("Amazon S3", "Hosting", [(HD, "server", r"AmazonS3")]),
    (
        "Fastly",
        "CDN",
        [(HD, "x-served-by", r"cache-"), (HD, "x-fastly-request-id", r".")],
    ),
    (
        "Akamai",
        "CDN",
        [(HD, "x-akamai-transformed", r"."), (HD, "server", r"AkamaiGHost")],
    ),
    ("GitHub Pages", "Hosting", [(HD, "server", r"GitHub\.com")]),
    ("Heroku", "Hosting", [(HD, "via", r"vegur")]),
    (
        "Google Cloud",
        "Hosting",
        [(HD, "server", r"Google Frontend"), (HD, "via", r"google")],
    ),
    (
        "Microsoft Azure",
        "Hosting",
        [(HD, "x-azure-ref", r"."), (HD, "x-ms-request-id", r".")],
    ),
    (
        "Render",
        "Hosting",
        [(HD, "rndr-id", r"."), (HD, "x-render-origin-server", r".")],
    ),
    ("Fly.io", "Hosting", [(HD, "fly-request-id", r"."), (HD, "server", r"Fly/")]),
    (
        "Shopify hosting",
        "Hosting",
        [(HD, "x-shopid", r"."), (HD, "x-shopify-stage", r".")],
    ),
    ("Nginx", "Web server", [(HD, "server", r"nginx")]),
    ("Apache", "Web server", [(HD, "server", r"^Apache")]),
    ("Microsoft IIS", "Web server", [(HD, "server", r"Microsoft-IIS")]),
    ("LiteSpeed", "Web server", [(HD, "server", r"LiteSpeed")]),
    ("Caddy", "Web server", [(HD, "server", r"^Caddy")]),
    ("Envoy", "Web server", [(HD, "server", r"envoy")]),
    # E-commerce
    (
        "Shopify",
        "E-commerce",
        [(H, r"cdn\.shopify\.com|Shopify\.theme"), (HD, "x-shopid", r".")],
    ),
    (
        "WooCommerce",
        "E-commerce",
        [(H, r"/wp-content/plugins/woocommerce/|woocommerce-no-js|wc-block-")],
    ),
    (
        "BigCommerce",
        "E-commerce",
        [(H, r"cdn11\.bigcommerce\.com|bigcommerce\.com/s-")],
    ),
    ("Magento", "E-commerce", [(H, r"Mage\.Cookies|/static/version\d+/|mage/cookies")]),
    ("PrestaShop", "E-commerce", [(H, r"var prestashop|/modules/ps_")]),
    # Analytics
    (
        "Google Analytics",
        "Analytics",
        [
            (
                H,
                r"googletagmanager\.com/gtag/js|google-analytics\.com/(analytics|ga)\.js",
            )
        ],
    ),
    (
        "Google Tag Manager",
        "Tag manager",
        [(H, r"googletagmanager\.com/gtm\.js|GTM-[A-Z0-9]{4,}")],
    ),
    ("Segment", "Analytics", [(H, r"cdn\.segment\.com|analytics\.load\(")]),
    ("Mixpanel", "Analytics", [(H, r"cdn\.mxpnl\.com|mixpanel\.init")]),
    (
        "Amplitude",
        "Analytics",
        [(H, r"cdn\.amplitude\.com|amplitude\.getInstance|@amplitude")],
    ),
    ("Heap", "Analytics", [(H, r"heap-\d+\.js|heapanalytics\.com")]),
    (
        "PostHog",
        "Analytics",
        [
            (
                H,
                r"posthog\.init|us\.i\.posthog\.com|eu\.i\.posthog\.com|app\.posthog\.com",
            )
        ],
    ),
    ("Plausible", "Analytics", [(H, r"plausible\.io/js")]),
    ("Fathom", "Analytics", [(H, r"cdn\.usefathom\.com")]),
    ("Matomo", "Analytics", [(H, r"matomo\.js|piwik\.js")]),
    ("Hotjar", "Analytics", [(H, r"static\.hotjar\.com|hotjar\.com/c/hotjar")]),
    ("Microsoft Clarity", "Analytics", [(H, r"clarity\.ms/tag")]),
    ("FullStory", "Analytics", [(H, r"fullstory\.com/s/fs\.js|_fs_namespace")]),
    (
        "Vercel Analytics",
        "Analytics",
        [(H, r"/_vercel/insights|va\.vercel-scripts\.com")],
    ),
    # Advertising pixels
    (
        "Meta Pixel",
        "Advertising",
        [(H, r"connect\.facebook\.net/[^\"']*/fbevents\.js|fbq\(")],
    ),
    (
        "LinkedIn Insight Tag",
        "Advertising",
        [(H, r"snap\.licdn\.com/li\.lms-analytics")],
    ),
    ("TikTok Pixel", "Advertising", [(H, r"analytics\.tiktok\.com")]),
    ("Google Ads", "Advertising", [(H, r"googleadservices\.com|AW-[0-9]{6,}")]),
    ("X (Twitter) Pixel", "Advertising", [(H, r"static\.ads-twitter\.com")]),
    # Marketing, CRM, support
    (
        "HubSpot",
        "Marketing automation",
        [(H, r"js\.hs-scripts\.com|js\.hsforms\.net|js\.hs-analytics\.net")],
    ),
    (
        "Marketo",
        "Marketing automation",
        [(H, r"munchkin\.marketo\.net|marketo\.com/js")],
    ),
    ("Pardot", "Marketing automation", [(H, r"pi\.pardot\.com|pardot\.com/pd\.js")]),
    ("Mailchimp", "Email marketing", [(H, r"chimpstatic\.com|list-manage\.com")]),
    ("Klaviyo", "Email marketing", [(H, r"static\.klaviyo\.com")]),
    ("Intercom", "Live chat", [(H, r"widget\.intercom\.io|js\.intercomcdn\.com")]),
    ("Drift", "Live chat", [(H, r"js\.driftt\.com")]),
    ("Crisp", "Live chat", [(H, r"client\.crisp\.chat")]),
    (
        "Zendesk",
        "Customer support",
        [(H, r"static\.zdassets\.com|zendesk\.com/embeddable")],
    ),
    (
        "Freshdesk",
        "Customer support",
        [(H, r"wchat\.freshchat\.com|widget\.freshworks\.com")],
    ),
    ("tawk.to", "Live chat", [(H, r"embed\.tawk\.to")]),
    ("Calendly", "Scheduling", [(H, r"assets\.calendly\.com|calendly\.com/assets")]),
    ("Typeform", "Forms", [(H, r"embed\.typeform\.com")]),
    # Payments
    ("Stripe", "Payments", [(H, r"js\.stripe\.com")]),
    ("PayPal", "Payments", [(H, r"paypal\.com/sdk/js|paypalobjects\.com")]),
    ("Paddle", "Payments", [(H, r"cdn\.paddle\.com")]),
    ("Chargebee", "Payments", [(H, r"js\.chargebee\.com")]),
    ("Lemon Squeezy", "Payments", [(H, r"lemonsqueezy\.com|lmsqueezy")]),
    # Consent, security, auth
    ("OneTrust", "Cookie consent", [(H, r"cdn\.cookielaw\.org|optanon")]),
    ("Cookiebot", "Cookie consent", [(H, r"consent\.cookiebot\.com")]),
    ("Osano", "Cookie consent", [(H, r"cmp\.osano\.com")]),
    ("reCAPTCHA", "Security", [(H, r"google\.com/recaptcha|gstatic\.com/recaptcha")]),
    ("hCaptcha", "Security", [(H, r"hcaptcha\.com/1/api\.js|js\.hcaptcha\.com")]),
    (
        "Cloudflare Turnstile",
        "Security",
        [(H, r"challenges\.cloudflare\.com/turnstile")],
    ),
    ("Auth0", "Authentication", [(H, r"cdn\.auth0\.com|auth0-spa-js")]),
    (
        "Clerk",
        "Authentication",
        [(H, r"clerk\.[a-z.]+/npm/@clerk|@clerk/clerk-js|clerk\.accounts\.dev")],
    ),
    ("Okta", "Authentication", [(H, r"oktacdn\.com|okta-signin-widget")]),
    # Content, media, search, fonts
    ("Algolia", "Search", [(H, r"algolianet\.com|algolia\.net|docsearch")]),
    ("Google Maps", "Maps", [(H, r"maps\.googleapis\.com")]),
    ("Mapbox", "Maps", [(H, r"api\.mapbox\.com")]),
    (
        "YouTube embed",
        "Video",
        [(H, r"youtube\.com/embed/|youtube-nocookie\.com/embed")],
    ),
    ("Vimeo", "Video", [(H, r"player\.vimeo\.com")]),
    ("Wistia", "Video", [(H, r"fast\.wistia\.(com|net)")]),
    ("Google Fonts", "Fonts", [(H, r"fonts\.googleapis\.com|fonts\.gstatic\.com")]),
    ("Adobe Fonts", "Fonts", [(H, r"use\.typekit\.net")]),
    ("Font Awesome", "Fonts", [(H, r"fontawesome|font-awesome")]),
    ("jsDelivr", "CDN", [(H, r"cdn\.jsdelivr\.net")]),
    ("cdnjs", "CDN", [(H, r"cdnjs\.cloudflare\.com")]),
    ("unpkg", "CDN", [(H, r"unpkg\.com")]),
    ("Optimizely", "A/B testing", [(H, r"cdn\.optimizely\.com")]),
    ("VWO", "A/B testing", [(H, r"dev\.visualwebsiteoptimizer\.com")]),
    ("Statuspage", "Status page", [(H, r"statuspage\.io|statuspage-production")]),
    (
        "Sentry",
        "Error monitoring",
        [(H, r"browser\.sentry-cdn\.com|sentry\.io/api|Sentry\.init")],
    ),
    ("Datadog RUM", "Monitoring", [(H, r"datadoghq-browser-agent|DD_RUM")]),
    ("New Relic", "Monitoring", [(H, r"js-agent\.newrelic\.com|NREUM")]),
]

_COMPILED = [
    (name, cat, [(m[0], *m[1:-1], re.compile(m[-1], re.IGNORECASE)) for m in ms])
    for name, cat, ms in RULES
]


def detect(
    html: str, headers: dict[str, str], cookies: str = ""
) -> list[dict[str, Any]]:
    """Technologies found, each with its category and the evidence that matched."""
    headers = {k.lower(): v for k, v in headers.items()}
    cookies = cookies or headers.get("set-cookie", "")
    found = []
    for name, cat, matchers in _COMPILED:
        for m in matchers:
            kind, rx = m[0], m[-1]
            if kind == H and (hit := rx.search(html)):
                evidence = f"html: {hit.group(0)[:80]}"
            elif kind == HD and m[1] in headers and rx.search(headers[m[1]]):
                evidence = f"header {m[1]}: {headers[m[1]][:80]}"
            elif kind == CK and (hit := rx.search(cookies)):
                evidence = f"cookie: {hit.group(0)[:40]}"
            else:
                continue
            found.append({"name": name, "category": cat, "evidence": evidence})
            break
    return found
