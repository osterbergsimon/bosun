# A standalone Orca box for bosun. Build it with `./box up`. x86_64 only.
FROM docker.io/library/debian:bookworm-slim

ARG ORCA_VERSION=1.4.308
ARG BD_VERSION=1.4.0
ARG BOSUN_REPO=https://github.com/osterbergsimon/bosun.git
ARG BOSUN_REF=main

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
 && ln -s /opt/orca-server/bin/orca-ide /usr/local/bin/orca-ide

RUN git init -q /opt/bosun \
 && git -C /opt/bosun fetch -q --depth 1 "$BOSUN_REPO" "$BOSUN_REF" \
 && git -C /opt/bosun checkout -q --detach FETCH_HEAD \
 && ln -s /opt/bosun/bin/bosun /usr/local/bin/bosun

COPY serve.sh redact.sh /opt/box/
RUN chmod 0755 /opt/box/serve.sh && ln -s /opt/box/serve.sh /usr/local/bin/box-serve

RUN useradd -m -s /bin/bash box
USER box
WORKDIR /home/box
ENV SHELL=/bin/bash LANG=C.UTF-8 PATH=/home/box/.local/bin:/usr/local/bin:/usr/bin:/bin
RUN mkdir -p .config/bosun .local/bin projects \
 && curl -fsSL https://claude.ai/install.sh -o /tmp/claude-install.sh \
 && bash /tmp/claude-install.sh && rm /tmp/claude-install.sh
# Orca's terminals run a login shell, which rebuilds PATH.
RUN echo 'export PATH="$HOME/.local/bin:$PATH"' | tee -a .profile >> .bashrc
COPY --chown=box:box config.toml .config/bosun/config.toml

CMD ["box-serve", "--bind", "127.0.0.1", "--no-pairing"]
