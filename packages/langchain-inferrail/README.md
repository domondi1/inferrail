# langchain-inferrail

Load web pages and PDFs into LangChain as clean Markdown, with the author, dates and content hash a citation needs. You pay $0.002 per delivered page. Pages that fail are free, and there is no subscription.

It ships a document loader for RAG and three tools for agents. They work in LangChain, LangGraph and any framework that accepts LangChain tools, CrewAI included.

## Install

```bash
pip install langchain-inferrail
```

## API key

Create one without an account. A first key normally comes with 40 free credits, enough for 20 pages (one grant per network address a day; the answer's `trial_credits` shows yours):

```bash
curl -X POST https://inferrail-cost-gateway.onrender.com/hosted/v1/workspaces
export INFERRAIL_API_KEY=irw_...
```

Add credits by card at https://inferrail-cost-gateway.onrender.com/hosted/v1/start ($10 buys 10,000 credits, which is 5,000 pages), or pay in USDC.

## Load pages for RAG

```python
from langchain_inferrail import InferrailLoader

docs = InferrailLoader(["https://docs.python.org/3/library/os.html"]).load()
print(docs[0].metadata["title"], docs[0].metadata["content_sha256"])
```

One `Document` per URL. The metadata holds `source`, `title`, `description`, `canonical_url`, `authors`, `published_at`, `modified_at`, `language`, `site_name`, `content_sha256` and `fetched_at`; a field the page doesn't state is left out. `authors` is one string, with names separated by commas, because many vector stores refuse lists. A page that can't be read raises `InferrailError`; pass `continue_on_failure=True` to log and skip it instead. A bad key or no credits always raises. After a timeout, load the same URL again within 10 minutes: you aren't charged twice.

## Give an agent the tools

| Tool | What the model gets | Cost |
|---|---|---|
| `InferrailWebRead` (`inferrail_read_page`) | A public web page or PDF as clean markdown, with title, URL and publish date when the page states one | 2 credits ($0.002) per delivered page |
| `InferrailPackageCheck` (`inferrail_check_packages`) | Known vulnerabilities (OSV.dev) for up to 20 package versions: advisory ids, CVEs, severity, fixed versions | 2 credits per check |
| `InferrailDomainLookup` (`inferrail_lookup_domain`) | DNS records, SPF/DMARC policy and registration (registrar, dates, status) | 2 credits per lookup |

You're charged only when a result is delivered. A page that can't be read (blocked, missing, bot check, JavaScript-only) or an upstream outage costs nothing, and the tool returns a short "Not served" message the model can act on instead of raising an exception.

```python
from langchain_inferrail import inferrail_tools

tools = inferrail_tools()          # reads INFERRAIL_API_KEY
model_with_tools = llm.bind_tools(tools)
```

LangGraph prebuilt agent:

```python
from langgraph.prebuilt import create_react_agent
from langchain_inferrail import inferrail_tools

agent = create_react_agent(llm, inferrail_tools())
agent.invoke({"messages": [("user", "Summarise https://example.com/changelog")]})
```

Each tool returns readable text as the message content and keeps the full JSON response, receipt included, as the tool message's `artifact`. A client without LangChain is included too:

```python
from langchain_inferrail import InferrailClient

page = InferrailClient().read_page("https://example.com/")
print(page["title"], page["word_count"])
```

## What it doesn't do

It reads public pages only and follows `robots.txt`. It doesn't run JavaScript, log in, get past paywalls or read scanned PDFs. If you need those, use a browser-based service. A PDF is read up to its first 50 pages, and the text says so when it was cut. A page over 2 MB or a PDF over 5 MB is refused, free of charge.

This is an Inferrail package, not an official LangChain one.

## License

Apache-2.0
