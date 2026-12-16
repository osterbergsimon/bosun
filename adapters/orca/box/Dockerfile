# A standalone Orca box for bosun. Build it with `./box up`. x86_64 only.
FROM docker.io/library/debian:bookworm-slim

ARG ORCA_VERSION=1.4.308
ARG BD_VERSION=1.4.0
ARG BOSUN_REPO=https://github.com/osterbergsimon/bosun.git
ARG BOSUN_REF=main
ARG BOX_USER=box
ARG BOX_GROUP=box
ARG BOX_HOME=/home/box
ARG BOX_PROJECTS=/home/box/projects

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git python3 tmux procps less openssh-client \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=amd64 signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

RUN mkdir /tmp/bd && cd /tmp/bd \
 && curl -fsSLO "https://github.com/gastownhall/beads/releases/download/v${BD_VERSION}/beads_${BD_VERSION}_linux_amd64.tar.gz" \
 && curl -fsSLO "https://github.com/gastownhall/beads/releases/download/v${BD_VERSION}/checksums.txt" \
 && sha256sum -c --ignore-missing checksums.txt \
 && tar -xzf "beads_${BD_VERSION}_linux_amd64.tar.gz" -C /usr/local/bin bd \
 && cd / && rm -rf /tmp/bd && bd --version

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
ENV SHELL=/bin/bash LANG=C.UTF-8 PATH=${BOX_HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin
RUN mkdir -p .config/bosun .local/bin \
 && curl -fsSL https://claude.ai/install.sh -o /tmp/claude-install.sh \
 && bash /tmp/claude-install.sh && rm /tmp/claude-install.sh
# Orca's terminals run a login shell, which rebuilds PATH.
RUN echo 'export PATH="$HOME/.local/bin:$PATH"' | tee -a .profile >> .bashrc
COPY --chown=${BOX_USER}:${BOX_GROUP} config.toml .config/bosun/config.toml

CMD ["box-serve", "--bind", "127.0.0.1", "--no-pairing"]
