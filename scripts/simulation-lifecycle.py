#!/usr/bin/env python3
"""Maintain one installed T554 simulation without creating a new Common namespace."""
import argparse
from copy import deepcopy
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time

spec = importlib.util.spec_from_file_location("install_simulation", Path(__file__).with_name("install-public-simulation.py"))
install = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install)
simulation, call = install.simulation, install.call
FRONTENDS = {"api-docs", "platform-web", "public-web", "tenant-web", "trade-web"}


def inspect(*containers):
    return json.loads(call("docker", "container", "inspect", *containers))


def image_id(ref):
    return call("docker", "image", "inspect", "-f", "{{.Id}}", ref)


class Installation:
    def __init__(self, base):
        self.receipt = base / "installation.json"
        self.journal = base / "service-update.json"
        self.state = json.loads(self.receipt.read_text())
        self.generation = self.state["generation"]
        if not re.fullmatch(r"sim-demo-\d{8}-\d{6}", self.generation):
            raise ValueError("Expected a T554 installation receipt")
        self.root = base / self.generation
        if self.root.is_symlink() or not self.root.is_dir():
            raise ValueError("Installation generation directory is missing")
        self.override = self.root / "compose.images.json"
        db = inspect("dc-saas-mysql")[0]
        labels = db["Config"]["Labels"]
        files = labels.get("com.docker.compose.project.config_files", "").split(",")
        if (labels.get("com.docker.compose.project") != self.generation or len(files) != 2
                or Path(files[1]) != self.override or Path(files[0]).name != "compose.yaml"
                or db["Image"] != self.state["runningImages"].get(db["Name"])):
            raise RuntimeError("The active engine does not own this installation's database")
        self.spec = Path(files[0])
        revision = call("git", "-C", str(self.spec.parent), "rev-parse", "HEAD")
        if revision != self.state["deploymentRevision"]:
            raise RuntimeError("Restore the exact original deployment checkout before maintenance")
        self.compose = ("docker", "compose", "-p", self.generation, "--env-file", str(self.root / "demo.env"),
                        "-f", str(self.spec), "-f", str(self.override))

    def compose_up(self, *services, wait=True):
        readiness = ["--wait", "--wait-timeout", "360"] if wait else []
        try:
            call(*self.compose, "up", "-d", "--no-deps", "--pull", "never", *readiness, *services)
        except RuntimeError as error:
            raise RuntimeError("Compose could not start " + ", ".join(services)) from error

    def assert_running(self):
        if install.inventory(self.generation) != self.state["runningImages"]:
            raise RuntimeError("Running images differ from the installation receipt")

    def wait_funded(self, seconds=240):
        until = time.monotonic() + seconds
        while install.simulation_tenants.funded(self.state["tenants"]) != 10:
            if time.monotonic() >= until:
                raise RuntimeError("Ten funded tenants did not return to active quoting")
            time.sleep(5)

    def recover_update(self):
        if not self.journal.exists():
            return
        change = json.loads(self.journal.read_text())
        if self.state.get("componentUpdates", {}) == change["previousUpdates"]:
            install.write_receipt(self.override, change["previousOverride"])
            self.compose_up(*change["services"])
        self.assert_running()
        self.journal.unlink()

    def update(self, bundle, digest, components):
        if self.state.get("uninstalled"):
            raise RuntimeError("Resume the installation before updating a service")
        self.recover_update()
        self.assert_running()
        if not components or set(components) - FRONTENDS:
            raise ValueError("Select API docs, platform-web, public-web, tenant-web or trade-web; backend rollouts require their own upgrade qualification")
        references = install.import_bundle(bundle, digest, components)
        current = json.loads(self.override.read_text())
        replacement = deepcopy(current)
        changes = {}
        updates = self.state.get("componentUpdates", {}).copy()
        release = json.loads((bundle / "simulation-images.json").read_text())["deploymentRevision"]
        for service, kind in simulation.APPS.items():
            if kind not in references:
                continue
            ref = references[kind]
            old = current["services"][service]
            candidate = image_id(ref)
            if candidate == image_id(old["image"]):
                continue
            changes[service] = candidate
            config = replacement["services"][service]
            config["image"] = ref
            if kind == "public-web":
                self.public_config(old, config, ref, digest)
            updates[kind] = {"deploymentRevision": release, "releaseManifestSha256": digest, "image": ref}
        if not changes:
            print("Selected services already use the requested images")
            return
        install.write_receipt(self.journal, {"services": list(changes), "previousUpdates": self.state.get("componentUpdates", {}),
                                            "previousOverride": current})
        try:
            install.write_receipt(self.override, replacement)
            self.compose_up(*changes)
            expected = self.state["runningImages"].copy()
            for service, candidate in changes.items():
                container = call(*self.compose, "ps", "-a", "-q", service)
                row = inspect(container)[0]
                if row["Image"] != candidate or row["Name"] not in expected:
                    raise RuntimeError(f"{service} did not start with the requested image")
                expected[row["Name"]] = candidate
            if install.inventory(self.generation) != expected:
                raise RuntimeError("An unrelated service changed or the Common cluster is unready")
            self.wait_funded()
            self.state.update(runningImages=expected, componentUpdates=updates)
            install.write_receipt(self.receipt, self.state)
        except Exception:
            self.state = json.loads(self.receipt.read_text())
            self.recover_update()
            raise
        self.journal.unlink()
        print("Updated and verified " + ", ".join(changes))

    def public_config(self, old, new, ref, digest):
        target = "/usr/share/nginx/html/assets/js/config.js"
        sources = [source.removesuffix(":" + target + ":ro") for source in old.get("volumes", [])
                   if source.endswith(":" + target + ":ro")]
        if len(sources) != 1:
            raise RuntimeError("Expected the installed public site's local configuration")
        existing = Path(sources[0])
        control = self.root / "runtime/control"
        if existing.parent != control:
            raise RuntimeError("Invalid public site configuration mount")
        trade = re.findall(r"^\s*tradeBaseUrl:(.+),\s*$", existing.read_text(), re.M)
        candidate = call("docker", "run", "--rm", "--network", "none", "--entrypoint", "cat", ref, target)
        default = '"https://trade.opentradingcore.com/#/trade?location="'
        if len(trade) != 1 or candidate.count(default) != 1:
            raise RuntimeError("Public website trading link configuration changed")
        output = control / f"public-site-{digest}.js"
        output.write_text(candidate.replace(default, trade[0]) + "\n")
        output.chmod(0o644)
        new["volumes"] = [f"{output}:{target}:ro" if item == f"{existing}:{target}:ro" else item
                          for item in old["volumes"]]

    def owned_containers(self):
        ids = call("docker", "ps", "-aq", "--filter", "label=com.docker.compose.project=" + self.generation).splitlines()
        apps = inspect(*ids)
        voters, witnesses = install.core_containers(self.generation)
        bare = inspect(*voters, *witnesses)
        if any(row["Image"] != self.state["runningImages"].get(row["Name"]) for row in apps + bare):
            raise RuntimeError("Installation ownership or image identity changed")
        return {row["Config"]["Labels"]["com.docker.compose.service"]: row for row in apps}, bare

    def uninstall(self):
        self.recover_update()
        apps, core = self.owned_containers()
        if not set(simulation.common.INFRA) <= apps.keys():
            raise RuntimeError("The original database containers are required for uninstall")
        self.state["uninstalled"] = True
        install.write_receipt(self.receipt, self.state)
        services = [apps[service]["Id"] for service in simulation.APPS if service in apps]
        if services:
            call("docker", "stop", "--time", "45", *services)
            call("docker", "container", "rm", *services)
        running = [row["Id"] for row in core if row["State"]["Running"]]
        if running:
            call("docker", "stop", "--time", "45", *running)
        running = [apps[service]["Id"] for service in simulation.common.INFRA if apps[service]["State"]["Running"]]
        if running:
            call("docker", "stop", "--time", "45", *running)
        print(f"{self.generation} uninstalled; database containers, Common containers and volumes retained for reinstall")

    def resume(self):
        self.recover_update()
        if not self.state.get("uninstalled"):
            self.assert_running()
            self.wait_funded()
            return
        apps, core = self.owned_containers()
        if not set(simulation.common.INFRA) <= apps.keys():
            raise RuntimeError("The original database containers are required to reinstall")
        databases = [apps[service]["Id"] for service in simulation.common.INFRA]
        call("docker", "start", *databases)

        def databases_ready():
            return all(row["State"]["Running"] and row["State"].get("Health", {}).get("Status") == "healthy"
                       for row in inspect(*databases))

        simulation.common.until(databases_ready, "original database containers healthy", 360)
        print(f"{self.generation} original databases and ZooKeeper restarted", flush=True)
        witnesses = [row["Id"] for row in core if row["Name"].endswith("-witness")]
        voters = [row["Id"] for row in core if row["Name"].endswith("-hostready")]
        call("docker", "start", *witnesses)
        dependencies = [service for service in simulation.common.APPS if service != "mdsvr"]
        # The gateway and voter discovery start together. Check their final
        # readiness after the original voters have been started, as on first boot.
        self.compose_up(*dependencies, simulation.common.PROJECTION, wait=False)
        call("docker", "start", *voters)
        for row in inspect(*voters):
            name = row["Name"].lstrip("/")
            kind, slot, _ = name.removeprefix(self.generation + "-").split("-")
            service = simulation.common.SERVICES[kind]
            simulation.wait_marker(name, f"COMMON_GATEWAY_DISCOVERY_CERTIFIED service={service} node={service}{slot.upper()}",
                                   since=row["State"]["StartedAt"])
        print(f"{self.generation} four original voters registered through Common", flush=True)
        self.compose_up(*simulation.APPS, wait=False)
        until = time.monotonic() + 480
        while True:
            try:
                self.assert_running()
                break
            except RuntimeError:
                if time.monotonic() >= until:
                    raise
                time.sleep(5)
        self.wait_funded()
        self.state.pop("uninstalled")
        install.write_receipt(self.receipt, self.state)
        print(f"{self.generation} reinstalled with its existing tenants and Common data")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("uninstall", "resume", "update"))
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--bundle", type=Path)
    parser.add_argument("--bundle-sha256")
    parser.add_argument("--component", action="append", default=[])
    args = parser.parse_args()
    if args.operation == "update" and not (args.bundle and args.bundle_sha256 and args.component):
        parser.error("An update requires the release directory, trusted manifest SHA-256 and component names")
    os.umask(0o077)
    base = args.state_dir.absolute()
    if base.is_symlink() or base.stat().st_uid != os.getuid() or base.stat().st_mode & 0o077:
        raise ValueError("Use the private installation directory owned by this account")
    with (base / ".installation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        instance = Installation(base)
        if args.operation == "update":
            instance.update(args.bundle.resolve(strict=True), args.bundle_sha256, set(args.component))
        elif args.operation == "uninstall":
            instance.uninstall()
        else:
            instance.resume()


if __name__ == "__main__":
    try:
        main()
    except (OSError, KeyError, ValueError, RuntimeError) as error:
        sys.exit(str(error))
