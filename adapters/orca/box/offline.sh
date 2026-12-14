# shellcheck shell=bash
# Sourced by `box`: the air-gapped half. `bundle` fills a folder on a machine with internet; `up --offline`
# and `native` use only that folder. Uses `die` and `here` from `box`.

base_image=localhost/bosun-box-base:local
kit_files="box offline.sh redact.sh serve.sh config.toml Dockerfile Dockerfile.base Dockerfile.offline README.md"
# What a bundle must hold, as patterns: each has to be listed in SHA256SUMS.
needed=('manifest\.txt' 'orca-server-linux-x64\.tar\.gz' 'node-v[0-9.]+-linux-x64\.tar\.gz' 'bosun\.tar\.gz'
    'beads_[0-9.]+_linux_amd64\.tar\.gz' 'gh_[0-9.]+_linux_amd64\.tar\.gz' 'claude'
    'kit/box' 'kit/offline\.sh' 'kit/redact\.sh' 'kit/serve\.sh' 'kit/config\.toml' 'kit/Dockerfile\.offline')

fetch() { curl -fsSL --retry 3 -o "$2" "$1" || die "could not download $1"; }

digest() { sha256sum "$1" | cut -d' ' -f1; }

# check <folder> <upstream checksum file> <file>: the file is listed there and matches.
check() {
    local want
    want=$(grep -E "^[0-9a-f]{64} [ *]?$3\$" "$1/$2" | cut -d' ' -f1) || die "$2 does not list $3"
    [ "$(digest "$1/$3")" = "$want" ] || die "$3 does not match $2"
}

# The Node version the Orca server tarball carries, and the hash of its Node binary.
orca_node_version() { tar -xzOf "$1" --wildcards '*/VERSION' | grep '^node ' | cut -d' ' -f2; }
orca_node_digest() { tar -tzf "$1" | grep -oE 'runtimes/node-[0-9a-f]{64}/bin/node$' | grep -oE '[0-9a-f]{64}'; }

# bundle <dir>; reads the version variables, `engine` (empty: no base image), `ca` is left for the user.
bundle() {
    local dir=$1 url node node_dir claude want commit tmp file
    for file in curl git tar sha256sum; do command -v "$file" >/dev/null || die "bundle needs $file"; done
    mkdir -p "$dir"
    [ -z "$(ls -A "$dir")" ] || die "$dir is not empty; bundle into a new folder"
    dir=$(cd "$dir" && pwd)

    echo "Orca $orca_version"
    url=https://github.com/stablyai/orca/releases/download/v$orca_version
    fetch "$url/orca-server-linux-x64.tar.gz" "$dir/orca-server-linux-x64.tar.gz"
    fetch "$url/orca-server-sha256sums.txt" "$dir/orca-server-sha256sums.txt"
    check "$dir" orca-server-sha256sums.txt orca-server-linux-x64.tar.gz

    node=$(orca_node_version "$dir/orca-server-linux-x64.tar.gz") || die "the Orca tarball names no Node version"
    echo "Node $node (the version Orca $orca_version carries)"
    url=https://nodejs.org/dist/v$node
    node_dir=node-v$node-linux-x64
    fetch "$url/$node_dir.tar.gz" "$dir/$node_dir.tar.gz"
    fetch "$url/SHASUMS256.txt" "$dir/SHASUMS256.txt"
    check "$dir" SHASUMS256.txt "$node_dir.tar.gz"
    want=$(orca_node_digest "$dir/orca-server-linux-x64.tar.gz") || die "the Orca tarball carries no Node binary"
    [ "$(tar -xzOf "$dir/$node_dir.tar.gz" "$node_dir/bin/node" | sha256sum | cut -d' ' -f1)" = "$want" ] \
        || die "this Node binary is not the one Orca carries"

    echo "bd $bd_version"
    url=https://github.com/gastownhall/beads/releases/download/v$bd_version
    file=beads_${bd_version}_linux_amd64.tar.gz
    fetch "$url/$file" "$dir/$file"
    fetch "$url/checksums.txt" "$dir/beads-checksums.txt"
    check "$dir" beads-checksums.txt "$file"

    echo "gh $gh_version"
    url=https://github.com/cli/cli/releases/download/v$gh_version
    file=gh_${gh_version}_linux_amd64.tar.gz
    fetch "$url/$file" "$dir/$file"
    fetch "$url/gh_${gh_version}_checksums.txt" "$dir/gh-checksums.txt"
    check "$dir" gh-checksums.txt "$file"

    url=https://downloads.claude.ai/claude-code-releases
    claude=$claude_version
    if [ "$claude" = latest ]; then
        fetch "$url/latest" "$dir/.latest"
        claude=$(cat "$dir/.latest")
        rm "$dir/.latest"
    fi
    [[ $claude =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]] || die "not a Claude Code version: $claude"
    echo "Claude Code $claude"
    fetch "$url/$claude/manifest.json" "$dir/claude-manifest.json"
    fetch "$url/$claude/linux-x64/claude" "$dir/claude"
    want=$(tr -d '\n\r\t' < "$dir/claude-manifest.json")
    [[ $want =~ \"linux-x64\"[[:space:]]*:[[:space:]]*\{[^{}]*\"checksum\"[[:space:]]*:[[:space:]]*\"([0-9a-f]{64})\" ]] \
        || die "Claude Code's manifest names no linux-x64 checksum"
    [ "$(digest "$dir/claude")" = "${BASH_REMATCH[1]}" ] || die "claude does not match its manifest"
    chmod 0755 "$dir/claude"

    echo "bosun $bosun_ref"
    tmp=$(mktemp -d)
    git init -q --bare "$tmp"
    git -C "$tmp" fetch -q --depth 1 "${bosun_repo:-https://github.com/osterbergsimon/bosun.git}" "$bosun_ref" \
        || die "could not fetch bosun $bosun_ref"
    commit=$(git -C "$tmp" rev-parse FETCH_HEAD)
    git -C "$tmp" archive --format=tar.gz --prefix=bosun/ FETCH_HEAD > "$dir/bosun.tar.gz"
    rm -rf "$tmp"

    mkdir "$dir/kit" "$dir/ca"
    for file in $kit_files; do cp "$here/$file" "$dir/kit/$file"; done
    chmod 0755 "$dir/kit/box" "$dir/kit/serve.sh"
    echo "Put your own CA certificates here as *.crt before \`up --offline\`, if you need any." > "$dir/ca/README.txt"

    if [ -n "$engine" ]; then
        echo "base image (with $engine)"
        "$engine" build -t "$base_image" -f "$here/Dockerfile.base" "$dir/ca"
        "$engine" save -o "$dir/base.tar" "$base_image"
    fi

    {
        echo "orca $orca_version"
        echo "node $node"
        echo "bosun $commit"
        echo "bd $bd_version"
        echo "gh $gh_version"
        echo "claude $claude"
        echo "base-image $([ -n "$engine" ] && echo "$base_image" || echo none)"
    } > "$dir/manifest.txt"
    # ca/ is left out: it is yours to fill.
    (cd "$dir" && shopt -s nullglob && for file in * kit/*; do
        [ ! -f "$file" ] || [ "$file" = SHA256SUMS ] || sha256sum "$file"
    done > .sums && mv .sums SHA256SUMS)

    cat <<NEXT

The bundle is in $dir. Its SHA256SUMS file has this hash; carry it separately and compare on the other side:
  $(digest "$dir/SHA256SUMS")
Copy the whole folder to the air-gapped host, then there:
  $dir/kit/box up --offline <the folder> --bind ADDR     (container)
  $dir/kit/box native <the folder> --bind ADDR           (without a container)
NEXT
}

# The folder is a complete bundle and nothing in it has changed. This finds damage and mistakes; it does not
# prove who made the folder (compare the hash `bundle` printed).
verify() {
    local dir=$1 pattern
    [ -f "$dir/SHA256SUMS" ] || die "$dir is not a bundle (no SHA256SUMS): run \`box bundle\` where there is internet"
    for pattern in "${needed[@]}"; do
        grep -qE "^[0-9a-f]{64} [ *]$pattern\$" "$dir/SHA256SUMS" || die "SHA256SUMS lists no file like $pattern"
    done
    (cd "$dir" && sha256sum -c --quiet SHA256SUMS >&2) || die "the files in $dir do not match SHA256SUMS"
}

# --- without a container ------------------------------------------------------------------------------

share=$HOME/.local/share/bosun-box
bin=$HOME/.local/bin

ours() { case $(readlink -f "$1" 2>/dev/null) in "$(readlink -f "$share")"/*) return 0 ;; *) return 1 ;; esac; }

# unpack <tarball> <folder> [tar options...]: into a new folder, moved into place whole.
unpack() {
    local tarball=$1 target=$2
    shift 2
    [ -d "$target" ] && return
    rm -rf "$target.new"
    mkdir -p "$target.new"
    tar -xzf "$tarball" -C "$target.new" "$@"
    mv "$target.new" "$target"
}

# link <name> <target>: ~/.local/bin/<name>, unless you have your own program of that name.
link() {
    local found
    if { [ -e "$bin/$1" ] || [ -L "$bin/$1" ]; } && ! ours "$bin/$1"; then
        echo "kept your own $bin/$1"
        return
    fi
    found=$(command -v "$1" || true)
    case $1 in
        orca-ide|bosun) ;;
        *)
            if [ -n "$found" ] && [ "$found" != "$bin/$1" ] && ! ours "$found"; then
                echo "kept your own $1: $found"
                return
            fi ;;
    esac
    ln -sfn "$2" "$bin/$1"
}

# native <dir>; `bind`, `pairing`, `port` and `name` as for `up`, bind may be empty (no unit is written).
native() {
    local dir=$1 orca node commit version want have found python unit
    verify "$dir"
    dir=$(cd "$dir" && pwd)
    command -v git >/dev/null || die "install git first (from your internal mirror)"
    mkdir -p "$share" "$bin"

    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
        python=$(command -v python3.13 || command -v python3.12 || command -v python3.11 || true)
        [ -n "$python" ] || die "bosun needs Python 3.11 or newer: install python3.11 from your internal mirror"
        ln -sfn "$python" "$bin/python3"
    fi

    orca=$(grep '^orca ' "$dir/manifest.txt" | cut -d' ' -f2)
    unpack "$dir/orca-server-linux-x64.tar.gz" "$share/orca-$orca" --strip-components=1
    link orca-ide "$share/orca-$orca/bin/orca-ide"
    "$share/orca-$orca/bin/orca-ide" --version >/dev/null \
        || die "this host cannot run the Orca server tarball; use the container"

    commit=$(grep '^bosun ' "$dir/manifest.txt" | cut -d' ' -f2)
    unpack "$dir/bosun.tar.gz" "$share/bosun-${commit:0:12}" --strip-components=1
    ln -sfn "$share/bosun-${commit:0:12}" "$share/bosun"
    link bosun "$share/bosun/bin/bosun"

    version=$(grep '^bd ' "$dir/manifest.txt" | cut -d' ' -f2)
    unpack "$dir"/beads_*_linux_amd64.tar.gz "$share/bd-$version"
    link bd "$share/bd-$version/bd"
    version=$(grep '^gh ' "$dir/manifest.txt" | cut -d' ' -f2)
    unpack "$dir"/gh_*_linux_amd64.tar.gz "$share/gh-$version" --strip-components=1
    link gh "$share/gh-$version/bin/gh"
    version=$(grep '^claude ' "$dir/manifest.txt" | cut -d' ' -f2)
    mkdir -p "$share/claude-$version"
    cp "$dir/claude" "$share/claude-$version/claude.new"
    chmod 0755 "$share/claude-$version/claude.new"
    mv -f "$share/claude-$version/claude.new" "$share/claude-$version/claude"
    link claude "$share/claude-$version/claude"

    # Orca runs the Node inside its own tarball. The host's is for your projects.
    node=$(grep '^node ' "$dir/manifest.txt" | cut -d' ' -f2)
    want=$(orca_node_digest "$dir/orca-server-linux-x64.tar.gz")
    found=$(command -v node || true)
    if [ -n "$found" ] && ! ours "$found"; then
        have=$("$found" --version)
        if [ "$have" != "v$node" ]; then
            echo "node: yours ($found) is $have; Orca carries v$node and uses its own copy. Yours is kept."
        elif [ "$(digest "$(readlink -f "$found")")" = "$want" ]; then
            echo "node: yours ($found) is $have, the same binary Orca carries."
        else
            echo "node: yours ($found) is $have, the same version as Orca's but not the same binary."
        fi
    else
        unpack "$dir/node-v$node-linux-x64.tar.gz" "$share/node-v$node" --strip-components=1
        link node "$share/node-v$node/bin/node"
        link npm "$share/node-v$node/bin/npm"
        link npx "$share/node-v$node/bin/npx"
    fi

    rm -rf "$share/kit"
    cp -r "$dir/kit" "$share/kit"
    local config=${XDG_CONFIG_HOME:-$HOME/.config}
    if [ ! -e "$config/bosun/config.toml" ]; then
        mkdir -p "$config/bosun"
        cp "$share/kit/config.toml" "$config/bosun/config.toml"
    else
        echo "kept your own $config/bosun/config.toml (the box needs orchestrator = \"orca\" and its gates)"
    fi
    PATH="$bin:$PATH" "$bin/bosun" install >/dev/null || echo "bosun install reported a problem; run it to see"

    if [ -n "$bind" ]; then
        unit=$config/systemd/user/$name.service
        mkdir -p "$(dirname "$unit")"
        cat > "$unit" <<UNIT
[Unit]
Description=bosun box (Orca server)

[Service]
Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
# For an internal CA, and your model endpoint's settings:
EnvironmentFile=-%h/.config/bosun-box.env
ExecStart=%h/.local/share/bosun-box/kit/serve.sh --bind $bind --port $port --pairing-address $pairing --refuse-public
# Leave lanes running when the server restarts.
KillMode=process
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
UNIT
        cat <<NEXT

Installed. Wrote $unit. Next:
  systemctl --user daemon-reload && systemctl --user enable $name && systemctl --user restart $name
  sudo loginctl enable-linger $(id -un)      so it runs without you logged in, and after a reboot
  open port $port if this host runs firewalld, then set up sign-in (guide: Air-gapped) and \`orca-ide pair\`
NEXT
    else
        echo "Installed. Pass --bind ADDR to also write the systemd user unit."
    fi
}
