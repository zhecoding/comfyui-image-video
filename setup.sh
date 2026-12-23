#!/usr/bin/env bash
# Entry point for the Vast.ai web terminal: download this repository and install profiles.
# Without arguments it shows a menu. Profile names can be passed instead.
set -Eeuo pipefail

ARCHIVE_URL="https://github.com/zhecoding/comfyui-image-video/archive/refs/heads/main.tar.gz"
INSTALL_DIR="/opt/comfy-cloud"

echo "正在获取安装程序……"
rm -rf "$INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
curl -fsSL --retry 3 "$ARCHIVE_URL" | tar -xz -C "$INSTALL_DIR" --strip-components=1

if [[ $# -eq 0 ]]; then
  mapfile -t names < <(cd "$INSTALL_DIR/profiles" && printf '%s\n' *.json | sed 's/\.json$//' | sort)
  echo
  echo "要装哪些工作流？"
  for index in "${!names[@]}"; do
    label="$(PYTHONIOENCODING=utf-8 python3 -c '
import json, sys
profile = json.load(open(sys.argv[1], encoding="utf-8"))
print(profile["title"] + "：" + profile["description"])
' "$INSTALL_DIR/profiles/${names[$index]}.json")"
    echo "  $((index + 1)). $label"
  done
  read -r -p "输入编号，多个用空格隔开，然后按回车：" -a choices
  selected=()
  for choice in "${choices[@]}"; do
    if [[ ! "$choice" =~ ^[1-9][0-9]?$ ]] || (( choice > ${#names[@]} )); then
      echo "没有编号 $choice，请重新运行命令。" >&2
      exit 2
    fi
    selected+=("${names[$((choice - 1))]}")
  done
  if [[ ${#selected[@]} -eq 0 ]]; then
    echo "没有选择工作流，请重新运行命令。" >&2
    exit 2
  fi
  set -- "${selected[@]}"
fi

if bash "$INSTALL_DIR/install.sh" "$@"; then
  echo
  echo "[完成] 刷新 ComfyUI 页面，在左侧“工作流”列表里打开。"
else
  echo
  echo "[失败] 先重新运行一次同样的命令，下载好的不会重来。还不行就把上面最后几十行发给 Claude。" >&2
  exit 1
fi
