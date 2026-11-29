#!/bin/sh
# Finding a Python for Wardroom. Sourced by ./wardroom and ops/setup-user.sh; plain POSIX sh, changes nothing.
#
#   find_python && "$PY" ...
#
# Sets PY to the first interpreter that can do everything: 3.11 or newer, tarfile extraction filters (Stoa unpacks
# apps with them), and venv with ensurepip. Failing that, PY_PARTIAL is one that is merely 3.11 or newer, if any.
# PATH comes first, then the places version managers and installers keep Pythons without putting them on PATH.

# 0: can do everything. 10: new enough, but something is missing. Anything else: not usable.
_python_grade() {
  _path=$(command -v "$1" 2>/dev/null) || return 1
  # Without Apple's command line tools, this one is a stub that opens an installer dialog.
  if [ "$_path" = /usr/bin/python3 ] && [ "$(uname -s 2>/dev/null)" = Darwin ] \
     && ! xcode-select -p >/dev/null 2>&1; then
    return 1
  fi
  "$1" -c '
import sys
if sys.version_info < (3, 11):
    sys.exit(1)
try:
    import ensurepip, tarfile, venv
    tarfile.data_filter
except (ImportError, AttributeError):
    sys.exit(10)
' </dev/null >/dev/null 2>&1
}

_python_try() {
  _python_grade "$1"
  case $? in
    0) PY=$1; return 0 ;;
    10) [ -n "$PY_PARTIAL" ] || PY_PARTIAL=$1 ;;
  esac
  return 1
}

find_python() {
  PY='' PY_PARTIAL=''
  _home=${HOME:-/nonexistent}
  # Settled releases first: the newest may not have wheels for every dependency yet.
  _names='python3.13 python3.12 python3.14 python3.11 python3.15 python3.16'

  for _candidate in python3 python $_names; do
    _python_try "$_candidate" && return 0
  done

  # Homebrew (Apple silicon, Intel, Linux), MacPorts, python.org, Debian-style /usr/local, user installs.
  for _dir in /opt/homebrew/bin /usr/local/bin /home/linuxbrew/.linuxbrew/bin /opt/local/bin \
              "$_home/.local/bin" "$_home/bin" /usr/bin; do
    for _name in python3 $_names; do
      [ -x "$_dir/$_name" ] && _python_try "$_dir/$_name" && return 0
    done
  done
  for _candidate in \
    /opt/homebrew/opt/python@3.*/bin/python3.[0-9]* /usr/local/opt/python@3.*/bin/python3.[0-9]* \
    /Library/Frameworks/Python.framework/Versions/3.*/bin/python3 \
    "${PYENV_ROOT:-$_home/.pyenv}"/versions/*/bin/python3 \
    "${ASDF_DATA_DIR:-$_home/.asdf}"/installs/python/*/bin/python3 \
    "${MISE_DATA_DIR:-${XDG_DATA_HOME:-$_home/.local/share}/mise}"/installs/python/*/bin/python3 \
    "$_home"/miniconda3/bin/python3 "$_home"/miniforge3/bin/python3 "$_home"/mambaforge/bin/python3 \
    "$_home"/anaconda3/bin/python3 /opt/miniconda3/bin/python3 /opt/anaconda3/bin/python3 \
    /opt/homebrew/Caskroom/mini*/base/bin/python3 \
    "$_home"/.nix-profile/bin/python3 /run/current-system/sw/bin/python3
  do
    case $_candidate in *-config) continue ;; esac
    [ -x "$_candidate" ] && _python_try "$_candidate" && return 0
  done

  # uv: ask it (its directory can be configured), never letting it download; then look where it keeps them.
  for _uv in uv "$_home/.local/bin/uv" "$_home/.cargo/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
    command -v "$_uv" >/dev/null 2>&1 || continue
    _candidate=$("$_uv" python find --no-project --system --no-python-downloads '>=3.11' 2>/dev/null) || continue
    [ -n "$_candidate" ] && _python_try "$_candidate" && return 0
  done
  for _candidate in "${UV_PYTHON_INSTALL_DIR:-${XDG_DATA_HOME:-$_home/.local/share}/uv/python}"/*/bin/python3; do
    [ -x "$_candidate" ] && _python_try "$_candidate" && return 0
  done
  return 1
}
