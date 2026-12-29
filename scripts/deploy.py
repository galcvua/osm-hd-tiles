"""Publish each resolution to its own standalone Worker."""

import argparse
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from tiles import CITY, CONFIG, MAX_FILES, TILE_SIZES, ZOOMS, asset_bounds, check_config, zone_secret

ROOT = Path(__file__).resolve().parents[1]
PNG_COUNT = check_config()
REFRESH_MONTHS = CONFIG.get("refresh_months", 1)


def summary(message):
    print(message, flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
        print(message, file=stream)


def cloudflare(path):
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    token = os.environ["CLOUDFLARE_API_TOKEN"]
    request = Request(f"https://api.cloudflare.com/client/v4/accounts/{account}/workers/{path}",
                      headers={"Authorization": f"Bearer {token}"})
    with urlopen(request, timeout=30) as response:
        return json.load(response)["result"]


def worker_name(resolution):
    prefix = os.environ["WORKER_PREFIX"].strip()
    return f"{prefix}-{CITY}" if resolution == "hd" else f"{prefix}-sd-{CITY}"


def active_version(name):
    # Cloudflare lists the current deployment first, even after a rollback.
    deployments = cloudflare(f"scripts/{name}/deployments")["deployments"]
    versions = deployments[0]["versions"] if deployments else []
    if len(versions) != 1 or versions[0]["percentage"] != 100:
        raise RuntimeError("Expected one version serving 100% of traffic")
    return versions[0]["version_id"]


def tile_host(variable, resolution):
    zone = os.environ.get(variable, "").strip()
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if not re.fullmatch(rf"{label}(?:\.{label})+", zone):
        raise ValueError(f"Missing or invalid domain suffix in {variable}")
    prefix = "osmhd" if resolution == "hd" else "osm"
    return f"{prefix}-{CITY}.{zone}"


def tile_hosts(resolution):
    if CITY != "lowzoom":
        return [tile_host(zone_secret(CONFIG), resolution)]
    hosts = [tile_host(key, resolution) for key in ("TILE_ZONE_DEFAULT", "TILE_ZONE_INTERNATIONAL", "TILE_ZONE_KHARKIV")]
    if len(set(hosts)) != len(hosts):
        raise ValueError("The shared Worker requires distinct zones")
    return hosts


def custom_domain(host, name):
    for domain in cloudflare(f"domains?hostname={host}"):
        if domain["hostname"] == host:
            if domain["service"] != name:
                raise RuntimeError("Custom domain belongs to a different Worker")
            return domain
    return None


def check_routes(name, domains):
    if any(not domain or not domain["enabled"] or domain["previews_enabled"] for domain in domains):
        raise RuntimeError("Expected the custom domain to serve production traffic only")
    settings = cloudflare(f"scripts/{name}/subdomain")
    if settings["enabled"] or settings["previews_enabled"]:
        raise RuntimeError("Disable workers.dev and Version URLs in Domains & Routes")


def renewal_month(created):
    # A manual deployment also starts a fresh interval.
    year, month = divmod(created.month - 1 + REFRESH_MONTHS, 12)
    return datetime(created.year + year, month + 1, 1, tzinfo=timezone.utc)


def current_version(name, version):
    # A rollback creates a new deployment but reuses the older version.
    metadata = cloudflare(f"scripts/{name}/versions/{version}")["metadata"]
    created = datetime.fromisoformat(metadata["created_on"]).astimezone(timezone.utc)
    return datetime.now(timezone.utc) < renewal_month(created)


def deployment_action(resolution):
    name = worker_name(resolution)
    domains = [custom_domain(host, name) for host in tile_hosts(resolution)]
    action = "deploy"
    try:
        version = active_version(name)
    except HTTPError as error:
        # Only a new Worker can claim a previously unused hostname.
        if error.code != 404 or any(domains):
            raise
    else:
        if not all(domains):
            raise RuntimeError("The Worker is missing its custom domain")
        if os.environ["GITHUB_EVENT_NAME"] == "schedule" and current_version(name, version):
            check_routes(name, domains)
            summary("Verified active version and routing. Public previews and workers.dev are off.")
            action = "skip"

    summary(f"Cloudflare tile deployment ({resolution}) — {action}")
    return action


def requested_resolutions():
    if os.environ["GITHUB_EVENT_NAME"] == "schedule":
        return list(TILE_SIZES) if CITY == "lowzoom" else ["hd"]
    requested = os.environ["REQUESTED_RESOLUTION"]
    if requested == "both":
        return list(TILE_SIZES)
    if requested not in TILE_SIZES:
        raise ValueError("Unknown tile resolution")
    return [requested]


def plan():
    pending = [r for r in requested_resolutions() if deployment_action(r) == "deploy"]
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        print("action=deploy" if pending else "action=skip", file=stream)
        print("resolutions=" + " ".join(pending), file=stream)


def tile_expiry(now):
    # Leave the old tiles fresh through the last retry on the 4th (UTC).
    return format_datetime(renewal_month(now).replace(day=5), usegmt=True)


def prepare_assets(output, public, resolution):
    stats = json.loads((output / "statistics.json").read_text())
    if (stats["city"] != CITY or stats.get("png_count", stats["asset_count"]) != PNG_COUNT
            or stats["tile_size"] != TILE_SIZES[resolution] or not 0 < stats["asset_count"] <= MAX_FILES):
        raise ValueError(f"Deployment requires all {PNG_COUNT:,} validated {resolution} PNGs for {CITY}")
    public.mkdir()
    expires = tile_expiry(datetime.now(timezone.utc))
    headers = (ROOT / "_headers").read_text().format(tile_expires=expires)
    (public / "_headers").write_text(headers)
    shutil.move(output / "tiles", public / "tiles")
    if "archive_min_zoom" in CONFIG:
        shutil.move(output / "packs", public / "packs")
        count = sum(1 for path in public.rglob("*") if path.is_file() and path.name != "_headers")
        if count != stats["asset_count"]:
            raise ValueError("Incomplete archive deployment")
    return expires


def publish(resolution):
    name = worker_name(resolution)
    output = Path(os.environ["OUTPUT"]) / resolution
    public = output / "public"
    expires = prepare_assets(output, public, resolution)
    runner = Path(os.environ["RUNNER_TEMP"])
    wrangler = runner / "cloudflare/node_modules/.bin/wrangler"
    log = output / "wrangler-upload.ndjson"
    config = json.loads((ROOT / "wrangler.template.json").read_text())
    config["name"] = name
    config["routes"] = [dict(config["routes"][0], pattern=host) for host in tile_hosts(resolution)]
    config["assets"]["directory"] = str(public.resolve())
    if "archive_min_zoom" in CONFIG:
        config["main"] = str(ROOT / "scripts/worker.mjs")
        # Only direct requests to the internal archive paths run the script first.
        config["assets"].update(binding="ASSETS", run_worker_first=["/packs/*"])
        config["vars"] = {"TILE_EXPIRES": expires, "PACK_BOUNDS": {
            str(z): asset_bounds(z) for z in ZOOMS if z >= CONFIG["archive_min_zoom"]
        }}
    config_path = output / "wrangler.json"
    config_path.write_text(json.dumps(config))
    # Wrangler prints the custom domain and account details in its output.
    subprocess.run([wrangler, "deploy", "--config", config_path], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   env={**os.environ, "WRANGLER_OUTPUT_FILE_PATH": str(log), "WRANGLER_SEND_METRICS": "false"})
    check_routes(name, [custom_domain(host, name) for host in tile_hosts(resolution)])
    records = (json.loads(line) for line in log.read_text().splitlines())
    upload, = (record for record in records if record["type"] == "deploy"
               and record["worker_name"] == name)
    version = upload["version_id"]
    for attempt in range(7):
        if active_version(name) == version:
            break
        if attempt == 6:
            raise RuntimeError("Cloudflare has not activated the new version")
        time.sleep(5)
    summary(f"Published {PNG_COUNT:,} {resolution} PNGs. Verified routing and confirmed "
            "the new version receives 100% of traffic.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["plan", "publish"])
    command = parser.parse_args().command
    for key in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN", "WORKER_PREFIX"):
        if not os.environ.get(key, "").strip():
            raise SystemExit(f"Missing production secret for {key}")
    try:
        if command == "plan":
            plan()
        else:
            for resolution in os.environ["RESOLUTIONS"].split():
                publish(resolution)
    except HTTPError as error:
        raise SystemExit(f"Cloudflare API returned HTTP {error.code}") from None
