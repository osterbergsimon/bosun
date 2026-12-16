# A standalone Orca box for bosun. Build it with `./box up`. x86_64 only.
FROM docker.io/library/debian:bookworm-slim

ARG ORCA_VERSION
ARG BD_VERSION
ARG GH_VERSION
ARG CLAUDE_VERSION
ARG BOSUN_REPO
ARG BOSUN_REF
ARG BOX_USER=box
ARG BOX_GROUP=box
ARG BOX_HOME=/home/box
ARG BOX_PROJECTS=/home/box/projects

# Every version and the bosun source come from versions.env through `box up`.
RUN [ -n "$ORCA_VERSION" ] && [ -n "$BD_VERSION" ] && [ -n "$GH_VERSION" ] && \
    [ -n "$CLAUDE_VERSION" ] && [ -n "$BOSUN_REPO" ] && [ -n "$BOSUN_REF" ] || \
    { echo "box: missing version build args; build with ./box up" >&2; exit 1; }

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git python3 tmux procps less openssh-client \
 && rm -rf /var/lib/apt/lists/*

# A kept home volume's ~/.gitconfig names gh by the path `gh auth setup-git` ran it from, so both paths work.
RUN mkdir /tmp/gh && cd /tmp/gh \
 && curl -fsSLO "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz" \
 && curl -fsSLO "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_checksums.txt" \
 && sha256sum -c --ignore-missing "gh_${GH_VERSION}_checksums.txt" \
 && tar -xzf "gh_${GH_VERSION}_linux_amd64.tar.gz" -C /tmp/gh \
 && install -m 0755 "/tmp/gh/gh_${GH_VERSION}_linux_amd64/bin/gh" /usr/local/bin/gh \
 && ln -s /usr/local/bin/gh /usr/bin/gh \
 && cd / && rm -rf /tmp/gh && gh --version

RUN mkdir /tmp/bd && cd /tmp/bd \
 && curl -fsSLO "https://github.com/gastownhall/beads/releases/download/v${BD_VERSION}/beads_${BD_VERSION}_linux_amd64.tar.gz" \
 && curl -fsSLO "https://github.com/gastownhall/beads/releases/download/v${BD_VERSION}/checksums.txt" \
 && sha256sum -c --ignore-missing checksums.txt \
 && tar -xzf "beads_${BD_VERSION}_linux_amd64.tar.gz" -C /usr/local/bin bd \
 && cd / && rm -rf /tmp/bd && bd --version

RUN set -eu; claude="${CLAUDE_VERSION}"; \
    if [ "$claude" = latest ]; then \
        claude=$(curl -fsSL https://downloads.claude.ai/claude-code-releases/latest); \
    fi; \
    echo "$claude" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+' \
        || { echo "box: not a Claude Code version: $CLAUDE_VERSION" >&2; exit 1; }; \
    url="https://downloads.claude.ai/claude-code-releases/$claude"; \
    mkdir /tmp/claude && cd /tmp/claude; \
    curl -fsSL "$url/manifest.json" -o manifest.json; \
    curl -fsSL "$url/linux-x64/claude" -o claude; \
    grep -Eq "\"version\"[[:space:]]*:[[:space:]]*\"$claude\"" manifest.json \
        || { echo "box: manifest.json is not for Claude Code $claude" >&2; exit 1; }; \
    want=$(tr -d '\n\r\t' < manifest.json | sed -nE \
        's/.*"linux-x64"[[:space:]]*:[[:space:]]*\{[^{}]*"checksum"[[:space:]]*:[[:space:]]*"([0-9a-f]{64})".*/\1/p'); \
    [ -n "$want" ] || { echo "box: manifest.json names no linux-x64 checksum" >&2; exit 1; }; \
    [ "$(sha256sum claude | cut -d' ' -f1)" = "$want" ] \
        || { echo "box: claude does not match manifest.json" >&2; exit 1; }; \
    install -m 0755 claude /usr/local/bin/claude; \
    cd / && rm -rf /tmp/claude; \
    claude --version

# Outside /home: the home folder is a volume, which a rebuilt image does not update.
RUN mkdir /tmp/orca /opt/orca-server && cd /tmp/orca \
 && curl -fsSLO "https://github.com/stablyai/orca/releases/download/v${ORCA_VERSION}/orca-server-linux-x64.tar.gz" \
 && curl -fsSLO "https://github.com/stablyai/orca/releases/download/v${ORCA_VERSION}/orca-server-sha256sums.txt" \
 && sha256sum -c --ignore-missing orca-server-sha256sums.txt \
 && tar -xzf orca-server-linux-x64.tar.gz -C /opt/orca-server --strip-components=1 \
 && cd / && rm -rf /tmp/orca \
 && ln -s /opt/orca-server/bin/orca-ide /usr/local/bin/orca-server

RUN git init -q /opt/bosun \
 && git -C /opt/bosun fetch -q --depth 1 "$BOSUN_REPO" "$BOSUN_REF" \
 && git -C /opt/bosun checkout -q --detach FETCH_HEAD \
 && ln -s /opt/bosun/bin/bosun /usr/local/bin/bosun

COPY serve.sh redact.sh /opt/box/
RUN chmod 0755 /opt/box/serve.sh && ln -s /opt/box/serve.sh /usr/local/bin/box-serve

RUN set -eu; \
    if ! getent group "$BOX_GROUP" >/dev/null; then groupadd "$BOX_GROUP"; fi; \
    if id -u "$BOX_USER" >/dev/null 2>&1; then \
        home=$(getent passwd "$BOX_USER" | cut -d: -f6); \
        group=$(id -gn "$BOX_USER"); \
        [ "$home" = "$BOX_HOME" ] || { echo "box: user $BOX_USER already exists with home $home; set BOX_HOME=$home" >&2; exit 1; }; \
        [ "$group" = "$BOX_GROUP" ] || { echo "box: user $BOX_USER already exists with group $group; set BOX_GROUP=$group" >&2; exit 1; }; \
    else \
        useradd -m -d "$BOX_HOME" -s /bin/bash -g "$BOX_GROUP" "$BOX_USER"; \
    fi; \
    mkdir -p "$BOX_HOME" "$BOX_PROJECTS"; \
    chown "$BOX_USER:$BOX_GROUP" "$BOX_HOME" "$BOX_PROJECTS"
USER ${BOX_USER}
WORKDIR ${BOX_HOME}
ENV SHELL=/bin/bash LANG=C.UTF-8 PATH=${BOX_HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin \
    DISABLE_AUTOUPDATER=1 BOX_IMAGE_CLAUDE=/usr/local/bin/claude
RUN mkdir -p .config/bosun .local/bin
# Orca's terminals run a login shell, which rebuilds PATH.
RUN echo 'export PATH="$HOME/.local/bin:$PATH"' | tee -a .profile >> .bashrc
COPY --chown=${BOX_USER}:${BOX_GROUP} config.toml .config/bosun/config.toml

CMD ["box-serve", "--bind", "127.0.0.1", "--no-pairing"]
