#!/usr/bin/env bash
# Run once on the owner’s Mac. This identity is only for local UI tests.
set +x
set -euo pipefail
umask 077

identity='Anpai UI Test Signing (local)'
login_keychain="$(/usr/bin/security login-keychain -d user)"
login_keychain="${login_keychain#"${login_keychain%%[![:space:]]*}"}"
login_keychain="${login_keychain#\"}"
login_keychain="${login_keychain%\"}"
if [[ -z "$login_keychain" ]]; then
  printf '%s\n' '无法确定登录钥匙串。' >&2
  exit 1
fi

if ! identities="$(/usr/bin/security find-identity -p codesigning "$login_keychain")"; then
  printf '%s\n' '无法查询登录钥匙串中的签名身份。' >&2
  exit 1
fi
if printf '%s\n' "$identities" | /usr/bin/grep -Fq -- "\"$identity\""; then
  printf '%s\n' '本机 UI 测试签名身份已存在，无需修改。'
  exit 0
fi

tmp_dir="$(mktemp -d "${TMPDIR:-/tmp}/anpai-ui-sign.XXXXXXXX")"
cleanup() { rm -rf -- "$tmp_dir"; }
trap cleanup EXIT
trap 'exit 1' HUP INT TERM

/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 3650 \
  -subj "/CN=$identity" \
  -addext 'basicConstraints=critical,CA:FALSE' \
  -addext 'keyUsage=critical,digitalSignature' \
  -addext 'extendedKeyUsage=codeSigning' \
  -keyout "$tmp_dir/key.pem" -out "$tmp_dir/cert.pem" 2>/dev/null
ANPAI_UI_P12_PASSWORD="$(/usr/bin/openssl rand -hex 32)"
export ANPAI_UI_P12_PASSWORD
/usr/bin/openssl pkcs12 -export -inkey "$tmp_dir/key.pem" -in "$tmp_dir/cert.pem" \
  -out "$tmp_dir/identity.p12" -name "$identity" -passout env:ANPAI_UI_P12_PASSWORD \
  -keypbe PBE-SHA1-3DES -certpbe PBE-SHA1-3DES -macalg sha1

printf '%s\n' '正在导入登录钥匙串；系统可能要求解锁钥匙串。'
/usr/bin/security import "$tmp_dir/identity.p12" -k "$login_keychain" \
  -T /usr/bin/codesign -P "$ANPAI_UI_P12_PASSWORD"
unset ANPAI_UI_P12_PASSWORD
printf '%s\n' '接下来仅为代码签名信任此证书，系统会要求确认。'
if ! /usr/bin/security add-trusted-cert -p codeSign -r trustRoot -k "$login_keychain" "$tmp_dir/cert.pem"; then
  printf '%s\n' '身份已导入，但未完成信任。请先按 README 删除该身份，再重新运行此脚本。' >&2
  exit 1
fi
printf '%s\n' '本机 UI 测试签名身份已创建。'
# To remove the identity and its user trust settings:
# security delete-identity -t -c 'Anpai UI Test Signing (local)'
