# Helpdeskly

Helpdeskly is a customer support agent for an online shop. It answers questions such as "where is my order?" or "I want to return this", checks the shop's orders and its returns policy, and asks a person before it gives any money back.

It is the project of a course on AI agents, and it grows one step at a time. Right now it answers one customer message with a single call to Claude. It cannot see orders yet, so it never makes up order details.

## Run it

You need [uv](https://docs.astral.sh/uv/). It installs the right Python version for you.

1. Copy the example settings file:

   ```bash
   cp .env.example .env
   ```

2. Open `.env` and paste your [Anthropic API key](https://platform.claude.com/settings/keys) after `ANTHROPIC_API_KEY=`. The file is ignored by git, so the key stays on your computer.

3. Check the configuration:

   ```bash
   uv run --env-file .env helpdeskly doctor
   ```

   It prints how many characters the key has, never the key itself.

4. Answer a customer:

   ```bash
   uv run --env-file .env helpdeskly ask "Where is my order 1042?"
   ```

   Each call is billed to your Anthropic account. If the reply is not complete, Helpdeskly says why on the error output and exits with code 1.

## Development

```bash
uv sync
uv run pytest
```

## License

[MIT](LICENSE)