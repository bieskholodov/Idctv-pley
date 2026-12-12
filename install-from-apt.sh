#!/bin/sh
set -eu

REPO_URL="https://bieskholodov.github.io/Idctv-pley"
SOURCE_FILE="/etc/apt/sources.list.d/idctv-pley.list"

if [ "$(id -u)" -ne 0 ]; then
  echo "Run with sudo: sudo sh install-from-apt.sh" >&2
  exit 1
fi

printf '%s\n' "deb [trusted=yes arch=all] ${REPO_URL} stable main" > "${SOURCE_FILE}"
apt-get update
apt-get install -y idctv-pley

echo
echo "IDC TV Player is installed."
echo "Future updates: sudo apt update && sudo apt upgrade"
