"""Dev check: the API accepts the persona request options (tiny call, ~$0.0001)."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
import anthropic  # noqa: E402

from connor import secrets  # noqa: E402
from connor.modules.discord.persona.generate import request_options  # noqa: E402


async def main():
    c = anthropic.AsyncAnthropic(api_key=secrets.get("anthropic_api_key"))
    for model in ("claude-haiku-5-5", "claude-sonnet-5-5"):
        extra = request_options(model, "low", False)
        r = await c.messages.create(model=model, max_tokens=200,
                                    messages=[{"role": "user", "content": 'Reply with JSON {"ok": true}'}], **extra)
        u = r.usage
        print(model, extra, "->", r.stop_reason, f"in={u.input_tokens} out={u.output_tokens}",
              [b.type for b in r.content])


asyncio.run(main())
