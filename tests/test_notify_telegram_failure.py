"""scripts/notify-telegram-failure.sh — the OnFailure= alert must reach Telegram.

Run against stub `systemctl` / `hostname` / `curl` on PATH. The curl stub
records its argv (NUL-separated: the text has newlines) and the --config file
the script writes the bot URL into.
"""
from __future__ import annotations

import os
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
  if [[ "$prev" == "--config" ]]; then cp "$a" "$STUB_DIR/config"; fi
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


def _run(tmp_path, *, curl_rc=0, token=TOKEN, pad=0):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("systemctl", _SYSTEMCTL), ("curl", _CURL),
                       ("hostname", "#!/usr/bin/env bash\necho 'pi&<host>'\n")):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    stub = tmp_path / "stub"
    stub.mkdir()
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_DIR": str(stub),
           "RSBS_TELEGRAM_CHAT_ID": "42", "CURL_RC": str(curl_rc), "LC_ALL": "C.UTF-8",
           "PAD": str(pad)}
    if token is not None:
        env["RSBS_TELEGRAM_TOKEN"] = token
    else:
        env.pop("RSBS_TELEGRAM_TOKEN", None)
    r = subprocess.run(["bash", str(SCRIPT), "readsbstats-collector.service"],
                       capture_output=True, env=env)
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
