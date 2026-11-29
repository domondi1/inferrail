# langchain-inferrail

LangChain tools for [Inferrail](https://tryinferrail.com/tools/)'s pay-per-result web data. They work in LangChain, LangGraph and any framework that accepts LangChain tools, CrewAI included.

| Tool | What the model gets | Cost |
|---|---|---|
| `InferrailWebRead` (`inferrail_read_page`) | Any public web page or PDF as clean markdown, with title, URL and publish date | 2 credits ($0.002) per delivered page |
| `InferrailPackageCheck` (`inferrail_check_packages`) | Known vulnerabilities (OSV.dev) for up to 20 package versions: advisory ids, CVEs, severity, fixed versions | 2 credits per check |
| `InferrailDomainLookup` (`inferrail_lookup_domain`) | DNS records, SPF/DMARC policy and registration (registrar, dates, status) | 2 credits per lookup |

You're charged only when a result is delivered. A page that can't be read (blocked, missing, bot check, JavaScript-only) or an upstream outage costs nothing, and the tool returns a short "Not served (nothing was charged)" message the model can act on instead of raising an exception.

## Install

```bash
pip install langchain-inferrail
```

## API key

Create a key and fund it once by card at https://inferrail-cost-gateway.onrender.com/hosted/v1/start. $10 buys 10,000 credits, which is 5,000 pages. Then:

```bash
export INFERRAIL_API_KEY=irw_...
```

## Use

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

## License

Apache-2.0
