"""`neuralosd plugin` — discover, enable, test and lock plugins.

    neuralosd plugin list
    neuralosd plugin inspect ./my-plugin
    neuralosd plugin enable acme --instance-dir ./inst --path ./acme-plugin
    neuralosd plugin test ./acme-plugin
    neuralosd plugin new my-probes --kind probes --out ./my-probes
    neuralosd plugin lock --instance-dir ./inst

A plugin is enabled per instance in `plugins.json`; an enabled but broken
plugin fails loudly, because a silently missing capability is worse.
"""
import hashlib
import json
import os
import shutil
import sys

from ..plugins.loader import CONFIG_NAME, LOCK_NAME, load_bundle, plugin_config
from ..plugins.manifest import (MANIFEST_NAME, PluginError, load_manifest,
                                tree_digest, verify_signature)


def _write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def _instance_config(instance_dir, create=False):
    path = os.path.join(instance_dir, CONFIG_NAME)
    config = plugin_config(instance_dir)
    if not config and create:
        config = {"plugins": []}
    config.setdefault("plugins", [])
    return path, config


def _find_entry(config, name):
    for entry in config.get("plugins") or []:
        if isinstance(entry, str):
            if os.path.basename(entry.rstrip("/")) == name:
                return entry
        elif entry.get("name") == name or (
                entry.get("path")
                and os.path.basename(str(entry["path"]).rstrip("/")) == name):
            return entry
    return None


def run(a):
    cmd = getattr(a, "plugin_cmd", None) or "list"
    instance_dir = getattr(a, "instance_dir", None)
    as_json = bool(getattr(a, "json", False))

    try:
        if cmd == "list":
            rows = []
            if instance_dir:
                config = plugin_config(instance_dir)
                for entry in config.get("plugins") or []:
                    rows.append(entry if isinstance(entry, dict)
                                else {"path": entry})
            try:
                from importlib.metadata import entry_points
                for ep in entry_points(group="neuralosd.plugins"):
                    rows.append({"entrypoint": ep.value, "name": ep.name,
                                 "installed": True})
            except Exception:
                pass
            if as_json:
                print(json.dumps({"plugins": rows}, indent=2))
            else:
                for row in rows:
                    print(f"{row.get('name', '-'):24s} "
                          f"{row.get('path') or row.get('entrypoint')}")
                if not rows:
                    print("no plugins enabled or installed")
            return 0

        if cmd == "inspect":
            manifest = load_manifest(getattr(a, "target"))
            print(json.dumps(manifest.to_dict(), indent=2))
            return 0

        if cmd == "enable":
            if not instance_dir:
                print("error: enable needs --instance-dir", file=sys.stderr)
                return 2
            path = getattr(a, "path", None)
            if not path:
                print("error: enable needs --path <plugin directory>",
                      file=sys.stderr)
                return 2
            manifest = load_manifest(path)
            cfg_path, config = _instance_config(instance_dir, create=True)
            entry = _find_entry(config, manifest.name)
            new = {"name": manifest.name, "path": os.path.abspath(path),
                   "enabled": True, "config": {}}
            if entry is not None:
                config["plugins"][config["plugins"].index(entry)] = new
            else:
                config["plugins"].append(new)
            _write_json(cfg_path, config)
            print(f"enabled {manifest.name} for {instance_dir}")
            return 0

        if cmd == "disable":
            if not instance_dir:
                print("error: disable needs --instance-dir", file=sys.stderr)
                return 2
            cfg_path, config = _instance_config(instance_dir, create=True)
            entry = _find_entry(config, getattr(a, "name"))
            if entry is None:
                print(f"error: no plugin {a.name!r} in {cfg_path}",
                      file=sys.stderr)
                return 1
            if isinstance(entry, dict):
                entry["enabled"] = False
            else:
                config["plugins"].remove(entry)
            _write_json(cfg_path, config)
            print(f"disabled {a.name} for {instance_dir}")
            return 0

        if cmd == "test":
            target = getattr(a, "target")
            from ..plugins.sbom import conformance_report
            rep = conformance_report(target)
            if not rep.get("ok"):
                for err in rep.get("errors") or []:
                    print(f"error: {err}", file=sys.stderr)
                return 1
            manifest = load_manifest(target)
            record_info = rep.get("checks") or {}
            caps = rep.get("capabilities") or {}
            probes = caps.get("probes") or []
            print(f"OK {manifest.name} {manifest.version}: "
                  f"{len(probes)} probe(s), "
                  f"{len(caps.get('providers') or [])} provider(s), "
                  f"{len(caps.get('sources') or [])} source(s), "
                  f"{len(caps.get('backends') or [])} backend(s), "
                  f"{len(record_info.get('kinds_registered') or [])} kind(s)")
            for name in probes:
                print(f"  probe {name}")
            for warn in rep.get("warnings") or []:
                print(f"  warning: {warn}")
            return 0

        if cmd == "conformance":
            target = getattr(a, "target")
            from ..plugins.sbom import conformance_report
            rep = conformance_report(target)
            if as_json:
                print(json.dumps(rep, indent=2, default=str))
            else:
                print(("OK" if rep.get("ok") else "FAIL") + " " +
                      str(rep.get("plugin")) + " " +
                      str(rep.get("version") or ""))
                for err in rep.get("errors") or []:
                    print(f"  error: {err}")
                for warn in rep.get("warnings") or []:
                    print(f"  warning: {warn}")
            return 0 if rep.get("ok") else 1

        if cmd == "sbom":
            if not instance_dir:
                print("error: sbom needs --instance-dir", file=sys.stderr)
                return 2
            from ..plugins.sbom import build_sbom
            doc = build_sbom(instance_dir)
            print(json.dumps(doc, indent=2, default=str))
            return 0

        if cmd == "verify":
            if not instance_dir:
                print("error: verify needs --instance-dir", file=sys.stderr)
                return 2
            from ..plugins.sbom import verify_instance_plugins
            rep = verify_instance_plugins(instance_dir)
            if as_json:
                print(json.dumps(rep, indent=2, default=str))
            else:
                print(("OK" if rep.get("ok") else "FAIL") + " " +
                      f"{len(rep.get('plugins') or [])} plugin(s)")
                for row in rep.get("plugins") or []:
                    mark = "OK" if row.get("ok") else "FAIL"
                    print(f"  {mark} {row.get('name')} {row.get('version')}")
                    for err in row.get("errors") or []:
                        print(f"    {err}")
            return 0 if rep.get("ok") else 1

        if cmd == "reload":
            if not instance_dir:
                print("error: reload needs --instance-dir", file=sys.stderr)
                return 2
            bundle = load_bundle(instance_dir)
            print(f"reloaded {len(bundle.registry.records)} plugin(s) for "
                  f"{instance_dir}")
            return 0

        if cmd in ("quarantine", "unquarantine"):
            if not instance_dir:
                print(f"error: {cmd} needs --instance-dir", file=sys.stderr)
                return 2
            cfg_path, config = _instance_config(instance_dir, create=True)
            entry = _find_entry(config, getattr(a, "name"))
            if entry is None:
                print(f"error: no plugin {a.name!r} in {cfg_path}",
                      file=sys.stderr)
                return 1
            if isinstance(entry, dict):
                entry["quarantined"] = (cmd == "quarantine")
            else:
                print("error: cannot quarantine a bare path entry; "
                      "re-enable it with plugin enable first",
                      file=sys.stderr)
                return 1
            _write_json(cfg_path, config)
            print(f"{'quarantined' if cmd == 'quarantine' else 'unquarantined'}"
                  f" {a.name} for {instance_dir}")
            return 0

        if cmd == "new":
            kind = getattr(a, "kind", "probes")
            out = os.path.abspath(getattr(a, "out") or a.name)
            os.makedirs(out, exist_ok=True)
            manifest = {
                "schema": "neuralosd.plugin/2", "name": a.name,
                "version": "0.1.0", "plugin_api": "2", "kinds": [kind],
                "entrypoint": "plugin:register", "runtime": "inprocess",
                "description": f"{a.name} plugin",
                "permissions": {}, "neuralosd": ">=3.6,<4",
            }
            body = ('"""Generated by `neuralosd plugin new`."""\n'
                    "from neuralosd import probe\n"
                    "from neuralosd.plugins.providers import ModelProvider\n"
                    "from neuralosd.plugins.enterprise import (\n"
                    "    JsonPolicyEngine, MemoryCacheStore, MemoryStateStore,\n"
                    "    RedactTransformer, RequiredFieldValidator,\n"
                    "    WeightedRetriever,\n"
                    ")\n\n\n")
            if kind == "model_provider":
                body += (
                    "class Provider(ModelProvider):\n"
                    "    name = %r\n\n"
                    "    def select(self, question, menu, k=8):\n"
                    "        return None   # abstain\n\n\n"
                    "def register(ctx):\n"
                    "    ctx.register_provider(%r, Provider())\n"
                    % (a.name, a.name))
            elif kind == "transformer":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_transformer(\n"
                    "        %r, RedactTransformer(keys=[\"secret\"]))\n"
                    % a.name)
            elif kind == "validator":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_validator(\n"
                    "        %r, RequiredFieldValidator(%r))\n"
                    % (a.name, a.name + "_probe"))
            elif kind == "retriever":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_retriever(\n"
                    "        %r, WeightedRetriever({}))\n" % a.name)
            elif kind == "policy_engine":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_policy_engine(\n"
                    "        %r, JsonPolicyEngine([]))\n" % a.name)
            elif kind == "exporter":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_exporter(%r, lambda row: None)\n"
                    % a.name)
            elif kind == "audit_sink":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_audit_sink(lambda row: None)\n")
            elif kind == "policy_hook":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_policy_hook(lambda q, p, a: None)\n")
            elif kind == "notifier":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_notifier(%r, lambda event, payload: None)\n"
                    % a.name)
            elif kind == "approval_channel":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_approval_channel(\n"
                    "        %r, lambda payload: {\"sent\": False})\n" % a.name)
            elif kind == "auth_provider":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_auth_provider(\n"
                    "        %r, lambda headers, token: None)\n" % a.name)
            elif kind == "tenant_resolver":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_tenant_resolver(\n"
                    "        %r, lambda headers, identity: None)\n" % a.name)
            elif kind == "secret_provider":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_secret_provider(\n"
                    "        %r, lambda ref: None)\n" % a.name)
            elif kind == "cache_store":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_cache_store(%r, MemoryCacheStore())\n"
                    % a.name)
            elif kind == "state_store":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_state_store(%r, MemoryStateStore())\n"
                    % a.name)
            elif kind == "widget":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_widget({\"name\": %r, \"title\": %r})\n"
                    % (a.name, a.name))
            elif kind == "adapter":
                body += (
                    "def register(ctx):\n"
                    "    ctx.register_adapter(%r, lambda spec: [])\n" % a.name)
            elif kind == "source":
                body += (
                    "class Source:\n"
                    "    def profile(self, spec):\n"
                    "        return {\"kind\": %r}\n"
                    "    def probes(self, spec):\n"
                    "        return []\n\n\n"
                    "def register(ctx):\n"
                    "    ctx.register_source(%r, Source())\n"
                    % (a.name, a.name))
            elif kind == "backend":
                body += (
                    "class Backend:\n"
                    "    def deploy(self, instance_dir, *, name, host, port):\n"
                    "        return {\"url\": f\"http://{host}:{port}\", "
                    "\"name\": name}\n"
                    "    @staticmethod\n"
                    "    def available():\n"
                    "        return True\n\n\n"
                    "def register(ctx):\n"
                    "    ctx.register_backend(%r, Backend)\n" % a.name)
            elif kind == "sandbox_runtime":
                body += (
                    "def register(ctx):\n"
                    "    # implement a backend factory and register it here\n"
                    "    pass\n")
            else:
                body += (
                    "@probe(description=%r, triggers=[%r])\n"
                    "def hello():\n"
                    "    return {\"hello\": \"from %s\"}\n\n\n"
                    "def register(ctx):\n"
                    "    ctx.register_probe(hello)\n"
                    % (f"{a.name} hello", f"{a.name} hello", a.name))
            with open(os.path.join(out, MANIFEST_NAME), "w",
                      encoding="utf-8") as fh:
                json.dump(manifest, fh, indent=2)
                fh.write("\n")
            with open(os.path.join(out, "plugin.py"), "w",
                      encoding="utf-8") as fh:
                fh.write(body)
            print(f"created {out} ({kind})")
            print(f"  test it: neuralosd plugin test {out}")
            return 0

        if cmd == "sources":
            names = []
            if instance_dir:
                names = load_bundle(instance_dir).registry.source_names()
            print("\n".join(names) or "no sources")
            return 0

        if cmd == "providers":
            print("\n".join(["deterministic", "ollama", "openai"]))
            return 0

        if cmd == "doctor":
            if not instance_dir:
                print("error: doctor needs --instance-dir", file=sys.stderr)
                return 2
            bundle = load_bundle(instance_dir)
            from ..plugins.sbom import verify_instance_plugins
            health = {}
            for proc in bundle.process_plugins:
                health[proc.manifest.name] = proc.health()
            print(json.dumps({
                "plugins": list(bundle.registry.records),
                "probes": [p._probe.name for p in bundle.probes()],
                "providers": bundle.registry.provider_names(),
                "backends": bundle.registry.backend_names(),
                "capabilities": bundle.registry.capabilities(),
                "process_health": health,
                "verify": verify_instance_plugins(instance_dir),
                "skipped": list(bundle.skipped),
            }, indent=2, default=str))
            return 0

        if cmd == "lock":
            if not instance_dir:
                print("error: lock needs --instance-dir", file=sys.stderr)
                return 2
            config = plugin_config(instance_dir)
            locked = {}
            for entry in config.get("plugins") or []:
                path = entry.get("path") if isinstance(entry, dict) else entry
                if not path:
                    continue
                path = os.path.expanduser(str(path))
                if not os.path.isabs(path):
                    path = os.path.join(instance_dir, path)
                manifest = load_manifest(path)
                from ..plugins.sbom import _tree_files
                locked[manifest.name] = {
                    "version": manifest.version,
                    "integrity": tree_digest(path),
                    "plugin_api": manifest.plugin_api,
                    "kinds": list(manifest.kinds),
                    "runtime": manifest.runtime,
                    "sandbox": manifest.sandbox,
                    "permissions": dict(manifest.permissions),
                    "depends_on": list(manifest.depends_on),
                    "digest": manifest.integrity or "",
                    "files": _tree_files(path),
                }
            _write_json(os.path.join(instance_dir, LOCK_NAME),
                        {"schema": "neuralosd.plugins.lock/2",
                         "lock_version": 2, "plugins": locked})
            print(f"locked {len(locked)} plugin(s) in {instance_dir}")
            return 0

        if cmd == "install":
            source = os.path.abspath(getattr(a, "target"))
            manifest = load_manifest(source)
            dest_root = os.path.abspath(
                os.path.expanduser("~/.neuralosd/plugins"))
            dest = os.path.abspath(os.path.join(dest_root, manifest.name))
            if os.path.commonpath([dest_root, dest]) != dest_root or \
                    os.path.basename(dest) != manifest.name:
                raise PluginError(
                    f"plugin name {manifest.name!r} escapes the plugin "
                    "install directory")
            # Verify BEFORE touching the destination: a refused install must
            # not leave a half-replaced plugin behind.
            if manifest.integrity and tree_digest(source) != manifest.integrity:
                raise PluginError(
                    f"integrity mismatch: {tree_digest(source)} != "
                    f"{manifest.integrity}")
            verify_signature(manifest)
            os.makedirs(dest_root, exist_ok=True)
            if os.path.isdir(dest):
                shutil.rmtree(dest)
            shutil.copytree(source, dest,
                            ignore=shutil.ignore_patterns("__pycache__"))
            print(f"installed {manifest.name} -> {dest}")
            print(f"  enable it: neuralosd plugin enable {manifest.name} "
                  f"--instance-dir <DIR> --path {dest}")
            return 0

        print(f"error: unknown plugin command {cmd}", file=sys.stderr)
        return 2
    except PluginError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
