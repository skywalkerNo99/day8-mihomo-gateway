#!/bin/sh
# One-shot administrator operations. launchd never executes anything from the checkout.
set -eu
PATH=/usr/bin:/bin:/usr/sbin:/sbin
export PATH
umask 077
base=/Library/PrivilegedHelperTools/io.day8gateway.tun
label=io.day8gateway.tun
job=/Library/LaunchDaemons/$label.plist
anchor=com.apple/000.day8gateway
token=/var/run/io.day8gateway.pf-token
rollback="$base/.rollback"
[ "$(id -u)" = 0 ] || exit 1

set_mihomo_digest() {
    case "$(uname -m)" in
        arm64) digest=49ef7ee8877093f645c1c3b233af7846411591fca2c02c95e9626ae558536acb ;;
        x86_64) digest=d6a4947b68651be583b503eac1e7bd1f5e3e735e338c373738c6673a423cac95 ;;
        *) exit 2 ;;
    esac
}

pid_of_core() {
    launchctl print "system/$label" | awk '$1=="pid" && $2=="=" {print $3;exit}'
}

restart_tun() {
    # A normal shutdown commits fake-IP mappings before launchd's KeepAlive restart.
    previous=$(pid_of_core)
    [ -n "$previous" ] || return 1
    launchctl kill SIGTERM "system/$label"
    tries=0
    while [ "$tries" -lt 100 ]; do
        current=$(pid_of_core)
        if [ -n "$current" ] && [ "$current" != "$previous" ]; then
            sleep .5
            if [ "$(pid_of_core)" = "$current" ]; then
                /usr/bin/dscacheutil -flushcache
                /usr/bin/killall -HUP mDNSResponder || true
                return 0
            fi
            return 1
        fi
        tries=$((tries+1))
        sleep .25
    done
    return 1
}

restore_rollback() {
    [ -d "$rollback" ] || return 1
    if [ -f "$rollback/mihomo" ]; then mv "$rollback/mihomo" "$base/mihomo"; fi
    if [ -f "$rollback/config.json" ]; then mv "$rollback/config.json" "$base/config.json"; fi
    if [ -f "$rollback/public-udp.pf" ]; then mv "$rollback/public-udp.pf" "$base/public-udp.pf"; fi
    if [ -f "$rollback/run.sh" ]; then mv "$rollback/run.sh" "$base/run.sh"; fi
    if [ -f "$rollback/day8-udp-allow.txt" ]; then
        mv "$rollback/day8-udp-allow.txt" "$base/day8-udp-allow.txt"
    elif [ ! -f "$rollback/had-allow" ]; then
        rm -f "$base/day8-udp-allow.txt"
    fi
    pfctl -a "$anchor" -f "$base/public-udp.pf" 2>/dev/null || true
    pfctl -a "$anchor" -t day8_udp_allow -T replace -f "$base/day8-udp-allow.txt" 2>/dev/null || true
    restart_tun || true
    rm -rf "$rollback"
}

case "${1:-}" in
prepare)
    src=$(cd "$(dirname "$0")" && pwd)
    [ ! -e "$base" ] && [ ! -L "$base" ] && [ ! -e "$job" ] || { echo "TUN installation already exists."; exit 1; }
    set_mihomo_digest
    read -r key
    [ "${#key}" = 64 ] || exit 2
    case "$key" in *[!0-9a-f]*) exit 2;; esac
    mkdir -m 700 "$base"
    trap 'rm -f "$job"; rm -rf "$base"' EXIT
    # Take a private copy before checking and unpacking it.
    cp "$2" "$base/core.gz"
    if [ "$(shasum -a 256 "$base/core.gz" | cut -d' ' -f1)" = "$digest" ]; then
        gzip -dc "$base/core.gz" > "$base/mihomo"
    else
        echo "Mihomo checksum mismatch."; exit 2
    fi
    rm -f "$base/core.gz"
    chmod 500 "$base/mihomo"
    # Only a fixed template and a 64-character local handoff key enter the root config.
    while IFS= read -r line; do
        case "$line" in
            *'__HANDOFF_KEY__'*) printf '%s%s%s\n' "${line%%__HANDOFF_KEY__*}" "$key" "${line#*__HANDOFF_KEY__}";;
            *) printf '%s\n' "$line";;
        esac
    done < "$src/capture.json.in" > "$base/config.json"
    install -m 500 "$src/run.sh" "$base/run.sh"
    install -m 400 "$src/dns.py" "$base/dns.py"
    install -m 400 "$src/proxy.py" "$base/proxy.py"
    if [ -n "${3:-}" ] && [ -f "$3" ]; then
        install -m 400 "$3" "$base/day8-udp-allow.txt"
    else
        : > "$base/day8-udp-allow.txt"
        chmod 400 "$base/day8-udp-allow.txt"
    fi
    install -m 400 "$src/public-udp.pf" "$base/public-udp.pf"
    "$base/mihomo" -t -d "$base" -f "$base/config.json" >/dev/null
    pfctl -n -a "$anchor" -f "$base/public-udp.pf"
    install -o root -g wheel -m 644 "$src/$label.plist" "$job"
    trap - EXIT
    ;;
update-tun)
    src=$(cd "$(dirname "$0")" && pwd)
    [ -d "$base" ] && [ -x "$base/mihomo" ] || { echo "TUN installation missing."; exit 1; }
    read -r key
    [ "${#key}" = 64 ] || exit 2
    case "$key" in *[!0-9a-f]*) exit 2;; esac
    stage=$(mktemp -d "$base/.upgrade.XXXXXX")
    trap 'rm -rf "$stage"' EXIT
    test_core="$base/mihomo"
    if [ -n "${3:-}" ]; then
        [ -f "$3" ] || { echo "Mihomo archive missing."; exit 2; }
        set_mihomo_digest
        # Take a private copy before checking and unpacking it.
        cp "$3" "$stage/core.gz"
        if [ "$(shasum -a 256 "$stage/core.gz" | cut -d' ' -f1)" = "$digest" ]; then
            gzip -dc "$stage/core.gz" > "$stage/mihomo"
        else
            echo "Mihomo checksum mismatch."; exit 2
        fi
        rm -f "$stage/core.gz"
        chown root:wheel "$stage/mihomo"
        chmod 500 "$stage/mihomo"
        test_core="$stage/mihomo"
    fi
    while IFS= read -r line; do
        case "$line" in
            *'__HANDOFF_KEY__'*) printf '%s%s%s\n' "${line%%__HANDOFF_KEY__*}" "$key" "${line#*__HANDOFF_KEY__}";;
            *) printf '%s\n' "$line";;
        esac
    done < "$src/capture.json.in" > "$stage/config.json"
    chmod 400 "$stage/config.json"
    "$test_core" -t -d "$base" -f "$stage/config.json" >/dev/null
    if [ -n "${2:-}" ] && [ -f "$2" ]; then
        install -m 400 "$2" "$stage/day8-udp-allow.txt"
    else
        : > "$stage/day8-udp-allow.txt"
        chmod 400 "$stage/day8-udp-allow.txt"
    fi
    install -m 400 "$src/public-udp.pf" "$stage/public-udp.pf"
    # Stage allowlist before pfctl syntax check because public-udp.pf references the fixed path.
    if [ -f "$base/day8-udp-allow.txt" ]; then cp "$base/day8-udp-allow.txt" "$stage/old-allow.txt"; fi
    mv "$stage/day8-udp-allow.txt" "$base/day8-udp-allow.txt"
    if ! pfctl -n -a "$anchor" -f "$stage/public-udp.pf"; then
        if [ -f "$stage/old-allow.txt" ]; then mv "$stage/old-allow.txt" "$base/day8-udp-allow.txt"; else rm -f "$base/day8-udp-allow.txt"; fi
        exit 1
    fi
    rm -rf "$rollback"
    mkdir -m 700 "$rollback"
    cp -p "$base/config.json" "$rollback/config.json"
    cp -p "$base/public-udp.pf" "$rollback/public-udp.pf"
    cp -p "$base/run.sh" "$rollback/run.sh"
    if [ -f "$stage/old-allow.txt" ]; then
        cp -p "$stage/old-allow.txt" "$rollback/day8-udp-allow.txt"
        touch "$rollback/had-allow"
    fi
    if [ -x "$stage/mihomo" ]; then cp -p "$base/mihomo" "$rollback/mihomo"; fi
    if [ -x "$stage/mihomo" ]; then mv "$stage/mihomo" "$base/mihomo"; fi
    mv "$stage/config.json" "$base/config.json"
    mv "$stage/public-udp.pf" "$base/public-udp.pf"
    install -m 500 "$src/run.sh" "$base/run.sh"
    if ! pfctl -a "$anchor" -f "$base/public-udp.pf" \
        || ! pfctl -a "$anchor" -t day8_udp_allow -T replace -f "$base/day8-udp-allow.txt" \
        || ! restart_tun; then
        restore_rollback
        exit 1
    fi
    ;;
rollback-tun)
    [ -d "$rollback" ] || { echo "No TUN upgrade rollback snapshot."; exit 1; }
    restore_rollback
    ;;
commit-tun)
    rm -rf "$rollback"
    ;;
guard)
    pfctl -sr 2>/dev/null | grep -Fq 'anchor "com.apple/*"'
    [ -z "$(pfctl -a "$anchor" -sr 2>/dev/null)" ]
    # Only flush an anchor that this installation successfully reserved.
    touch "$base/owns-anchor"
    # Establish the packet filter before the previous tunnel is released.
    pfctl -a "$anchor" -f "$base/public-udp.pf"
    result=$(pfctl -E 2>&1)
    value=$(echo "$result" | awk '/Token/ {print $NF}')
    case "$value" in ''|*[!0-9]*) exit 1;; esac
    echo "$value" > "$token"
    ;;
start) launchctl bootstrap system "$job" ;;
restart)
    restart_tun
    ;;
proxy-apply) /usr/bin/python3 "$base/proxy.py" apply ;;
proxy-restore) if [ -f "$base/proxy.py" ]; then /usr/bin/python3 "$base/proxy.py" restore; fi ;;
stop)
    if launchctl print "system/$label" >/dev/null 2>&1; then launchctl bootout "system/$label"; fi
    if [ -f "$base/proxy.py" ]; then /usr/bin/python3 "$base/proxy.py" restore; fi
    /usr/bin/python3 "$(dirname "$0")/dns.py" restore
    ;;
remove)
    if launchctl print "system/$label" >/dev/null 2>&1; then launchctl bootout "system/$label"; fi
    if [ -f "$base/proxy.py" ]; then /usr/bin/python3 "$base/proxy.py" restore; fi
    /usr/bin/python3 "$(dirname "$0")/dns.py" restore
    if [ -f "$base/owns-anchor" ] || [ -s "$token" ]; then pfctl -a "$anchor" -F rules; fi
    if [ -s "$token" ]; then pfctl -X "$(cat "$token")"; rm -f "$token"; fi
    rm -f "$job"
    rm -rf "$base"
    ;;
udp-count)
    pfctl -a "$anchor" -vvsr 2>/dev/null | awk '/day8-public-udp/{found=1} found && /Packets:/ {for(i=1;i<=NF;i++) if($i=="Packets:"){print $(i+1);exit}}'
    ;;
*) exit 2 ;;
esac
