# shellcheck shell=bash
# Sourced by `box` and serve.sh: blank out pairing links, which work as passwords. Arguments go to sed.
redact() {
    sed "$@" -E -e 's|orca://[^[:space:]"]*|orca://<redacted>|g' \
        -e 's|(https?://[^[:space:]"]*[?#])[^[:space:]"]*|\1<redacted>|g'
}
