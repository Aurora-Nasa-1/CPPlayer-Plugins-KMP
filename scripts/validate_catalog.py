"""Validate the static catalog; optionally verify published ZIPs without running code."""

import argparse
import hashlib
import io
import json
import re
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

MAX_PACKAGE = 256 * 1024 * 1024
RESERVED = {"con", "prn", "aux", "nul"} | {
    f"{prefix}{i}" for prefix in ("com", "lpt") for i in range(1, 10)
}
SEMVER = re.compile(
    r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def https_url(value):
    parsed = urllib.parse.urlsplit(value)
    require(
        parsed.scheme == "https" and parsed.hostname and not parsed.username
        and not parsed.password and not parsed.fragment,
        f"Invalid HTTPS URL: {value}",
    )
    return value


def safe_path(value):
    require(isinstance(value, str) and 0 < len(value) <= 512, "Invalid archive path")
    require("\\" not in value and ":" not in value, f"Unsafe archive path: {value}")
    for part in value.split("/"):
        require(
            part and part not in (".", "..") and not part.endswith((".", " "))
            and part.split(".")[0].lower() not in RESERVED
            and all(ord(c) >= 32 for c in part),
            f"Unsafe archive path: {value}",
        )


def validate_catalog(data):
    require(data.get("schemaVersion") == 1, "Unsupported schemaVersion")
    require(isinstance(data.get("name"), str) and 0 < len(data["name"].strip()) <= 120, "Invalid catalog name")
    plugins = data.get("plugins", [])
    require(isinstance(plugins, list) and len(plugins) <= 1000, "Invalid plugin list")
    seen = set()
    for p in plugins:
        identity = (p["kind"], p["id"])
        require(identity not in seen, "Duplicate kind:id")
        seen.add(identity)
        require(p["kind"] in ("provider", "lyrics"), "Invalid kind")
        require(re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,127}", p["id"]), "Invalid plugin id")
        require(".." not in p["id"] and not p["id"].endswith(".") and p["id"].split(".")[0] not in RESERVED, "Unsafe plugin id")
        require(isinstance(p["name"], str) and 0 < len(p["name"].strip()) <= 120, "Invalid plugin name")
        match = SEMVER.fullmatch(p["version"])
        require(match is not None, "Invalid SemVer")
        pre = match.group(4)
        require(not pre or not any(x.isdigit() and len(x) > 1 and x[0] == "0" for x in pre.split(".")), "Leading-zero prerelease")
        require(type(p.get("apiVersion", 1)) is int and p.get("apiVersion", 1) > 0, "Invalid apiVersion")
        require(type(p.get("minHostApiVersion", 1)) is int and p.get("minHostApiVersion", 1) > 0, "Invalid minHostApiVersion")
        require(len(p.get("description", "")) <= 8192 and len(p.get("changelog", "")) <= 16384, "Text too long")
        if p["kind"] == "lyrics":
            require(type(p.get("versionCode")) is int and p["versionCode"] > 0, "Missing lyrics versionCode")
        artifacts = p["artifacts"]
        require(isinstance(artifacts, list) and 1 <= len(artifacts) <= 32, "Invalid artifacts")
        targets = set()
        for a in artifacts:
            platform, arch = a["platform"], a.get("arch", "any")
            require(platform in ("any", "windows", "linux", "macos", "android"), "Invalid platform")
            require(arch in ("any", "x64", "arm64", "armv7"), "Invalid arch")
            require((platform, arch) not in targets, "Duplicate target artifact")
            targets.add((platform, arch))
            runtimes = ("http", "jni", "native", "binary", "js", "script") if p["kind"] == "provider" else ("rhino-js",)
            require(a["runtime"] in runtimes, "Invalid runtime")
            if a["runtime"] in ("jni", "native", "binary"):
                require(platform != "any" and arch != "any", "Native artifact needs an exact target")
            require(not (platform == "android" and a["runtime"] == "binary"), "Android binary not supported")
            https_url(a["url"])
            require(re.fullmatch(r"[0-9a-f]{64}", a["sha256"]), "Invalid SHA-256")
            require(type(a["bytes"]) is int and 1 <= a["bytes"] <= MAX_PACKAGE, "Invalid package length")
    return plugins


class HttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(artifact):
    opener = urllib.request.build_opener(HttpsRedirect())
    request = urllib.request.Request(https_url(artifact["url"]), headers={"User-Agent": "CPPlayer-Catalog-Validator/1"})
    with opener.open(request, timeout=60) as response:
        require(response.status == 200, f"HTTP {response.status}")
        payload = response.read(artifact["bytes"] + 1)
    require(len(payload) == artifact["bytes"], "Package length mismatch")
    require(hashlib.sha256(payload).hexdigest() == artifact["sha256"], "SHA-256 mismatch")
    return payload


def verify_archive(plugin, artifact, payload):
    require(len(payload) == artifact["bytes"], "Package length mismatch")
    require(hashlib.sha256(payload).hexdigest() == artifact["sha256"], "SHA-256 mismatch")
    lyrics = plugin["kind"] == "lyrics"
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        entries = archive.infolist()
        require(len(entries) <= (512 if lyrics else 4096), "Too many archive entries")
        seen, total = set(), 0
        for entry in entries:
            name = entry.filename.rstrip("/")
            safe_path(name)
            require(name.lower() not in seen, "Case-insensitive duplicate archive path")
            seen.add(name.lower())
            require(name == "manifest.json" or not name.lower().endswith("/manifest.json"), "Nested manifest")
            if entry.is_dir():
                continue
            size = 0
            with archive.open(entry) as stream:
                while chunk := stream.read(65536):
                    size += len(chunk)
                    total += len(chunk)
                    require(size <= (16 * 1024 * 1024 if lyrics else MAX_PACKAGE), "Entry too large")
                    require(total <= (64 * 1024 * 1024 if lyrics else 512 * 1024 * 1024), "Archive expands too far")
            if name == "manifest.json":
                require(size <= 256 * 1024, "Manifest too large")
        m = json.loads(archive.read("manifest.json").decode("utf-8"))
        require(m["id"] == plugin["id"], "Manifest ID mismatch")
        require(m["versionName" if lyrics else "version"] == plugin["version"], "Manifest version mismatch")
        require(m.get("apiVersion", 1) == plugin.get("apiVersion", 1), "Manifest API mismatch")
        require(m.get("minHostApiVersion", 1) == plugin.get("minHostApiVersion", 1), "Manifest minimum host API mismatch")
        if lyrics:
            require(m.get("versionCode", 1) == plugin["versionCode"], "Manifest versionCode mismatch")
            safe_path(m.get("entry", "source.js"))
            require(m.get("entry", "source.js") in archive.namelist(), "Missing lyric entry")
            for path in m.get("includeDirs", []):
                safe_path(path)
        else:
            require(m["type"] == artifact["runtime"], "Manifest runtime mismatch")
            if m["type"] == "http":
                url = urllib.parse.urlsplit(m["entryPoint"])
                require(url.scheme in ("http", "https") and url.hostname and not url.username, "Invalid HTTP entry")
            elif m["type"] in ("js", "script"):
                safe_path(m["entryPoint"])
                require(m["entryPoint"] in archive.namelist(), "Missing script entry")
            else:
                safe_path(m["entryPoint"])
                abi = {"x64": "x86_64", "arm64": "arm64-v8a", "armv7": "armeabi-v7a"}[artifact["arch"]]
                paths = (m["entryPoint"], f"lib/{abi}/{m['entryPoint']}")
                require(any(path in archive.namelist() and not archive.getinfo(path).is_dir() for path in paths), "Missing native entry")


ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")
V2_PLATFORMS = {"any", "windows", "linux", "macos", "android", "web"}
V2_ARCHES = {"any", "x64", "arm64", "armv7", "x86", "wasm32"}
V2_RUNTIMES = {"js", "script", "native", "jni", "rhino-js"}
V2_NATIVE_EXPORTS = {"jni", "c-abi-v1"}


def positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def semver_tuple(value):
    match = SEMVER.fullmatch(value)
    return tuple(int(match.group(index)) for index in (1, 2, 3))


def validate_catalog_v2(data):
    require(data.get("schemaVersion") == 2, "Unsupported v2 schemaVersion")
    repository = data.get("repository") or {}
    require(bool(ID_PATTERN.fullmatch(str(repository.get("id", "")))), "Invalid v2 repository id")
    require(isinstance(repository.get("name"), str) and repository["name"].strip(), "Invalid v2 repository name")
    plugins = data.get("plugins")
    require(isinstance(plugins, list) and len(plugins) <= 2000, "Invalid v2 plugin list")
    seen = set()
    for p in plugins:
        key = f"{p.get('kind')}:{p.get('id')}"
        require(key not in seen, f"Duplicate v2 plugin: {key}")
        seen.add(key)
        require(p.get("kind") in ("provider", "lyrics"), f"Invalid v2 kind: {key}")
        require(bool(ID_PATTERN.fullmatch(str(p.get("id", "")))), f"Invalid v2 plugin id: {key}")
        require(bool(ID_PATTERN.fullmatch(str(p.get("publisher", "")))), f"Invalid v2 publisher: {key}")
        require(isinstance(p.get("name"), str) and p["name"].strip(), f"Invalid v2 plugin name: {key}")
        require(p.get("status", "active") in ("active", "retired"), f"Invalid v2 plugin status: {key}")
        releases = p.get("releases")
        require(isinstance(releases, list) and 1 <= len(releases) <= 50, f"Invalid v2 releases: {key}")
        versions = set()
        for release in releases:
            require(isinstance(release.get("version"), str) and SEMVER.fullmatch(release["version"]),
                    f"Invalid v2 version: {key}")
            require(release["version"] not in versions, f"Duplicate v2 release: {key} {release['version']}")
            versions.add(release["version"])
            require(release.get("channel") in ("stable", "beta", "nightly"),
                    f"Invalid v2 channel: {key} {release['version']}")
            require(release.get("status") in ("active", "deprecated", "yanked", "revoked"),
                    f"Invalid v2 status: {key} {release['version']}")
            if p["kind"] == "lyrics":
                require(positive_int(release.get("versionCode")),
                        f"Lyrics release needs versionCode: {key} {release['version']}")
            requires = release.get("requires") or {}
            require(isinstance(requires.get("contract"), str) and requires["contract"].strip(),
                    f"Invalid v2 contract: {key} {release['version']}")
            host_api = requires.get("hostApi") or {}
            require(positive_int(host_api.get("min", 1)), f"Invalid v2 host API: {key}")
            if host_api.get("max") is not None:
                require(positive_int(host_api["max"]) and host_api["max"] >= host_api.get("min", 1),
                        f"Invalid v2 host API range: {key}")
            require(positive_int(requires.get("apiVersion", 1)), f"Invalid v2 apiVersion: {key}")
            app = requires.get("app")
            if app is not None:
                for bound in ("min", "max"):
                    if app.get(bound) is not None:
                        require(SEMVER.fullmatch(app[bound]), f"Invalid v2 app range: {key}")
                if app.get("min") and app.get("max"):
                    require(semver_tuple(app["min"]) <= semver_tuple(app["max"]),
                            f"Invalid v2 app range order: {key}")
            require(isinstance(requires.get("features", []), list), f"Invalid v2 features: {key}")
            artifacts = release.get("artifacts")
            require(isinstance(artifacts, list) and 1 <= len(artifacts) <= 32,
                    f"Invalid v2 artifacts: {key} {release['version']}")
            targets = set()
            for artifact in artifacts:
                target = artifact.get("target") or {}
                platform, arch = target.get("platform"), target.get("arch", "any")
                require(platform in V2_PLATFORMS and arch in V2_ARCHES,
                        f"Invalid v2 target: {key} {release['version']}")
                runtime = artifact.get("runtime")
                require(runtime in V2_RUNTIMES, f"Invalid v2 runtime: {key}")
                priority = artifact.get("priority", 0)
                require(isinstance(priority, int) and not isinstance(priority, bool) and 0 <= priority <= 1000,
                        f"Invalid v2 priority: {key}")
                if runtime in ("native", "jni"):
                    require(platform != "any" and arch != "any", f"Native v2 artifact needs exact target: {key}")
                    exports = artifact.get("nativeExports") or []
                    require(isinstance(exports, list) and exports and set(exports) <= V2_NATIVE_EXPORTS,
                            f"Invalid v2 nativeExports: {key}")
                identity = (platform, arch, priority)
                require(identity not in targets, f"Duplicate v2 target/priority: {key}")
                targets.add(identity)
                https_url(artifact.get("url", ""))
                if artifact.get("sha256") is not None:
                    require(re.fullmatch(r"[0-9a-f]{64}", artifact["sha256"]),
                            f"Invalid v2 SHA-256: {key}")
    return plugins


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", nargs="?", type=Path, default=Path(__file__).resolve().parents[1] / "index.json")
    parser.add_argument("--verify-packages", action="store_true")
    args = parser.parse_args()
    payload = args.catalog.read_bytes()
    require(len(payload) <= 16 * 1024 * 1024, "Catalog too large")
    data = json.loads(payload.decode("utf-8"))
    if data.get("schemaVersion") == 2:
        plugins = validate_catalog_v2(data)
        print(f"Validated v2 catalog with {len(plugins)} plugin(s)")
        return
    require(len(payload) <= 5 * 1024 * 1024, "Catalog too large")
    plugins = validate_catalog(data)
    downloaded = {}
    for plugin in plugins:
        for artifact in plugin["artifacts"]:
            if args.verify_packages:
                key = (artifact["url"], artifact["sha256"], artifact["bytes"])
                if key not in downloaded:
                    downloaded[key] = fetch(artifact)
                verify_archive(plugin, artifact, downloaded[key])
    print(f"Validated {len(plugins)} plugin(s); package checks: {args.verify_packages}")


if __name__ == "__main__":
    main()
