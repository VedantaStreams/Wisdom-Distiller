"""
Single entry point for every Claude call in Wisdom Distiller.

Change the model or effort here; no page or helper names a model directly.
"""
import anthropic

CLAUDE_MODEL = "claude-sonnet-5-5"

# Sonnet 5.5 thinks before answering (adaptive thinking). "low" keeps that
# short and skips it on simple requests; raise to "medium" if quality drops.
CLAUDE_EFFORT = "low"

# If Sonnet 5.5 declines a request, the API re-runs it on this model inside
# the same call instead of failing.
_FALLBACK_BETA = "server-side-fallback-2026-06-01"
_FALLBACKS = [{"model": "claude-sonnet-5"}]

# Requests whose max_tokens exceed this are streamed so long outputs
# (full transcripts, translations) don't hit HTTP timeouts.
_STREAM_ABOVE = 16000


class ClaudeRefusal(RuntimeError):
    """Claude (and the fallback model) declined the request."""


class ClaudeTruncated(RuntimeError):
    """The reply hit max_tokens and was cut off. .partial_text holds what came back."""

    def __init__(self, partial_text: str):
        super().__init__(
            "Claude's response was cut off before it finished. "
            "Try a shorter input or fewer focus presets."
        )
        self.partial_text = partial_text


def ask_claude(api_key: str, prompt: str, *, system: str = None,
               max_tokens: int = 16000) -> str:
    """Send one user message and return Claude's text reply.

    max_tokens is a ceiling, not a target length: thinking counts toward it,
    so it is set well above the expected reply. Length is set in the prompt.
    """
    client = anthropic.Anthropic(api_key=api_key)
    params = dict(
        model=CLAUDE_MODEL,
        max_tokens=max_tokens,
        output_config={"effort": CLAUDE_EFFORT},
        messages=[{"role": "user", "content": prompt}],
        betas=[_FALLBACK_BETA],
        fallbacks=_FALLBACKS,
    )
    if system:
        params["system"] = system

    if max_tokens > _STREAM_ABOVE:
        with client.beta.messages.stream(**params) as stream:
            msg = stream.get_final_message()
    else:
        msg = client.beta.messages.create(**params)

    if msg.stop_reason == "refusal":
        raise ClaudeRefusal(
            "Claude declined to process this request. "
            "Please try again or rephrase it."
        )

    # The reply can start with a thinking block, so read text blocks by type
    # rather than taking content[0].
    text = "".join(b.text for b in msg.content if b.type == "text")

    # Never hand back a silently cut-off reply.
    if msg.stop_reason == "max_tokens":
        raise ClaudeTruncated(text)
    return text
