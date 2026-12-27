# llama-index-readers-inferrail

Read web pages and PDFs into LlamaIndex as clean Markdown, with the author, dates and content hash a citation needs. You pay $0.002 per delivered page. Pages that fail are free, and there is no subscription.

## Install

```bash
pip install llama-index-readers-inferrail
```

## API key

Create one without an account. It comes with 40 free credits, enough for 20 pages:

```bash
curl -X POST https://inferrail-cost-gateway.onrender.com/hosted/v1/workspaces
export INFERRAIL_API_KEY=irw_...
```

Add credits by card at https://inferrail-cost-gateway.onrender.com/hosted/v1/start ($10 buys 10,000 credits, which is 5,000 pages), or pay in USDC.

## Use

```python
from llama_index.core import VectorStoreIndex
from llama_index.readers.inferrail import InferrailWebReader

docs = InferrailWebReader().load_data(["https://docs.python.org/3/library/os.html"])
index = VectorStoreIndex.from_documents(docs)
```

One `Document` per URL. The metadata holds `source`, `title`, `description`, `canonical_url`, `authors`, `published_at`, `modified_at`, `language`, `site_name`, `content_sha256` and `fetched_at`; a field the page doesn't state is left out. The hash and the retrieval time are kept out of embeddings and prompts.

A page that can't be read raises `InferrailError`. Pass `continue_on_failure=True` to log and skip it instead. Running out of credits always raises.

## What it doesn't do

It reads public pages only and follows `robots.txt`. It doesn't run JavaScript, log in, get past paywalls or read scanned PDFs. If you need those, use a browser-based service.

This is an Inferrail package, not an official LlamaIndex one.

## License

Apache-2.0
