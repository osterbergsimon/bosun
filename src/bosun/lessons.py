"""What `bosun lessons add` refuses to write: private data in a note (docs/architecture.md, Lessons).

A lesson is read back into briefs, and a brief may end up in public text, so a note must say what it
teaches without this machine's own paths, addresses or secrets. The scan names what it found by kind,
never the value. It is no proof: a coordinator still reads its note before it adds it.
"""

from __future__ import annotations

import ipaddress
import re

HOME_PATH = "a path under a home folder"
PRIVATE_IP = "a private IP address"
TOKEN = "a token"
KEY_BLOCK = "a private key block"
# What a note in the shared store may not hold, beyond private data (docs/architecture.md, Lessons): a
# shared lesson must read the same on every machine, so it names no project, no path and no host.
PROJECT_NAME = "a registered project's name"
ABSOLUTE_PATH = "an absolute path"
HOST = "a host"

# /home/<name>, /var/home/<name>, /Users/<name>, /root; ~/<folder> and $HOME/<folder>, except a dot folder
# (~/.config is every machine's tool config). Only where a path starts, or after file:// : a URL's /home/
# page is no folder of this machine.
_HOME = re.compile(r"(?:(?<![\w.~/-])|(?<=file://)|(?<=(?<![\w.~/-])/var))(?:/home/|/Users/)[\w][\w.-]*"
                   r"|(?<![\w.~/-])/root(?![\w.-])"
                   r"|(?<![\w$])(?:~[\w.-]*|\$HOME|\$\{HOME\})/(?!\.)[\w-]")
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w]|\.\d)")
_IPV6 = re.compile(r"(?<![\w:.])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![\w:])")
# LAN, carrier-grade NAT (VPN meshes), link-local; IPv6 unique-local and link-local. Loopback and the
# documentation ranges (192.0.2.0/24 and the like) are anyone's, so examples stay possible.
_PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "169.254.0.0/16",
    "fc00::/7", "fe80::/10"))
# The shapes of real tokens: a known prefix, a JWT, an Authorization scheme, or a secret-named key with a
# value. A name like `sk-learn-demo` is no token: the match must hold one run of 16 or more letters and
# digits with both in it.
_TOKEN_SHAPE = re.compile(
    r"(?<![A-Za-z0-9])(?:sk-(?:ant-|proj-|live-|test-)?|ghp_|gho_|ghu_|ghs_|ghr_|github_pat_|glpat-"
    r"|xox[abposr]-|AKIA|ASIA|AIza|ya29\.)[A-Za-z0-9_-]{16,}"
    r"|(?<![A-Za-z0-9])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*")
_BEARER = re.compile(r"\b(?:Bearer|Basic)[ \t]+(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{12,}")
_SECRET_NAME = r"(?:password|passwd|pass|pwd|secret|token|api[_.-]?key|access[_.-]?key|auth[_.-]?key)"
_KEY_VALUE = re.compile(
    r"(?i)(?<![\w-])[\w.-]*" + _SECRET_NAME + r"[\"']?[ \t]*[=:][ \t]*[\"']?(?P<value>[^\s\"',;)\]}]+)"
    # a flag and its value as two words: --token abc123..., --password s3cr3t...
    r"|(?<![\w-])--[\w-]*" + _SECRET_NAME + r"[ \t]+[\"']?(?P<flagged>[^\s\"',;)\]}-][^\s\"',;)\]}]*)")
# a password in a URL: scheme://user:<value>@host
_USERINFO = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s/:@]+:(?P<value>[^\s/@]+)@")
_NO_VALUE = re.compile(r"[<$*{\[%]|\.\.\.|…|x{4,}|(?i:redacted|changeme|example)")
_KEY_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY")
# An absolute path: a POSIX path of at least two segments (`/etc/hosts`; a lone `/compact` is a slash
# command and a closing tag `</p>` is markup), a single-segment path under a common root (`/tmp`,
# `/home`, `/etc`, `/var`, `/opt`, `/srv`, `/mnt`, `/root`, `/Users`), a `file:` URL (a local path by
# another name), a path right after a colon (`path:/etc/hosts`), or a Windows drive or UNC path (both
# `\\server\share` and `//server/share`, where a URL's `//` follows `:`). A URL with a host
# (`https://host/path`) passes: its path follows a word character and its slashes follow `:` and `/`.
# Home paths (`~/x`, `/home/<name>`, `$HOME/x`) are private data already, and `~/.config` stays allowed:
# it is every machine's tool config.
_FILE_URL = re.compile(r"(?i)(?<![\w])file:/")
_POSIX_PATH = re.compile(r"(?<![\w.~$}{<>/-])(?:/[A-Za-z0-9._~+-]+){2,}/?")
_ROOT_PATH = re.compile(r"(?<![\w.~$}{<>/-])/(?:tmp|home|etc|var|opt|srv|mnt|root|Users)(?![\w-]|\.\w)/?")
_DRIVE_PATH = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"'`<>|]*")
_UNC_PATH = re.compile(r"\\\\[A-Za-z0-9._$-]+\\[A-Za-z0-9._$-]+"
                       r"|(?<![\w:])//[A-Za-z0-9._$-]+/[A-Za-z0-9._$-]+")
# A hostname: any dotted name whose top label is alphabetic (two or more letters), so every TLD and
# ccTLD is covered without a list, except a top label that is a known file extension (`README.md`,
# `test.py`, `app.ts`, `config.env`). File extensions that collide with TLDs (`rs`, `sh`, `pl`, `zip`
# and `md`, `py`) are treated as extensions, so a host on such a TLD passes. `localhost` is caught on
# its own; other single-label names (`buildserver`) are ordinary words and pass. Versions like `1.2.3`
# have a numeric top label. A scan, no proof: names found by kind, never value.
_FILE_EXTS = frozenset((
    "7z", "adoc", "asc", "avi", "bak", "bash", "bat", "bin", "bmp", "bz2", "c", "cfg", "cjs", "class",
    "cmd", "conf", "cpp", "crt", "cs", "csv", "css", "der", "diff", "dll", "doc", "docx", "dylib",
    "env", "eot", "eps", "exe", "fish", "fs", "gif", "go", "graphql", "gz", "h", "hcl", "hpp", "htm",
    "html", "ico", "ini", "ipynb", "jar", "java", "jpeg", "jpg", "js", "jsx", "json", "kt", "kts",
    "less", "lock", "log", "lua", "markdown", "md", "mjs", "mkv", "mov", "mp3", "mp4", "odp", "ods",
    "odt", "otf", "out", "p12", "patch", "pdf", "pem", "pfx", "php", "pl", "png", "ppt", "pptx",
    "proto", "ps1", "psd", "rar", "rb", "rs", "rst", "rtf", "sass", "scss", "sh", "sql", "svg",
    "svelte", "swift", "tar", "tex", "tf", "tif", "tiff", "tmp", "toml", "ts", "tsv", "tsx", "ttf",
    "txt", "vue", "wasm", "wav", "webm", "webp", "whl", "woff", "woff2", "xls", "xlsx", "xml", "xz",
    "yaml", "yml", "zip", "zsh"))
_DOTTED_HOST = re.compile(r"(?<![\w.-])(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,60}[A-Za-z0-9])?\.)+[A-Za-z]{2,}"
                          r"(?![\w-])")
_LOCALHOST = re.compile(r"(?<![\w.-])localhost(?![\w-])", re.IGNORECASE)


def _private_ip(text: str) -> bool:
    for rx in (_IPV4, _IPV6):
        for m in rx.finditer(text):
            try:
                ip = ipaddress.ip_address(m.group(0))
            except ValueError:
                continue
            if any(ip in net for net in _PRIVATE_NETS if net.version == ip.version):
                return True
    return False


def _token(text: str) -> bool:
    for m in _TOKEN_SHAPE.finditer(text):
        if m.group(0).startswith("eyJ"):
            return True
        if any(re.search(r"\d", run) and re.search(r"[A-Za-z]", run)
               for run in re.findall(r"[A-Za-z0-9]{16,}", m.group(0))):
            return True
    if _BEARER.search(text):
        return True
    for m in _KEY_VALUE.finditer(text):
        value = (m["value"] or m["flagged"]).rstrip(".:!?`")
        if len(value) >= 8 and re.search(r"\d", value) and not _NO_VALUE.search(value):
            return True
    for m in _USERINFO.finditer(text):
        value = m["value"]
        if not _NO_VALUE.search(value) and value.lower() not in ("password", "pass", "secret", "token") \
                and (re.search(r"\d", value) or len(value) >= 12):
            return True
    return False


def private_data(text: str) -> list[str]:
    """The kinds of private data in `text`, in a fixed order, each once; [] when none was found."""
    found = []
    if _HOME.search(text):
        found.append(HOME_PATH)
    if _private_ip(text):
        found.append(PRIVATE_IP)
    if _token(text):
        found.append(TOKEN)
    if _KEY_BLOCK.search(text):
        found.append(KEY_BLOCK)
    return found


def shared_data(text: str, project_names: tuple[str, ...]) -> list[str]:
    """What `bosun lessons add --shared` refuses beyond private data, in a fixed order, each once.

    A note in the shared store is read beside every project, so it must not name a registered project
    (a word equal to one of `project_names`, any case), an absolute path or a host. Names each kind it
    found, never the value; a scan, no proof (a coordinator still reads its note before it adds it)."""
    found = []
    for name in project_names:
        if re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", text, re.IGNORECASE):
            found.append(PROJECT_NAME)
            break
    if any(rx.search(text) for rx in (_FILE_URL, _POSIX_PATH, _ROOT_PATH, _DRIVE_PATH, _UNC_PATH)):
        found.append(ABSOLUTE_PATH)
    if _LOCALHOST.search(text) or any(
            m.group(0).rsplit(".", 1)[1].lower() not in _FILE_EXTS for m in _DOTTED_HOST.finditer(text)):
        found.append(HOST)
    return found
