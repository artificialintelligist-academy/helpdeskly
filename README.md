# Helpdeskly

Helpdeskly is a customer support agent for an online shop. It answers questions such as "where is my order?" or "I want to return this", checks the shop's orders and its returns policy, and asks a person before it gives any money back.

It is the project of a course on AI agents, and it grows one step at a time. Right now it only checks that it is configured.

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

## Development

```bash
uv sync
uv run pytest
```

## License

[MIT](LICENSE)
