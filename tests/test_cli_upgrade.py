"""base/cli-upgrade.sh: a new CLI that does not run must not hide the one of the image."""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "base" / "cli-upgrade.sh"
# Like npm: `install` puts a CLI into the user prefix, without its binary as often as $HOLES says.
NPM = r'''#!/bin/bash
echo "$1 ${@: -1}" >> "$LOG"
[ "$1" = install ] && [ -n "$DOWN" ] && exit 1
case "${@: -1}" in *claude*) bin=claude;; *) bin=codex;; esac
[ "$1" = uninstall ] && { rm -f "$NPM_CONFIG_PREFIX/bin/$bin"; exit 0; }
n=$(grep -c "^install .*$bin" "$LOG")
if [ "$bin" = codex ] && [ "$n" -le "$HOLES" ]; then body='echo "Missing optional dependency" >&2; exit 1'; else body="echo $bin 2.0"; fi
printf '#!/bin/bash\n%s\n' "$body" > "$NPM_CONFIG_PREFIX/bin/$bin"; chmod +x "$NPM_CONFIG_PREFIX/bin/$bin"
'''


@pytest.fixture
def run(tmp_path):
    image, home = tmp_path / "image", tmp_path / "home"
    image.mkdir()
    home.mkdir()
    for name, text in (("npm", NPM), ("claude", "#!/bin/bash\necho claude 1.0\n"), ("codex", "#!/bin/bash\necho codex 1.0\n")):
        (image / name).write_text(text)
        (image / name).chmod(0o755)

    def go(holes=0, down=""):
        env = {"PATH": f"{image}:{os.environ['PATH']}", "HOME": str(home), "LOG": str(tmp_path / "log"), "HOLES": str(holes), "DOWN": down}
        r = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
        env["PATH"] = f"{home}/.npm-global/bin:{env['PATH']}"
        codex = subprocess.run(["codex", "--version"], env=env, capture_output=True, text=True, timeout=60).stdout.strip()
        return r.returncode, r.stderr, codex
    return go


def test_an_upgrade(run):
    code, said, codex = run()
    assert code == 0 and codex == "codex 2.0" and "codex CLI codex 1.0 → codex 2.0" in said


def test_a_binary_that_did_not_arrive_is_fetched_again(run):
    code, said, codex = run(holes=1)
    assert code == 0 and codex == "codex 2.0" and "codex CLI codex 1.0 → codex 2.0" in said


def test_an_upgrade_that_stays_broken_gives_way_to_the_cli_of_the_image(run):
    code, said, codex = run(holes=9)
    assert code == 0 and codex == "codex 1.0" and "codex CLI upgrade failed — continuing with codex 1.0" in said


def test_no_network(run):
    code, said, codex = run(down="1")
    assert code == 1 and codex == "codex 1.0" and "continuing with claude 1.0" in said
