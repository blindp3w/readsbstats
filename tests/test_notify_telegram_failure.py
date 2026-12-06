"""scripts/notify-telegram-failure.sh — the OnFailure= alert must reach Telegram.

Run against stub `systemctl` / `hostname` / `curl` on PATH. The curl stub
records its argv (NUL-separated: the text has newlines) and the --config file
the script writes the bot URL into.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "notify-telegram-failure.sh"
TOKEN = "123456:SECRET-test-token"

# 30+ long status lines with HTML specials and multibyte characters. The body
# repeats `&ą` (7 bytes once escaped: `&amp;` + 2-byte `ą`); a PAD prefix of
# 0-6 bytes moves the 3500-byte clamp through every phase of that pattern, so
# some runs cut inside an entity and some inside a UTF-8 character.
_SYSTEMCTL = r"""#!/usr/bin/env bash
printf '%*s' "${PAD:-0}" '' | tr ' ' x
for i in $(seq 1 40); do
  printf '● line %02d <tag> a&b %s\n' "$i" "$(printf '&ą%.0s' $(seq 1 60))"
done
exit 3
"""

_CURL = r"""#!/usr/bin/env bash
printf '%s\0' "$@" > "$STUB_DIR/argv"
prev=""
for a in "$@"; do
  if [[ "$prev" == "--config" ]]; then
    cp "$a" "$STUB_DIR/config"
    printf '%s' "$a" > "$STUB_DIR/config_path"
    # GNU stat first, BSD (macOS) fallback: octal permission bits of the file.
    { stat -c %a "$a" 2>/dev/null || stat -f %Lp "$a"; } > "$STUB_DIR/config_mode"
  fi
  prev="$a"
done
if [[ "${CURL_RC:-0}" != 0 ]]; then
  echo '{"ok":false,"error_code":400,"description":"Bad Request: can'"'"'t parse entities"}'
fi
exit "${CURL_RC:-0}"
"""


@pytest.fixture(autouse=True)
def setup():
    yield


_DEFAULT_UNIT = "readsbstats-collector.service"
_REAL_MKTEMP = shutil.which("mktemp")


def _run(tmp_path, *, curl_rc=0, token=TOKEN, pad=0, chat_id="42", unit=_DEFAULT_UNIT):
    """Run the script against the stubs. Returns (proc, curl_argv, config_text);
    the proc also carries `.stub` (stub dir) and `.tmpdir` (the TMPDIR the
    script's mktemp used) for the temp-file assertions."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("systemctl", _SYSTEMCTL), ("curl", _CURL),
                       ("hostname", "#!/usr/bin/env bash\necho 'pi&<host>'\n"),
                       # macOS's `mktemp` (no template) ignores $TMPDIR; GNU's honours it.
                       # Force $TMPDIR on both so the leftover check is portable.
                       ("mktemp", f'#!/usr/bin/env bash\nexec {_REAL_MKTEMP} "$TMPDIR/tmp.XXXXXXXXXX"\n')):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    stub = tmp_path / "stub"
    stub.mkdir()
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_DIR": str(stub),
           "CURL_RC": str(curl_rc), "LC_ALL": "C.UTF-8", "PAD": str(pad),
           "TMPDIR": str(tmpdir)}
    for key, val in (("RSBS_TELEGRAM_TOKEN", token), ("RSBS_TELEGRAM_CHAT_ID", chat_id)):
        if val is not None:
            env[key] = val
        else:
            env.pop(key, None)
    r = subprocess.run(["bash", str(SCRIPT)] + ([unit] if unit is not None else []),
                       capture_output=True, env=env)
    r.stub, r.tmpdir = stub, tmpdir
    argv = (stub / "argv").read_bytes().split(b"\0")[:-1] if (stub / "argv").exists() else None
    config = (stub / "config").read_text() if (stub / "config").exists() else None
    return r, argv, config


def _text(argv: list[bytes]) -> str:
    raw = next(a for a in argv if a.startswith(b"text="))[len(b"text="):]
    return raw.decode("utf-8")          # must be valid UTF-8 (Telegram rejects otherwise)


@pytest.mark.parametrize("pad", range(7))
def test_message_fits_telegram_limit_and_is_valid_utf8(tmp_path, pad):
    """A2612-24: 30 long status lines exceeded 4096 chars → 400 → alert lost.
    The clamp must not leave a split UTF-8 character (Telegram rejects it)."""
    r, argv, _ = _run(tmp_path, pad=pad)
    assert r.returncode == 0, r.stderr
    # GNU sed passes a split character through (caught by the decode below);
    # BSD sed fails on it and silently drops the line, so check that too.
    assert b"illegal byte sequence" not in r.stderr
    text = _text(argv)
    assert len(text) <= 4096
    assert text.endswith("</pre>")


@pytest.mark.parametrize("pad", range(7))
def test_message_is_escaped_without_a_cut_entity(tmp_path, pad):
    r, argv, _ = _run(tmp_path, pad=pad)
    text = _text(argv)
    body = text.split("<pre>", 1)[1].rsplit("</pre>", 1)[0]
    assert "<tag>" not in body and "&lt;tag&gt;" in body
    assert "a&amp;b" in body
    # No raw `&` that is not the start of a complete entity (a clamp that cuts
    # `&amp;` to `&am` makes Telegram reject the HTML).
    import re
    assert not re.search(r"&(?!(amp|lt|gt);)", body)
    header = text.split("<pre>", 1)[0]
    assert "pi&amp;&lt;host&gt;" in header


def test_token_only_in_the_config_file_and_curl_has_a_timeout(tmp_path):
    r, argv, config = _run(tmp_path)
    assert all(TOKEN.encode() not in a for a in argv)
    assert config is not None and TOKEN in config
    assert b"-m" in argv or any(a.startswith(b"--max-time") for a in argv)


def test_curl_failure_is_logged_but_exits_zero(tmp_path):
    """A failed send must leave a trace in the journal; the unit itself should
    not turn failed because of it."""
    r, argv, _ = _run(tmp_path, curl_rc=22)
    assert r.returncode == 0
    assert b"telegram" in r.stderr.lower()
    assert b"can't parse entities" in r.stderr      # Telegram's reason, not just "failed"
    assert TOKEN.encode() not in r.stderr


def test_missing_token_exits_before_curl(tmp_path):
    r, argv, _ = _run(tmp_path, token=None)
    assert r.returncode != 0
    assert argv is None
    assert b"RSBS_TELEGRAM_TOKEN" in r.stderr


def test_missing_chat_id_exits_before_curl(tmp_path):
    r, argv, _ = _run(tmp_path, chat_id=None)
    assert r.returncode != 0
    assert argv is None
    # The explicit `:?` guard message, not a generic `set -u` "unbound variable".
    assert b"RSBS_TELEGRAM_CHAT_ID not set" in r.stderr
    assert b"unbound variable" not in r.stderr


def test_missing_unit_argument_exits_before_curl(tmp_path):
    r, argv, _ = _run(tmp_path, unit=None)
    assert r.returncode != 0
    assert argv is None
    assert b"unit name required" in r.stderr


def test_curl_receives_chat_id_unit_and_html_parse_mode(tmp_path):
    r, argv, _ = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    assert b"chat_id=42" in argv
    assert b"parse_mode=HTML" in argv
    assert _DEFAULT_UNIT in _text(argv).split("<pre>", 1)[0]


def test_config_file_is_mode_600_and_removed_on_exit(tmp_path):
    r, argv, config = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    cfg_path = (r.stub / "config_path").read_text()
    # The URL (with the bot token) went through a file inside our TMPDIR ...
    assert cfg_path.startswith(str(r.tmpdir)), cfg_path
    # ... which was owner-only while curl read it ...
    assert (r.stub / "config_mode").read_text().strip() == "600"
    # ... and is gone once the script has exited (EXIT trap).
    assert not Path(cfg_path).exists()
    assert list(r.tmpdir.iterdir()) == []


def test_config_file_removed_even_when_curl_fails(tmp_path):
    r, _, _ = _run(tmp_path, curl_rc=22)
    assert r.returncode == 0
    assert list(r.tmpdir.iterdir()) == []
