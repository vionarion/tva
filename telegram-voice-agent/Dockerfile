FROM python:3.12-slim

# Tools the agent commonly needs when it runs shell commands.
RUN apt-get update && apt-get install -y --no-install-recommends \
        git curl wget ca-certificates openssh-client procps jq nano unzip tzdata nodejs npm \
    && rm -rf /var/lib/apt/lists/*

# Codex CLI provides the app-server runtime and ChatGPT sign-in flow.
RUN npm install --global @openai/codex@latest

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY agent_bot ./agent_bot

# Codex sign-in and threads and Claude Code sessions live on the mounted data volume and survive rebuilds.
ENV PYTHONUNBUFFERED=1 DATA_DIR=/app/data WORKSPACE_DIR=/workspace CODEX_HOME=/app/data/codex \
    CLAUDE_CONFIG_DIR=/app/data/claude
CMD ["python", "-m", "agent_bot.bot"]
