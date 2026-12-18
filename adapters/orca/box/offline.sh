# shellcheck shell=bash
# Sourced by `box`: the air-gapped half. `bundle` fills a folder on a machine with internet; `up --offline`
# and `native` use only that folder. `bundle --from` fills it from files you downloaded yourself, and
# `list_urls` says which. Uses `die` and `here` from `box`.

base_image=localhost/bosun-box-base:local
kit_files="box offline.sh redact.sh serve.sh config.toml versions.env Dockerfile Dockerfile.base Dockerfile.offline README.md"
# What a bundle must hold, as patterns: each has to be listed in SHA256SUMS.
needed=('manifest\.txt' 'orca-server-linux-x64\.tar\.gz' 'node-v[0-9.]+-linux-x64\.tar\.gz' 'bosun\.tar\.gz'
    'beads_[0-9.]+_linux_amd64\.tar\.gz' 'gh_[0-9.]+_linux_amd64\.tar\.gz' 'claude'
    'kit/box' 'kit/offline\.sh' 'kit/redact\.sh' 'kit/serve\.sh' 'kit/config\.toml'
    'kit/versions\.env' 'kit/Dockerfile\.offline')

orca_base() { echo "https://github.com/stablyai/orca/releases/download/v$orca_version"; }
node_base() { echo "https://nodejs.org/dist/v$1"; }
bd_base() { echo "https://github.com/gastownhall/beads/releases/download/v$bd_version"; }
gh_base() { echo "https://github.com/cli/cli/releases/download/v$gh_version"; }
claude_base=https://downloads.claude.ai/claude-code-releases

# The files `bundle` fetches, under their upstream names, each with its address.
list_urls() {
    local node=$NODE_VERSION claude=$claude_version file flags=""
    [ "$orca_version" = "$ORCA_VERSION" ] || { flags="$flags --orca-version $orca_version" node="<NODE>"; }
    [ "$bd_version" = "$BD_VERSION" ] || flags="$flags --bd-version $bd_version"
    [ "$gh_version" = "$GH_VERSION" ] || flags="$flags --gh-version $gh_version"
    [ "$claude_version" = "$CLAUDE_VERSION" ] || flags="$flags --claude-version $claude_version"
    [ "$bosun_ref" = "$BOSUN_REF" ] || flags="$flags --bosun-ref $bosun_ref"
    [ "$claude" != latest ] || claude="<CLAUDE>"
    echo "# Put these files, under these names, in one folder: then \`box bundle DIR --from <that folder>$flags\`."
    [ "$node" != "<NODE>" ] || echo "# <NODE>: the 'node' line of the VERSION file inside the Orca tarball."
    if [ "$claude_version" = latest ]; then
        echo "# <CLAUDE>: the version written in the file 'latest' (or list again with --claude-version V)."
    fi
    for file in orca-server-linux-x64.tar.gz orca-server-sha256sums.txt; do echo "$file  $(orca_base)/$file"; done
    for file in "node-v$node-linux-x64.tar.gz" SHASUMS256.txt; do echo "$file  $(node_base "$node")/$file"; done
    for file in "beads_${bd_version}_linux_amd64.tar.gz" checksums.txt; do echo "$file  $(bd_base)/$file"; done
    for file in "gh_${gh_version}_linux_amd64.tar.gz" "gh_${gh_version}_checksums.txt"; do echo "$file  $(gh_base)/$file"; done
    [ "$claude_version" != latest ] || echo "latest  $claude_base/latest"
    echo "manifest.json  $claude_base/$claude/manifest.json"
    echo "claude  $claude_base/$claude/linux-x64/claude"
    cat <<OTHER
# Not a download. bosun, on a machine with git:
#   git clone $bosun_repo bosun && git -C bosun bundle create ../bosun.bundle $bosun_ref
# Optional, the container's base image as base.tar (guide: Air-gapped).
OTHER
}

# get <url> <path>: download it, or with --from copy the file of the same name out of that folder.
get() {
    local file=${1##*/}
    if [ -z "$from" ]; then
        curl -fsSL --retry 3 -o "$2" "$1" || die "could not download $1"
    else
        [ -f "$from/$file" ] || die "$from has no $file: download it from $1"
        cp "$from/$file" "$2"
    fi
}

digest() { sha256sum "$1" | cut -d' ' -f1; }

# check <folder> <checksum file> <file> <file's url> <checksum file's url>: listed there and matching.
check() {
    local want
    want=$(grep -E "^[0-9a-f]{64} [ *]?$3\$" "$1/$2" | cut -d' ' -f1) \
        || die "${5##*/} does not list $3; download it from $5"
    [ "$(digest "$1/$3")" = "$want" ] || die "$3 does not match ${5##*/}; download it again from $4"
}

# The Node version the Orca server tarball carries, and the hash of its Node binary.
orca_node_version() { tar -xzOf "$1" --wildcards '*/VERSION' | grep '^node ' | cut -d' ' -f2; }
orca_node_digest() { tar -tzf "$1" | grep -oE 'runtimes/node-[0-9a-f]{64}/bin/node$' | grep -oE '[0-9a-f]{64}'; }

# A bundle that did not finish leaves its folder empty, so the same command can be run again.
partial="" scratch=""
discard() {
    [ -z "$partial" ] || rm -rf -- "${partial:?}"/* "${partial:?}"/.[!.]*
    [ -z "$scratch" ] || rm -rf -- "$scratch"
}

# bundle <dir>; reads the version variables, `engine` (empty: no base image), `ca` is left for the user.
bundle() {
    local dir=$1 url node node_dir claude want commit tmp file tools="git tar sha256sum"
    [ -n "$from" ] || tools="curl $tools"
    [ -z "$from" ] || [ -d "$from" ] || die "--from $from is not a folder"
    for file in $tools; do command -v "$file" >/dev/null || die "bundle needs $file"; done
    mkdir -p "$dir"
    [ -z "$(ls -A "$dir")" ] || die "$dir is not empty; bundle into a new folder"
    dir=$(cd "$dir" && pwd)
    partial=$dir  # it was empty, so all that is in it from here on is ours
    trap discard EXIT

    echo "Orca $orca_version"
    url=$(orca_base)/orca-server-linux-x64.tar.gz
    get "$url" "$dir/orca-server-linux-x64.tar.gz"
    get "$(orca_base)/orca-server-sha256sums.txt" "$dir/orca-server-sha256sums.txt"
    check "$dir" orca-server-sha256sums.txt orca-server-linux-x64.tar.gz "$url" "$(orca_base)/orca-server-sha256sums.txt"
    # A download carries its version in its address; a file you brought has to say so itself.
    if [ -n "$from" ]; then
        tar -tzf "$dir/orca-server-linux-x64.tar.gz" | grep -F "orca-server-$orca_version-linux-x64/" >/dev/null \
            || die "orca-server-linux-x64.tar.gz is not Orca $orca_version; download it from $url"
    fi

    node=$(orca_node_version "$dir/orca-server-linux-x64.tar.gz") || die "the Orca tarball names no Node version"
    echo "Node $node (the version Orca $orca_version carries)"
    node_dir=node-v$node-linux-x64
    url=$(node_base "$node")/$node_dir.tar.gz
    get "$url" "$dir/$node_dir.tar.gz"
    get "$(node_base "$node")/SHASUMS256.txt" "$dir/SHASUMS256.txt"
    check "$dir" SHASUMS256.txt "$node_dir.tar.gz" "$url" "$(node_base "$node")/SHASUMS256.txt"
    want=$(orca_node_digest "$dir/orca-server-linux-x64.tar.gz") || die "the Orca tarball carries no Node binary"
    [ "$(tar -xzOf "$dir/$node_dir.tar.gz" "$node_dir/bin/node" | sha256sum | cut -d' ' -f1)" = "$want" ] \
        || die "the Node binary in $node_dir.tar.gz is not the one Orca carries; download it again from $url"

    echo "bd $bd_version"
    file=beads_${bd_version}_linux_amd64.tar.gz
    get "$(bd_base)/$file" "$dir/$file"
    get "$(bd_base)/checksums.txt" "$dir/beads-checksums.txt"
    check "$dir" beads-checksums.txt "$file" "$(bd_base)/$file" "$(bd_base)/checksums.txt"

    echo "gh $gh_version"
    file=gh_${gh_version}_linux_amd64.tar.gz
    get "$(gh_base)/$file" "$dir/$file"
    get "$(gh_base)/gh_${gh_version}_checksums.txt" "$dir/gh-checksums.txt"
    check "$dir" gh-checksums.txt "$file" "$(gh_base)/$file" "$(gh_base)/gh_${gh_version}_checksums.txt"

    claude=$claude_version
    if [ "$claude" = latest ]; then
        get "$claude_base/latest" "$dir/.latest"
        claude=$(cat "$dir/.latest")
        rm -f "$dir/.latest"
    fi
    [[ $claude =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]] || die "not a Claude Code version: $claude"
    echo "Claude Code $claude"
    url=$claude_base/$claude
    get "$url/manifest.json" "$dir/claude-manifest.json"
    get "$url/linux-x64/claude" "$dir/claude"
    want=$(tr -d '\n\r\t' < "$dir/claude-manifest.json")
    if [ -n "$from" ]; then
        [[ $want =~ \"version\"[[:space:]]*:[[:space:]]*\""$claude"\" ]] \
            || die "manifest.json is not for Claude Code $claude; download it from $url/manifest.json"
    fi
    [[ $want =~ \"linux-x64\"[[:space:]]*:[[:space:]]*\{[^{}]*\"checksum\"[[:space:]]*:[[:space:]]*\"([0-9a-f]{64})\" ]] \
        || die "manifest.json names no linux-x64 checksum; download it from $url/manifest.json"
    [ "$(digest "$dir/claude")" = "${BASH_REMATCH[1]}" ] \
        || die "claude does not match manifest.json; download it again from $url/linux-x64/claude"
    chmod 0755 "$dir/claude"

    echo "bosun $bosun_ref"
    local source=$bosun_repo depth=(--depth 1)
    if [ -n "$from" ]; then
        source=$(cd "$from" && pwd)/bosun.bundle depth=()
        [ -f "$source" ] || die "$from has no bosun.bundle: where there is git, \`git clone" \
            "$bosun_repo bosun\`, then \`git bundle create bosun.bundle $bosun_ref\` in it"
    fi
    tmp=$(mktemp -d)
    scratch=$tmp
    git init -q --bare "$tmp"
    git -C "$tmp" fetch -q ${depth[@]+"${depth[@]}"} "$source" "$bosun_ref" \
        || die "could not fetch bosun $bosun_ref from $source"
    commit=$(git -C "$tmp" rev-parse FETCH_HEAD)
    git -C "$tmp" archive --format=tar.gz --prefix=bosun/ FETCH_HEAD > "$dir/bosun.tar.gz"
    rm -rf "$tmp"

    mkdir "$dir/kit" "$dir/ca"
    for file in $kit_files; do cp "$here/$file" "$dir/kit/$file"; done
    chmod 0755 "$dir/kit/box" "$dir/kit/serve.sh"
    echo "Put your own CA certificates here as *.crt before \`up --offline\`, if you need any." > "$dir/ca/README.txt"

    local base=none
    if [ -n "$from" ] && [ -z "$no_image" ] && [ -f "$from/base.tar" ]; then
        echo "base image (base.tar from $from)"
        cp "$from/base.tar" "$dir/base.tar"
        base=$base_image
    elif [ -n "$engine" ]; then
        echo "base image (with $engine)"
        "$engine" build --platform linux/amd64 -t "$base_image" -f "$here/Dockerfile.base" "$dir/ca" \
            || die "could not build the base image: put a base.tar in the --from folder, or pass --no-image"
        "$engine" save -o "$dir/base.tar" "$base_image"
        base=$base_image
    else
        echo "no base image: the folder installs with \`native\`, not with \`up --offline\`"
    fi

    {
        echo "orca $orca_version"
        echo "node $node"
        echo "bosun $commit"
        echo "bd $bd_version"
        echo "gh $gh_version"
        echo "claude $claude"
        echo "base-image $base"
    } > "$dir/manifest.txt"
    # ca/ is left out: it is yours to fill.
    (cd "$dir" && shopt -s nullglob && for file in * kit/*; do
        [ ! -f "$file" ] || [ "$file" = SHA256SUMS ] || sha256sum "$file"
    done > .sums && mv .sums SHA256SUMS)

    cat <<NEXT

The bundle is in $dir. Its SHA256SUMS file has this hash; carry it separately and compare on the other side:
  $(digest "$dir/SHA256SUMS")
Copy the whole folder to the air-gapped host. There, compare that hash (\`sha256sum <the folder>/SHA256SUMS\`),
check every file against it, and only then run anything from the folder:
  (cd $dir && sha256sum -c SHA256SUMS)
NEXT
    [ "$base" = none ] || echo "  $dir/kit/box up --offline <the folder> --bind ADDR     (container)"
    echo "  $dir/kit/box native <the folder> --bind ADDR           (without a container)"
    partial=""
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
    # Nothing but what is listed, ca/ aside: the image and `native` pick some files by pattern.
    local file
    while IFS= read -r file; do
        cut -c67- "$dir/SHA256SUMS" | grep -qxF -- "$file" \
            || die "$dir/$file is not listed in SHA256SUMS: remove it, or make the bundle again"
    done < <(cd "$dir" && shopt -s globstar dotglob nullglob && for file in **; do
        { [ -d "$file" ] && [ ! -L "$file" ]; } || case $file in ca/*|SHA256SUMS) ;; *) echo "$file" ;; esac
    done)
}

# Each certificate in ca/ becomes an authority the image trusts, and no checksum covers it: say which.
name_certificates() {
    local certificates
    certificates=$(cd "$1" && shopt -s globstar dotglob nullglob && for file in ca/**/*.crt; do echo "  $file"; done)
    [ -z "$certificates" ] || printf 'The image will trust these certificate authorities from %s:\n%s\n' \
        "$1" "$certificates"
}

# --- without a container ------------------------------------------------------------------------------

# Follow the user's HOME and XDG base directories; relative XDG values are ignored, as the XDG spec says.
home=${HOME%/}
[ -n "$home" ] || home=/
case ${XDG_DATA_HOME:-} in
    /*) data_home=${XDG_DATA_HOME%/}; [ -n "$data_home" ] || data_home=/ ;;
    *) data_home=$home/.local/share ;;
esac
case ${XDG_CONFIG_HOME:-} in
    /*) config=${XDG_CONFIG_HOME%/}; [ -n "$config" ] || config=/ ;;
    *) config=$home/.config ;;
esac
share=$data_home/bosun-box
bin=$home/.local/bin

# Escape a resolved path for ExecStart= and Environment=: %% for a literal %, C escapes for whitespace.
unit_path() {
    local path=$1 char out=""
    path=${path//%/%%}
    while [ -n "$path" ]; do
        char=${path:0:1}
        path=${path:1}
        case $char in
            [[:space:]]) printf -v char '\\x%02x' "'$char" ;;
        esac
        out+=$char
    done
    printf '%s' "$out"
}

# A quote or a backslash would need more than unit_path's escaping.
unit_safe() {
    case $2 in *\\*|*\"*|*\'*) die "refusing a $1 path with a quote or backslash (systemd ExecStart cannot take it): $2" ;; esac
}

# The environment `native` installs bosun for, as [Service] lines: the box's unit and the ratchet tick's.
native_environment() {
    cat <<UNIT
Environment=PATH=$(unit_path "$bin"):/usr/local/bin:/usr/bin:/bin
Environment=DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
# For an internal CA, and your model endpoint's settings:
EnvironmentFile=-${config//%/%%}/bosun-box.env
UNIT
}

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
        orca-server|bosun) ;;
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
    local dir=$1 orca node commit version want have found python unit login_path
    if [ "$(id -u)" = 0 ]; then
        die "run box native as the box's own user, not root: it installs into that user's home and writes a systemd user unit; use box up for a container"
    fi
    unit_safe data "$share"
    verify "$dir"
    dir=$(cd "$dir" && pwd)
    command -v git >/dev/null || die "install git first (from your internal mirror)"
    mkdir -p "$share" "$bin"

    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
        python=$(command -v python3.13 || command -v python3.12 || command -v python3.11 || true)
        [ -n "$python" ] || die "bosun needs Python 3.11 or newer: install python3.11 from your internal mirror"
        if [ -e "$bin/python3" ] || [ -L "$bin/python3" ]; then
            "$bin/python3" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null \
                || die "$bin/python3 is yours and is not Python 3.11 or newer: move it away, then run this again"
        else
            ln -s "$python" "$bin/python3"
        fi
    fi

    orca=$(grep '^orca ' "$dir/manifest.txt" | cut -d' ' -f2)
    unpack "$dir/orca-server-linux-x64.tar.gz" "$share/orca-$orca" --strip-components=1
    link orca-server "$share/orca-$orca/bin/orca-ide"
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
        for program in node npm npx; do link "$program" "$share/node-v$node/bin/$program"; done
    fi

    rm -rf "$share/kit"
    cp -r "$dir/kit" "$share/kit"
    if [ ! -e "$config/bosun/config.toml" ]; then
        mkdir -p "$config/bosun"
        cp "$share/kit/config.toml" "$config/bosun/config.toml"
    else
        echo "kept your own $config/bosun/config.toml (the box needs orchestrator = \"orca\" and its gates)"
    fi
    PATH="$bin:$PATH" "$bin/bosun" install >/dev/null || echo "bosun install reported a problem; run it to see"
    login_path=$(bash -lc 'printf "%s" "$PATH"' 2>/dev/null || true)
    case ":$login_path:" in
        *":$bin:"*) ;;
        *) echo "box: $bin is not on the login shell's PATH: add it to your shell profile so new shells find bosun, claude and gh" >&2 ;;
    esac

    if [ -n "$bind" ]; then
        unit=$config/systemd/user/$name.service
        mkdir -p "$(dirname "$unit")"
        cat > "$unit" <<UNIT
[Unit]
Description=bosun box (Orca server)

[Service]
$(native_environment)
ExecStart=$(unit_path "$share")/kit/serve.sh --bind $bind --port $port --pairing-address $pairing --refuse-public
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
  open port $port if this host runs firewalld, then set up sign-in (guide: Air-gapped) and \`$0 pair\`
NEXT
        split_endpoint "$pairing" || true
        if is_loopback "$ep_host" && [ -z "$ep_port" ]; then
            echo "box: the unit advertises $pairing, a loopback address: a desktop on another machine cannot dial it." \
                "Install again with --pairing-address HOST:PORT, a LAN or VPN address or what a forward on the desktop dials" >&2
        elif is_loopback "$ep_host"; then
            echo "box: the unit advertises $pairing, a loopback address: the desktop dials it, forwarded to this host's port $port" >&2
        fi
    else
        echo "Installed. Pass --bind ADDR to also write the systemd user unit."
    fi
}
