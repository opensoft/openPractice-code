#!/usr/bin/env bash
# Install only in a fresh, disposable T026 bench after the base manifest check.
set -euo pipefail
bench=$1
[[ $bench =~ ^openpractice-registry-t026-[a-f0-9]{16}-bench$ ]]
site=registry.localhost
bench_path=$(docker exec "$bench" pwd)
host=apps/t026_host/t026_host
docker exec -i "$bench" env/bin/python -IB - <<'SETUP'
import importlib.util
import json
from pathlib import Path
import sysconfig

site = Path("sites/registry.localhost/site_config.json")
config = json.loads(site.read_bytes())
assert config["registry_bench_acceptance"] == 1
assert "open_practice_portal_host_app" not in config
assert importlib.util.find_spec("t026_host") is None
assert "t026_host" not in Path("sites/apps.txt").read_text().splitlines()
base = Path("apps/t026_host")
base.mkdir()
package = base / "t026_host"
package.mkdir()
(package / "__init__.py").write_text('__version__ = "0.0.1"\n')
(package / "hooks.py").write_text('app_name = "t026_host"\napp_title = "T026 host"\n'
                                  'app_description = "Isolated synthetic portal controls"\n')
for name in ("modules.txt", "patches.txt"):
    (package / name).touch()
with (Path(sysconfig.get_path("purelib")) / "t026_host.pth").open("x") as loader:
    loader.write(str(base.resolve()) + "\n")
with Path("sites/apps.txt").open("a") as apps:
    apps.write("\nt026_host\n")
SETUP
docker cp _t026.py "$bench:$bench_path/$host/_t026.py"
docker cp _t026_oidc.py "$bench:$bench_path/$host/portal_site.py"
if [[ ${2:-} == --staff-comparison ]]; then
    docker cp _t026_staff_oidc.py "$bench:$bench_path/$host/_t026_staff_oidc.py"
fi
docker exec "$bench" bench --site "$site" install-app t026_host
docker exec "$bench" bench --site "$site" set-config open_practice_portal_host_app t026_host
docker exec "$bench" bench --site "$site" list-apps --format json |
    python3 -IB -c 'import json,sys; assert sorted(json.load(sys.stdin)["registry.localhost"]) == ["frappe","open_practice","t026_host"]'
docker exec "$bench" env/bin/python -IB -c '
from importlib.util import find_spec
assert find_spec("t026_host.portal_site")
for name in ("portal_site", "_t026", "_t026_staff_oidc"):
    assert find_spec("open_practice." + name) is None'
echo "STEP t026_host installed separately without portal overlays"
