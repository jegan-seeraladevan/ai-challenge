"""Cost estimate and the usage footer printed after every answer."""


def estimate_cost(input_tokens, output_tokens, price_input_per_mtok, price_output_per_mtok):
    """Estimated cost in USD: tokens / 1,000,000 x price per million tokens."""
    return input_tokens / 1_000_000 * price_input_per_mtok + output_tokens / 1_000_000 * price_output_per_mtok


def format_footer(answer, settings):
    cost = estimate_cost(answer.input_tokens, answer.output_tokens,
                         settings.price_input_per_mtok, settings.price_output_per_mtok)
    attempts = f" | attempts: {answer.attempts}" if answer.attempts > 1 else ""
    return (
        "-" * 72 + "\n"
        f"model: {answer.model}\n"
        f"tokens in: {answer.input_tokens:,} | tokens out: {answer.output_tokens:,} | "
        f"latency: {answer.latency_seconds:.2f}s | est. cost: ${cost:.6f}{attempts}\n"
        f"(cost at ${settings.price_input_per_mtok:.2f} in / ${settings.price_output_per_mtok:.2f} out per 1M tokens)"
    )
