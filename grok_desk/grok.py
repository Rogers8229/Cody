# grok.py -- the only file that holds the key and talks to xAI
import os, json
from openai import OpenAI
from config import MODEL

_client = None


def ask(system: str, payload: dict, schema, x_from: str | None = None):
    """JSON in, typed object out. x_from turns on live X search from that date."""
    global _client
    if _client is None:
        _client = OpenAI(api_key=os.environ["XAI_API_KEY"], base_url="https://api.x.ai/v1")
    r = _client.responses.parse(
        model=MODEL, temperature=0,
        input=[{"role": "system", "content": system},
               {"role": "user", "content": json.dumps(payload)}],
        tools=[{"type": "x_search", "from_date": x_from}] if x_from else [],
        text_format=schema,
    )
    if r.output_parsed is None:
        raise ValueError("grok returned nothing parsable")
    return r.output_parsed
