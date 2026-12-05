#!/usr/bin/env bash
# Install official Luau 0.748 Linux x64 compiler/analyzer after verifying the release archive.
# Run from any directory; existing binaries are replaced only after checksum + tool smoke tests.
set -euo pipefail
version=0.748
expected=e6905c04dbccaeff54ca4986b0017f125db5aa301bcb34d0446355cbfee5bc83
tools="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
archive="$tmp/luau-ubuntu.zip"
curl --fail --location --silent --show-error \
  "https://github.com/luau-lang/luau/releases/download/${version}/luau-ubuntu.zip" -o "$archive"
printf '%s  %s\n' "$expected" "$archive" | sha256sum --check --status || {
  echo "Luau ${version} archive SHA-256 mismatch" >&2; exit 1;
}
mkdir "$tmp/extract"
unzip -q "$archive" -d "$tmp/extract"
for name in luau-compile luau-analyze; do
  source="$(find "$tmp/extract" -type f -name "$name" -print -quit)"
  test -n "$source" || { echo "Release archive missing $name" >&2; exit 1; }
  "$source" --help >/dev/null
  install -m 0755 "$source" "$tools/.${name}.new"
done
mv "$tools/.luau-compile.new" "$tools/luau-compile"
mv "$tools/.luau-analyze.new" "$tools/luau-analyze"
compile_sha="$(sha256sum "$tools/luau-compile" | awk '{print $1}')"
analyze_sha="$(sha256sum "$tools/luau-analyze" | awk '{print $1}')"
printf 'version=%s\narchive_sha256=%s\nluau-compile=%s\nluau-analyze=%s\n' \
  "$version" "$expected" "$compile_sha" "$analyze_sha" > "$tools/luau-version.txt"
echo "Installed checksum-verified official Luau ${version} tools."
