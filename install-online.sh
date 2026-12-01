#!/usr/bin/env bash
# Bash reads the entire group before running it, including when fed by curl.
{
    set -euo pipefail

    repository=https://github.com/ShuShengSeven/traffic-balancer
    curl_options=(-q -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 10 --max-time 120)

    release_url=$(curl "${curl_options[@]}" --head --output /dev/null \
        --write-out '%{url_effective}' "$repository/releases/latest")
    tag=${release_url#"$repository/releases/tag/"}
    if [[ ! $tag =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        printf '%s\n' '无法识别 TrafficBalancer 最新正式版的标签。' >&2
        exit 1
    fi

    package="traffic-balancer-$tag"
    archive="$package.tar.gz"
    download_url="$repository/releases/download/$tag"
    temp_dir=$(mktemp -d)
    trap 'rm -rf -- "$temp_dir"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    cd "$temp_dir"

    printf '正在下载 TrafficBalancer %s\n' "$tag"
    curl "${curl_options[@]}" --output "$archive" "$download_url/$archive"
    curl "${curl_options[@]}" --output SHA256SUMS "$download_url/SHA256SUMS"
    checksum=$(awk -v archive="$archive" '$2 == archive || $2 == "*" archive' SHA256SUMS)
    if [[ -z $checksum ]] || ! sha256sum --check --strict <<< "$checksum"; then
        printf '安装包 %s 的 SHA-256 校验失败。\n' "$archive" >&2
        exit 1
    fi

    tar -xzf "$archive"
    if (( EUID == 0 )); then
        bash "./$package/install.sh"
    else
        sudo bash "./$package/install.sh"
    fi
}
